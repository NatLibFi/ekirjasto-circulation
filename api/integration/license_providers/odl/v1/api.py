from __future__ import annotations

import binascii
import datetime
import uuid
from abc import ABC
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, cast

from dependency_injector.wiring import Provide, inject
from flask import url_for
from pydantic import ValidationError
from requests import Response
from uritemplate import URITemplate

from api.circulation import (
    BaseCirculationAPI,
    EllibsStreamingFulfillment,
    FetchFulfillment,
    Fulfillment,
    HoldInfo,
    LoanInfo,
    RedirectFulfillment,
    StreamingFulfillment,
    UrlFulfillment,
)
from api.circulation_exceptions import (
    AlreadyCheckedOut,
    AlreadyOnHold,
    CannotFulfill,
    CannotLoan,
    CannotReturn,
    CurrentlyAvailable,
    FormatNotAvailable,
    NoAvailableCopies,
    NoAvailableCopiesWhenReserved,
    NoLicenses,
    NotCheckedOut,
    NotOnHold,
)
from api.integration.demarque_webreader import DEMARQUE_WEBREADER_REL, DeMarqueWebReader
from api.integration.license_providers.odl.errors import OpdsWithOdlException
from api.integration.license_providers.odl.v1.settings import (
    LibrarySettingsType,
    ODLLibrarySettings,
    ODLSettings,
    SettingsType,
)
from api.lcp.hash import Hasher, HasherFactory
from api.lcp.status import LoanStatus
from api.schemas.opds.types.link import BaseLink
from core.lcp.credential import (
    LCPCredentialFactory,
    LCPHashedPassphrase,
    LCPUnhashedPassphrase,
)
from core.metadata_layer import LicenseData
from core.model import (
    Collection,
    DataSource,
    DeliveryMechanism,
    ExternalIntegration,
    Hold,
    License,
    LicensePool,
    LicensePoolDeliveryMechanism,
    Loan,
    Resource,
    Session,
    get_one,
)
from core.model.circulationevent import CirculationEvent
from core.model.licensing import LicenseStatus
from core.model.patron import Patron
from core.service.container import Services
from core.util import base64
from core.util.datetime_helpers import utc_now
from core.util.http import HTTP, BadResponseException, RemoteIntegrationException
from core.util.log import LoggerMixin


@dataclass(frozen=True)
class LicenseRefreshResult:
    fetched: tuple[LicenseData, ...]
    failed: tuple[License, ...]

    @property
    def complete(self) -> bool:
        return not self.failed

    @property
    def verified_capacity(self) -> int:
        return sum(data.currently_available_loans or 0 for data in self.fetched)


