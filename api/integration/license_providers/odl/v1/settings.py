from __future__ import annotations

from typing import TypeVar

from flask_babel import lazy_gettext as _
from pydantic import PositiveInt

from api.circulation import BaseCirculationEbookLoanSettings
from api.integration.license_providers.opds.v1.settings import OPDSImporterSettings
from api.integration.lcp.hash import HashingAlgorithm
from core.integration.settings import (
    ConfigurationFormItem,
    ConfigurationFormItemType,
    FormField,
)
from core.model import Collection
from core.util.pydantic import HttpUrl


class ODLAPIConstants:
    DEFAULT_PASSPHRASE_HINT = "View the help page for more information."
    DEFAULT_PASSPHRASE_HINT_URL = "https://lyrasis.zendesk.com/"


class ODLSettings(OPDSImporterSettings):
    external_account_id: HttpUrl = FormField(
        form=ConfigurationFormItem(
            label=_("ODL feed URL"),
            required=True,
        ),
    )

    username: str = FormField(
        form=ConfigurationFormItem(
            label=_("Library's API username"),
            required=True,
        )
    )

    password: str = FormField(
        form=ConfigurationFormItem(
            label=_("Library's API password"),
            required=True,
        ),
    )

    default_reservation_period: PositiveInt | None = FormField(
        default=Collection.STANDARD_DEFAULT_RESERVATION_PERIOD,
        form=ConfigurationFormItem(
            label=_("Default Reservation Period (in Days)"),
            description=_(
                "The number of days a patron has to check out a book after a hold becomes available."
            ),
            type=ConfigurationFormItemType.NUMBER,
            required=False,
        ),
    )

    passphrase_hint: str = FormField(
        default=ODLAPIConstants.DEFAULT_PASSPHRASE_HINT,
        form=ConfigurationFormItem(
            label=_("Passphrase hint"),
            description=_(
                "Hint displayed to the user when opening an LCP protected publication."
            ),
            type=ConfigurationFormItemType.TEXT,
            required=True,
        ),
    )

    passphrase_hint_url: HttpUrl = FormField(
        default=ODLAPIConstants.DEFAULT_PASSPHRASE_HINT_URL,
        form=ConfigurationFormItem(
            label=_("Passphrase hint URL"),
            description=_(
                "Hint URL available to the user when opening an LCP protected publication."
            ),
            type=ConfigurationFormItemType.TEXT,
            required=True,
        ),
    )

    encryption_algorithm: HashingAlgorithm = FormField(
        default=HashingAlgorithm.SHA256,
        form=ConfigurationFormItem(
            label=_("Passphrase encryption algorithm"),
            description=_("Algorithm used for encrypting the passphrase."),
            type=ConfigurationFormItemType.SELECT,
            required=False,
            options={alg: alg.name for alg in HashingAlgorithm},
        ),
    )


class ODLLibrarySettings(BaseCirculationEbookLoanSettings):
    pass


SettingsType = TypeVar("SettingsType", bound=ODLSettings, covariant=True)


LibrarySettingsType = TypeVar(
    "LibrarySettingsType", bound=ODLLibrarySettings, covariant=True
)
