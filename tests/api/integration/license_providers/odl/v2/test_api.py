import pytest
from api.circulation_exceptions import PatronHoldLimitReached, PatronLoanLimitReached
from core.model import LicensePool, Work
from core.model.licensing import LicensePool
from tests.fixtures.api_odl import mirror_local_license_state
from tests.fixtures.database import DatabaseTransactionFixture
from tests.fixtures.odl import ODL2ApiFixture


class TestODL2API:
    @staticmethod
    def enable_license_refresh(
        odl2_api_fixture: ODL2ApiFixture, pool: LicensePool
    ) -> None:
        """Make the fixture license refresh successfully from its current state."""
        for license_ in pool.licenses:
            license_.status_url = "https://example.com/status"
        mirror_local_license_state(odl2_api_fixture.api)

    def test_loan_limit(self, odl2_api_fixture: ODL2ApiFixture):
        """Test the loan limit collection setting"""
        # Set the loan limit
        odl2_api_fixture.api.loan_limit = 1
        pool = odl2_api_fixture.work.active_license_pool()
        assert pool is not None
        self.enable_license_refresh(odl2_api_fixture, pool)

        with odl2_api_fixture.mock_http.patch():
            response = odl2_api_fixture.checkout(
                patron=odl2_api_fixture.patron,
                pool=odl2_api_fixture.work.active_license_pool(),
                create_loan=True,
            )
        # Did the loan take place correctly?
        assert (
            response.identifier
            == odl2_api_fixture.work.presentation_edition.primary_identifier.identifier
        )

        # Second loan for the patron should fail due to the loan limit
        work2: Work = odl2_api_fixture.create_work(odl2_api_fixture.collection)
        with pytest.raises(PatronLoanLimitReached) as exc:
            with odl2_api_fixture.mock_http.patch():
                odl2_api_fixture.checkout(
                    patron=odl2_api_fixture.patron, pool=work2.active_license_pool()
                )
        assert exc.value.limit == 1

    def test_hold_limit(
        self, db: DatabaseTransactionFixture, odl2_api_fixture: ODL2ApiFixture
    ):
        """Test the hold limit collection setting"""
        # Set the hold limit
        odl2_api_fixture.api.hold_limit = 1
        pool = odl2_api_fixture.work.active_license_pool()
        assert pool is not None
        self.enable_license_refresh(odl2_api_fixture, pool)

        patron1 = db.patron()

        # First checkout with patron1, then place a hold with the test patron
        pool = odl2_api_fixture.work.active_license_pool()
        with odl2_api_fixture.mock_http.patch():
            response = odl2_api_fixture.checkout(patron=patron1, pool=pool)
        assert (
            response.identifier
            == odl2_api_fixture.work.presentation_edition.primary_identifier.identifier
        )

        hold_response = odl2_api_fixture.place_hold(
            odl2_api_fixture.patron, pool, create_hold=True
        )
        # Hold was successful
        assert hold_response.hold_position == 1

        # Second work should fail for the test patron due to the hold limit
        work2: Work = odl2_api_fixture.create_work(odl2_api_fixture.collection)
        # Generate a license
        odl2_api_fixture.setup_license(work2)
        pool = work2.active_license_pool()
        assert pool is not None
        self.enable_license_refresh(odl2_api_fixture, pool)

        # Do the same, patron1 checkout and test patron hold
        pool = work2.active_license_pool()
        with odl2_api_fixture.mock_http.patch():
            response = odl2_api_fixture.checkout(patron=patron1, pool=pool)
        assert (
            response.identifier
            == work2.presentation_edition.primary_identifier.identifier
        )

        # Hold should fail
        with pytest.raises(PatronHoldLimitReached) as exc:
            odl2_api_fixture.place_hold(odl2_api_fixture.patron, pool)
        assert exc.value.limit == 1


