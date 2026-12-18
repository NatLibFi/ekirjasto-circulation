from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from requests import Response

from api.integration.license_providers.schemas.opds.odl.license_info import LicenseInfo
from core.metadata_layer import LicenseData
from core.model import DeliveryMechanism, MediaTypes
from core.model.licensing import LicenseStatus
from core.util.log import LoggerMixin


class ODLLicenseInfoMixin(LoggerMixin):
    FEEDBOOKS_AUDIO = "{}; protection={}".format(
        MediaTypes.AUDIOBOOK_MANIFEST_MEDIA_TYPE,
        DeliveryMechanism.FEEDBOOKS_AUDIOBOOK_DRM,
    )

    CONTENT_TYPE = "content-type"

    DRM_SCHEME = "drm-scheme"

    LICENSE_FORMATS = {
        FEEDBOOKS_AUDIO: {
            CONTENT_TYPE: MediaTypes.AUDIOBOOK_MANIFEST_MEDIA_TYPE,
            DRM_SCHEME: DeliveryMechanism.FEEDBOOKS_AUDIOBOOK_DRM,
        }
    }

    @classmethod
    def fetch_license_info(
        cls, document_link: str, do_get: Callable[..., Response]
    ) -> bytes | None:
        try:
            resp = do_get(document_link, headers={})
            if resp.status_code in (200, 201):
                return resp.content
            else:
                cls.logger().warning(
                    f"License Info Document is not available. "
                    f"Status link {document_link} failed with {resp.status_code} code."
                )
                return None
        except Exception as e:
            cls.logger().error(
                "An error occurred while fetching the License Info Document "
                f"from {document_link}: {e}"
            )
            return None

    @classmethod
    def parse_license_info(
        cls,
        license_info_document: bytes | str | None,
        license_info_link: str,
        checkout_link: str | None,
        metadata: dict[str, Any] | None = None,
    ) -> LicenseData | None:
        """Check the license's attributes passed as parameters:
        - if they're correct, turn them into a LicenseData object
        - otherwise, return a None

        :param license_info_document: License Info Document
        :param license_info_link: Link to fetch License Info Document
        :param checkout_link: License's checkout link

        :return: LicenseData if all the license's attributes are correct, None, otherwise
        """

        if license_info_document is None:
            return None

        try:
            document = LicenseInfo.model_validate_json(license_info_document)
        except ValidationError as e:
            cls.logger().error(
                f"License Info Document at {license_info_link} is not valid. {e}"
            )
            return None

            cls.logger().info(
                f"License {document.identifier}: Status: {document.status}, "
                f"Concurrency {document.terms.concurrency}, "
                f"Checkouts left: {document.checkouts.left}, "
                f"Checkouts available: {document.checkouts.available}, "
                f"Expires: {document.terms.expires_datetime}"
            )
        return LicenseData(
            identifier=document.identifier,
            checkout_url=checkout_link,
            status_url=license_info_link,
            expires=document.terms.expires_datetime,
            checkouts_left=document.checkouts.left,
            checkouts_available=document.checkouts.available,
            status=document.status,
            terms_concurrency=document.terms.concurrency,
            source_loans=len(document.checkouts.active),
            **(metadata or {}),
            content_types=list(document.formats),
        )

    @classmethod
    def fetch_and_parse_license_data(
        cls,
        license_info_link: str,
        checkout_link: str | None,
        feed_license_identifier: str | None,
        feed_license_expires: datetime.datetime | None,
        feed_concurrency: int | None,
        do_get: Callable[..., Response],
        metadata: dict[str, Any] | None = None,
    ) -> LicenseData | None:
        license_info_document = cls.fetch_license_info(license_info_link, do_get)

        if not license_info_document:
            return None

        cls.logger().info(f"Parsing License Info Document {license_info_link}")

        parsed_license = cls.parse_license_info(
            license_info_document, license_info_link, checkout_link, metadata=metadata
        )

        if not parsed_license:
            return None

        if parsed_license.identifier != feed_license_identifier:
            # There is a mismatch between the license info document and
            # the feed we are importing. Since we don't know which to believe
            # we log an error and continue.
            cls.logger().error(
                f"Mismatch between license identifier in the feed ({feed_license_identifier}) "
                f"and the identifier in the license info document "
                f"({parsed_license.identifier}) ignoring license completely."
            )
            return None

        if parsed_license.expires != feed_license_expires:
            cls.logger().error(
                f"License identifier {feed_license_identifier}. Mismatch between license "
                f"expiry in the feed ({feed_license_expires}) and the expiry in the license "
                f"info document ({parsed_license.expires}) setting license status "
                f"to unavailable."
            )
            parsed_license.status = LicenseStatus.unavailable

        if parsed_license.terms_concurrency != feed_concurrency:
            cls.logger().error(
                f"License identifier {feed_license_identifier}. Mismatch between license "
                f"concurrency in the feed ({feed_concurrency}) and the "
                f"concurrency in the license info document ("
                f"{parsed_license.terms_concurrency}) setting license status "
                f"to unavailable."
            )
            parsed_license.status = LicenseStatus.unavailable

        return parsed_license
