from __future__ import annotations

import datetime
import json
import urllib.parse
import uuid
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import dateutil
import pytest
from freezegun import freeze_time
from jwcrypto.jwt import JWT
from requests import Response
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
from api.integration.license_providers.odl.errors import OpdsWithOdlException
from api.integration.license_providers.odl.v1.api import (
    LicenseRefreshResult,
    ODLAPI,
)
from api.integration.license_providers.odl.v1.importer import (
    BaseODLImporter,
    ODLImporter,
)
from api.integration.lcp.status import LoanStatus
from core.metadata_layer import LicenseData
from core.model.collection import Collection
from core.model.constants import MediaTypes
from core.model.edition import Edition
from core.model.licensing import (
    DeliveryMechanism,
    LicensePoolDeliveryMechanism,
    LicenseStatus,
    RightsStatus,
)
from core.model.patron import Hold, Loan
from core.model.resource import Representation
from core.util import datetime_helpers
from core.util.datetime_helpers import datetime_utc, utc_now
from core.util.http import BadResponseException, RemoteIntegrationException
from tests.api.mockapi.mock import MockHTTPClient
from tests.fixtures.api_odl import (
    LicenseHelper,
    LicenseInfoHelper,
    MockGet,
    OdlImportTemplatedFixture,
    mirror_local_license_state,
)
from tests.fixtures.database import DatabaseTransactionFixture
from tests.fixtures.odl import ODLTestFixture, OPDS2WithODLApiFixture

if TYPE_CHECKING:
    from core.model import LicensePool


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


