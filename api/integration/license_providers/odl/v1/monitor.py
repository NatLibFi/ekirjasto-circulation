from __future__ import annotations

from typing import Any

from api.integration.license_providers.odl.v1.importer import ODLImporter
from api.integration.license_providers.opds.v1.importer import OPDSImporter
from api.integration.license_providers.opds.v1.monitor import OPDSImportMonitor
from core.model import Collection, Session


class ODLImportMonitor(OPDSImportMonitor):
    """Import information from an ODL feed."""

    PROTOCOL = ODLImporter.NAME
    SERVICE_NAME = "ODL Import Monitor"

    def __init__(
        self,
        _db: Session,
        collection: Collection,
        import_class: type[OPDSImporter],
        **import_class_kwargs: Any,
    ):
        # Always force reimport ODL collections to get up to date license information
        super().__init__(
            _db, collection, import_class, force_reimport=True, **import_class_kwargs
        )
