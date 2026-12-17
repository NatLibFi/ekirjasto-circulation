from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.expression import and_, or_

from api.integration.license_providers.odl.v2.api import ODL2API
from core.metadata_layer import TimestampData
from core.model import Collection, LicensePool, Loan
from core.model.licensing import License, LicenseStatus
from core.model.patron import Hold
from core.monitor import CollectionMonitor
from core.util.datetime_helpers import utc_now


class ODL2LoanReaper(CollectionMonitor):
    """Check for loans that have expired and delete them, and update
    the holds queues for their pools."""

    SERVICE_NAME = "ODL2 Loan Reaper"
    PROTOCOL = ODL2API.label()

    def __init__(
        self,
        _db: Session,
        collection: Collection,
        api: ODL2API | None = None,
        **kwargs: Any,
    ):
        super().__init__(_db, collection, **kwargs)
        self.api = api or ODL2API(_db, collection)

    def run_once(self, progress: TimestampData) -> TimestampData:
        # Find loans that have expired.
        self.log.info("Loan Reaper Job started")
        now = utc_now()
        expired_loans = (
            self._db.query(Loan)
            .join(Loan.license_pool)
            .filter(
                and_(
                    LicensePool.open_access == False,
                    LicensePool.collection_id == self.api.collection_id,
                    or_(
                        Loan.end
                        < now
                        - datetime.timedelta(
                            days=1
                        ),  # Loans that ended before yesterday
                        Loan.start < now - datetime.timedelta(days=90),
                        Loan.end == None,
                    ),  # Loans that started more than 90 days ago and have no end date
                )
            )
        )

        changed_pools = set()
        total_deleted_loans = 0
        for loan in expired_loans:
            # Only a license can be checked in
            if loan.license:
                loan.license.checkin()
            changed_pools.add(loan.license_pool)
            self.log.info(f"Deleting loan {loan} in pool {loan.license_pool}")
            self._db.delete(loan)
            total_deleted_loans += 1

        for pool in changed_pools:
            self.api.update_licensepool_and_hold_queue(pool)

        message = "Loans deleted: %d. License pools updated: %d" % (
            total_deleted_loans,
            len(changed_pools),
        )
        progress = TimestampData(achievements=message)
        return progress


class ODL2HoldReaper(CollectionMonitor):
    """Check for loans that have expired and delete them, and update
    the holds queues for their pools."""

    SERVICE_NAME = "ODL2 Hold Reaper"
    PROTOCOL = ODL2API.label()

    def __init__(
        self,
        _db: Session,
        collection: Collection,
        api: ODL2API | None = None,
        **kwargs: Any,
    ):
        super().__init__(_db, collection, **kwargs)
        self.api = api or ODL2API(_db, collection)

    def run_once(self, progress: TimestampData) -> TimestampData:
        """Find expired holds."""
        self.log.info("Hold Reaper Job started")
        now = utc_now()
        expired_holds = (
            self._db.query(Hold)
            .join(Hold.license_pool)
            .filter(LicensePool.collection_id == self.api.collection_id)
            .filter(or_(Hold.end < now, Hold.end == None))
            .filter(Hold.position == 0)
        )
        changed_pools = set()
        total_deleted_holds = 0
        for hold in expired_holds:
            changed_pools.add(hold.license_pool)
            self._db.delete(hold)
            # log circulation event:  hold expired
            total_deleted_holds += 1

        for pool in changed_pools:
            self.api.update_licensepool_and_hold_queue(pool)

        message = "Holds deleted: %d. License pools updated: %d" % (
            total_deleted_holds,
            len(changed_pools),
        )
        progress = TimestampData(achievements=message)
        return progress


class ODL2HoldQueueReaper(CollectionMonitor):
    """Delete hold queues in expired license pools."""

    SERVICE_NAME = "Hold Queue Reaper"
    PROTOCOL = ODL2API.label()

    def __init__(
        self,
        _db: Session,
        collection: Collection,
        api: ODL2API | None = None,
        **kwargs: Any,
    ):
        super().__init__(_db, collection, **kwargs)
        self.api = api or ODL2API(_db, collection)

    def run_once(self, progress: TimestampData) -> TimestampData:
        """Delete holds in expired license pools."""
        self.log.info("Hold Queue Reaper Job started")

        # Find license pools where all licenses are unavailable
        expired_pools = (
            select(LicensePool.id)
            .outerjoin(License, License.license_pool_id == LicensePool.id)
            .filter(LicensePool.collection_id == self.api.collection_id)
            .group_by(LicensePool.id)
            # Checks if the total amount of licenses matches the amount of 'unavailable' licenses
            .having(
                func.count(License.id)
                == func.count(
                    case(
                        whens=[(License.status == LicenseStatus.unavailable, 1)],
                        else_=None,
                    )
                )
            )
        ).subquery()
        # Find all the holds in those license pools
        holds = (
            self._db.query(Hold)
            .join(Hold.license_pool)
            .filter(Hold.license_pool_id.in_(select(expired_pools)))
        ).all()

        holds_count = len(holds)
        message = ["Hold queue reaping is done!"]
        if holds:
            cleaned_pools = set()
            # Execute the deletions
            for hold in holds:
                cleaned_pools.add(hold.license_pool)
                self._db.delete(hold)
            message.append(
                f"Removed {holds_count} holds from {len(cleaned_pools)} license pools:"
            )
            for pool in cleaned_pools:
                edition = pool.presentation_edition
                identifier = pool.identifier
                message.append(
                    f"   {identifier.identifier}/{edition.title}: {len(pool.holds)} holds"
                )
        else:
            message.append("No expired license pools to reap.")

        progress = TimestampData(achievements="\n".join(message))
        return progress
