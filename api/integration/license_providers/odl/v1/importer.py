from __future__ import annotations

from abc import ABC
from collections.abc import Callable
from functools import cached_property
from typing import Any

import dateutil
from lxml.etree import Element
from pydantic import TypeAdapter
from requests import Response

from api.integration.license_providers.opds.v1.importer import (
    BaseOPDSImporter,
    OPDSImporter,
    OPDSXMLParser,
)
from api.integration.license_providers.odl.v1.api import ODLAPI
from api.integration.license_providers.odl.license_info import ODLLicenseInfoMixin
from api.integration.license_providers.odl.v1.settings import (
    ODLSettings,
    SettingsType,
)
from api.integration.license_providers.schemas.opds import opds2
from api.integration.license_providers.schemas.opds.odl import odl
from api.integration.license_providers.schemas.opds.odl.odl import Opds2OrOpds2WithOdlPublication
from core.coverage import CoverageFailure
from core.metadata_layer import CirculationData, FormatData, LicenseData, Metadata
from core.model import (
    DeliveryMechanism,
    Edition,
    Hyperlink,
    License,
    LicensePool,
    MediaTypes,
    RightsStatus,
    get_one,
)
from core.model.licensing import LicenseStatus
from core.util.datetime_helpers import to_utc, utc_now
from core.util.http import HTTP

class ODLXMLParser(OPDSXMLParser):
    NAMESPACES = dict(OPDSXMLParser.NAMESPACES, odl="http://opds-spec.org/odl")


class BaseODLImporter(ODLLicenseInfoMixin, BaseOPDSImporter[SettingsType], ABC):
    def recover_missing_licenses(self, metadata: Metadata) -> None:
        """Refresh omitted licenses through their stored ODL status URLs."""
        primary_identifier = metadata.primary_identifier
        if not primary_identifier or not self.collection:
            return

        identifier, _ = primary_identifier.load(self._db)
        if identifier is None:
            return

        pool = get_one(
            self._db,
            LicensePool,
            identifier=identifier,
            collection=self.collection,
            on_multiple="interchangeable",
        )
        if pool is None:
            return

        circulation = metadata.circulation
        if circulation is None:
            circulation = CirculationData(
                data_source=self.data_source_name,
                primary_identifier=primary_identifier,
                licenses=[],
                formats=[],
                import_started_at=self.import_started_at,
            )
            metadata.circulation = circulation

        known_identifiers = {
            license_data.identifier for license_data in circulation.licenses or []
        }
        recovered: list[LicenseData] = []
        import_started_at = self.import_started_at or utc_now()
        for license_ in pool.licenses:
            if license_.identifier in known_identifiers:
                continue
            if (
                license_.is_missing is False
                and license_.last_checked is not None
                and license_.last_checked >= import_started_at
            ):
                # Another occurrence of this work may have included the
                # license elsewhere in the feed.
                continue

            if not license_.status_url:
                self._mark_missing_license_unavailable(license_)
                continue

            license_data = self.fetch_and_parse_license_data(
                license_.status_url,
                license_.checkout_url,
                license_.identifier,
                license_.expires,
                license_.terms_concurrency,
                self.http_get,
            )
            if license_data is None:
                self._mark_missing_license_unavailable(license_)
                continue

            recovered.append(license_data)

        if recovered:
            circulation.licenses = list(circulation.licenses or []) + recovered

    @staticmethod
    def _mark_missing_license_unavailable(license_: License) -> None:
        license_.is_missing = True
        license_.last_checked = utc_now()
        license_.status = LicenseStatus.unavailable

    @cached_property
    def _publication_type_adapter(self) -> TypeAdapter[Opds2OrOpds2WithOdlPublication]:
        return TypeAdapter(Opds2OrOpds2WithOdlPublication)

    def _get_publication(
        self,
        publication: dict[str, Any],
    ) -> opds2.Publication | odl.Publication:
        return self._publication_type_adapter.validate_python(publication)

