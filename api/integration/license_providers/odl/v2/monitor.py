from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from api.integration.license_providers.odl.v2.api import ODL2API
from api.integration.license_providers.odl.v2.importer import ODL2Importer
from api.integration.license_providers.opds.v2.monitor import OPDS2ImportMonitor
from core.model import Collection


class ODL2ImportMonitor(OPDS2ImportMonitor):
    """Import information from an ODL feed."""

    PROTOCOL = ODL2API.label()
    SERVICE_NAME = "ODL 2.x Import Monitor"

    def __init__(
        self,
        _db: Session,
        collection: Collection,
        import_class: type[ODL2Importer],
        **import_class_kwargs: Any,
    ) -> None:
        # Always force reimport ODL collections to get up to date license information
        super().__init__(
            _db, collection, import_class, force_reimport=True, **import_class_kwargs
        )
