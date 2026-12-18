from __future__ import annotations

import datetime
import json
from typing import Any

import dateutil
import pytest
from freezegun import freeze_time
from requests import Response

from api.integration.license_providers.odl.v1.importer import ODLImporter
from core.metadata_layer import LicenseData
from core.model.licensing import LicenseStatus
from core.util import datetime_helpers
from core.util.datetime_helpers import utc_now
from tests.api.mockapi.mock import MockHTTPClient
from tests.fixtures.api_odl import (
    LicenseHelper,
    LicenseInfoHelper,
    OdlImportTemplatedFixture,
)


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
