from __future__ import annotations

import datetime
import json
import urllib.parse
import uuid
from typing import cast
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import dateutil
import pytest
from freezegun import freeze_time
from jwcrypto.jwt import JWT
from sqlalchemy import delete

from api.circulation import (
    EllibsStreamingFulfillment,
    FetchFulfillment,
    HoldInfo,
    RedirectFulfillment,
    StreamingFulfillment,
)
from api.circulation_exceptions import (
    AlreadyOnHold,
    CannotFulfill,
    CannotLoan,
    CannotReturn,
    CurrentlyAvailable,
    NoAvailableCopies,
    NoLicenses,
    NotCheckedOut,
    NotOnHold,
)
from api.integration.demarque_webreader import DEMARQUE_WEBREADER_REL
from api.integration.lcp.status import LoanStatus
from api.integration.license_providers.odl.api import LicenseRefreshResult
from api.integration.license_providers.odl.errors import OpdsWithOdlException
from api.integration.license_providers.odl.v1.api import ODLAPI
from api.integration.license_providers.odl.v1.importer import BaseODLImporter
from core.metadata_layer import LicenseData
from core.model.collection import Collection
from core.model.constants import MediaTypes
from core.model.licensing import (
    DeliveryMechanism,
    LicensePool,
    LicensePoolDeliveryMechanism,
    LicenseStatus,
)
from core.model.patron import Hold, Loan
from core.util.datetime_helpers import datetime_utc, utc_now
from core.util.http import BadResponseException, RemoteIntegrationException
from tests.fixtures.api_odl import mirror_local_license_state
from tests.fixtures.database import DatabaseTransactionFixture
from tests.fixtures.odl import OPDS2WithODLApiFixture