class TestODLImporter:
    def test_import_context_is_cleared_after_failure(
        self, odl_importer: ODLImporter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail_extract(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("import failed")

        monkeypatch.setattr(odl_importer, "extract_feed_data", fail_extract)
        with pytest.raises(RuntimeError, match="import failed"):
            odl_importer.import_from_feed("<feed />")

        assert odl_importer.import_started_at is None

    @pytest.mark.parametrize("status_document_valid", [True, False])
    def test_missing_license_is_refreshed_from_status_url(
        self,
        odl_import_templated: OdlImportTemplatedFixture,
        status_document_valid: bool,
    ) -> None:
        license_info = LicenseInfoHelper(
            license=LicenseHelper(concurrency=1), available=1
        )
        _, pools, _, failures = odl_import_templated([license_info])
        assert failures == {}
        [pool] = pools
        [license_] = pool.licenses
        assert license_.status_url

        missing_license_identifier = license_info.license.identifier
        replacement_license = LicenseInfoHelper(
            license=LicenseHelper(concurrency=2), available=2
        )
        has_replacement = not isinstance(odl_import_templated.importer, ODLImporter)
        if status_document_valid:
            status_document = license_info.dict
            fallback_status_document = json.dumps(status_document)
        else:
            fallback_status_document = "{}"

        # A valid status response for the replacement license is fetched before
        # the fallback status URL for the omitted license.
        feed = odl_import_templated.get_templated_feed(
            odl_import_templated.files_fixture,
            odl_import_templated.feed_template,
            [replacement_license.license] if has_replacement else [],
        )
        if has_replacement:
            odl_import_templated.mock_get.add(replacement_license)
        odl_import_templated.mock_get.add(fallback_status_document)
        assert license_.last_checked
        with freeze_time(license_.last_checked + datetime.timedelta(hours=5)):
            _, pools, _, failures = odl_import_templated.importer.import_from_feed(feed)
        assert failures == {}
        [pool] = pools
        license_ = next(
            license_
            for license_ in pool.licenses
            if license_.identifier == missing_license_identifier
        )

        if status_document_valid:
            assert license_.is_missing is False
            assert license_.status == LicenseStatus.available
            assert pool.licenses_available == (3 if has_replacement else 1)

        else:
            assert license_.is_missing is True
            assert license_.status == LicenseStatus.unavailable
            assert pool.licenses_available == (2 if has_replacement else 0)

    @freeze_time("2019-01-01T00:00:00+00:00")
    def test_import(
        self,
        odl_importer: ODLImporter,
        odl_mock_get: MockGet,
        odl_test_fixture: ODLTestFixture,
    ) -> None:
        """Ensure that ODLImporter correctly processes and imports the ODL feed encoded using OPDS 1.x.

        NOTE: `freeze_time` decorator is required to treat the licenses in the ODL feed as non-expired.
        """
        feed = odl_test_fixture.files.sample_data("feedbooks_bibliographic.atom")

        warrior_time_limited = LicenseInfoHelper(
            license=LicenseHelper(
                identifier="1", concurrency=1, expires="2019-03-31T03:13:35+02:00"
            ),
            left=52,
            available=1,
        )
        canadianity_loan_limited = LicenseInfoHelper(
            license=LicenseHelper(identifier="2", concurrency=10), left=40, available=10
        )
        canadianity_perpetual = LicenseInfoHelper(
            license=LicenseHelper(identifier="3", concurrency=1), available=1
        )
        midnight_loan_limited_1 = LicenseInfoHelper(
            license=LicenseHelper(
                identifier="4",
                concurrency=1,
            ),
            left=20,
            available=1,
        )
        midnight_loan_limited_2 = LicenseInfoHelper(
            license=LicenseHelper(identifier="5", concurrency=1), left=52, available=1
        )
        dragons_loan = LicenseInfoHelper(
            license=LicenseHelper(
                identifier="urn:uuid:01234567-890a-bcde-f012-3456789abcde",
                concurrency=5,
            ),
            left=10,
            available=5,
        )

        for r in [
            warrior_time_limited,
            canadianity_loan_limited,
            canadianity_perpetual,
            midnight_loan_limited_1,
            midnight_loan_limited_2,
            dragons_loan,
        ]:
            odl_mock_get.add(r)

        (
            imported_editions,
            imported_pools,
            imported_works,
            failures,
        ) = odl_importer.import_from_feed(feed)

        # This importer works the same as the base OPDSImporter, except that
        # it extracts format information from 'odl:license' tags and creates
        # LicensePoolDeliveryMechanisms.

        # The importer created 6 editions, pools, and works.
        assert {} == failures
        assert 6 == len(imported_editions)
        assert 6 == len(imported_pools)
        assert 6 == len(imported_works)

        [
            canadianity,
            everglades,
            dragons,
            warrior,
            blazing,
            midnight,
        ] = sorted(imported_editions, key=lambda x: str(x.title))
        assert "The Blazing World" == blazing.title
        assert "Sun Warrior" == warrior.title
        assert "Canadianity" == canadianity.title
        assert "The Midnight Dance" == midnight.title
        assert "Everglades Wildguide" == everglades.title
        assert "Rise of the Dragons, Book 1" == dragons.title

        # This book is open access and has no applicable DRM
        [blazing_pool] = [
            p for p in imported_pools if p.identifier == blazing.primary_identifier
        ]
        assert True == blazing_pool.open_access
        [lpdm] = blazing_pool.delivery_mechanisms
        assert Representation.EPUB_MEDIA_TYPE == lpdm.delivery_mechanism.content_type
        assert DeliveryMechanism.NO_DRM == lpdm.delivery_mechanism.drm_scheme

        # # This book has a single 'odl:license' tag.
        [warrior_pool] = [
            p for p in imported_pools if p.identifier == warrior.primary_identifier
        ]
        assert False == warrior_pool.open_access
        [lpdm] = warrior_pool.delivery_mechanisms
        assert Edition.BOOK_MEDIUM == warrior_pool.presentation_edition.medium
        assert Representation.EPUB_MEDIA_TYPE == lpdm.delivery_mechanism.content_type
        assert DeliveryMechanism.ADOBE_DRM == lpdm.delivery_mechanism.drm_scheme
        assert RightsStatus.IN_COPYRIGHT == lpdm.rights_status.uri
        assert (
            1 == warrior_pool.licenses_owned
        )  # 52 remaining checkouts in the License Info Document but also care about concurrency
        assert 1 == warrior_pool.licenses_available
        [license] = warrior_pool.licenses
        assert "1" == license.identifier
        assert (
            "https://loan.feedbooks.net/loan/get/{?id,checkout_id,expires,patron_id,notification_url}"
            == license.checkout_url
        )
        assert (
            "https://license.feedbooks.net/license/status/?uuid=1" == license.status_url
        )

        # The original value for 'expires' in the ODL is:
        # 2019-03-31T03:13:35+02:00
        #
        # As stored in the database, license.expires may not have the
        # same tzinfo, but it does represent the same point in time.
        assert (
            datetime.datetime(
                2019, 3, 31, 3, 13, 35, tzinfo=dateutil.tz.tzoffset("", 3600 * 2)
            )
            == license.expires
        )
        assert (
            52 == license.checkouts_left
        )  # 52 remaining checkouts in the License Info Document but only 1 concurrent user
        assert 1 == license.checkouts_available

        # This item is an open access audiobook.
        [everglades_pool] = [
            p for p in imported_pools if p.identifier == everglades.primary_identifier
        ]
        assert True == everglades_pool.open_access
        [lpdm] = everglades_pool.delivery_mechanisms
        assert Edition.AUDIO_MEDIUM == everglades_pool.presentation_edition.medium

        assert (
            Representation.AUDIOBOOK_MANIFEST_MEDIA_TYPE
            == lpdm.delivery_mechanism.content_type
        )
        assert DeliveryMechanism.NO_DRM == lpdm.delivery_mechanism.drm_scheme

        # This is a non-open access audiobook. There is no
        # <odl:protection> tag; the drm_scheme is implied by the value
        # of <dcterms:format>.
        [dragons_pool] = [
            p for p in imported_pools if p.identifier == dragons.primary_identifier
        ]
        assert Edition.AUDIO_MEDIUM == dragons_pool.presentation_edition.medium
        assert False == dragons_pool.open_access
        [lpdm] = dragons_pool.delivery_mechanisms

        assert (
            Representation.AUDIOBOOK_MANIFEST_MEDIA_TYPE
            == lpdm.delivery_mechanism.content_type
        )
        assert (
            DeliveryMechanism.FEEDBOOKS_AUDIOBOOK_DRM
            == lpdm.delivery_mechanism.drm_scheme
        )

        # This book has two 'odl:license' tags for the same format and drm scheme
        # (this happens if the library purchases two copies).
        [canadianity_pool] = [
            p for p in imported_pools if p.identifier == canadianity.primary_identifier
        ]
        assert False == canadianity_pool.open_access
        [lpdm] = canadianity_pool.delivery_mechanisms
        assert Representation.EPUB_MEDIA_TYPE == lpdm.delivery_mechanism.content_type
        assert DeliveryMechanism.ADOBE_DRM == lpdm.delivery_mechanism.drm_scheme
        assert RightsStatus.IN_COPYRIGHT == lpdm.rights_status.uri
        assert (
            11
            == canadianity_pool.licenses_owned  # 10+1 now that concurrency is also accounted
        )  # 40 remaining checkouts + 1 perpetual license in the License Info Documents
        assert 11 == canadianity_pool.licenses_available
        [license1, license2] = sorted(
            canadianity_pool.licenses, key=lambda x: str(x.identifier)
        )
        assert "2" == license1.identifier
        assert (
            "https://loan.feedbooks.net/loan/get/{?id,checkout_id,expires,patron_id,notification_url}"
            == license1.checkout_url
        )
        assert (
            "https://license.feedbooks.net/license/status/?uuid=2"
            == license1.status_url
        )
        assert None == license1.expires
        assert 40 == license1.checkouts_left
        assert 10 == license1.checkouts_available
        assert "3" == license2.identifier
        assert (
            "https://loan.feedbooks.net/loan/get/{?id,checkout_id,expires,patron_id,notification_url}"
            == license2.checkout_url
        )
        assert (
            "https://license.feedbooks.net/license/status/?uuid=3"
            == license2.status_url
        )
        assert None == license2.expires
        assert None == license2.checkouts_left
        assert 1 == license2.checkouts_available

        # This book has two 'odl:license' tags, and they have different formats.
        # TODO: the format+license association is not handled yet.
        [midnight_pool] = [
            p for p in imported_pools if p.identifier == midnight.primary_identifier
        ]
        assert False == midnight_pool.open_access
        lpdms = midnight_pool.delivery_mechanisms
        assert 2 == len(lpdms)
        assert {Representation.EPUB_MEDIA_TYPE, Representation.PDF_MEDIA_TYPE} == {
            lpdm.delivery_mechanism.content_type for lpdm in lpdms
        }
        assert [DeliveryMechanism.ADOBE_DRM, DeliveryMechanism.ADOBE_DRM] == [
            lpdm.delivery_mechanism.drm_scheme for lpdm in lpdms
        ]
        assert [RightsStatus.IN_COPYRIGHT, RightsStatus.IN_COPYRIGHT] == [
            lpdm.rights_status.uri for lpdm in lpdms
        ]
        assert (
            2 == midnight_pool.licenses_owned
        )  # 20 + 52 remaining checkouts in corresponding License Info Documents
        assert 2 == midnight_pool.licenses_available
        [license1, license2] = sorted(
            midnight_pool.licenses, key=lambda x: str(x.identifier)
        )
        assert "4" == license1.identifier
        assert (
            "https://loan.feedbooks.net/loan/get/{?id,checkout_id,expires,patron_id,notification_url}"
            == license1.checkout_url
        )
        assert (
            "https://license.feedbooks.net/license/status/?uuid=4"
            == license1.status_url
        )
        assert None == license1.expires
        assert 20 == license1.checkouts_left
        assert 1 == license1.checkouts_available
        assert "5" == license2.identifier
        assert (
            "https://loan.feedbooks.net/loan/get/{?id,checkout_id,expires,patron_id,notification_url}"
            == license2.checkout_url
        )
        assert (
            "https://license.feedbooks.net/license/status/?uuid=5"
            == license2.status_url
        )
        assert None == license2.expires
        assert 52 == license2.checkouts_left
        assert 1 == license2.checkouts_available


class TestOdlAndOdl2Importer:
    @pytest.mark.parametrize(
        "license",
        [
            pytest.param(
                LicenseInfoHelper(
                    license=LicenseHelper(
                        concurrency=1, expires="2021-01-01T00:01:00+01:00"
                    ),
                    left=52,
                    available=1,
                ),
                id="expiration_date_in_the_past",
            ),
            pytest.param(
                LicenseInfoHelper(
                    license=LicenseHelper(
                        concurrency=1,
                    ),
                    left=0,
                    available=1,
                ),
                id="left_is_zero",
            ),
            pytest.param(
                LicenseInfoHelper(
                    license=LicenseHelper(
                        concurrency=1,
                    ),
                    available=1,
                    status="unavailable",
                ),
                id="status_unavailable",
            ),
        ],
    )
    @freeze_time("2021-01-01T00:00:00+00:00")
    def test_odl_importer_expired_licenses(
        self,
        odl_import_templated: OdlImportTemplatedFixture,
        license: LicenseInfoHelper,
    ):
        """Ensure ODLImporter imports expired licenses, but does not count them."""
        # Import the test feed with an expired ODL license.
        (
            imported_editions,
            imported_pools,
            imported_works,
            failures,
        ) = odl_import_templated([license])

        # The importer created 1 edition and 1 work with no failures.
        assert failures == {}
        assert len(imported_editions) == 1
        assert len(imported_works) == 1

        # Ensure that the license pool was successfully created, with no available copies.
        assert len(imported_pools) == 1

        [imported_pool] = imported_pools
        assert imported_pool.licenses_owned == 0
        assert imported_pool.licenses_available == 0
        assert len(imported_pool.licenses) == 1

        # Ensure the license was imported and is expired.
        [imported_license] = imported_pool.licenses
        assert imported_license.is_inactive is True

    def test_odl_importer_reimport_expired_licenses(
        self, odl_import_templated: OdlImportTemplatedFixture
    ):
        license_expiry = dateutil.parser.parse("2021-01-01T00:01:00+00:00")
        licenses = [
            LicenseInfoHelper(
                license=LicenseHelper(concurrency=1, expires=license_expiry),
                available=1,
            )
        ]

        # First import the license when it is not expired
        with freeze_time(license_expiry - datetime.timedelta(days=1)):
            # Import the test feed.
            (
                imported_editions,
                imported_pools,
                imported_works,
                failures,
            ) = odl_import_templated(licenses)

            # The importer created 1 edition and 1 work with no failures.
            assert failures == {}
            assert len(imported_editions) == 1
            assert len(imported_works) == 1
            assert len(imported_pools) == 1

            # Ensure that the license pool was successfully created, with available copies.
            [imported_pool] = imported_pools
            assert imported_pool.licenses_owned == 1
            assert imported_pool.licenses_available == 1
            assert len(imported_pool.licenses) == 1

            # Ensure the license was imported and is not expired.
            [imported_license] = imported_pool.licenses
            assert imported_license.is_inactive is False

        # Reimport the license when it is expired
        with freeze_time(license_expiry + datetime.timedelta(days=1)):
            # Import the test feed.
            (
                imported_editions,
                imported_pools,
                imported_works,
                failures,
            ) = odl_import_templated(licenses)

            # The importer created 1 edition and 1 work with no failures.
            assert failures == {}
            assert len(imported_editions) == 1
            assert len(imported_works) == 1
            assert len(imported_pools) == 1

            # Ensure that the license pool was successfully created, with no available copies.
            [imported_pool] = imported_pools
            assert imported_pool.licenses_owned == 0
            assert imported_pool.licenses_available == 0
            assert len(imported_pool.licenses) == 1

            # Ensure the license was imported and is expired.
            [imported_license] = imported_pool.licenses
            assert imported_license.is_inactive is True

    @freeze_time("2021-01-01T00:00:00+00:00")
    def test_odl_importer_multiple_expired_licenses(
        self, odl_import_templated: OdlImportTemplatedFixture
    ):
        """Ensure ODLImporter imports expired licenses
        and does not count them in the total number of available licenses."""

        # 1.1. Import the test feed with three inactive ODL licenses and two active licenses.
        inactive = [
            LicenseInfoHelper(
                # Expired
                # (expiry date in the past)
                license=LicenseHelper(
                    concurrency=1,
                    expires=datetime_helpers.utc_now() - datetime.timedelta(days=1),
                ),
                available=1,
            ),
            LicenseInfoHelper(
                # Expired
                # (left is 0)
                license=LicenseHelper(concurrency=1),
                available=1,
                left=0,
            ),
            LicenseInfoHelper(
                # Expired
                # (status is unavailable)
                license=LicenseHelper(concurrency=1),
                available=1,
                status="unavailable",
            ),
        ]
        active = [
            LicenseInfoHelper(
                # Valid
                license=LicenseHelper(concurrency=1),
                available=1,
            ),
            LicenseInfoHelper(
                # Valid
                license=LicenseHelper(concurrency=5),
                available=5,
                left=40,
            ),
        ]
        (
            imported_editions,
            imported_pools,
            imported_works,
            failures,
        ) = odl_import_templated(active + inactive)

        assert failures == {}

        # License pool was successfully created
        assert len(imported_pools) == 1
        [imported_pool] = imported_pools

        # All licenses were imported
        assert len(imported_pool.licenses) == 5

        # Make sure that the license statistics are correct and include only active licenses.
        assert imported_pool.licenses_owned == 6
        assert imported_pool.licenses_available == 6

        # Correct number of active and inactive licenses
        assert sum(not l.is_inactive for l in imported_pool.licenses) == len(active)
        assert sum(l.is_inactive for l in imported_pool.licenses) == len(inactive)

    def test_odl_importer_reimport_multiple_licenses(
        self, odl_import_templated: OdlImportTemplatedFixture
    ):
        """Ensure ODLImporter correctly imports licenses that have already been imported."""

        # 1.1. Import the test feed with ODL licenses that are not expired.
        license_expiry = dateutil.parser.parse("2021-01-01T00:01:00+00:00")

        date = LicenseInfoHelper(
            license=LicenseHelper(
                concurrency=1,
                expires=license_expiry,
            ),
            available=1,
        )
        left = LicenseInfoHelper(
            license=LicenseHelper(concurrency=2), available=1, left=5
        )
        perpetual = LicenseInfoHelper(license=LicenseHelper(concurrency=1), available=0)
        licenses = [date, left, perpetual]

        # Import with all licenses valid
        with freeze_time(license_expiry - datetime.timedelta(days=1)):
            (
                imported_editions,
                imported_pools,
                imported_works,
                failures,
            ) = odl_import_templated(licenses)

            # No failures in the import
            assert failures == {}

            assert len(imported_pools) == 1

            [imported_pool] = imported_pools
            assert len(imported_pool.licenses) == 3
            assert imported_pool.licenses_available == 2
            assert imported_pool.licenses_owned == 4

            # No licenses are expired
            assert sum(not l.is_inactive for l in imported_pool.licenses) == len(
                licenses
            )

        # Expire the first two licenses

        # The first one is expired by changing the time
        with freeze_time(license_expiry + datetime.timedelta(days=1)):
            # The second one is expired by setting left to 0
            left.left = 0

            # The perpetual license has a copy available
            perpetual.available = 1

            # Reimport
            (
                imported_editions,
                imported_pools,
                imported_works,
                failures,
            ) = odl_import_templated(licenses)

            # No failures in the import
            assert failures == {}

            assert len(imported_pools) == 1

            [imported_pool] = imported_pools
            assert len(imported_pool.licenses) == 3
            assert imported_pool.licenses_available == 1
            assert imported_pool.licenses_owned == 1

            # One license not expired
            assert sum(not l.is_inactive for l in imported_pool.licenses) == 1

            # Two licenses expired
            assert sum(l.is_inactive for l in imported_pool.licenses) == 2

    @pytest.mark.parametrize(
        "license",
        [
            pytest.param(
                LicenseInfoHelper(
                    license=LicenseHelper(expires="2027-01-01T00:01:00+01:00"),
                    left=50,
                    available=50,
                ),
                id="no concurrency",
            ),
        ],
    )
    @freeze_time("2021-01-01T00:00:00+00:00")
    def test_odl_license_with_no_concurrency(
        self,
        odl_import_templated: OdlImportTemplatedFixture,
        license: LicenseInfoHelper,
    ):
        """
        It's possible to not have a set concurrency value.
        """
        # Import the test feed with a license.
        (
            imported_editions,
            imported_pools,
            imported_works,
            failures,
        ) = odl_import_templated([license])

        [imported_pool] = imported_pools
        # The license is active and does not have concurrency.
        [imported_license] = imported_pool.licenses
        assert imported_license.is_inactive is False
        assert not imported_license.terms_concurrency
        # Since there's no concurrency, there are as many licenses owned as available.
        assert imported_pool.licenses_owned == 50
        assert imported_pool.licenses_available == 50

    def test_parse_license_info(self) -> None:
        """Ensure that OPDS2WithODLImporter correctly parses license information."""

        def license_info_dict() -> dict[str, Any]:
            return LicenseInfoHelper(available=10, license=LicenseHelper()).dict

        info_link = "http://example.org/info"
        checkout_link = "http://example.org/checkout"

        # All fields present
        expiry = utc_now() + datetime.timedelta(days=1)
        license_helper = LicenseInfoHelper(
            available=10, left=4, license=LicenseHelper(concurrency=11, expires=expiry)
        )
        license_dict = license_helper.dict
        license_dict["checkouts"]["active"] = [
            {
                "href": "https://source/loans/1",
                "id": "loan-1",
                "patron": "patron-1",
                "expires": "2025-01-02T03:04:05Z",
            },
            {
                "href": "https://source/loans/2",
                "id": "loan-2",
                "patron": "patron-2",
                "expires": "2025-01-03T03:04:05Z",
            },
        ]
        parsed = ODLImporter.parse_license_info(
            json.dumps(license_dict), info_link, checkout_link
        )
        assert parsed.checkouts_available == 10  # type: ignore[union-attr]
        assert parsed.checkouts_left == 4  # type: ignore[union-attr]
        assert parsed.terms_concurrency == 11  # type: ignore[union-attr]
        assert parsed.expires == expiry  # type: ignore[union-attr]
        assert parsed.status == LicenseStatus.available  # type: ignore[union-attr]
        assert parsed.identifier == license_helper.license.identifier  # type: ignore[union-attr]
        assert parsed.source_loans == 2  # type: ignore[union-attr]

        # No identifier
        license_dict = license_info_dict()
        license_dict.pop("identifier")
        assert (
            ODLImporter.parse_license_info(
                json.dumps(license_dict), info_link, checkout_link
            )
            is None
        )

        # No status
        license_dict = license_info_dict()
        license_dict.pop("status")
        assert (
            ODLImporter.parse_license_info(
                json.dumps(license_dict), info_link, checkout_link
            )
            is None
        )

        # Bad status
        license_dict = license_info_dict()
        license_dict["status"] = "bad"
        assert (
            ODLImporter.parse_license_info(
                json.dumps(license_dict), info_link, checkout_link
            )
            is None
        )

        # No available
        license_dict = license_info_dict()
        license_dict["checkouts"].pop("available")
        assert (
            ODLImporter.parse_license_info(
                json.dumps(license_dict), info_link, checkout_link
            )
            is None
        )

        # No concurrency
        license_dict = license_info_dict()
        license_dict["terms"].pop("concurrency")
        parsed = ODLImporter.parse_license_info(
            json.dumps(license_dict), info_link, checkout_link
        )
        assert parsed.terms_concurrency is None  # type: ignore[union-attr]

        # Format str
        license_dict = license_info_dict()
        license_dict["format"] = "single format"
        parsed = ODLImporter.parse_license_info(
            json.dumps(license_dict), info_link, checkout_link
        )
        assert parsed.content_types == ["single format"]  # type: ignore[union-attr]

        # Format list
        license_dict = license_info_dict()
        license_dict["format"] = ["format1", "format2"]
        parsed = ODLImporter.parse_license_info(
            json.dumps(license_dict), info_link, checkout_link
        )
        assert parsed.content_types == ["format1", "format2"]  # type: ignore[union-attr]

    def test_fetch_license_info(self):
        """Ensure that OPDS2WithODLImporter correctly retrieves license data from an OPDS2 feed."""

        http = MockHTTPClient()

        # Bad status code
        http.queue_response(400, content=b"Bad Request")

        assert (
            ODLImporter.fetch_license_info("http://example.org/feed", http.do_get)
            is None
        )
        assert len(http.requests) == 1
        assert http.requests.pop() == "http://example.org/feed"

        # 200 status - directly returns response body
        content = b"data"
        http.queue_response(200, content=content)
        assert (
            ODLImporter.fetch_license_info("http://example.org/feed", http.do_get)
            == content
        )
        assert len(http.requests) == 1
        assert http.requests.pop() == "http://example.org/feed"

        # 201 status - directly returns response body
        http.queue_response(201, content=content)
        assert (
            ODLImporter.fetch_license_info("http://example.org/feed", http.do_get)
            == content
        )
        assert len(http.requests) == 1
        assert http.requests.pop() == "http://example.org/feed"

    def test_fetch_and_parse_license_data(self, monkeypatch: pytest.MonkeyPatch):
        expires = utc_now() + datetime.timedelta(days=1)

        responses: list[tuple[int, str]] = []

        def get(url: str, *args: Any, **kwargs: Any) -> Response:
            status_code, body = responses.pop(0)
            resp = Response()
            resp.status_code = status_code
            resp._content = body.encode("utf-8")
            return resp

        def fetch_and_parse_license_data() -> LicenseData | None:
            return ODLImporter.fetch_and_parse_license_data(
                "license_info_link",
                "checkout_link",
                "identifier",
                expires,
                12,
                get,
            )

        # Bad status code returns None
        responses.append((400, "Bad Request"))
        assert fetch_and_parse_license_data() is None

        # Bad data returns None
        responses.append((200, "{}"))
        assert fetch_and_parse_license_data() is None

        # Identifier mismatch returns None
        responses.append(
            (
                200,
                LicenseInfoHelper(
                    available=10, license=LicenseHelper(identifier="other")
                ).json,
            )
        )
        assert fetch_and_parse_license_data() is None

        # Expiry mismatch makes license unavailable
        responses.append(
            (
                200,
                LicenseInfoHelper(
                    available=10,
                    license=LicenseHelper(
                        identifier="identifier",
                        concurrency=12,
                        expires=expires + datetime.timedelta(minutes=1),
                    ),
                ).json,
            )
        )
        license_data = fetch_and_parse_license_data()
        assert license_data is not None
        assert license_data.status == LicenseStatus.unavailable

        # Concurrency mismatch makes license unavailable
        responses.append(
            (
                200,
                LicenseInfoHelper(
                    available=10,
                    license=LicenseHelper(
                        identifier="identifier", concurrency=11, expires=expires
                    ),
                ).json,
            )
        )
        license_data = fetch_and_parse_license_data()
        assert license_data is not None
        assert license_data.status == LicenseStatus.unavailable

        # Good data returns LicenseData
        responses.append(
            (
                200,
                LicenseInfoHelper(
                    available=10,
                    license=LicenseHelper(
                        identifier="identifier", concurrency=12, expires=expires
                    ),
                ).json,
            )
        )
        license_data = fetch_and_parse_license_data()
        assert license_data is not None
        assert license_data.status == LicenseStatus.available
        assert license_data.checkouts_available == 10
        assert license_data.expires == expires
        assert license_data.identifier == "identifier"
        assert license_data.terms_concurrency == 12
