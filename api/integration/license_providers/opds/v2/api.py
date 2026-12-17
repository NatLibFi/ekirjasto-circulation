from __future__ import annotations

from sqlalchemy.orm import Session
from uritemplate import URITemplate

from api.circulation import Fulfillment, FulfillmentInfo
from api.circulation_exceptions import CannotFulfill
from api.integration.license_providers.opds.v1.api import BaseOPDSAPI
from api.integration.license_providers.opds.v2.settings import (
    OPDS2ImporterLibrarySettings,
    OPDS2ImporterSettings,
)
from core.model import (
    Collection,
    DataSource,
    ExternalIntegration,
    LicensePool,
    LicensePoolDeliveryMechanism,
    Patron,
)
from core.util.http import HTTP


class OPDS2API(BaseOPDSAPI):
    @classmethod
    def settings_class(cls) -> type[OPDS2ImporterSettings]:
        return OPDS2ImporterSettings

    @classmethod
    def library_settings_class(cls) -> type[OPDS2ImporterLibrarySettings]:
        return OPDS2ImporterLibrarySettings

    @classmethod
    def label(cls) -> str:
        return "OPDS 2.0 Import"

    @classmethod
    def description(cls) -> str:
        return "Import books from a publicly-accessible OPDS 2.0 feed."

    def __init__(self, _db: Session, collection: Collection):
        super().__init__(_db, collection)
        self.token_auth_configuration: str | None = (
            collection.integration_configuration.context.get(
                ExternalIntegration.TOKEN_AUTH
            )
        )

    @classmethod
    def get_authentication_token(
        cls, patron: Patron, datasource: DataSource, token_auth_url: str
    ) -> str:
        """Get the authentication token for a patron"""
        log = cls.logger()

        patron_id = patron.identifier_to_remote_service(datasource)
        url = URITemplate(token_auth_url).expand(patron_id=patron_id)
        response = HTTP.get_with_timeout(url)
        if response.status_code != 200:
            log.error(
                f"Could not authenticate the patron (authorization identifier: '{patron.authorization_identifier}' "
                f"external identifier: '{patron_id}'): {str(response.content)}"
            )
            raise CannotFulfill()

        # The response should be the JWT token, not wrapped in any format like JSON
        token = response.text
        if not token:
            log.error(
                f"Could not authenticate the patron({patron_id}): {str(response.content)}"
            )
            raise CannotFulfill()

        return token

    def fulfill_token_auth(
        self, patron: Patron, licensepool: LicensePool, fulfillment: FulfillmentInfo
    ) -> FulfillmentInfo:
        if not fulfillment.content_link:
            self.log.warning(
                "No content link found in fulfillment, unable to fulfill via OPDS2 token auth."
            )
            return fulfillment

        templated = URITemplate(fulfillment.content_link)
        if "authentication_token" not in templated.variable_names:
            self.log.warning(
                "No authentication_token variable found in content_link, unable to fulfill via OPDS2 token auth."
            )
            return fulfillment

        if not self.token_auth_configuration:
            self.log.warning(
                "No token auth configuration found, unable to fulfill via OPDS2 token auth."
            )
            return fulfillment

        token = self.get_authentication_token(
            patron, licensepool.data_source, self.token_auth_configuration
        )
        fulfillment.content_link = templated.expand(authentication_token=token)
        fulfillment.content_link_redirect = True
        return fulfillment

    def fulfill(
        self,
        patron: Patron,
        pin: str,
        licensepool: LicensePool,
        delivery_mechanism: LicensePoolDeliveryMechanism,
    ) -> Fulfillment | FulfillmentInfo:
        fufillment_info = super().fulfill(patron, pin, licensepool, delivery_mechanism)
        if self.token_auth_configuration:
            fufillment_info = self.fulfill_token_auth(
                patron, licensepool, fufillment_info  # type: ignore
            )
        return fufillment_info
