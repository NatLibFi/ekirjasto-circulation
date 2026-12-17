from __future__ import annotations

import urllib
from abc import ABC

from sqlalchemy.orm.session import Session

from api.circulation import (
    BaseCirculationAPI,
    Fulfillment,
    FulfillmentInfo,
    HoldInfo,
    LoanInfo,
)
from api.circulation_exceptions import (
    CurrentlyAvailable,
    FormatNotAvailable,
    NotOnHold,
)
from api.integration.license_providers.opds.v1.settings import (
    OPDSImporterLibrarySettings,
    OPDSImporterSettings,
)
from api.saml.credential import SAMLCredentialManager
from core.model import Collection, LicensePool, LicensePoolDeliveryMechanism, Patron
from core.saml.wayfless import SAMLWAYFlessConstants, SAMLWAYFlessFulfillmentError


class BaseOPDSAPI(
    BaseCirculationAPI[OPDSImporterSettings, OPDSImporterLibrarySettings], ABC
):
    def __init__(self, _db: Session, collection: Collection):
        super().__init__(_db, collection)
        self.saml_wayfless_url_template = self.settings.saml_wayfless_url_template
        self.saml_credential_manager = SAMLCredentialManager()

    def checkin(self, patron: Patron, pin: str, licensepool: LicensePool) -> None:
        # All the CM side accounting for this loan is handled by CirculationAPI
        # since we don't have any remote API we need to call this method is
        # just a no-op.
        pass

    def release_hold(self, patron: Patron, pin: str, licensepool: LicensePool) -> None:
        # Since there is no such thing as a hold, there is no such
        # thing as releasing a hold.
        raise NotOnHold()

    def place_hold(
        self,
        patron: Patron,
        pin: str,
        licensepool: LicensePool,
        notification_email_address: str | None,
    ) -> HoldInfo:
        # Because all OPDS content is assumed to be simultaneously
        # available to all patrons, there is no such thing as a hold.
        raise CurrentlyAvailable()

    def update_availability(self, licensepool: LicensePool) -> None:
        # We already know all the availability information we're going
        # to know, so we don't need to do anything.
        pass

    def fulfill_saml_wayfless(
        self, template: str, patron: Patron, fulfillment: FulfillmentInfo
    ) -> FulfillmentInfo:
        self.log.debug(f"WAYFless acquisition link template: {template}")

        db = Session.object_session(patron)
        saml_credential = self.saml_credential_manager.lookup_saml_token_by_patron(
            db, patron
        )

        self.log.debug(f"SAML credentials: {saml_credential}")

        if not saml_credential:
            raise SAMLWAYFlessFulfillmentError(
                f"There are no existing SAML credentials for patron {patron}"
            )

        saml_subject = self.saml_credential_manager.extract_saml_token(saml_credential)

        self.log.debug(f"SAML subject: {saml_subject}")

        if not saml_subject.idp:
            raise SAMLWAYFlessFulfillmentError(
                f"SAML subject {saml_subject} does not contain an IdP's entityID"
            )

        acquisition_link = template.replace(
            SAMLWAYFlessConstants.IDP_PLACEHOLDER,
            urllib.parse.quote(saml_subject.idp, safe=""),
        )
        if fulfillment.content_link is None:
            self.log.warning(
                f"Fulfillment {fulfillment} has no content link, unable to transform it"
            )
            content_link = ""
        else:
            content_link = fulfillment.content_link

        acquisition_link = acquisition_link.replace(
            SAMLWAYFlessConstants.ACQUISITION_LINK_PLACEHOLDER,
            urllib.parse.quote(content_link, safe=""),
        )

        self.log.debug(
            f"Old acquisition link {fulfillment.content_link} has been transformed to {acquisition_link}"
        )

        fulfillment.content_link = acquisition_link
        return fulfillment

    def fulfill(
        self,
        patron: Patron,
        pin: str,
        licensepool: LicensePool,
        delivery_mechanism: LicensePoolDeliveryMechanism,
    ) -> FulfillmentInfo | Fulfillment:
        requested_mechanism = delivery_mechanism.delivery_mechanism
        fulfillment = None
        for lpdm in licensepool.delivery_mechanisms:
            if (
                lpdm.resource is None
                or lpdm.resource.representation is None
                or lpdm.resource.representation.public_url is None
            ):
                # This LicensePoolDeliveryMechanism can't actually
                # be used for fulfillment.
                continue
            if lpdm.delivery_mechanism == requested_mechanism:
                # We found it! This is how the patron wants
                # the book to be delivered.
                fulfillment = lpdm
                break

        if not fulfillment:
            # There is just no way to fulfill this loan the way the
            # patron wants.
            raise FormatNotAvailable()

        rep = fulfillment.resource.representation
        content_link = rep.public_url
        media_type = rep.media_type

        fulfillment_info = FulfillmentInfo(
            licensepool.collection,
            licensepool.data_source.name,
            identifier_type=licensepool.identifier.type,
            identifier=licensepool.identifier.identifier,
            content_link=content_link,
            content_type=media_type,
            content=None,
            content_expires=None,
        )

        if self.saml_wayfless_url_template:
            fulfillment_info = self.fulfill_saml_wayfless(
                self.saml_wayfless_url_template, patron, fulfillment_info
            )

        return fulfillment_info

    def checkout(
        self,
        patron: Patron,
        pin: str | None,
        licensepool: LicensePool,
        delivery_mechanism: LicensePoolDeliveryMechanism | None,
    ) -> LoanInfo:
        return LoanInfo.from_license_pool(licensepool, end_date=None)

    def can_fulfill_without_loan(
        self,
        patron: Patron | None,
        pool: LicensePool,
        lpdm: LicensePoolDeliveryMechanism,
    ) -> bool:
        return True


class OPDSAPI(BaseOPDSAPI):
    @classmethod
    def settings_class(cls) -> type[OPDSImporterSettings]:
        return OPDSImporterSettings

    @classmethod
    def library_settings_class(cls) -> type[OPDSImporterLibrarySettings]:
        return OPDSImporterLibrarySettings

    @classmethod
    def description(cls) -> str:
        return "Import books from a publicly-accessible OPDS feed."

    @classmethod
    def label(cls) -> str:
        return "OPDS Import"
