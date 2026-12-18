from __future__ import annotations

from typing import TYPE_CHECKING

from api.integration.license_providers.opds.v1.importer import OPDSImporter
from core.coverage import CoverageFailure
from core.metadata_layer import FormatData, Metadata
from core.model import DeliveryMechanism, Hyperlink, LicensePool, RightsStatus
from core.model.constants import EditionConstants

if TYPE_CHECKING:
    from core.metadata_layer import CirculationData
    from core.model import Edition, Work

from api.integration.license_providers.opds.distributors.api import (
    OPDSForDistributorsAPI,
)
from api.integration.license_providers.opds.distributors.settings import (
    OPDSForDistributorsSettings,
)


class OPDSForDistributorsImporter(OPDSImporter):
    NAME = OPDSForDistributorsAPI.label()

    @classmethod
    def settings_class(cls) -> type[OPDSForDistributorsSettings]:
        return OPDSForDistributorsSettings

    def update_work_for_edition(
        self,
        edition: Edition,
        is_open_access: bool = False,
    ) -> tuple[LicensePool | None, Work | None]:
        """After importing a LicensePool, set its availability appropriately.

        Books imported through OPDS For Distributors can be designated as
        either Open Access (handled elsewhere) or licensed (handled here). For
        licensed content, a library that can perform this import is deemed to
        have a license for the title and can distribute unlimited copies.
        """
        pool, work = super().update_work_for_edition(edition, is_open_access=False)
        if pool:
            pool.unlimited_access = True

        return pool, work

    @classmethod
    def _add_format_data(cls, circulation: CirculationData) -> None:
        for link in circulation.links:
            if (
                link.rel == Hyperlink.GENERIC_OPDS_ACQUISITION
                and link.media_type in OPDSForDistributorsAPI.SUPPORTED_MEDIA_TYPES
            ):
                circulation.formats.append(
                    FormatData(
                        content_type=link.media_type,
                        drm_scheme=DeliveryMechanism.BEARER_TOKEN,
                        link=link,
                        rights_uri=RightsStatus.IN_COPYRIGHT,
                    )
                )

    def extract_feed_data(
        self, feed: str | bytes, feed_url: str | None = None
    ) -> tuple[dict[str, Metadata], dict[str, list[CoverageFailure]]]:
        metadatas, failures = super().extract_feed_data(feed, feed_url)

        # Force all audiobook licensepools to track playtime
        for _, metadata in metadatas.items():
            if (
                metadata.medium == EditionConstants.AUDIO_MEDIUM
                and metadata.circulation is not None
            ):
                metadata.circulation.should_track_playtime = True

        return metadatas, failures
