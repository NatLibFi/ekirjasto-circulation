from __future__ import annotations

from sqlalchemy.orm import Session

from api.circulation import HoldInfo, LoanInfo
from api.circulation_exceptions import PatronHoldLimitReached, PatronLoanLimitReached
from api.integration.license_providers.odl.v1.api import BaseODLAPI
from api.integration.license_providers.odl.v1.settings import ODLLibrarySettings
from api.integration.license_providers.odl.v2.settings import ODL2Settings
from core.model import Collection, LicensePool
from core.model.configuration import ExternalIntegration
from core.model.patron import Hold, Patron


class ODL2API(BaseODLAPI[ODL2Settings, ODLLibrarySettings]):
    @classmethod
    def settings_class(cls) -> type[ODL2Settings]:
        return ODL2Settings

    @classmethod
    def library_settings_class(cls) -> type[ODLLibrarySettings]:
        return ODLLibrarySettings

    @classmethod
    def label(cls) -> str:
        return ExternalIntegration.ODL2

    @classmethod
    def description(cls) -> str:
        return "Import books from a distributor that uses OPDS2 + ODL (Open Distribution to Libraries)."

    def __init__(self, _db: Session, collection: Collection) -> None:
        super().__init__(_db, collection)
        self.loan_limit = self.settings.loan_limit
        self.hold_limit = self.settings.hold_limit

    def _checkout(
        self, patron: Patron, licensepool: LicensePool, hold: Hold | None = None
    ) -> LoanInfo:
        # If the loan limit is not None or 0
        if self.loan_limit:
            loans = list(
                filter(
                    lambda x: x.license_pool.collection.id == self.collection_id,
                    patron.loans,
                )
            )
            if len(loans) >= self.loan_limit:  # Changed back operator > to >=
                raise PatronLoanLimitReached(limit=self.loan_limit)
        return super()._checkout(patron, licensepool, hold)

    def _place_hold(self, patron: Patron, licensepool: LicensePool) -> HoldInfo:
        # If the hold limit is not None or 0
        if self.hold_limit:
            holds = list(
                filter(
                    lambda x: x.license_pool.collection.id == self.collection_id,
                    patron.holds,
                )
            )
            if len(holds) >= self.hold_limit:  # Changed back operator > to >=
                raise PatronHoldLimitReached(limit=self.hold_limit)
        return super()._place_hold(patron, licensepool)
