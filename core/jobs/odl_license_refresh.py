from __future__ import annotations

from api.integration.license_providers.odl.v1.api import ODLAPI
from api.integration.license_providers.odl.v2.api import ODL2API
from core.model import Collection, LicensePool
from core.model.integration import IntegrationConfiguration
from core.model.licensing import LicenseStatus
from core.scripts import Script


class ODLLicenseRefreshScript(Script):
    """Refresh stored ODL license data for all ODL collections."""

    name = "Refresh ODL license availability from stored license info URLs."

    API_BY_PROTOCOL = {
        ODLAPI.label(): ODLAPI,
        ODL2API.label(): ODL2API,
    }

    def do_run(self) -> None:
        collections: list[Collection] = (
            self._db.query(Collection)
            .join(Collection.integration_configuration)
            .filter(IntegrationConfiguration.protocol.in_(self.API_BY_PROTOCOL))
            .order_by(Collection.id)
            .all()
        )
        unsupported = [
            collection.name
            for collection in collections
            if collection.protocol not in self.API_BY_PROTOCOL
        ]
        if unsupported:
            raise ValueError(
                "License refresh only supports ODL and ODL2 collections: "
                + ", ".join(unsupported)
            )

        for collection in collections:
            api_class = self.API_BY_PROTOCOL[collection.protocol]
            api = api_class(self._db, collection)
            pools = (
                self._db.query(LicensePool)
                .join(LicensePool.licenses)
                .filter(LicensePool.collection_id == collection.id)
                .distinct()
                .order_by(LicensePool.id)
            )

            refreshed = skipped = failed = updated_pools = 0
            for pool in pools:
                (
                    pool_refreshed,
                    pool_skipped,
                    pool_failed,
                    pool_updated,
                ) = self._refresh_pool(api, pool)
                refreshed += pool_refreshed
                skipped += pool_skipped
                failed += pool_failed
                updated_pools += int(pool_updated)

            self._db.commit()
            self.log.info(
                "License refresh for collection %s complete: %s refreshed, "
                "%s non-available skipped, %s failed, %s pools updated",
                collection.name,
                refreshed,
                skipped,
                failed,
                updated_pools,
            )

    def _refresh_pool(
        self, api: ODLAPI | ODL2API, pool: LicensePool
    ) -> tuple[int, int, int, bool]:
        """Refresh licenses, treating failed source checks as zero availability."""
        skipped = sum(
            license.status == LicenseStatus.unavailable for license in pool.licenses
        )
        result = api.refresh_license_data(pool)
        api.apply_license_refresh_result(pool, result)
        pool.update_status_from_licenses()
        return len(result.fetched), skipped, len(result.failed), True
