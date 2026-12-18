from __future__ import annotations

from flask_babel import lazy_gettext as _
from pydantic import PositiveInt

from api.integration.license_providers.odl.v1.settings import ODLSettings
from api.integration.license_providers.opds.v2.settings import OPDS2ImporterSettings
from core.integration.settings import (
    ConfigurationFormItem,
    ConfigurationFormItemType,
    FormField,
)


class ODL2Settings(ODLSettings, OPDS2ImporterSettings):
    skipped_license_formats: list[str] = FormField(
        default=["text/html"],
        alias="odl2_skipped_license_formats",
        form=ConfigurationFormItem(
            label=_("Skipped license formats"),
            description=_(
                "List of license formats that will NOT be imported into Circulation Manager."
            ),
            type=ConfigurationFormItemType.LIST,
            required=False,
        ),
    )

    skipped_drm_schemes: list[str] = FormField(
        default=[],
        alias="odl2_skipped_drm_schemes",
        form=ConfigurationFormItem(
            label=_("Skipped DRM schemes"),
            description=_(
                "List of DRM schemes (from the license's protection.format) that "
                "will NOT be imported into Circulation Manager. "
                "<br>"
                "Adobe: application/vnd.adobe.adept+xml "
                "<br>"
                "Derived DeMarque streaming DRM: Streaming "
                "<br>"
                "LCP: application/vnd.readium.lcp.license.v1.0+json"
            ),
            type=ConfigurationFormItemType.LIST,
            required=False,
        ),
    )

    loan_limit: PositiveInt | None = FormField(
        default=None,
        alias="odl2_loan_limit",
        form=ConfigurationFormItem(
            label=_("Loan limit per patron"),
            description=_(
                "The maximum number of books a patron can have loaned out at any given time."
            ),
            type=ConfigurationFormItemType.NUMBER,
            required=False,
        ),
    )

    hold_limit: PositiveInt | None = FormField(
        default=None,
        alias="odl2_hold_limit",
        form=ConfigurationFormItem(
            label=_("Hold limit per patron"),
            description=_(
                "The maximum number of books a patron can have on hold at any given time."
            ),
            type=ConfigurationFormItemType.NUMBER,
            required=False,
        ),
    )
