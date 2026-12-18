from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from requests import Response
from sqlalchemy.orm import Session

from api.integration.license_providers.odl.v1.importer import BaseODLImporter
from api.integration.license_providers.odl.v2.api import ODL2API
from api.integration.license_providers.odl.v2.settings import ODL2Settings
from api.integration.license_providers.opds.v2.importer import OPDS2Importer
from api.integration.lcp.status import LoanStatus
from api.integration.license_providers.schemas.opds import opds2, rwpm
from api.integration.license_providers.schemas.opds.odl import odl
from api.integration.license_providers.schemas.opds.odl.license_info import LicenseInfo
from core.metadata_layer import FormatData, LicenseData, Metadata
from core.model import Collection, Edition, RightsStatus
from core.model.constants import MediaTypes
from core.model.licensing import DeliveryMechanism, LicenseStatus
from core.util.http import HTTP


class ODL2Importer(BaseODLImporter[ODL2Settings], OPDS2Importer):
    """Import information and formats from an ODL feed.

    The only change from OPDS2Importer is that this importer extracts
    FormatData and LicenseData from ODL 2.x's "licenses" arrays.
    """

    NAME = ODL2API.label()

    @classmethod
    def settings_class(cls) -> type[ODL2Settings]:
        return ODL2Settings

    def __init__(
        self,
        db: Session,
        collection: Collection,
        data_source_name: str | None = None,
        http_get: Callable[..., Response] | None = None,
    ):
        """Initialize a new instance of ODL2Importer class.

        :param db: Database session
        :type db: sqlalchemy.orm.session.Session

        :param collection: Circulation Manager's collection.
            LicensePools created by this OPDS2Import class will be associated with the given Collection.
            If this is None, no LicensePools will be created -- only Editions.
        :type collection: Collection

        :param data_source_name: Name of the source of this OPDS feed.
            All Editions created by this import will be associated with this DataSource.
            If there is no DataSource with this name, one will be created.
            NOTE: If `collection` is provided, its .data_source will take precedence over any value provided here.
            This is only for use when you are importing OPDS metadata without any particular Collection in mind.
        :type data_source_name: str
        """
        super().__init__(
            db,
            collection,
            data_source_name,
            http_get,
        )
        self._logger = logging.getLogger(__name__)
        self.http_get = http_get or HTTP.get_with_timeout

    def _extract_medium_from_license_formats(
        self,
        publication: opds2.BasePublication,
        default_medium: str | None = Edition.BOOK_MEDIUM,
    ) -> str | None:
        """Extract the publication's medium from its metadata.

        :param publication: Publication object
        :return: Publication's medium
        """
        media_types: list[str] = []

        # Extract content types from license formats
        if isinstance(publication, odl.Publication) and publication.licenses:
            for license_info in publication.licenses:
                media_types.extend(license_info.metadata.formats)

        # Extract content types from links
        for link in publication.links:
            if not link.rels or not link.type or not self._is_acquisition_link(link):
                continue
            for (
                media_type,
                drm_scheme,
            ) in self._extract_media_types_and_drm_scheme_from_link(link):
                media_types.append(media_type)

        for media_type in media_types:
            medium: str | None = Edition.medium_from_media_type(media_type)
            if medium:
                return medium

        # Our fallback is to use the medium based on the type of the document, this seems like
        # it should be the way we determine the medium generally, but in practice we get all
        # sorts of types supplied, and they don't always correlate to the medium of the
        # files contained in the publication.
        return default_medium

    def _extract_publication_metadata(
        self,
        publication: opds2.BasePublication,
        data_source_name: str | None,
        feed_self_url: str,
    ) -> Metadata:
        """Extract a Metadata object from opds2.BasePublication.

        :param publication: Feed object
        :param publication: Publication object
        :param data_source_name: Data source's name

        :return: Publication's metadata
        """
        metadata = super()._extract_publication_metadata(
            publication, data_source_name, feed_self_url
        )

        formats = []
        licenses = []
        # Most likely the OPDS2 importer did not extract a reliable medium.
        medium = self._extract_medium_from_license_formats(publication)

        # E-Kirjasto: If this is a generic OPDS2 publication, it is an open-access title.
        if isinstance(publication, odl.Publication):
            skipped_license_formats = set(self.settings.skipped_license_formats)
            skipped_drm_schemes = set(self.settings.skipped_drm_schemes)
            publication_availability = publication.metadata.availability.available

            for odl_license in publication.licenses:
                license_identifier = odl_license.metadata.identifier

                checkout_link = odl_license.links.get(
                    rel=opds2.AcquisitionLinkRelations.borrow,
                    type=LoanStatus.content_type(),
                    raising=True,
                ).href

                license_info_document_link = odl_license.links.get(
                    rel=rwpm.LinkRelations.self,
                    type=LicenseInfo.content_type(),
                    raising=True,
                ).href

                expires = odl_license.metadata.terms.expires_datetime
                concurrency = odl_license.metadata.terms.concurrency
                total_checkouts = odl_license.metadata.terms.checkouts
                created = odl_license.metadata.created
                price = odl_license.metadata.price
                order = odl_license.metadata.order
                availability = odl_license.metadata.availability

                license_metadata = dict(
                    total_checkouts=total_checkouts,
                    created=created,
                    price_currency=(str(price.currency) if price else None),
                    price_value=(price.value if price else None),
                    order_name=(order.name if order else None),
                    order_identifier=(order.identifier if order else None),
                    order_href=(order.href if order else None),
                    availability_state=availability.state if availability else None,
                    availability_status=availability.status if availability else None,
                    availability_since=availability.since
                    if availability and availability.since
                    else None,
                    availability_reason=availability.reason
                    if availability and availability.reason
                    else None,
                )

                parsed_license = (
                    LicenseData(
                        identifier=license_identifier,
                        checkout_url=checkout_link,
                        status_url=license_info_document_link,
                        status=LicenseStatus.unavailable,
                        checkouts_available=0,
                        checkouts_left=0,
                        source_loans=0,
                        expires=expires,
                        terms_concurrency=concurrency,
                        total_checkouts=total_checkouts,
                        created=created,
                        price_currency=(str(price.currency) if price else None),
                        price_value=(price.value if price else None),
                        order_name=(order.name if order else None),
                        order_identifier=(order.identifier if order else None),
                        order_href=(order.href if order else None),
                        availability_state=(
                            availability.state if availability else None
                        ),
                        availability_status=(
                            availability.status if availability else None
                        ),
                        availability_since=(
                            availability.since
                            if availability and availability.since
                            else None
                        ),
                        availability_reason=(
                            availability.reason if availability else None
                        ),
                    )
                    if (
                        not odl_license.metadata.availability.available
                        or not publication_availability
                    )
                    else self.fetch_and_parse_license_data(
                        license_info_document_link,
                        checkout_link,
                        license_identifier,
                        expires,
                        concurrency,
                        self.http_get,
                        metadata=license_metadata,
                    )
                )

                if parsed_license is not None:
                    licenses.append(parsed_license)

                license_formats = set(odl_license.metadata.formats)
                for license_format in license_formats:
                    if (
                        skipped_license_formats
                        and license_format in skipped_license_formats
                    ):
                        continue

                    if license_format == BaseODLImporter.FEEDBOOKS_AUDIO:
                        # Handle DeMarque audiobooks which include the protection
                        # in the content type. When we see a license format of
                        # application/audiobook+json; protection=http://www.feedbooks.com/audiobooks/access-restriction
                        # it means that this audiobook title is available through the DeMarque streaming manifest
                        # endpoint.
                        if (
                            DeliveryMechanism.FEEDBOOKS_AUDIOBOOK_DRM
                            in skipped_drm_schemes
                        ):
                            continue
                        formats.append(
                            FormatData(
                                content_type=MediaTypes.AUDIOBOOK_MANIFEST_MEDIA_TYPE,
                                drm_scheme=DeliveryMechanism.FEEDBOOKS_AUDIOBOOK_DRM,
                                rights_uri=RightsStatus.IN_COPYRIGHT,
                            )
                        )
                    elif license_format == MediaTypes.TEXT_HTML_MEDIA_TYPE:
                        # Handle web reader content. When the license format is text/html, we ignore any
                        # protection.formats and instead use the streaming delivery mechanism, which has
                        # its own access control (STREAMING_DRM). The content type is determined by the
                        # publication medium (audio vs. text).
                        streaming_content_type = (
                            DeliveryMechanism.STREAMING_AUDIO_CONTENT_TYPE
                            if medium == Edition.AUDIO_MEDIUM
                            else DeliveryMechanism.STREAMING_TEXT_CONTENT_TYPE
                        )

                        # Handle the case where we want to skip the derived license format
                        if streaming_content_type in skipped_license_formats:
                            continue
                        # or the case where we want to skip the derived DRM
                        if DeliveryMechanism.STREAMING_DRM in skipped_drm_schemes:
                            continue

                        formats.append(
                            FormatData(
                                content_type=streaming_content_type,
                                drm_scheme=DeliveryMechanism.STREAMING_DRM,
                                rights_uri=RightsStatus.IN_COPYRIGHT,
                            )
                        )
                    else:
                        # Standard format handling: create a format entry for each DRM scheme
                        # in protection.formats, using the license format as the content type.
                        # If no DRM schemes are specified, create one entry with no DRM.
                        no_drm: list[str | None] = [None]
                        drm_schemes: Sequence[str | None] = (
                            odl_license.metadata.protection.formats or no_drm
                        )
                        for drm_scheme in drm_schemes:
                            if drm_scheme in skipped_drm_schemes:
                                continue
                            formats.append(
                                FormatData(
                                    content_type=license_format,
                                    drm_scheme=drm_scheme,
                                    rights_uri=RightsStatus.IN_COPYRIGHT,
                                )
                            )

            metadata.circulation.licenses = licenses
            metadata.circulation.licenses_owned = None
            metadata.circulation.licenses_available = None
            metadata.circulation.licenses_reserved = None
            metadata.circulation.patrons_in_hold_queue = None
            metadata.circulation.formats.extend(formats)
            metadata.medium = medium

        # Filter out any FormatData (including those produced by the base
        # OPDS2 importer from acquisition links) whose DRM scheme has been
        # configured to be skipped.
        skipped_drm_schemes = set(self.settings.skipped_drm_schemes)
        if skipped_drm_schemes and metadata.circulation:
            metadata.circulation.formats = [
                format_data
                for format_data in metadata.circulation.formats
                if format_data.drm_scheme not in skipped_drm_schemes
            ]

        self.recover_missing_licenses(metadata)
        return metadata
