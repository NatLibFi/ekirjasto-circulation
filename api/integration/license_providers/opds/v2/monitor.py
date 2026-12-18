from __future__ import annotations

from requests import Response

from api.integration.license_providers.opds.v1.monitor import OPDSImportMonitor
from api.integration.license_providers.schemas.opds import opds2
from core.model import ExternalIntegration
from core.util.http import BadResponseException


class OPDS2ImportMonitor(OPDSImportMonitor):
    PROTOCOL = ExternalIntegration.OPDS2_IMPORT
    MEDIA_TYPE = opds2.PublicationFeed.content_type(), "application/json"

    def _verify_media_type(self, url: str, response: Response) -> None:
        # Make sure we got an OPDS feed, and not an error page that was
        # sent with a 200 status code.
        media_type = response.headers.get("Content-Type")
        if not media_type or not any(x in media_type for x in self.MEDIA_TYPE):
            message = "Expected {} OPDS 2.0 feed, got {}".format(
                self.MEDIA_TYPE, media_type
            )

            raise BadResponseException(url, message=message, response=response)

    def _get_accept_header(self) -> str:
        return "{}, {};q=0.9, */*;q=0.1".format(
            opds2.PublicationFeed.content_type(), "application/json"
        )