class ODLImporter(OPDSImporter, BaseODLImporter[ODLSettings]):
    """Import information and formats from an ODL feed.

    The only change from OPDSImporter is that this importer extracts
    format information from 'odl:license' tags.
    """

    NAME = ODLAPI.label()
    PARSER_CLASS = ODLXMLParser

    # The media type for a License Info Document, used to get information
    # about the license.
    LICENSE_INFO_DOCUMENT_MEDIA_TYPE = "application/vnd.odl.info+json"

    @classmethod
    def settings_class(cls) -> type[ODLSettings]:
        return ODLSettings

    def extract_feed_data(
        self, feed: str | bytes, feed_url: str | None = None
    ) -> tuple[dict[str, Metadata], dict[str, list[CoverageFailure]]]:
        metadata, failures = super().extract_feed_data(feed, feed_url)
        for item in metadata.values():
            self.recover_missing_licenses(item)
        return metadata, failures

    @classmethod
    def _detail_for_elementtree_entry(
        cls,
        parser: OPDSXMLParser,
        entry_tag: Element,
        feed_url: str | None = None,
        do_get: Callable[..., Response] | None = None,
    ) -> dict[str, Any]:
        do_get = do_get or HTTP.get_with_timeout
        # TODO: Review for consistency when updated ODL spec is ready.
        subtag = parser.text_of_optional_subtag
        data = OPDSImporter._detail_for_elementtree_entry(parser, entry_tag, feed_url)
        formats = []
        licenses = []

        odl_license_tags = parser._xpath(entry_tag, "odl:license") or []
        medium = None
        for odl_license_tag in odl_license_tags:
            identifier = subtag(odl_license_tag, "dcterms:identifier")
            full_content_type = subtag(odl_license_tag, "dcterms:format")

            if not medium:
                medium = Edition.medium_from_media_type(full_content_type)

            # By default, dcterms:format includes the media type of a
            # DRM-free resource.
            content_type = full_content_type
            drm_schemes: list[str | None] = []

            # But it may instead describe an audiobook protected with
            # the Feedbooks access-control scheme.
            if full_content_type == cls.FEEDBOOKS_AUDIO:
                content_type = MediaTypes.AUDIOBOOK_MANIFEST_MEDIA_TYPE
                drm_schemes.append(DeliveryMechanism.FEEDBOOKS_AUDIOBOOK_DRM)

            # Additional DRM schemes may be described in <odl:protection>
            # tags.
            protection_tags = parser._xpath(odl_license_tag, "odl:protection") or []
            for protection_tag in protection_tags:
                drm_scheme = subtag(protection_tag, "dcterms:format")
                if drm_scheme:
                    drm_schemes.append(drm_scheme)

            for drm_scheme in drm_schemes or [None]:
                formats.append(
                    FormatData(
                        content_type=content_type,
                        drm_scheme=drm_scheme,
                        rights_uri=RightsStatus.IN_COPYRIGHT,
                    )
                )

            data["medium"] = medium

            checkout_link = None
            for link_tag in parser._xpath(odl_license_tag, "odl:tlink") or []:
                rel = link_tag.attrib.get("rel")
                if rel == Hyperlink.BORROW:
                    checkout_link = link_tag.attrib.get("href")
                    break

            # Look for a link to the License Info Document for this license.
            odl_status_link = None
            for link_tag in parser._xpath(odl_license_tag, "atom:link") or []:
                attrib = link_tag.attrib
                rel = attrib.get("rel")
                type = attrib.get("type", "")
                if rel == "self" and type.startswith(
                    cls.LICENSE_INFO_DOCUMENT_MEDIA_TYPE
                ):
                    odl_status_link = attrib.get("href")
                    break

            expires = None
            concurrent_checkouts = None

            terms = parser._xpath(odl_license_tag, "odl:terms")
            if terms:
                concurrent_checkouts = subtag(terms[0], "odl:concurrent_checkouts")
                expires = subtag(terms[0], "odl:expires")

            concurrent_checkouts_int = (
                int(concurrent_checkouts) if concurrent_checkouts is not None else None
            )
            expires_datetime = (
                to_utc(dateutil.parser.parse(expires)) if expires is not None else None
            )

            if not odl_status_link:
                parsed_license = None
            else:
                parsed_license = cls.fetch_and_parse_license_data(
                    odl_status_link,
                    checkout_link,
                    identifier,
                    expires_datetime,
                    concurrent_checkouts_int,
                    do_get,
                )

            if parsed_license is not None:
                licenses.append(parsed_license)

        if not data.get("circulation"):
            data["circulation"] = dict()
        if not data["circulation"].get("formats"):
            data["circulation"]["formats"] = []
        data["circulation"]["formats"].extend(formats)
        if not data["circulation"].get("licenses"):
            data["circulation"]["licenses"] = []
        data["circulation"]["licenses"].extend(licenses)
        data["circulation"]["licenses_owned"] = None
        data["circulation"]["licenses_available"] = None
        data["circulation"]["licenses_reserved"] = None
        data["circulation"]["patrons_in_hold_queue"] = None
        return data