class TestODLAPI:
    @pytest.fixture(autouse=True)
    def license_source_mirrors_local_state(
        self, request: pytest.FixtureRequest
    ) -> None:
        """Keep the source in sync with local licenses unless a test overrides it."""
        if "opds2_with_odl_api_fixture" not in request.fixturenames:
            return
        fixture = request.getfixturevalue("opds2_with_odl_api_fixture")
        mirror_local_license_state(fixture.api)

    def test_notification_refresh_skips_permanently_unavailable_licenses(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        fixture = opds2_with_odl_api_fixture
        hold, _ = fixture.pool.on_hold_to(
            fixture.patron,
            start=utc_now(),
            end=utc_now() + datetime.timedelta(days=1),
            position=0,
        )
        active = fixture.setup_license(concurrency=1, available=1)
        unavailable = fixture.db.license(
            fixture.pool,
            status=LicenseStatus.unavailable,
            checkouts_available=0,
            terms_concurrency=1,
        )
        unavailable.status_url = "https://source/unavailable"
        fixture.api._fetch_license_data = MagicMock(
            return_value=LicenseData(
                identifier=cast(str, active.identifier),
                checkout_url=active.checkout_url,
                status_url=cast(str, active.status_url),
                status=LicenseStatus.available,
                checkouts_available=1,
                terms_concurrency=1,
            )
        )

        eligible = fixture.api.refresh_hold_availability(fixture.pool)

        # Permanently unavailable licenses are skipped; the active license alone
        # verifies enough capacity for the ready hold.
        assert eligible == {hold.id}
        fixture.api._fetch_license_data.assert_called_once_with(active)

    @freeze_time()
    def test_notification_refresh_requeues_unavailable_ready_holds(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        fixture = opds2_with_odl_api_fixture
        now = utc_now()
        first, _ = fixture.pool.on_hold_to(
            fixture.patron,
            start=now - datetime.timedelta(days=2),
            end=now + datetime.timedelta(days=1),
            position=0,
        )
        second, _ = fixture.pool.on_hold_to(
            db.patron(),
            start=now - datetime.timedelta(days=1),
            end=now + datetime.timedelta(days=1),
            position=0,
        )
        third, _ = fixture.pool.on_hold_to(db.patron(), start=now, position=1)
        license_ = fixture.setup_license(concurrency=2, available=2)
        fixture.api._fetch_license_data = MagicMock(
            return_value=LicenseData(
                identifier=cast(str, license_.identifier),
                checkout_url=license_.checkout_url,
                status_url=cast(str, license_.status_url),
                status=LicenseStatus.available,
                checkouts_available=0,
                terms_concurrency=2,
            )
        )

        eligible = fixture.api.refresh_hold_availability(fixture.pool)

        # The source reports zero copies, so both existing pickup holds return
        # to their start-date positions in the waiting queue.
        assert eligible == set()
        assert fixture.pool.licenses_available == 0
        assert fixture.pool.licenses_reserved == 0
        assert fixture.pool.patrons_in_hold_queue == 3
        assert [first.position, second.position, third.position] == [1, 2, 3]
        assert first.end == now + datetime.timedelta(days=365)
        assert second.end == now + datetime.timedelta(days=365)
        assert third.end == now + datetime.timedelta(days=365)
        fixture.api._fetch_license_data.assert_called_once_with(license_)

    @freeze_time()
    def test_notification_partial_refresh_requeues_unverified_holds(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        fixture = opds2_with_odl_api_fixture
        now = utc_now()
        first, _ = fixture.pool.on_hold_to(
            fixture.patron, start=now, end=now + datetime.timedelta(days=1), position=0
        )
        second, _ = fixture.pool.on_hold_to(
            db.patron(), start=now, end=now + datetime.timedelta(days=1), position=0
        )
        first_license = fixture.setup_license(concurrency=1, available=1)
        second_license = db.license(
            fixture.pool, checkouts_available=1, terms_concurrency=1
        )
        second_license.status_url = "https://source/second"
        fixture.pool.update_availability_from_licenses()
        fixture.api._fetch_license_data = MagicMock(
            side_effect=[
                # The first license is verified as 0 checkouts, so it adds no
                # capacity for either ready hold.
                LicenseData(
                    identifier=cast(str, first_license.identifier),
                    checkout_url=first_license.checkout_url,
                    status_url=cast(str, first_license.status_url),
                    status=LicenseStatus.available,
                    checkouts_available=0,
                    terms_concurrency=1,
                ),
                # The second license cannot be verified and is treated as
                # unavailable too. With no verified capacity, both holds return
                # to the waiting queue.
                RuntimeError("source unavailable"),
            ]
        )

        eligible = fixture.api.refresh_hold_availability(fixture.pool)

        assert eligible == set()
        assert fixture.pool.licenses_reserved == 0
        assert [first.position, second.position] == [1, 2]
        assert first.end == now + datetime.timedelta(days=365)
        assert second.end == now + datetime.timedelta(days=365)
        assert first_license.checkouts_available == 0
        assert second_license.checkouts_available == 0
        assert second_license.status == LicenseStatus.available

    def test_refresh_license_data_reports_partial_fetch_without_applying_it(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        fixture = opds2_with_odl_api_fixture
        first = fixture.setup_license(concurrency=1, available=1)
        second = fixture.db.license(
            fixture.pool, checkouts_available=1, terms_concurrency=1
        )
        second.status_url = "https://source/second"
        first_data = LicenseData(
            identifier=cast(str, first.identifier),
            checkout_url=first.checkout_url,
            status_url=cast(str, first.status_url),
            status=LicenseStatus.available,
            checkouts_available=0,
            terms_concurrency=1,
        )
        fixture.api._fetch_license_data = MagicMock(
            side_effect=[first_data, RuntimeError("source unavailable")]
        )
        first.unsuccessful_refresh = utc_now() - datetime.timedelta(hours=1)

        result = fixture.api.refresh_license_data(fixture.pool)

        # Fetching is separate from applying: a successful response is retained
        # in the result, while the local license stays unchanged for now.
        assert result.fetched == (first_data,)
        assert result.failed == (second,)
        assert result.complete is False
        assert result.verified_capacity == 0
        assert first.checkouts_available == 1
        assert first.refreshed is not None
        assert first.unsuccessful_refresh is None

    def test_refresh_license_data_updates_success_and_continues_after_failure(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        fixture = opds2_with_odl_api_fixture
        first = fixture.license
        first.status_url = "https://source/first"
        second = fixture.db.license(
            fixture.pool, checkouts_available=1, terms_concurrency=1
        )
        second.status_url = "https://source/second"
        first_data = LicenseData(
            identifier=cast(str, first.identifier),
            checkout_url=first.checkout_url,
            status_url=first.status_url,
            status=LicenseStatus.available,
            checkouts_available=1,
            terms_concurrency=1,
        )
        fixture.api._fetch_license_data = MagicMock(
            side_effect=[first_data, RuntimeError("source unavailable")]
        )
        previously_failed = utc_now() - datetime.timedelta(hours=1)
        first.unsuccessful_refresh = previously_failed
        previously_checked = utc_now() - datetime.timedelta(days=1)
        fixture.pool.last_checked = previously_checked

        fixture.api.update_licensepool_and_hold_queue(fixture.pool, refresh_source=True)

        # Apply the successful license result and zero the one whose refresh failed.
        assert first.checkouts_available == 1
        assert second.checkouts_available == 0
        assert second.status == LicenseStatus.available
        assert first.last_checked is not None
        assert first.refreshed is not None
        assert fixture.pool.last_checked == previously_checked
        assert fixture.pool.licenses_reserved == 0

    def test_missing_status_url_requeues_hold_without_marking_pool_checked(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        fixture = opds2_with_odl_api_fixture
        hold, _ = fixture.pool.on_hold_to(
            fixture.patron,
            start=utc_now(),
            end=utc_now() + datetime.timedelta(days=1),
            position=0,
        )
        previously_checked = utc_now() - datetime.timedelta(days=1)
        fixture.pool.update_availability_from_licenses(as_of=previously_checked)
        assert fixture.pool.licenses_reserved == 1
        fixture.license.checkouts_available = 0
        fixture.license.status_url = None

        fixture.api.update_licensepool_and_hold_queue(fixture.pool, refresh_source=True)

        # Without a status URL, the stale ready reservation is removed, but the
        # failed refresh does not advance the pool's last-checked timestamp.
        assert fixture.pool.last_checked == previously_checked
        assert fixture.pool.licenses_reserved == 0
        assert hold.position == 1
        assert hold.end is not None
        assert utc_now() + datetime.timedelta(days=364) < hold.end
        assert hold.end < utc_now() + datetime.timedelta(days=366)
        assert fixture.license.status == LicenseStatus.available

    @pytest.mark.parametrize(
        "status_code",
        [pytest.param(200, id="existing loan"), pytest.param(200, id="new loan")],
    )
    def test__request_loan_status_success(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture, status_code: int
    ) -> None:
        expected_document = opds2_with_odl_api_fixture.loan_status_document("active")

        opds2_with_odl_api_fixture.mock_http.queue_response(
            status_code, content=expected_document.model_dump_json()
        )
        with opds2_with_odl_api_fixture.mock_http.patch():
            requested_document = opds2_with_odl_api_fixture.api._request_loan_status(
                "http://loan"
            )

        assert "http://loan" == opds2_with_odl_api_fixture.mock_http.requests.pop()
        assert requested_document == expected_document

    @pytest.mark.parametrize(
        "status, headers, content, exception, expected_log_message",
        [
            pytest.param(
                200,
                {},
                "not json",
                RemoteIntegrationException,
                "Error validating Loan Status Document. 'http://loan' returned and invalid document.",
                id="invalid json",
            ),
            pytest.param(
                200,
                {},
                json.dumps(dict(status="unknown")),
                RemoteIntegrationException,
                "Error validating Loan Status Document. 'http://loan' returned and invalid document.",
                id="invalid document",
            ),
            pytest.param(
                403,
                {"header": "value"},
                "server error",
                RemoteIntegrationException,
                "Error requesting Loan Status Document. 'http://loan' returned status code 403. "
                "Response headers: header: value. Response content: server error.",
                id="bad status code",
            ),
            pytest.param(
                403,
                {"Content-Type": "application/api-problem+json"},
                json.dumps(
                    dict(
                        type="http://problem-detail-uri",
                        title="server error",
                        detail="broken",
                    )
                ),
                OpdsWithOdlException,
                "Error requesting Loan Status Document. 'http://loan' returned status code 403. "
                "Problem Detail: 'http://problem-detail-uri' - server error - broken",
                id="problem detail response",
            ),
            pytest.param(
                409,
                {"Content-Type": "application/problem+json; charset=UTF-8"},
                json.dumps(
                    dict(
                        type="http://opds-spec.org/odl/error/checkout/loan",
                        description="No available loans left for selected license 111.",
                        code="409",
                    )
                ),
                OpdsWithOdlException,
                "Error requesting Loan Status Document. 'http://loan' returned status code 409. "
                "Problem Detail: 'http://opds-spec.org/odl/error/checkout/loan' - no title - No available loans left for selected license 111.",
                id="problem detail response from Ellibs",
            ),
        ],
    )
    def test__request_loan_status_errors(
        self,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
        caplog: pytest.LogCaptureFixture,
        status: int,
        headers: dict[str, str],
        content: str,
        exception: type[Exception],
        expected_log_message: str,
    ) -> None:
        # The response can't be parsed as JSON.
        opds2_with_odl_api_fixture.mock_http.queue_response(
            status, other_headers=headers, content=content
        )
        with pytest.raises(exception):
            with opds2_with_odl_api_fixture.mock_http.patch():
                opds2_with_odl_api_fixture.api._request_loan_status("http://loan")
        assert expected_log_message in caplog.text

    def test_checkin_success(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # A patron has a copy of this book checked out.
        opds2_with_odl_api_fixture.setup_license(concurrency=7, available=6)

        loan, _ = opds2_with_odl_api_fixture.license.loan_to(
            opds2_with_odl_api_fixture.patron
        )
        loan.external_identifier = "http://loan/" + db.fresh_str()
        loan.end = utc_now() + datetime.timedelta(days=3)
        refresh = MagicMock(return_value=LicenseRefreshResult((), ()))
        opds2_with_odl_api_fixture.api.refresh_license_data = refresh

        # The patron returns the book successfully.
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.checkin()
        assert 2 == len(opds2_with_odl_api_fixture.mock_http.requests)
        assert "http://loan" in opds2_with_odl_api_fixture.mock_http.requests[0]
        assert "http://return" == opds2_with_odl_api_fixture.mock_http.requests[1]

        # The pool's availability has increased
        assert 7 == opds2_with_odl_api_fixture.pool.licenses_available

        # The license on the pool has also been updated
        assert 7 == opds2_with_odl_api_fixture.license.checkouts_available
        # A successful return is followed by a source refresh before the queue updates.
        refresh.assert_called_once_with(opds2_with_odl_api_fixture.pool)

    def test_checkin_success_with_holds_queue(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # A patron has the only copy of this book checked out.
        opds2_with_odl_api_fixture.setup_license(concurrency=1, available=0)
        loan, _ = opds2_with_odl_api_fixture.license.loan_to(
            opds2_with_odl_api_fixture.patron
        )
        loan.external_identifier = "http://loan/" + db.fresh_str()
        loan.end = utc_now() + datetime.timedelta(days=3)

        # Another patron has the book on hold.
        patron_with_hold = db.patron()
        opds2_with_odl_api_fixture.pool.patrons_in_hold_queue = 1
        hold, ignore = opds2_with_odl_api_fixture.pool.on_hold_to(
            patron_with_hold, start=utc_now(), end=None, position=1
        )

        refresh = MagicMock(return_value=LicenseRefreshResult((), ()))
        opds2_with_odl_api_fixture.api.refresh_license_data = refresh

        # The first patron returns the book successfully.
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.checkin()
        assert 2 == len(opds2_with_odl_api_fixture.mock_http.requests)
        assert "http://loan" in opds2_with_odl_api_fixture.mock_http.requests[0]
        assert "http://return" == opds2_with_odl_api_fixture.mock_http.requests[1]
        refresh.assert_called_once_with(opds2_with_odl_api_fixture.pool)

        # Now the license is reserved for the next patron.
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 1 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 1 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue

    def test_checkin_not_checked_out(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # Not checked out locally.
        with opds2_with_odl_api_fixture.mock_http.patch():
            pytest.raises(
                NotCheckedOut,
                opds2_with_odl_api_fixture.api.checkin,
                opds2_with_odl_api_fixture.patron,
                "pin",
                opds2_with_odl_api_fixture.pool,
            )

        # Not checked out according to the distributor.
        loan, _ = opds2_with_odl_api_fixture.license.loan_to(
            opds2_with_odl_api_fixture.patron
        )
        loan.external_identifier = db.fresh_str()
        loan.end = utc_now() + datetime.timedelta(days=3)

        opds2_with_odl_api_fixture.mock_http.queue_response(
            200,
            content=opds2_with_odl_api_fixture.loan_status_document(
                "revoked"
            ).model_dump_json(),
        )
        # Checking in silently does nothing.
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.api.checkin(
                opds2_with_odl_api_fixture.patron,
                "pin",
                opds2_with_odl_api_fixture.pool,
            )

    def test_checkin_cannot_return(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # Not fulfilled yet, but no return link from the distributor.
        loan, ignore = opds2_with_odl_api_fixture.license.loan_to(
            opds2_with_odl_api_fixture.patron
        )
        loan.external_identifier = db.fresh_str()
        loan.end = utc_now() + datetime.timedelta(days=3)

        opds2_with_odl_api_fixture.mock_http.queue_response(
            200,
            content=opds2_with_odl_api_fixture.loan_status_document(
                "ready", return_link=False
            ).model_dump_json(),
        )
        # Checking in raises the CannotReturn exception, since the distributor
        # does not support returning the book.
        with opds2_with_odl_api_fixture.mock_http.patch():
            with pytest.raises(CannotReturn):
                opds2_with_odl_api_fixture.api.checkin(
                    opds2_with_odl_api_fixture.patron,
                    "pin",
                    opds2_with_odl_api_fixture.pool,
                )

        # If the return link doesn't change the status, we raise the same exception.
        lsd = opds2_with_odl_api_fixture.loan_status_document(
            "ready", return_link="http://return"
        ).model_dump_json()

        opds2_with_odl_api_fixture.mock_http.queue_response(200, content=lsd)
        opds2_with_odl_api_fixture.mock_http.queue_response(200, content=lsd)
        with opds2_with_odl_api_fixture.mock_http.patch():
            with pytest.raises(CannotReturn):
                opds2_with_odl_api_fixture.api.checkin(
                    opds2_with_odl_api_fixture.patron,
                    "pin",
                    opds2_with_odl_api_fixture.pool,
                )

    def test_checkin_open_access(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # Checking in an open-access book doesn't need to call out to the distributor API.
        oa_work = db.work(
            with_open_access_download=True,
            collection=opds2_with_odl_api_fixture.collection,
        )
        pool = oa_work.license_pools[0]
        loan, ignore = pool.loan_to(opds2_with_odl_api_fixture.patron)

        # make sure that _checkin isn't called since it is not needed for an open access work
        opds2_with_odl_api_fixture.api._checkin = MagicMock(
            side_effect=Exception("Should not be called")
        )
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.api.checkin(
                opds2_with_odl_api_fixture.patron, "pin", pool
            )

    def test__notification_url(self):
        short_name = "short_name"
        patron_id = str(uuid.uuid4())
        license_id = str(uuid.uuid4())

        def get_path(path: str) -> str:
            return urlparse(path).path

        # Import the app so we can setup a request context to verify that we can correctly generate
        # notification url via url_for.
        from api.app import app

        # Test that we generated the expected URL
        with app.test_request_context():
            notification_url = ODLAPI._notification_url(
                short_name, patron_id, license_id
            )

        assert (
            get_path(notification_url)
            == f"/{short_name}/odl/notify/{patron_id}/{license_id}"
        )

        # Test that our mock generates the same URL
        with app.test_request_context():
            assert get_path(
                ODLAPI._notification_url(short_name, patron_id, license_id)
            ) == get_path(ODLAPI._notification_url(short_name, patron_id, license_id))

    def test_checkout_success(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # This book is available to check out.
        opds2_with_odl_api_fixture.setup_license(concurrency=6, available=6, left=30)

        # A patron checks out the book successfully.
        loan_url = db.fresh_str()
        with opds2_with_odl_api_fixture.mock_http.patch():
            loan = opds2_with_odl_api_fixture.checkout(loan_url=loan_url)

        assert opds2_with_odl_api_fixture.collection == loan.collection(db.session)
        assert opds2_with_odl_api_fixture.pool.identifier.type == loan.identifier_type
        assert opds2_with_odl_api_fixture.pool.identifier.identifier == loan.identifier
        assert datetime_utc(3017, 10, 21, 11, 12, 13) == loan.end_date
        assert loan_url == loan.external_identifier

        # The pool's availability and the license's remaining checkouts have decreased.
        assert 5 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 29 == opds2_with_odl_api_fixture.license.checkouts_left

        # The parameters that we templated into the checkout URL are correct.
        requested_url = opds2_with_odl_api_fixture.mock_http.requests.pop()

        parsed = urlparse(requested_url)
        assert "https" == parsed.scheme
        assert "loan.feedbooks.net" == parsed.netloc
        params = parse_qs(parsed.query)

        assert (
            opds2_with_odl_api_fixture.api.settings.passphrase_hint == params["hint"][0]
        )
        assert (
            opds2_with_odl_api_fixture.api.settings.passphrase_hint_url
            == params["hint_url"][0]
        )

        assert opds2_with_odl_api_fixture.license.identifier == params["id"][0]

        # The checkout id is a random UUID.
        checkout_id = params["checkout_id"][0]
        assert uuid.UUID(checkout_id)

        # The patron id is the UUID of the patron, for this distributor.
        expected_patron_id = (
            opds2_with_odl_api_fixture.patron.identifier_to_remote_service(
                opds2_with_odl_api_fixture.pool.data_source
            )
        )
        patron_id = params["patron_id"][0]
        assert uuid.UUID(patron_id)
        assert patron_id == expected_patron_id

        # Loans expire in 21 days by default.
        now = utc_now()
        after_expiration = now + datetime.timedelta(days=23)
        expires = urllib.parse.unquote(params["expires"][0])

        # The expiration time passed to the server is associated with
        # the UTC time zone.
        assert expires.endswith("+00:00")
        expires_t = dateutil.parser.parse(expires)
        assert expires_t.tzinfo == dateutil.tz.tz.tzutc()

        # It's a time in the future, but not _too far_ in the future.
        assert expires_t > now
        assert expires_t < after_expiration

        notification_url = urllib.parse.unquote_plus(params["notification_url"][0])
        expected_notification_url = opds2_with_odl_api_fixture.api._notification_url(
            opds2_with_odl_api_fixture.library.short_name,
            patron_id,
            opds2_with_odl_api_fixture.license.identifier,
        )
        assert notification_url == expected_notification_url

    def test_checkout_open_access(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # This book is available to check out.
        oa_work = db.work(
            with_open_access_download=True,
            collection=opds2_with_odl_api_fixture.collection,
        )
        loan = opds2_with_odl_api_fixture.api_checkout(
            licensepool=oa_work.license_pools[0],
        )

        assert loan.collection(db.session) == opds2_with_odl_api_fixture.collection
        assert loan.identifier == oa_work.license_pools[0].identifier.identifier
        assert loan.identifier_type == oa_work.license_pools[0].identifier.type
        assert loan.start_date is None
        assert loan.end_date is None
        assert loan.external_identifier is None

    def test_checkout_success_with_hold(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # A patron has this book on hold, and the book just became available to check out.
        opds2_with_odl_api_fixture.pool.on_hold_to(
            opds2_with_odl_api_fixture.patron,
            start=utc_now() - datetime.timedelta(days=1),
            end=utc_now() + datetime.timedelta(days=1),
            position=0,
        )
        opds2_with_odl_api_fixture.setup_license(concurrency=1, available=1, left=5)

        assert opds2_with_odl_api_fixture.pool.licenses_available == 0
        assert opds2_with_odl_api_fixture.pool.licenses_reserved == 1
        assert opds2_with_odl_api_fixture.pool.patrons_in_hold_queue == 1

        # The patron checks out the book.
        loan_url = db.fresh_str()
        with opds2_with_odl_api_fixture.mock_http.patch():
            loan = opds2_with_odl_api_fixture.checkout(loan_url=loan_url)

        # The patron gets a loan successfully.
        assert opds2_with_odl_api_fixture.collection == loan.collection(db.session)
        assert opds2_with_odl_api_fixture.pool.identifier.type == loan.identifier_type
        assert opds2_with_odl_api_fixture.pool.identifier.identifier == loan.identifier
        assert datetime_utc(3017, 10, 21, 11, 12, 13) == loan.end_date
        assert loan_url == loan.external_identifier

        # The book is no longer reserved for the patron.
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_available
        assert (
            0 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue
        )  # CirculationAPI removes the hold.

    def test_releasing_hold_does_not_block_the_next_patron(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        """Promotes the next hold while the released hold is being removed."""
        fixture = opds2_with_odl_api_fixture
        first, _ = fixture.pool.on_hold_to(
            fixture.db.patron(),
            start=utc_now() - datetime.timedelta(days=1),
            end=utc_now() + datetime.timedelta(days=1),
            position=0,
        )
        second, _ = fixture.pool.on_hold_to(
            fixture.db.patron(), start=utc_now(), end=None, position=1
        )
        fixture.setup_license(concurrency=1, available=1, left=5)

        # CirculationAPI deletes the released hold after this queue update.
        fixture.api.update_licensepool_and_hold_queue(
            fixture.pool, ignored_holds={first}
        )

        assert second.position == 0
        assert second.end is not None
        assert second.end > utc_now()
        assert fixture.pool.licenses_reserved == 1

    def test_checkout_expired_hold(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # The patron was at the beginning of the hold queue, but the hold already expired.
        yesterday = utc_now() - datetime.timedelta(days=1)
        hold, _ = opds2_with_odl_api_fixture.pool.on_hold_to(
            opds2_with_odl_api_fixture.patron,
            start=yesterday,
            end=yesterday,
            position=0,
        )
        other_hold, _ = opds2_with_odl_api_fixture.pool.on_hold_to(
            db.patron(), start=utc_now()
        )
        opds2_with_odl_api_fixture.setup_license(concurrency=2, available=1)

        with opds2_with_odl_api_fixture.mock_http.patch():
            with pytest.raises(NoAvailableCopies):
                opds2_with_odl_api_fixture.api_checkout()

    def test_checkout_no_available_copies(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # A different patron has the only copy checked out.
        opds2_with_odl_api_fixture.setup_license(concurrency=1, available=0)
        existing_loan, _ = opds2_with_odl_api_fixture.license.loan_to(db.patron())

        with pytest.raises(NoAvailableCopies):
            opds2_with_odl_api_fixture.api_checkout()

        assert 1 == db.session.query(Loan).count()

        db.session.delete(existing_loan)

        now = utc_now()
        yesterday = now - datetime.timedelta(days=1)
        last_week = now - datetime.timedelta(weeks=1)

        # A different patron has the only copy reserved.
        other_patron_hold, _ = opds2_with_odl_api_fixture.pool.on_hold_to(
            db.patron(), position=0, start=last_week
        )
        opds2_with_odl_api_fixture.pool.update_availability_from_licenses()

        with pytest.raises(NoAvailableCopies):
            opds2_with_odl_api_fixture.api_checkout()

        assert 0 == db.session.query(Loan).count()

        # The patron has a hold, but another patron is ahead in the holds queue.
        hold, _ = opds2_with_odl_api_fixture.pool.on_hold_to(
            db.patron(), position=1, start=yesterday
        )
        opds2_with_odl_api_fixture.pool.update_availability_from_licenses()

        with pytest.raises(NoAvailableCopies):
            opds2_with_odl_api_fixture.api_checkout()

        assert 0 == db.session.query(Loan).count()

        # The patron has the first hold, but it's expired.
        hold.start = last_week - datetime.timedelta(days=1)
        hold.end = yesterday
        opds2_with_odl_api_fixture.pool.update_availability_from_licenses()

        with pytest.raises(NoAvailableCopies):
            opds2_with_odl_api_fixture.api_checkout()

        assert 0 == db.session.query(Loan).count()

    @pytest.mark.parametrize(
        "response_type",
        ["application/api-problem+json", "application/problem+json"],
    )
    @pytest.mark.parametrize(
        "problem_type",
        [
            "http://opds-spec.org/odl/error/checkout/unavailable",
            "http://opds-spec.org/odl/error/checkout/loan",
        ],
    )
    def test_checkout_no_available_copies_unknown_to_us(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
        response_type: str,
        problem_type: str,
    ) -> None:
        """
        The title has no available copies, but we are out of sync with the distributor, so we think there
        are copies available.
        """
        # We think there are copies available.
        pool = opds2_with_odl_api_fixture.pool
        pool.licenses = []
        license_1 = db.license(pool, terms_concurrency=1, checkouts_available=1)
        license_2 = db.license(pool, checkouts_available=1)
        pool.update_availability_from_licenses()

        # But the distributor says there are no available copies.
        problem = json.loads(
            opds2_with_odl_api_fixture.files.sample_text("unavailable.json")
        )
        problem["type"] = problem_type
        opds2_with_odl_api_fixture.mock_http.queue_response(
            400,
            response_type,
            content=json.dumps(problem),
        )
        opds2_with_odl_api_fixture.mock_http.queue_response(
            400,
            response_type,
            content=json.dumps(problem),
        )

        with opds2_with_odl_api_fixture.mock_http.patch():
            with pytest.raises(NoAvailableCopies):
                opds2_with_odl_api_fixture.api_checkout()

        assert db.session.query(Loan).count() == 0
        assert opds2_with_odl_api_fixture.pool.licenses_available == 0
        assert license_1.checkouts_available == 0
        assert license_2.checkouts_available == 0

    def test_checkout_many_licenses(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        """
        The title has 5 different licenses. Several of them seem to have copies available. But
        we are out of sync, so it turns out that not all of them do.
        """
        # We think there are copies available.
        pool = opds2_with_odl_api_fixture.pool
        pool.licenses = []
        license_unavailable_1 = db.license(
            pool, checkouts_available=2, expires=utc_now() + datetime.timedelta(weeks=4)
        )
        license_unavailable_2 = db.license(
            pool, terms_concurrency=1, checkouts_available=1
        )
        license_untouched = db.license(pool, checkouts_left=1, checkouts_available=1)
        license_lent = db.license(
            pool,
            checkouts_left=4,
            checkouts_available=4,
            expires=utc_now() + datetime.timedelta(weeks=1),
        )
        license_expired = db.license(
            pool,
            terms_concurrency=10,
            checkouts_available=10,
            expires=utc_now() - datetime.timedelta(weeks=1),
        )
        pool.update_availability_from_licenses()
        assert pool.licenses_available == 8

        assert opds2_with_odl_api_fixture.pool.best_available_licenses() == [
            license_unavailable_1,
            license_unavailable_2,
            license_lent,
            license_untouched,
        ]

        # But the distributor says there are no available copies for license_unavailable_1
        opds2_with_odl_api_fixture.mock_http.queue_response(
            400,
            "application/api-problem+json",
            content=opds2_with_odl_api_fixture.files.sample_text("unavailable.json"),
        )
        # And for license_unavailable_2
        opds2_with_odl_api_fixture.mock_http.queue_response(
            400,
            "application/api-problem+json",
            content=opds2_with_odl_api_fixture.files.sample_text("unavailable.json"),
        )
        # But license_lent is still available, and we successfully check it out
        opds2_with_odl_api_fixture.mock_http.queue_response(
            201,
            content=opds2_with_odl_api_fixture.loan_status_document().model_dump_json(),
        )

        with opds2_with_odl_api_fixture.mock_http.patch():
            loan_info = opds2_with_odl_api_fixture.api_checkout()

        assert opds2_with_odl_api_fixture.pool.licenses_available == 4
        assert license_unavailable_2.checkouts_available == 0
        assert license_unavailable_1.checkouts_available == 0
        assert license_lent.checkouts_available == 3
        assert license_untouched.checkouts_available == 1

        assert loan_info.license_identifier == license_lent.identifier

    @freeze_time()
    def test_checkout_ready_hold_no_available_copies(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        """
        We think there is a hold ready for us, but we are out of sync with the distributor,
        so there actually isn't a copy ready for our hold.
        """
        now = utc_now()
        # We think there is a copy available for this hold.
        hold, _ = opds2_with_odl_api_fixture.pool.on_hold_to(
            opds2_with_odl_api_fixture.patron,
            start=utc_now() - datetime.timedelta(days=1),
            end=utc_now() + datetime.timedelta(days=1),
            position=0,
        )
        # Set the reservation period and loan period.
        library = hold.patron.library
        config = (
            opds2_with_odl_api_fixture.collection.integration_configuration.for_library(
                library.id
            )
        )
        assert config is not None
        DatabaseTransactionFixture.set_settings(
            config,
            **{
                Collection.DEFAULT_RESERVATION_PERIOD_KEY: 3,
                Collection.EBOOK_LOAN_DURATION_KEY: 6,
            },
        )
        opds2_with_odl_api_fixture.db.session.commit()
        opds2_with_odl_api_fixture.setup_license(concurrency=1, available=1)

        assert opds2_with_odl_api_fixture.pool.licenses_available == 0
        assert opds2_with_odl_api_fixture.pool.licenses_reserved == 1
        assert opds2_with_odl_api_fixture.pool.patrons_in_hold_queue == 1

        # We have another hold in the queue.
        hold2, _ = opds2_with_odl_api_fixture.pool.on_hold_to(
            db.patron(),
            start=now,
            end=now + datetime.timedelta(days=365),
            position=1,
        )

        # The source check fails, so the patron cannot check out the ready hold.
        opds2_with_odl_api_fixture.api._fetch_license_data = MagicMock(
            return_value=None
        )
        with pytest.raises(NoAvailableCopies):
            opds2_with_odl_api_fixture.api_checkout()
        assert db.session.query(Hold).count() == 2

        # Requeued ready holds receive a year; waiting holds keep their deadline.
        assert opds2_with_odl_api_fixture.pool.licenses_available == 0
        assert opds2_with_odl_api_fixture.pool.licenses_reserved == 0
        assert opds2_with_odl_api_fixture.pool.patrons_in_hold_queue == 2
        assert hold.position == 1
        assert hold.end is not None
        assert utc_now() + datetime.timedelta(days=364) < hold.end
        assert hold.end < utc_now() + datetime.timedelta(days=366)
        assert hold2.position == 2
        assert hold2.end == now + datetime.timedelta(days=365)

    @freeze_time()
    def test_checkout_requeues_two_ready_holds_when_source_has_no_copies(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        fixture = opds2_with_odl_api_fixture
        now = utc_now()
        first, _ = fixture.pool.on_hold_to(
            fixture.patron,
            start=now - datetime.timedelta(days=2),
            end=now + datetime.timedelta(days=1),
            position=0,
        )
        second, _ = fixture.pool.on_hold_to(
            db.patron(),
            start=now - datetime.timedelta(days=1),
            end=now + datetime.timedelta(days=1),
            position=0,
        )
        third, _ = fixture.pool.on_hold_to(db.patron(), start=now, position=1)
        license_ = fixture.setup_license(concurrency=2, available=2)
        assert fixture.pool.licenses_reserved == 2
        assert [first.position, second.position, third.position] == [0, 0, 1]

        fixture.api._fetch_license_data = MagicMock(
            return_value=LicenseData(
                identifier=cast(str, license_.identifier),
                checkout_url=license_.checkout_url,
                status_url=cast(str, license_.status_url),
                status=LicenseStatus.available,
                checkouts_available=0,
                terms_concurrency=2,
            )
        )

        with pytest.raises(NoAvailableCopies):
            fixture.api_checkout()

        fixture.api._fetch_license_data.assert_called_once_with(license_)
        assert db.session.query(Hold).count() == 3
        # All ready holds return to the queue when the distributor confirms zero copies.
        assert fixture.pool.licenses_available == 0
        assert fixture.pool.licenses_reserved == 0
        assert fixture.pool.patrons_in_hold_queue == 3
        assert [first.position, second.position, third.position] == [1, 2, 3]
        assert first.end == now + datetime.timedelta(days=365)
        assert second.end == now + datetime.timedelta(days=365)
        assert third.end == now + datetime.timedelta(days=365)

    @pytest.mark.parametrize(
        "response_type",
        ["application/api-problem+json", "application/problem+json"],
    )
    def test_checkout_unrelated_problem_preserves_ready_hold(
        self,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
        response_type: str,
    ) -> None:
        """Unrelated distributor errors must not send a ready hold back to the queue."""
        fixture = opds2_with_odl_api_fixture
        fixture.setup_license(concurrency=1, available=1)
        end = utc_now() + datetime.timedelta(days=1)
        hold, _ = fixture.pool.on_hold_to(
            fixture.patron,
            start=utc_now() - datetime.timedelta(days=1),
            end=end,
            position=0,
        )
        fixture.api.update_licensepool_and_hold_queue(fixture.pool)
        problem_type = "http://opds-spec.org/odl/error/checkout/forbidden"
        fixture.mock_http.queue_response(
            403,
            response_type,
            content=json.dumps(
                dict(type=problem_type, title="Checkout forbidden", status=403)
            ),
        )

        with fixture.mock_http.patch():
            with pytest.raises(OpdsWithOdlException) as exc_info:
                fixture.api_checkout()

        assert exc_info.value.type == problem_type
        assert exc_info.value.response.status_code == 403
        assert fixture.license.checkouts_available == 1
        assert fixture.pool.licenses_reserved == 1
        assert hold.position == 0
        assert hold.end == end

    def test_checkout_failures(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        # We think there are copies available.
        opds2_with_odl_api_fixture.setup_license(concurrency=1, available=1)

        # Test the case where we get bad JSON back from the distributor.
        opds2_with_odl_api_fixture.mock_http.queue_response(
            400,
            "application/api-problem+json",
            content="hot garbage",
        )

        with opds2_with_odl_api_fixture.mock_http.patch():
            with pytest.raises(BadResponseException):
                opds2_with_odl_api_fixture.api_checkout()

        # Test the case where we just get an unknown bad response.
        opds2_with_odl_api_fixture.mock_http.queue_response(
            500, "text/plain", content="halt and catch fire 🔥"
        )
        with opds2_with_odl_api_fixture.mock_http.patch():
            with pytest.raises(BadResponseException):
                opds2_with_odl_api_fixture.api_checkout()

    def test_checkout_no_licenses(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        opds2_with_odl_api_fixture.setup_license(concurrency=1, available=1, left=0)

        with pytest.raises(NoLicenses):
            opds2_with_odl_api_fixture.api_checkout()

        assert 0 == db.session.query(Loan).count()

    def test_checkout_when_all_licenses_expired(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        # license expired by expiration date
        opds2_with_odl_api_fixture.setup_license(
            concurrency=1,
            available=2,
            left=1,
            expires=utc_now() - datetime.timedelta(weeks=1),
        )

        with pytest.raises(NoLicenses):
            opds2_with_odl_api_fixture.api_checkout()

        # license expired by no remaining checkouts
        opds2_with_odl_api_fixture.setup_license(
            concurrency=1,
            available=2,
            left=0,
            expires=utc_now() + datetime.timedelta(weeks=1),
        )

        with pytest.raises(NoLicenses):
            opds2_with_odl_api_fixture.api_checkout()

    def test_checkout_cannot_loan(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        opds2_with_odl_api_fixture.mock_http.queue_response(
            200,
            content=opds2_with_odl_api_fixture.loan_status_document(
                "revoked"
            ).model_dump_json(),
        )
        with opds2_with_odl_api_fixture.mock_http.patch():
            with pytest.raises(CannotLoan):
                opds2_with_odl_api_fixture.api_checkout()
        assert 0 == db.session.query(Loan).count()

        # No external identifier.
        opds2_with_odl_api_fixture.mock_http.queue_response(
            200,
            content=opds2_with_odl_api_fixture.loan_status_document(
                self_link=False, license_link=False
            ).model_dump_json(),
        )
        with opds2_with_odl_api_fixture.mock_http.patch():
            with pytest.raises(CannotLoan):
                opds2_with_odl_api_fixture.api_checkout()
        assert 0 == db.session.query(Loan).count()

    @pytest.mark.parametrize(
        "drm_scheme, content_type, links, expected_type, expected_link, expected_class",
        [
            pytest.param(
                DeliveryMechanism.ADOBE_DRM,
                "ignored/format",
                [
                    {
                        "rel": "license",
                        "href": "http://acsm",
                        "type": DeliveryMechanism.ADOBE_DRM,
                    }
                ],
                DeliveryMechanism.ADOBE_DRM,
                "http://acsm",
                FetchFulfillment,
                id="adobe drm",
            ),
            pytest.param(
                DeliveryMechanism.LCP_DRM,
                "ignored/format",
                [
                    {
                        "rel": "license",
                        "href": "http://lcp",
                        "type": DeliveryMechanism.LCP_DRM,
                    }
                ],
                DeliveryMechanism.LCP_DRM,
                "http://lcp",
                FetchFulfillment,
                id="lcp drm",
            ),
            pytest.param(
                DeliveryMechanism.NO_DRM,
                "application/epub+zip",
                [
                    {
                        "rel": "publication",
                        "href": "http://publication",
                        "type": "application/epub+zip",
                    }
                ],
                "application/epub+zip",
                "http://publication",
                RedirectFulfillment,
                id="no drm",
            ),
            pytest.param(
                DeliveryMechanism.FEEDBOOKS_AUDIOBOOK_DRM,
                "ignored/format",
                [
                    {
                        "rel": "license",
                        "href": "http://acsm",
                        "type": DeliveryMechanism.ADOBE_DRM,
                    },
                    {
                        "rel": "manifest",
                        "href": "http://correct",
                        "type": BaseODLImporter.FEEDBOOKS_AUDIO,
                    },
                ],
                BaseODLImporter.FEEDBOOKS_AUDIO,
                "http://correct",
                FetchFulfillment,
                id="demarque audio",
            ),
            pytest.param(
                DeliveryMechanism.STREAMING_DRM,
                DeliveryMechanism.STREAMING_TEXT_CONTENT_TYPE,
                [
                    {
                        "rel": "publication",
                        "href": "http://streaming-content",
                        "type": "text/html",
                    }
                ],
                DeliveryMechanism.EKIRJASTO_STREAMING_PROFILE,
                "http://streaming-content",
                StreamingFulfillment,
                id="demarque text streaming drm",
            ),
            pytest.param(
                DeliveryMechanism.STREAMING_DRM,
                DeliveryMechanism.STREAMING_AUDIO_CONTENT_TYPE,
                [
                    {
                        "rel": "publication",
                        "href": "http://streaming-content",
                        "type": "text/html",
                    }
                ],
                DeliveryMechanism.EKIRJASTO_STREAMING_PROFILE,
                "http://streaming-content",
                StreamingFulfillment,
                id="demarque audio streaming drm",
            ),
            pytest.param(
                DeliveryMechanism.LCP_DRM,
                DeliveryMechanism.EKIRJASTO_STREAMING_PROFILE,
                [
                    {
                        "rel": "license",
                        "href": "http://lcp-streaming-content",
                        "type": DeliveryMechanism.LCP_DRM,
                    }
                ],
                DeliveryMechanism.LCP_DRM,
                "http://lcp-streaming-content",
                EllibsStreamingFulfillment,
                id="lcp with e-kirjasto streaming profile",
            ),
        ],
    )
    def test_fulfill_success(
        self,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
        db: DatabaseTransactionFixture,
        drm_scheme: str,
        content_type: str,
        links: list[dict[str, str]],
        expected_type: str,
        expected_link: str,
        expected_class: type,
    ) -> None:
        # Fulfill a loan in a way that gives access to a license file.
        opds2_with_odl_api_fixture.setup_license(concurrency=1, available=1)
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.checkout(create_loan=True)

        lpdm = MagicMock(spec=LicensePoolDeliveryMechanism)
        lpdm.delivery_mechanism = MagicMock(spec=DeliveryMechanism)
        lpdm.delivery_mechanism.content_type = content_type
        lpdm.delivery_mechanism.drm_scheme = drm_scheme

        lsd = opds2_with_odl_api_fixture.loan_status_document("active", links=links)
        opds2_with_odl_api_fixture.mock_http.queue_response(
            200, content=lsd.model_dump_json()
        )
        with opds2_with_odl_api_fixture.mock_http.patch():
            fulfillment = opds2_with_odl_api_fixture.api.fulfill(
                opds2_with_odl_api_fixture.patron,
                "pin",
                opds2_with_odl_api_fixture.pool,
                lpdm,
            )

        assert isinstance(fulfillment, expected_class)
        assert expected_link == fulfillment.content_link  # type: ignore[attr-defined]
        assert expected_type == fulfillment.content_type  # type: ignore[attr-defined]
        if isinstance(fulfillment, FetchFulfillment):
            assert fulfillment.allowed_response_codes == ["2xx"]

    def test_fulfill_open_access(
        self,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
        db: DatabaseTransactionFixture,
    ) -> None:
        oa_work = db.work(
            with_open_access_download=True,
            collection=opds2_with_odl_api_fixture.collection,
        )
        pool = oa_work.license_pools[0]
        loan, ignore = pool.loan_to(opds2_with_odl_api_fixture.patron)

        # If we can't find a delivery mechanism, we can't fulfill the loan.
        mock_lpdm = MagicMock(
            spec=LicensePoolDeliveryMechanism,
            delivery_mechanism=MagicMock(drm_scheme=None),
        )
        with pytest.raises(CannotFulfill):
            opds2_with_odl_api_fixture.api.fulfill(
                opds2_with_odl_api_fixture.patron, "pin", pool, mock_lpdm
            )

        lpdm = pool.delivery_mechanisms[0]
        fulfillment = opds2_with_odl_api_fixture.api.fulfill(
            opds2_with_odl_api_fixture.patron, "pin", pool, lpdm
        )

        assert isinstance(fulfillment, RedirectFulfillment)
        assert fulfillment.content_link == pool.open_access_download_url
        assert fulfillment.content_type == lpdm.delivery_mechanism.content_type

    @pytest.mark.parametrize(
        "status_document",
        [
            pytest.param(
                OPDS2WithODLApiFixture.loan_status_document("revoked"),
                id="revoked",
            ),
            pytest.param(
                OPDS2WithODLApiFixture.loan_status_document("cancelled"),
                id="cancelled",
            ),
            pytest.param(
                OPDS2WithODLApiFixture.loan_status_document("active"),
                id="missing link",
            ),
        ],
    )
    def test_fulfill_cannot_fulfill(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
        status_document: LoanStatus,
    ) -> None:
        opds2_with_odl_api_fixture.setup_license(concurrency=7, available=7)
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.checkout(create_loan=True)

        assert 1 == db.session.query(Loan).count()
        assert 6 == opds2_with_odl_api_fixture.pool.licenses_available

        opds2_with_odl_api_fixture.mock_http.queue_response(
            200, content=status_document.model_dump_json()
        )
        with opds2_with_odl_api_fixture.mock_http.patch():
            with pytest.raises(CannotFulfill):
                opds2_with_odl_api_fixture.api.fulfill(
                    opds2_with_odl_api_fixture.patron,
                    "pin",
                    opds2_with_odl_api_fixture.pool,
                    MagicMock(),
                )

    def test_fulfill_streaming_demarque_webreader(
        self,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        """Test streaming fulfillment with DeMarque WebReader JWT authentication."""
        opds2_with_odl_api_fixture.setup_license(concurrency=1, available=1)

        # Checkout must be done within a mock HTTP context
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.checkout(create_loan=True)

        lpdm = MagicMock(spec=LicensePoolDeliveryMechanism)
        lpdm.delivery_mechanism = MagicMock(spec=DeliveryMechanism)
        lpdm.delivery_mechanism.content_type = (
            DeliveryMechanism.STREAMING_TEXT_CONTENT_TYPE
        )
        lpdm.delivery_mechanism.drm_scheme = DeliveryMechanism.STREAMING_DRM

        # Create LSD with DeMarque WebReader link
        # The rel can include multiple values, one of which is DEMARQUE_WEBREADER_REL
        lsd = opds2_with_odl_api_fixture.loan_status_document(
            "active",
            links=[
                {
                    "rel": ["publication", DEMARQUE_WEBREADER_REL],
                    "href": "https://r.cantook.com/read/{?token}",
                    "type": MediaTypes.TEXT_HTML_MEDIA_TYPE,
                    "templated": True,
                    "properties": {"identifier": "test-publication-id"},
                },
            ],
        )
        opds2_with_odl_api_fixture.mock_http.queue_response(
            200, content=lsd.model_dump_json()
        )

        # Fulfill must also be done within a mock HTTP context
        with opds2_with_odl_api_fixture.mock_http.patch():
            fulfillment = opds2_with_odl_api_fixture.api.fulfill(
                opds2_with_odl_api_fixture.patron,
                "pin",
                opds2_with_odl_api_fixture.pool,
                lpdm,
            )

        assert isinstance(fulfillment, StreamingFulfillment)

        # Verify the URL contains a JWT token
        assert "token=" in fulfillment.content_link
        assert fulfillment.content_link.startswith("https://r.cantook.com/read/?token=")

        # Verify that we have a valid JWT token
        parsed = urlparse(fulfillment.content_link)
        token = parse_qs(parsed.query)["token"][0]

        jwt = JWT(jwt=token, key=opds2_with_odl_api_fixture.demarque_webreader_jwk)
        claims = json.loads(jwt.claims)
        assert claims["sub"] == "test-publication-id"
        assert claims["aud"] == "https://r.cantook.com"
        assert "iat" in claims
        assert "jti" in claims

    @freeze_time()
    def test_place_hold_success(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        with opds2_with_odl_api_fixture.mock_http.patch():
            loan = opds2_with_odl_api_fixture.checkout(
                patron=db.patron(), create_loan=True
            )
            hold = opds2_with_odl_api_fixture.place_hold()

        assert 1 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue
        assert opds2_with_odl_api_fixture.collection == hold.collection(db.session)
        assert opds2_with_odl_api_fixture.pool.identifier.type == hold.identifier_type
        assert opds2_with_odl_api_fixture.pool.identifier.identifier == hold.identifier
        assert hold.start_date is not None
        assert hold.start_date == utc_now()
        assert 1 == hold.hold_position

    def test_place_hold_already_on_hold(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        opds2_with_odl_api_fixture.setup_license(concurrency=1, available=0)
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.place_hold(create_hold=True)
            with pytest.raises(AlreadyOnHold):
                opds2_with_odl_api_fixture.place_hold()

    def test_place_hold_currently_available(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        with opds2_with_odl_api_fixture.mock_http.patch():
            with pytest.raises(CurrentlyAvailable):
                opds2_with_odl_api_fixture.place_hold()

    def test_release_hold_success(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        loan_patron = db.patron()
        hold1_patron = db.patron()
        hold2_patron = db.patron()
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.checkout(patron=loan_patron, create_loan=True)
            opds2_with_odl_api_fixture.place_hold(patron=hold1_patron, create_hold=True)
            opds2_with_odl_api_fixture.place_hold(patron=hold2_patron, create_hold=True)

        assert 0 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 2 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.api.release_hold(
                hold1_patron, "pin", opds2_with_odl_api_fixture.pool
            )
        db.session.execute(delete(Hold).where(Hold.patron == hold1_patron))
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 1 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue
        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.checkin(patron=loan_patron)
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 1 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 1 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue

        with opds2_with_odl_api_fixture.mock_http.patch():
            opds2_with_odl_api_fixture.api.release_hold(
                hold2_patron, "pin", opds2_with_odl_api_fixture.pool
            )
        assert 1 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 0 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue

    def test_release_hold_not_on_hold(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        pytest.raises(
            NotOnHold,
            opds2_with_odl_api_fixture.api.release_hold,
            opds2_with_odl_api_fixture.patron,
            "pin",
            opds2_with_odl_api_fixture.pool,
        )

    def _holdinfo_from_hold(self, hold: Hold) -> HoldInfo:
        pool: LicensePool = hold.license_pool
        return HoldInfo.from_license_pool(
            pool,
            start_date=hold.start,
            end_date=hold.end,
            hold_position=hold.position,
        )

    def test_update_licensepool_and_hold_queue(
        self,
        db: DatabaseTransactionFixture,
        opds2_with_odl_api_fixture: OPDS2WithODLApiFixture,
    ) -> None:
        licenses = [opds2_with_odl_api_fixture.license]

        DatabaseTransactionFixture.set_settings(
            opds2_with_odl_api_fixture.collection.integration_configuration,
            **{Collection.DEFAULT_RESERVATION_PERIOD_KEY: 3},
        )

        # If there's no holds queue when we try to update the queue, it
        # will remove a reserved license and make it available instead.
        opds2_with_odl_api_fixture.pool.licenses_owned = 1
        opds2_with_odl_api_fixture.pool.licenses_available = 0
        opds2_with_odl_api_fixture.pool.licenses_reserved = 1
        opds2_with_odl_api_fixture.pool.patrons_in_hold_queue = 0
        last_update = utc_now() - datetime.timedelta(minutes=5)
        opds2_with_odl_api_fixture.work.last_update_time = last_update
        opds2_with_odl_api_fixture.api.update_licensepool_and_hold_queue(
            opds2_with_odl_api_fixture.pool
        )
        assert 1 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 0 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue
        # The work's last update time is changed so it will be moved up in the crawlable OPDS feed.
        assert opds2_with_odl_api_fixture.work.last_update_time > last_update

        # If there are holds, a license will get reserved for the next hold
        # and its end date will be set.
        hold, _ = opds2_with_odl_api_fixture.pool.on_hold_to(
            opds2_with_odl_api_fixture.patron, start=utc_now(), position=1
        )
        later_hold, _ = opds2_with_odl_api_fixture.pool.on_hold_to(
            db.patron(), start=utc_now() + datetime.timedelta(days=1), position=2
        )
        opds2_with_odl_api_fixture.api.update_licensepool_and_hold_queue(
            opds2_with_odl_api_fixture.pool
        )

        # The pool's licenses were updated.
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 1 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 2 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue

        # And the first hold changed.
        assert 0 == hold.position
        # assert hold.end - utc_now() - datetime.timedelta(days=3) < datetime.timedelta(
        #     hours=1
        # )
        assert hold.end.hour == 23 and hold.end.minute == 59

        # The later hold also moved one position.
        assert 1 == later_hold.position

        # Now there's a reserved hold. If we add another license, it's reserved and,
        # the later hold is also updated.
        l = db.license(
            opds2_with_odl_api_fixture.pool, terms_concurrency=1, checkouts_available=1
        )
        licenses.append(l)
        opds2_with_odl_api_fixture.api.update_licensepool_and_hold_queue(
            opds2_with_odl_api_fixture.pool
        )

        assert 0 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 2 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 2 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue
        assert 0 == later_hold.position
        # assert later_hold.end - utc_now() - datetime.timedelta(
        #     days=3
        # ) < datetime.timedelta(hours=1)
        assert later_hold.end.hour == 23 and later_hold.end.minute == 59

        # Now there are no more holds. If we add another license,
        # it ends up being available.
        l = db.license(
            opds2_with_odl_api_fixture.pool, terms_concurrency=1, checkouts_available=1
        )
        licenses.append(l)
        opds2_with_odl_api_fixture.api.update_licensepool_and_hold_queue(
            opds2_with_odl_api_fixture.pool
        )
        assert 1 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 2 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 2 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue

        # License pool is updated when the holds are removed.
        db.session.delete(hold)
        db.session.delete(later_hold)
        opds2_with_odl_api_fixture.api.update_licensepool_and_hold_queue(
            opds2_with_odl_api_fixture.pool
        )
        assert 3 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 0 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue

        # We can also make multiple licenses reserved at once.
        loans = []
        holds = []
        with opds2_with_odl_api_fixture.mock_http.patch():
            for i in range(3):
                p = db.patron()
                loan = opds2_with_odl_api_fixture.checkout(patron=p, create_loan=True)
                loans.append((loan, p))
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 0 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue

        l = db.license(
            opds2_with_odl_api_fixture.pool, terms_concurrency=2, checkouts_available=2
        )
        licenses.append(l)
        for i in range(3):
            hold, ignore = opds2_with_odl_api_fixture.pool.on_hold_to(
                db.patron(),
                start=utc_now() - datetime.timedelta(days=3 - i),
                position=i + 1,
            )
            holds.append(hold)
        opds2_with_odl_api_fixture.api.update_licensepool_and_hold_queue(
            opds2_with_odl_api_fixture.pool
        )
        assert 2 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 0 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 3 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue
        assert 0 == holds[0].position
        assert 0 == holds[1].position
        assert 1 == holds[2].position
        assert holds[0].end.hour == 23 and holds[0].end.minute == 59
        assert holds[1].end.hour == 23 and holds[1].end.minute == 59

        # If there are more licenses that change than holds, some of them become available.
        with opds2_with_odl_api_fixture.mock_http.patch():
            for i in range(2):
                loan, patron = loans[i]
                opds2_with_odl_api_fixture.checkin(patron=patron)
        assert 3 == opds2_with_odl_api_fixture.pool.licenses_reserved
        assert 1 == opds2_with_odl_api_fixture.pool.licenses_available
        assert 3 == opds2_with_odl_api_fixture.pool.patrons_in_hold_queue
        assert 0 == holds[0].position
        assert 0 == holds[1].position
        assert 0 == holds[2].position  # The last hold also became ready for checkout.

    def test_restarts_pickup_period_when_reserved_copy_becomes_available_again(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        """Restarts a pickup period when a reserved copy becomes available again."""
        fixture = opds2_with_odl_api_fixture
        pickup_days = 5
        fixture.collection.default_reservation_period = pickup_days

        with freeze_time("2030-01-01 12:00:00") as clock:
            first, _ = fixture.pool.on_hold_to(
                fixture.db.patron(), position=1, end=None
            )
            second, _ = fixture.pool.on_hold_to(
                fixture.db.patron(), position=2, start=utc_now(), end=None
            )
            fixture.api.update_licensepool_and_hold_queue(fixture.pool)
            first_deadline = (utc_now() + datetime.timedelta(days=pickup_days)).replace(
                hour=23, minute=59, second=59, microsecond=999999
            )
            assert first.position == 0
            assert first.end == first_deadline
            assert second.position == 1

            # With no available copy, the first hold returns to the queue.
            fixture.license.checkouts_available = 0
            clock.move_to(first_deadline - datetime.timedelta(seconds=1))
            fixture.api.update_licensepool_and_hold_queue(fixture.pool)
            assert first.position == 1
            assert first.end == utc_now() + datetime.timedelta(days=365)
            assert second.position == 2

            # When a copy returns, the first hold gets a fresh pickup period.
            fixture.license.checkouts_available = 1
            fixture.api.update_licensepool_and_hold_queue(fixture.pool)
            restored_deadline = (
                utc_now() + datetime.timedelta(days=pickup_days)
            ).replace(hour=23, minute=59, second=59, microsecond=999999)
            assert first.position == 0
            assert first.end == restored_deadline
            assert second.position == 1

            # After that period expires, the next hold gets the available copy.
            clock.move_to(restored_deadline + datetime.timedelta(microseconds=1))
            fixture.api.update_licensepool_and_hold_queue(fixture.pool)
            assert first.end == restored_deadline
            assert second.position == 0
            assert second.end == (
                utc_now() + datetime.timedelta(days=pickup_days)
            ).replace(hour=23, minute=59, second=59, microsecond=999999)

    def test_recalculation_preserves_and_assigns_hold_deadlines(
        self, opds2_with_odl_api_fixture: OPDS2WithODLApiFixture
    ) -> None:
        """Preserves an existing deadline and assigns one to a newly reserved hold."""
        fixture = opds2_with_odl_api_fixture
        pickup_days = 5
        fixture.collection.default_reservation_period = pickup_days

        with freeze_time("2030-01-01 12:00:00"):
            previous_deadline = datetime.datetime(2030, 1, 2, tzinfo=datetime.UTC)
            queued_deadline = datetime.datetime(2030, 1, 10, tzinfo=datetime.UTC)
            previously_reserved, _ = fixture.pool.on_hold_to(
                fixture.db.patron(),
                position=0,
                start=utc_now() - datetime.timedelta(days=3),
                end=previous_deadline,
            )
            newly_reserved, _ = fixture.pool.on_hold_to(
                fixture.db.patron(),
                position=1,
                start=utc_now() - datetime.timedelta(days=2),
                end=None,
            )
            queued, _ = fixture.pool.on_hold_to(
                fixture.db.patron(),
                position=2,
                start=utc_now() - datetime.timedelta(days=1),
                end=queued_deadline,
            )
            fixture.pool.licenses_reserved = 2
            fixture.api.recalculate_holds_in_license_pool(fixture.pool)
            new_deadline = (utc_now() + datetime.timedelta(days=pickup_days)).replace(
                hour=23, minute=59, second=59, microsecond=999999
            )

        assert previously_reserved.position == 0
        assert previously_reserved.end == previous_deadline
        assert newly_reserved.position == 0
        assert newly_reserved.end == new_deadline
        assert queued.position == 1
        assert queued.end == queued_deadline
