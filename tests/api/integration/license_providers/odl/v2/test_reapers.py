import datetime

from api.integration.license_providers.odl.v2.reaper import (
    ODL2HoldQueueReaper,
    ODL2HoldReaper,
    ODL2LoanReaper,
)
from core.model import Collection, DataSource, Hold, Loan
from core.util.datetime_helpers import utc_now
from tests.fixtures.database import DatabaseTransactionFixture
from tests.fixtures.odl import ODL2ApiFixture


class TestODL2LoanReaper:
    def test_run_once(
        self, odl2_api_fixture: ODL2ApiFixture, db: DatabaseTransactionFixture
    ):
        data_source = DataSource.lookup(db.session, "Feedbooks", autocreate=True)
        DatabaseTransactionFixture.set_settings(
            odl2_api_fixture.collection.integration_configuration,
            **{Collection.DATA_SOURCE_NAME_SETTING: data_source.name},
        )
        reaper = ODL2LoanReaper(
            db.session, odl2_api_fixture.collection, api=odl2_api_fixture.api
        )

        now = utc_now()
        yesterday = now - datetime.timedelta(days=1)
        tomorrow = now + datetime.timedelta(days=1)

        # License with all its checkouts on loan to 4 patrons.
        odl2_api_fixture.setup_license(concurrency=4, available=0)
        expired_loan1, ignore = odl2_api_fixture.license.loan_to(
            db.patron(), end=yesterday
        )
        expired_loan2, ignore = odl2_api_fixture.license.loan_to(
            db.patron(), end=yesterday
        )
        current_loan, ignore = odl2_api_fixture.license.loan_to(
            db.patron(), end=tomorrow
        )
        very_old_loan, ignore = odl2_api_fixture.license.loan_to(
            db.patron(), start=now - datetime.timedelta(days=90), end=None
        )
        assert 4 == db.session.query(Loan).count()
        assert 0 == odl2_api_fixture.pool.licenses_available

        progress = reaper.run_once(reaper.timestamp().to_data())

        # The expired loans have been deleted and the current loan remains.
        assert 1 == db.session.query(Loan).count()

        assert 3 == odl2_api_fixture.pool.licenses_available

        # The TimestampData returned reflects what work was done.
        assert "Loans deleted: 3. License pools updated: 1" == progress.achievements

        # The TimestampData does not include any timing information --
        # that will be applied by run().
        assert None == progress.start
        assert None == progress.finish


class TestODL2HoldReaper:
    def test_run_once(
        self, odl2_api_fixture: ODL2ApiFixture, db: DatabaseTransactionFixture
    ):
        pool = odl2_api_fixture.work.active_license_pool()

        data_source = DataSource.lookup(db.session, "Feedbooks", autocreate=True)
        DatabaseTransactionFixture.set_settings(
            odl2_api_fixture.collection.integration_configuration,
            **{Collection.DATA_SOURCE_NAME_SETTING: data_source.name},
        )
        reaper = ODL2HoldReaper(
            db.session, odl2_api_fixture.collection, api=odl2_api_fixture.api
        )

        now = utc_now()
        yesterday = now - datetime.timedelta(days=1)

        odl2_api_fixture.setup_license(concurrency=3, available=3)
        expired_hold1, ignore = pool.on_hold_to(  # type:ignore
            db.patron(), end=yesterday, position=0
        )
        expired_hold2, ignore = pool.on_hold_to(  # type:ignore
            db.patron(), end=yesterday, position=0
        )
        current_hold, ignore = pool.on_hold_to(db.patron(), position=3)  # type:ignore
        # This hold has an end date in the past, but its position is greater than 0
        # so the end date is not reliable.
        bad_end_date, ignore = pool.on_hold_to(  # type:ignore
            db.patron(), end=yesterday, position=4
        )
        # This hold has no end date.
        no_end_date, ignore = pool.on_hold_to(  # type:ignore
            db.patron(), end=None, position=0
        )

        progress = reaper.run_once(reaper.timestamp().to_data())

        # The expired holds have been deleted and the other holds have been updated to be reserved.
        assert 2 == db.session.query(Hold).count()
        assert [current_hold, bad_end_date] == db.session.query(Hold).order_by(
            Hold.start
        ).all()
        assert 0 == current_hold.position
        assert 0 == bad_end_date.position
        assert current_hold.end > now
        assert bad_end_date.end > now
        assert 1 == pool.licenses_available  # type:ignore
        assert 2 == pool.licenses_reserved  # type:ignore

        # The TimestampData returned reflects what work was done.
        assert "Holds deleted: 3. License pools updated: 1" == progress.achievements

        # The TimestampData does not include any timing information --
        # that will be applied by run().
        assert None == progress.start
        assert None == progress.finish


class TestODL2HoldQueueReaper:
    def test_run_once(
        self, odl2_api_fixture: ODL2ApiFixture, db: DatabaseTransactionFixture
    ):
        data_source = DataSource.lookup(db.session, "Feedbooks", autocreate=True)
        DatabaseTransactionFixture.set_settings(
            odl2_api_fixture.collection.integration_configuration,
            **{Collection.DATA_SOURCE_NAME_SETTING: data_source.name},
        )
        reaper = ODL2HoldQueueReaper(
            db.session, odl2_api_fixture.collection, api=odl2_api_fixture.api
        )
        now = utc_now()
        month_later = now - datetime.timedelta(days=30)

        # A license pool with a license that's expired.
        expired_pool = odl2_api_fixture.pool
        expired_pool.licenses = []
        expired_license1 = db.license(expired_pool, status="unavailable")
        # Active holds in the expired pool.
        hold1, ignore = expired_pool.on_hold_to(
            db.patron(), end=month_later, position=10
        )
        hold2, ignore = expired_pool.on_hold_to(
            db.patron(), end=month_later, position=1
        )
        # A license pool with both an active and an expired license. The pool
        # is therefore still active.
        active_pool = db.licensepool(
            None,
            collection=odl2_api_fixture.collection,
            data_source_name=data_source.name,
        )
        active_pool.licenses = []
        active_license = db.license(active_pool, status="available")
        expired_license = db.license(active_pool, status="unavailable")
        # And the pool has an active hold.
        active_hold, ignore = active_pool.on_hold_to(
            db.patron(), end=month_later, position=1
        )

        expired_pool.update_availability_from_licenses()
        active_pool.update_availability_from_licenses()
        assert expired_pool.patrons_in_hold_queue == 2
        assert active_pool.patrons_in_hold_queue == 1

        progress = reaper.run_once(reaper.timestamp().to_data())

        assert "Removed 2 holds from 1 license pools" in progress.achievements
        # After reaping, the holds in the expired pool have been deleted and
        # only the holds in the active pool remain.
        expired_pool.update_availability_from_licenses()
        active_pool.update_availability_from_licenses()
        assert expired_pool.patrons_in_hold_queue == 0
        assert active_pool.patrons_in_hold_queue == 1