class BaseODLAPI(
    BaseCirculationAPI[SettingsType, LibrarySettingsType], LoggerMixin, ABC
):
    """ODL (Open Distribution to Libraries) is a specification that allows
    libraries to manage their own loans and holds. It offers a deeper level
    of control to the library, but it requires the circulation manager to
    keep track of individual copies rather than just license pools, and
    manage its own holds queues.

    In addition to circulating books to patrons of a library on the current circulation
    manager, this API can be used to circulate books to patrons of external libraries.
    """

    SET_DELIVERY_MECHANISM_AT = BaseCirculationAPI.FULFILL_STEP

    @inject
    def __init__(
        self,
        _db: Session,
        collection: Collection,
        analytics: Any = Provide[Services.analytics.analytics],
        demarque_webreader: DeMarqueWebReader | None = None,
    ) -> None:
        super().__init__(_db, collection)
        if collection.protocol != self.label():
            raise ValueError(
                "Collection protocol is %s, but passed into %s!"
                % (collection.protocol, self.__class__.__name__)
            )
        self.collection_id = collection.id
        settings = self.settings
        self.data_source_name = settings.data_source
        # Create the data source if it doesn't exist yet.
        DataSource.lookup(_db, self.data_source_name, autocreate=True)

        self.username = settings.username
        self.password = settings.password
        self.analytics = analytics

        self._hasher_factory = HasherFactory()
        self._credential_factory = LCPCredentialFactory()
        self._hasher_instance: Hasher | None = None
        # Create DeMarque WebReader client (None if not configured)
        self._demarque_webreader = demarque_webreader or DeMarqueWebReader.create()

    def _get_hasher(self) -> Hasher:
        """Returns a Hasher instance

        :return: Hasher instance
        """
        settings = self.settings
        if self._hasher_instance is None:
            self._hasher_instance = self._hasher_factory.create(
                settings.encryption_algorithm
            )

        return self._hasher_instance

    def _get(
        self, url: str, headers: dict[str, str] | None = None, *args: Any, **kwargs: Any
    ) -> Response:
        """Make a normal HTTP request, but include an authentication
        header with the credentials for the collection.
        """

        username = self.username
        password = self.password
        headers = dict(headers or {})
        auth_header = "Basic %s" % base64.b64encode(f"{username}:{password}")
        headers["Authorization"] = auth_header

        try:
            response = HTTP.get_with_timeout(
                url, headers=headers, timeout=30, *args, **kwargs
            )
            return response
        except BadResponseException as e:
            response = e.response
            if opds_exception := OpdsWithOdlException.from_response(response):
                raise opds_exception from e
            raise

    def _url_for(self, *args: Any, **kwargs: Any) -> str:
        """Wrapper around flask's url_for to be overridden for tests."""
        return url_for(*args, **kwargs)

    @staticmethod
    def _notification_url(
        short_name: str | None, patron_id: str, license_id: str
    ) -> str:
        """Get the notification URL that should be passed in the ODL checkout link.

        This is broken out into a separate function to make it easier to override
        in tests.
        """
        return url_for(
            "opds2_with_odl_notification",
            library_short_name=short_name,
            patron_identifier=patron_id,
            license_identifier=license_id,
            _external=True,
        )

    def _request_loan_status(
        self, url: str, ignored_problem_types: list[str] | None = None
    ) -> LoanStatus:
        """Retrieves the Loan Status Document."""
        try:
            response = self._get(url, allowed_response_codes=["2xx"])
            status_doc = LoanStatus.model_validate_json(response.content)
        except ValidationError as e:
            self.log.exception(
                f"Error validating Loan Status Document. '{url}' returned and invalid document. {e}"
            )
            raise RemoteIntegrationException(
                url, "Loan Status Document not valid."
            ) from e
        except BadResponseException as e:
            response = e.response
            error_message = f"Error requesting Loan Status Document. '{url}' returned status code {response.status_code}."
            if isinstance(e, OpdsWithOdlException):
                # It this problem type is explicitly ignored, we just raise the exception instead of proceeding with
                # logging the information about it. The caller will handle the exception.
                if ignored_problem_types and e.type in ignored_problem_types:
                    raise
                error_message += f" Problem Detail: '{e.type}' - {e.title}"
                if e.detail:
                    error_message += f" - {e.detail}"
            else:
                header_string = ", ".join(
                    {f"{k}: {v}" for k, v in response.headers.items()}
                )
                response_string = (
                    response.text
                    if len(response.text) < 100
                    else response.text[:100] + "..."
                )
                error_message += f" Response headers: {header_string}. Response content: {response_string}."
            self.log.exception(error_message)
            raise
        return status_doc

    def checkin(self, patron: Patron, pin: str, licensepool: LicensePool) -> None:
        """Return a loan early."""
        self.log.info(f"Checking in a loan in license pool {licensepool}")
        _db = Session.object_session(patron)

        loan = (
            _db.query(Loan)
            .filter(Loan.patron == patron)
            .filter(Loan.license_pool_id == licensepool.id)
        )
        if loan.count() < 1:
            raise NotCheckedOut()
        loan_result = loan.one()

        if licensepool.open_access:
            # If this is an open-access book, we don't need to do anything.
            return

        self._checkin(loan_result)

    def _checkin(self, loan: Loan) -> None:
        _db = Session.object_session(loan)
        if loan.external_identifier is None:
            # We can't return a loan that doesn't have an external identifier. This should never happen
            # but if it does, we self.log an error and continue on, so it doesn't stay on the patrons
            # bookshelf forever.
            self.log.error(f"Loan {loan.id} has no external identifier.")
            return
        if loan.license is None:
            # We can't return a loan that doesn't have a license. This should never happen but if it does,
            # we self.log an error and continue on, so it doesn't stay on the patrons bookshelf forever.
            self.log.error(f"Loan {loan.id} has no license.")  # type: ignore
            return

        loan_status = self._request_loan_status(loan.external_identifier)
        if not loan_status.active:
            self.log.warning(
                f"Loan {loan.id} was {loan_status.status} was already returned early, revoked by the distributor, or it expired."
            )
            loan.license.checkin()
            self.update_licensepool_and_hold_queue(
                loan.license_pool, refresh_source=True
            )
            return

        assert loan_status.links  # To satisfy mypy
        return_link = loan_status.links.get(
            rel="return", type=LoanStatus.content_type()
        )
        if not return_link:
            # The distributor didn't provide a link to return this loan. This means that the distributor
            # does not support early returns, and the patron will have to wait until the loan expires.
            raise CannotReturn()

        # The parameters for this link (if its templated) are defined here:
        # https://readium.org/lcp-specs/releases/lsd/latest.html#34-returning-a-publication
        # None of them are required, and often the link is not templated. But in the case
        # of the open source LCP server, the link is templated, so we need to process the
        # template before we can make the request.
        return_url = return_link.href

        # Hit the distributor's return link, and if it's successful, update the pool
        # availability.
        loan_status = self._request_loan_status(return_url)
        if loan_status.active:
            # If the distributor says the loan is still active, we didn't return it, and
            # something went wrong. We self.log an error and don't delete the loan, so the patron
            # can try again later.
            self.log.error(
                f"Loan {loan.id} was {loan_status.status} not returned. The distributor says it's still active. {loan_status.model_dump_json()}"
            )
            raise CannotReturn()
        loan.license.checkin()
        self.update_licensepool_and_hold_queue(loan.license_pool, refresh_source=True)

    def checkout(
        self,
        patron: Patron,
        pin: str,
        licensepool: LicensePool,
        delivery_mechanism: LicensePoolDeliveryMechanism,
    ) -> LoanInfo:
        """Create a new loan."""
        self.log.info(f"Checking out a loan in license pool {licensepool}")
        _db = Session.object_session(patron)

        loan = (
            _db.query(Loan)
            .filter(Loan.patron == patron)
            .filter(Loan.license_pool_id == licensepool.id)
        )
        if loan.count() > 0:
            raise AlreadyCheckedOut()

        if licensepool.open_access or licensepool.unlimited_access:
            return LoanInfo.from_license_pool(
                licensepool,
                end_date=None,
            )
        else:
            hold = get_one(_db, Hold, patron=patron, license_pool_id=licensepool.id)
            return self._checkout(patron, licensepool, hold)

    def _checkout(
        self, patron: Patron, licensepool: LicensePool, hold: Hold | None = None
    ) -> LoanInfo:
        db = Session.object_session(patron)

        if not any(l for l in licensepool.licenses if not l.is_inactive):
            raise NoLicenses()
        # Make sure pool info is updated.
        self.update_licensepool_and_hold_queue(licensepool, refresh_source=True)

        # If there's a holds queue, the patron must have a non-expired hold
        # with position 0 to check out the book.
        if (
            not hold
            or (hold.position and hold.position > 0)
            or (hold.end and hold.end < utc_now())
        ) and licensepool.licenses_available < 1:
            raise NoAvailableCopies()

        if self.collection is None:
            raise ValueError(f"Collection not found: {self.collection_id}")
        default_loan_period = self.collection.default_loan_period(patron.library)
        requested_expiry = utc_now() + datetime.timedelta(days=default_loan_period)
        patron_id = patron.identifier_to_remote_service(licensepool.data_source)
        library_short_name = patron.library.short_name
        hasher = self._get_hasher()
        unhashed_pass: LCPUnhashedPassphrase = (
            self._credential_factory.get_patron_passphrase(db, patron)
        )
        hashed_pass: LCPHashedPassphrase = unhashed_pass.hash(hasher)
        self._credential_factory.set_hashed_passphrase(db, patron, hashed_pass)
        encoded_pass = base64.b64encode(binascii.unhexlify(hashed_pass.hashed))

        licenses = licensepool.best_available_licenses()
        self.log.info(
            f"Available licenses in license pool {licensepool.identifier}: {len(licenses)}"
        )

        license_: License | None = None
        loan_status: LoanStatus | None = None
        for license_ in licenses:
            try:
                self.log.info(
                    f"Trying license id {license_.identifier} with {license_.checkouts_available} checkouts..."
                )
                loan_status = self._checkout_license(
                    license_,
                    library_short_name,
                    patron_id,
                    requested_expiry.isoformat(),
                    encoded_pass,
                )
                break
            except NoAvailableCopies:
                self.log.info(
                    f"No available checkouts for license: {license_.identifier}. Trying the next one..."
                )
                # This license had no available copies, so we try the next one.
                ...

        # No best available licenses were found in the first place or, for some reason, there's no status.
        if license_ is None or loan_status is None:
            # Instantly update availability.
            licensepool.update_availability_from_licenses()
            # If we have a hold, it means we thought the book was available, but it wasn't.
            if hold:
                # The hold still exists, so include it when returning ready holds
                # to the queue after the provider reports no available copy.
                self.recalculate_holds_in_license_pool(licensepool)
                raise NoAvailableCopiesWhenReserved()
            raise NoAvailableCopies()

        if not loan_status.active:
            # Something went wrong with this loan, and we don't actually
            # have the book checked out. This should never happen.
            self.log.warning(
                f"Loan status for license {license_.identifier} was {loan_status.status} instead of active"
            )
            raise CannotLoan()

        assert loan_status.links  # To satisfy mypy
        # We save the link to the loan status document in the loan's external_identifier field, so
        # we are able to retrieve it later.
        loan_status_document_link: BaseLink | None = loan_status.links.get(
            rel="self", type=LoanStatus.content_type()
        )

        if not loan_status_document_link:
            self.log.warning(
                f"There was no loan status link for license {license_.identifier}"
            )
            raise CannotLoan()

        loan_start = utc_now()
        loan = LoanInfo.from_license_pool(
            licensepool,
            start_date=loan_start,
            end_date=loan_status.potential_rights.end,
            external_identifier=loan_status_document_link.href,
            license_identifier=license_.identifier,
        )

        # We also need to update the remaining checkouts for the license.
        license_.checkout()

        # If there was a hold CirculationAPI will take care of deleting it. So we just need to
        # update the license pool to reflect the loan. Since update_availability_from_licenses
        # takes into account holds, we need to tell it to ignore the hold about to be deleted.
        self.update_licensepool_and_hold_queue(
            licensepool, ignored_holds={hold} if hold else None
        )
        self.log.info(f"License {license_.identifier} checked out with LoanInfo {loan}")
        return loan

    def _checkout_license(
        self,
        license_: License,
        library_short_name: str | None,
        patron_id: str,
        expiry: str,
        encoded_pass: str,
    ) -> LoanStatus:
        identifier = str(license_.identifier)
        checkout_id = str(uuid.uuid4())
        notification_url = self._notification_url(
            library_short_name,
            patron_id,
            identifier,
        )
        # We should never be able to get here if the license doesn't have a checkout_url, but
        # we assert it anyway, to be sure we fail fast if it happens.
        assert license_.checkout_url is not None
        url_template = URITemplate(license_.checkout_url)
        checkout_url = url_template.expand(
            id=identifier,
            checkout_id=checkout_id,
            patron_id=patron_id,
            expires=expiry,
            notification_url=notification_url,
            passphrase=encoded_pass,
            hint=self.settings.passphrase_hint,
            hint_url=self.settings.passphrase_hint_url,
        )

        try:
            loan_status = self._request_loan_status(
                checkout_url,
                ignored_problem_types=[
                    "http://opds-spec.org/odl/error/checkout/unavailable",
                    "http://opds-spec.org/odl/error/checkout/loan",
                ],
            )
            return loan_status
        except OpdsWithOdlException as e:
            if e.type in (
                "http://opds-spec.org/odl/error/checkout/unavailable",
                "http://opds-spec.org/odl/error/checkout/loan",
            ):
                # TODO: This would be a good place to do an async availability update, since we know
                #   the book is unavailable, when we thought it was available. For now, we know that
                #   the license has no checkouts_available, so we do that update.
                license_.checkouts_available = 0
                raise NoAvailableCopies() from e
            raise

    def fulfill(
        self,
        patron: Patron,
        pin: str,
        licensepool: LicensePool,
        delivery_mechanism: LicensePoolDeliveryMechanism,
    ) -> Fulfillment:
        """Get the actual resource file to the patron."""
        _db = Session.object_session(patron)
        loan = (
            _db.query(Loan)
            .filter(Loan.patron == patron)
            .filter(Loan.license_pool_id == licensepool.id)
        ).one()
        return self._fulfill(loan, delivery_mechanism)

    @staticmethod
    def _get_resource_for_delivery_mechanism(
        requested_delivery_mechanism: DeliveryMechanism, licensepool: LicensePool
    ) -> Resource:
        resource = next(
            (
                lpdm.resource
                for lpdm in licensepool.delivery_mechanisms
                if lpdm.delivery_mechanism == requested_delivery_mechanism
                and lpdm.resource is not None
            ),
            None,
        )
        if resource is None:
            raise FormatNotAvailable()
        return resource

    def _unlimited_access_fulfill(
        self, loan: Loan, delivery_mechanism: LicensePoolDeliveryMechanism
    ) -> Fulfillment:
        licensepool = loan.license_pool
        resource = self._get_resource_for_delivery_mechanism(
            delivery_mechanism.delivery_mechanism, licensepool
        )
        if resource.representation is None:
            raise FormatNotAvailable()
        content_link = resource.representation.public_url
        content_type = resource.representation.media_type
        return RedirectFulfillment(content_link, content_type)

    def _license_fulfill(
        self, loan: Loan, delivery_mechanism: LicensePoolDeliveryMechanism
    ) -> Fulfillment:
        self.log.info(
            f"Fulfilling loan of license {loan.license.identifier} in license pool {loan.license_pool}"
        )
        # We are unable to fulfill a loan that doesn't have its external identifier set,
        # since we use this to get to the checkout link. It shouldn't be possible to get
        # into this state.
        license_status_url = loan.external_identifier
        assert license_status_url is not None

        loan_status = self._request_loan_status(license_status_url)

        if not loan_status.active:
            # This loan isn't available for some reason. It's possible
            # the distributor revoked it or the patron already returned it
            # through the DRM system, and we didn't get a notification
            # from the distributor yet.
            db = Session.object_session(loan)
            db.delete(loan)
            self.log.warning(
                f"Loan status was not active but {loan_status.status}, can not fulfill"
            )
            raise CannotFulfill()

        content_type = delivery_mechanism.delivery_mechanism.content_type
        drm_scheme = delivery_mechanism.delivery_mechanism.drm_scheme
        fulfill_cls: Callable[[str, str | None], UrlFulfillment]
        assert loan_status.links  # To satisfy mypy
        if drm_scheme == DeliveryMechanism.NO_DRM:
            # If we have no DRM, we can just redirect to the content link and let the patron download the book.
            # In E-kirjasto, this is not used for fulfilling loans at the moment.
            fulfill_link = loan_status.links.get(
                rel="publication",
                type=content_type,
            )
            fulfill_cls = RedirectFulfillment
        elif drm_scheme == DeliveryMechanism.STREAMING_DRM:
            # Streaming DRM returns an OPDS entry containing the streaming reader link.
            link_content_type = (
                DeliveryMechanism.MEDIA_TYPES_FOR_STREAMING.get(content_type)
                if content_type
                else None
            )
            if link_content_type is None:
                self.log.error(
                    f"Unsupported streaming content type: {content_type!r}. "
                    f"Supported types: {list(DeliveryMechanism.MEDIA_TYPES_FOR_STREAMING.keys())}."
                )
                raise CannotFulfill("The requested streaming format is not available.")
            # Check for DeMarque WebReader link first (requires JWT config)
            if (
                self._demarque_webreader is not None
                and (
                    webreader_link := loan_status.links.get(
                        rel=DEMARQUE_WEBREADER_REL, type=link_content_type
                    )
                )
                is not None
            ):
                fulfill_link = self._demarque_webreader.fulfill_link(webreader_link)
            else:
                fulfill_link = loan_status.links.get(
                    rel="publication",
                    type=link_content_type,
                )
            fulfill_cls = StreamingFulfillment
        elif drm_scheme == DeliveryMechanism.FEEDBOOKS_AUDIOBOOK_DRM:
            # For DeMarque audiobook content using "FEEDBOOKS_AUDIOBOOK_DRM", the link
            # we are looking for is stored in the 'manifest' rel.
            from api.integration.license_providers.odl.v1.importer import (
                BaseODLImporter,
            )

            fulfill_link = loan_status.links.get(
                rel="manifest", type=BaseODLImporter.FEEDBOOKS_AUDIO
            )
            fulfill_cls = partial(FetchFulfillment, allowed_response_codes=["2xx"])
        elif (
            drm_scheme == DeliveryMechanism.LCP_DRM
            and content_type == DeliveryMechanism.EKIRJASTO_STREAMING_PROFILE
        ):
            # For E-Kirjasto streaming content, the link is in "license" (just as for downlaodable content), but the
            # fulfillment class is different, since we need to handle the E-Kirjasto specific streaming format later
            # for statistics purposes.
            fulfill_link = loan_status.links.get(rel="license", type=drm_scheme)
            fulfill_cls = partial(
                EllibsStreamingFulfillment, allowed_response_codes=["2xx"]
            )

        else:
            # We are getting content via a loan status document, so we need to find the link
            # that corresponds to the delivery mechanism we are using.
            fulfill_link = loan_status.links.get(rel="license", type=drm_scheme)
            fulfill_cls = partial(FetchFulfillment, allowed_response_codes=["2xx"])

        if fulfill_link is None:
            raise CannotFulfill()

        self.log.info(f"Fulfilling with {drm_scheme}, Link: {fulfill_link.href}")
        return fulfill_cls(fulfill_link.href, fulfill_link.type)

    def _fulfill(
        self,
        loan: Loan,
        delivery_mechanism: LicensePoolDeliveryMechanism,
    ) -> Fulfillment:
        if loan.license_pool.open_access or loan.license_pool.unlimited_access:
            return self._unlimited_access_fulfill(loan, delivery_mechanism)
        else:
            return self._license_fulfill(loan, delivery_mechanism)

    def refresh_hold_availability(self, licensepool: LicensePool) -> set[int]:
        """Return ready hold IDs covered by freshly verified license capacity.

        The source refresh also updates the pool and its hold queue.
        Existing pickup reservations consume capacity even if their patrons
        have already been notified or have no push token.
        """
        now = utc_now()
        ready_holds = [
            hold
            for hold in licensepool.holds_by_start_date()
            if hold.position == 0 and hold.end is not None and hold.end > now
        ]
        if not ready_holds:
            return set()

        result = self.refresh_license_data(licensepool)
        self.apply_license_refresh_result(licensepool, result)

        eligible: set[int] = set()
        for hold in ready_holds[: result.verified_capacity]:
            hold_id = hold.id
            if hold_id is not None and hold.position == 0:
                eligible.add(hold_id)
        return eligible

    def _fetch_license_data(self, license: License) -> LicenseData | None:
        """Fetch one license's current data. Errors are handled by the caller."""
        if not license.status_url:
            return None
        from api.integration.license_providers.odl.v1.importer import (
            BaseODLImporter,
        )

        return BaseODLImporter.fetch_and_parse_license_data(
            license.status_url,
            license.checkout_url,
            license.identifier,
            license.expires,
            license.terms_concurrency,
            self._get,
        )

    def refresh_license_data(self, licensepool: LicensePool) -> LicenseRefreshResult:
        """Fetch current license data without changing local license or pool state."""
        fetched: list[LicenseData] = []
        failed: list[License] = []
        for license in licensepool.licenses:
            # Unavailable licenses stay unavailable and do not need a source check.
            if license.status == LicenseStatus.unavailable:
                continue
            if not license.status_url:
                self.log.warning(
                    "Unable to refresh license %s in pool %s without a status URL",
                    license.identifier,
                    licensepool.identifier,
                )
                failed.append(license)
                license.unsuccessful_refresh = utc_now()
                continue
            try:
                data = self._fetch_license_data(license)
            except Exception:
                self.log.exception(
                    "Unable to refresh license %s in pool %s",
                    license.identifier,
                    licensepool.identifier,
                )
                failed.append(license)
                license.unsuccessful_refresh = utc_now()
                continue
            if data is None:
                failed.append(license)
                license.unsuccessful_refresh = utc_now()
                continue
            license.refreshed = utc_now()
            license.unsuccessful_refresh = None
            fetched.append(data)
        return LicenseRefreshResult(tuple(fetched), tuple(failed))

    def apply_license_refresh_result(
        self,
        licensepool: LicensePool,
        result: LicenseRefreshResult,
        ignored_holds: set[Hold] | None = None,
    ) -> None:
        """Apply fetched data and treat failed checks as zero available copies."""
        for data in result.fetched:
            data.add_to_pool(self._db, licensepool)
        for license in result.failed:
            license.checkouts_available = 0
        if not result.complete:
            self.log.warning(
                "License refresh for pool %s was partial: %s of %s licenses refreshed",
                licensepool.identifier,
                len(result.fetched),
                len(result.fetched) + len(result.failed),
            )
        self.update_licensepool_and_hold_queue(
            licensepool,
            ignored_holds=ignored_holds,
            as_of=utc_now() if result.complete else CirculationEvent.NO_DATE,
        )

    def recalculate_holds_in_license_pool(
        self, licensepool: LicensePool, ignored_holds: set[Hold] | None = None
    ) -> None:
        """Assign verified reserved capacity to holds in start-date order."""
        now = utc_now()
        ignored_ids = {hold.id for hold in (ignored_holds or set())}
        holds = [
            hold
            for hold in licensepool.holds_by_start_date()
            if hold.id not in ignored_ids
        ]
        capacity = max(0, licensepool.licenses_reserved or 0)
        ready_for_checkout = holds[:capacity]
        waiting = holds[capacity:]
        self.log.info(
            f"Holds in License pool [{licensepool.identifier}]: {len(holds)} "
            f"holds / {len(ready_for_checkout)} ready / {len(waiting)} in queue"
        )

        assert self.collection is not None
        default_reservation_period = self.collection.default_reservation_period
        for hold in ready_for_checkout:
            # Keep the existing deadline for holds that remain ready.
            if hold.position == 0 and hold.end is not None:
                continue
            # Newly ready holds are set a deadline according to library settings.

            hold.position = 0
            hold.end = (
                now + datetime.timedelta(days=default_reservation_period)
            ).replace(hour=23, minute=59, second=59, microsecond=999999)

        # Update the rest of the queue.
        for idx, hold in enumerate(waiting):
            position = idx + 1
            was_ready = hold.position == 0
            if hold.position != position:
                hold.position = position
            if was_ready:
                # A hold returning from ready status (availability changed) gets a
                # fresh one-year deadline.
                hold.end = now + datetime.timedelta(days=365)
            # If no end date is set, set it now according to E-kirjasto's one year
            # expiration limit.
            elif hold.end is None:
                hold.end = now + datetime.timedelta(days=365)

    def update_licensepool_and_hold_queue(
        self,
        licensepool: LicensePool,
        ignored_holds: set[Hold] | None = None,
        refresh_source: bool = False,
        as_of: datetime.datetime | object | None = None,
    ) -> None:
        """Update pool availability and recalculate its hold queue."""
        if refresh_source:
            result = self.refresh_license_data(licensepool)
            self.apply_license_refresh_result(
                licensepool, result, ignored_holds=ignored_holds
            )
            return
        licensepool.update_availability_from_licenses(
            as_of=cast(
                datetime.datetime | None,
                as_of if as_of is not None else utc_now(),
            ),
            ignored_holds=ignored_holds,
        )
        self.recalculate_holds_in_license_pool(licensepool, ignored_holds=ignored_holds)

    def place_hold(
        self,
        patron: Patron,
        pin: str,
        licensepool: LicensePool,
        notification_email_address: str | None,
    ) -> HoldInfo:
        """Create a new hold."""
        self.log.info(f"Placing hold in license pool {licensepool}")
        return self._place_hold(patron, licensepool)

    def _place_hold(self, patron: Patron, licensepool: LicensePool) -> HoldInfo:
        _db = Session.object_session(patron)
        # Make sure pool info is updated.
        licensepool.update_availability_from_licenses()

        if licensepool.licenses_available > 0:
            raise CurrentlyAvailable()

        # Check for local hold
        hold = get_one(
            _db,
            Hold,
            patron_id=patron.id,
            license_pool_id=licensepool.id,
        )

        if hold is not None:
            raise AlreadyOnHold()

        patrons_in_hold_queue = (
            licensepool.patrons_in_hold_queue
            if licensepool.patrons_in_hold_queue
            else 0
        )
        licensepool.patrons_in_hold_queue = patrons_in_hold_queue + 1
        holdinfo = HoldInfo.from_license_pool(
            licensepool,
            start_date=utc_now(),
            end_date=utc_now() + datetime.timedelta(days=365),  # E-Kirjasto
            hold_position=licensepool.patrons_in_hold_queue,
        )
        return holdinfo

    def release_hold(self, patron: Patron, pin: str, licensepool: LicensePool) -> None:
        """Cancel a hold."""
        self.log.info(f"Releasing hold in license pool {licensepool}")
        _db = Session.object_session(patron)

        hold = get_one(
            _db,
            Hold,
            license_pool_id=licensepool.id,
            patron=patron,
        )
        if not hold:
            raise NotOnHold()
        # The hold itself will be deleted by the caller CirculationAPI,
        # so we just need to update the license pool to reflect the released hold.
        self.update_licensepool_and_hold_queue(licensepool, ignored_holds={hold})

    def update_availability(self, licensepool: LicensePool) -> None:
        licensepool.update_availability_from_licenses()


class ODLAPI(
    BaseODLAPI[ODLSettings, ODLLibrarySettings],
):
    """ODL (Open Distribution to Libraries) is a specification that allows
    libraries to manage their own loans and holds. It offers a deeper level
    of control to the library, but it requires the circulation manager to
    keep track of individual copies rather than just license pools, and
    manage its own holds queues.

    In addition to circulating books to patrons of a library on the current circulation
    manager, this API can be used to circulate books to patrons of external libraries.
    """

    @classmethod
    def settings_class(cls) -> type[ODLSettings]:
        return ODLSettings

    @classmethod
    def library_settings_class(cls) -> type[ODLLibrarySettings]:
        return ODLLibrarySettings

    @classmethod
    def label(cls) -> str:
        return ExternalIntegration.ODL

    @classmethod
    def description(cls) -> str:
        return "Import books from a distributor that uses ODL (Open Distribution to Libraries)."
