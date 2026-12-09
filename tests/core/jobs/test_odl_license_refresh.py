from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from core.jobs.odl_license_refresh import ODLLicenseRefreshScript
from core.metadata_layer import LicenseData
from core.model.licensing import LicensePoolStatus, LicenseStatus
from core.util.datetime_helpers import utc_now
from tests.fixtures.odl import OPDS2WithODLApiFixture


@pytest.fixture
def odl_license_fixture(db, opds2_with_odl_files_fixture):
    return OPDS2WithODLApiFixture(db, opds2_with_odl_files_fixture)


def make_script(db) -> ODLLicenseRefreshScript:
    return ODLLicenseRefreshScript(_db=db.session, services=MagicMock())


def license_data(
    license, status=LicenseStatus.available, available=1, source_loans=None
):
    return LicenseData(
        identifier=license.identifier,
        checkout_url=license.checkout_url,
        status_url=license.status_url,
        status=status,
        checkouts_available=available,
        terms_concurrency=license.terms_concurrency,
        source_loans=source_loans,
    )


class TestODLLicenseRefreshScript:
    def test_refreshes_odl_collections(
        self, odl_license_fixture: OPDS2WithODLApiFixture
    ) -> None:
        fixture = odl_license_fixture
        script = make_script(fixture.db)
        script._refresh_pool = MagicMock(return_value=(1, 0, 0, True))

        script.do_run()

        script._refresh_pool.assert_called_once()
        assert script._refresh_pool.call_args.args[1] == fixture.pool

    def test_refreshes_available_license_and_skips_unavailable(
        self, odl_license_fixture: OPDS2WithODLApiFixture
    ) -> None:
        fixture = odl_license_fixture
        available = fixture.license
        available.status_url = "https://source/available"
        available.terms_concurrency = 1
        available.checkouts_available = 0
        available.unsuccessful_refresh = utc_now()
        unavailable = fixture.db.license(
            fixture.pool,
            status=LicenseStatus.unavailable,
            checkouts_available=0,
            terms_concurrency=1,
        )
        fixture.pool.update_availability_from_licenses()
        hold, _ = fixture.pool.on_hold_to(
            fixture.db.patron(), start=utc_now(), position=1
        )
        fixture.api._fetch_license_data = MagicMock(
            return_value=license_data(available, available=1, source_loans=3)
        )

        result = make_script(fixture.db)._refresh_pool(fixture.api, fixture.pool)

        assert result == (1, 1, 0, True)
        fixture.api._fetch_license_data.assert_called_once_with(available)
        assert available.checkouts_available == 1
        assert available.source_loans == 3
        assert available.refreshed is not None
        assert available.unsuccessful_refresh is None
        assert unavailable.status == LicenseStatus.unavailable
        assert fixture.pool.status == LicensePoolStatus.active
        assert fixture.pool.licenses_reserved == 1
        assert hold.position == 0

    def test_source_unavailable_marks_pool_exhausted_and_updates_holds(
        self, odl_license_fixture: OPDS2WithODLApiFixture
    ) -> None:
        fixture = odl_license_fixture
        available = fixture.license
        available.status_url = "https://source/available"
        available.terms_concurrency = 1
        available.checkouts_available = 1
        hold, _ = fixture.pool.on_hold_to(
            fixture.db.patron(), start=utc_now(), position=1
        )
        fixture.api._fetch_license_data = MagicMock(
            return_value=license_data(
                available, status=LicenseStatus.unavailable, available=0
            )
        )

        result = make_script(fixture.db)._refresh_pool(fixture.api, fixture.pool)

        assert result == (1, 0, 0, True)
        assert available.status == LicenseStatus.unavailable
        assert fixture.pool.status == LicensePoolStatus.exhausted
        assert fixture.pool.licenses_available == 0
        assert hold.position == 1

    def test_partial_refresh_zeros_failed_license_and_updates_holds(
        self, odl_license_fixture: OPDS2WithODLApiFixture
    ) -> None:
        fixture = odl_license_fixture
        first = fixture.license
        first.status_url = "https://source/first"
        first.terms_concurrency = 1
        second = fixture.db.license(
            fixture.pool,
            status_url="https://source/second",
            checkouts_available=1,
            terms_concurrency=1,
        )
        fixture.pool.licenses_available = 7
        fixture.pool.licenses_reserved = 2
        fixture.pool.status = LicensePoolStatus.active
        hold, _ = fixture.pool.on_hold_to(
            fixture.db.patron(), start=utc_now(), position=3
        )
        previously_checked = utc_now()
        fixture.pool.last_checked = previously_checked
        fixture.api._fetch_license_data = MagicMock(
            side_effect=[license_data(first, available=0), None]
        )

        result = make_script(fixture.db)._refresh_pool(fixture.api, fixture.pool)

        assert result == (1, 0, 1, True)
        assert first.checkouts_available == 0
        assert second.checkouts_available == 0
        assert second.status == LicenseStatus.available
        assert fixture.pool.licenses_available == 0
        assert fixture.pool.licenses_reserved == 0
        assert fixture.pool.status == LicensePoolStatus.active
        assert hold.position == 1
        assert hold.end is None
        assert fixture.pool.last_checked == previously_checked
        assert first.refreshed is not None
        assert first.unsuccessful_refresh is None
        assert second.refreshed is None
        assert second.unsuccessful_refresh is not None

    def test_available_license_without_status_url_has_zero_availability(
        self, odl_license_fixture: OPDS2WithODLApiFixture
    ) -> None:
        fixture = odl_license_fixture
        fixture.license.status_url = None
        fixture.pool.licenses_available = 4

        result = make_script(fixture.db)._refresh_pool(fixture.api, fixture.pool)

        assert result == (0, 0, 1, True)
        assert fixture.pool.licenses_available == 0
        assert fixture.license.status == LicenseStatus.available

    def test_later_successful_refresh_restores_ready_hold(
        self, odl_license_fixture: OPDS2WithODLApiFixture
    ) -> None:
        fixture = odl_license_fixture
        license_ = fixture.license
        license_.status_url = "https://source/license"
        license_.terms_concurrency = 1
        license_.checkouts_available = 1
        hold, _ = fixture.pool.on_hold_to(
            fixture.db.patron(), start=utc_now(), position=0
        )
        fixture.pool.update_availability_from_licenses()
        fixture.api._fetch_license_data = MagicMock(
            side_effect=[None, license_data(license_, available=1)]
        )
        script = make_script(fixture.db)

        script._refresh_pool(fixture.api, fixture.pool)

        assert license_.checkouts_available == 0
        assert license_.status == LicenseStatus.available
        assert hold.position == 1

        script._refresh_pool(fixture.api, fixture.pool)

        assert license_.checkouts_available == 1
        assert fixture.pool.licenses_reserved == 1
        assert hold.position == 0
        assert hold.end is not None
