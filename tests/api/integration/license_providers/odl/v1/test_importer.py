from __future__ import annotations

import datetime
import json
from typing import Any

import dateutil
import pytest
from freezegun import freeze_time

from api.integration.license_providers.odl.v1.importer import ODLImporter
from core.model.edition import Edition
from core.model.licensing import DeliveryMechanism, LicenseStatus, RightsStatus
from core.model.resource import Representation
from tests.fixtures.api_odl import (
    LicenseHelper,
    LicenseInfoHelper,
    MockGet,
    OdlImportTemplatedFixture,
)
from tests.fixtures.odl import ODLTestFixture


class TestODLImporter:
    def test_import_context_is_cleared_after_failure(
        self, odl_importer: ODLImporter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail_extract(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("import failed")

        monkeypatch.setattr(odl_importer, "extract_feed_data", fail_extract)
        with pytest.raises(RuntimeError, match="import failed"):
            odl_importer.import_from_feed("<feed />")

        assert odl_importer.import_started_at is None

    @pytest.mark.parametrize("status_document_valid", [True, False])
    def test_missing_license_is_refreshed_from_status_url(
        self,
        odl_import_templated: OdlImportTemplatedFixture,
        status_document_valid: bool,
    ) -> None:
        license_info = LicenseInfoHelper(
            license=LicenseHelper(concurrency=1), available=1
        )
        _, pools, _, failures = odl_import_templated([license_info])
        assert failures == {}
        [pool] = pools
        [license_] = pool.licenses
        assert license_.status_url

        missing_license_identifier = license_info.license.identifier
        replacement_license = LicenseInfoHelper(
            license=LicenseHelper(concurrency=2), available=2
        )
        has_replacement = not isinstance(odl_import_templated.importer, ODLImporter)
        if status_document_valid:
            status_document = license_info.dict
            fallback_status_document = json.dumps(status_document)
        else:
            fallback_status_document = "{}"

        # A valid status response for the replacement license is fetched before
        # the fallback status URL for the omitted license.
        feed = odl_import_templated.get_templated_feed(
            odl_import_templated.files_fixture,
            odl_import_templated.feed_template,
            [replacement_license.license] if has_replacement else [],
        )
        if has_replacement:
            odl_import_templated.mock_get.add(replacement_license)
        odl_import_templated.mock_get.add(fallback_status_document)
        assert license_.last_checked
        with freeze_time(license_.last_checked + datetime.timedelta(hours=5)):
            _, pools, _, failures = odl_import_templated.importer.import_from_feed(feed)
        assert failures == {}
        [pool] = pools
        license_ = next(
            license_
            for license_ in pool.licenses
            if license_.identifier == missing_license_identifier
        )

        if status_document_valid:
            assert license_.is_missing is False
            assert license_.status == LicenseStatus.available
            assert pool.licenses_available == (3 if has_replacement else 1)

        else:
            assert license_.is_missing is True
            assert license_.status == LicenseStatus.unavailable
            assert pool.licenses_available == (2 if has_replacement else 0)

    @freeze_time("2019-01-01T00:00:00+00:00")
    def test_import(
        self,
        odl_importer: ODLImporter,
        odl_mock_get: MockGet,
        odl_test_fixture: ODLTestFixture,
    ) -> None:
        """Ensure that ODLImporter correctly processes and imports the ODL feed encoded using OPDS 1.x.

        NOTE: `freeze_time` decorator is required to treat the licenses in the ODL feed as non-expired.
        """
        feed = odl_test_fixture.files.sample_data("feedbooks_bibliographic.atom")

        warrior_time_limited = LicenseInfoHelper(
            license=LicenseHelper(
                identifier="1", concurrency=1, expires="2019-03-31T03:13:35+02:00"
            ),
            left=52,
            available=1,
        )
        canadianity_loan_limited = LicenseInfoHelper(
            license=LicenseHelper(identifier="2", concurrency=10), left=40, available=10
        )
        canadianity_perpetual = LicenseInfoHelper(
            license=LicenseHelper(identifier="3", concurrency=1), available=1
        )
        midnight_loan_limited_1 = LicenseInfoHelper(
            license=LicenseHelper(
                identifier="4",
                concurrency=1,
            ),
            left=20,
            available=1,
        )
        midnight_loan_limited_2 = LicenseInfoHelper(
            license=LicenseHelper(identifier="5", concurrency=1), left=52, available=1
        )
        dragons_loan = LicenseInfoHelper(
            license=LicenseHelper(
                identifier="urn:uuid:01234567-890a-bcde-f012-3456789abcde",
                concurrency=5,
            ),
            left=10,
            available=5,
        )

        for r in [
            warrior_time_limited,
            canadianity_loan_limited,
            canadianity_perpetual,
            midnight_loan_limited_1,
            midnight_loan_limited_2,
            dragons_loan,
        ]:
            odl_mock_get.add(r)

        (
            imported_editions,
            imported_pools,
            imported_works,
            failures,
        ) = odl_importer.import_from_feed(feed)

        # This importer works the same as the base OPDSImporter, except that
        # it extracts format information from 'odl:license' tags and creates
        # LicensePoolDeliveryMechanisms.

        # The importer created 6 editions, pools, and works.
        assert {} == failures
        assert 6 == len(imported_editions)
        assert 6 == len(imported_pools)
        assert 6 == len(imported_works)

        [
            canadianity,
            everglades,
            dragons,
            warrior,
            blazing,
            midnight,
        ] = sorted(imported_editions, key=lambda x: str(x.title))
        assert "The Blazing World" == blazing.title
        assert "Sun Warrior" == warrior.title
        assert "Canadianity" == canadianity.title
        assert "The Midnight Dance" == midnight.title
        assert "Everglades Wildguide" == everglades.title
        assert "Rise of the Dragons, Book 1" == dragons.title

        # This book is open access and has no applicable DRM
        [blazing_pool] = [
            p for p in imported_pools if p.identifier == blazing.primary_identifier
        ]
        assert True == blazing_pool.open_access
        [lpdm] = blazing_pool.delivery_mechanisms
        assert Representation.EPUB_MEDIA_TYPE == lpdm.delivery_mechanism.content_type
        assert DeliveryMechanism.NO_DRM == lpdm.delivery_mechanism.drm_scheme

        # # This book has a single 'odl:license' tag.
        [warrior_pool] = [
            p for p in imported_pools if p.identifier == warrior.primary_identifier
        ]
        assert False == warrior_pool.open_access
        [lpdm] = warrior_pool.delivery_mechanisms
        assert Edition.BOOK_MEDIUM == warrior_pool.presentation_edition.medium
        assert Representation.EPUB_MEDIA_TYPE == lpdm.delivery_mechanism.content_type
        assert DeliveryMechanism.ADOBE_DRM == lpdm.delivery_mechanism.drm_scheme
        assert RightsStatus.IN_COPYRIGHT == lpdm.rights_status.uri
        assert (
            1 == warrior_pool.licenses_owned
        )  # 52 remaining checkouts in the License Info Document but also care about concurrency
        assert 1 == warrior_pool.licenses_available
        [license] = warrior_pool.licenses
        assert "1" == license.identifier
        assert (
            "https://loan.feedbooks.net/loan/get/{?id,checkout_id,expires,patron_id,notification_url}"
            == license.checkout_url
        )
        assert (
            "https://license.feedbooks.net/license/status/?uuid=1" == license.status_url
        )

        # The original value for 'expires' in the ODL is:
        # 2019-03-31T03:13:35+02:00
        #
        # As stored in the database, license.expires may not have the
        # same tzinfo, but it does represent the same point in time.
        assert (
            datetime.datetime(
                2019, 3, 31, 3, 13, 35, tzinfo=dateutil.tz.tzoffset("", 3600 * 2)
            )
            == license.expires
        )
        assert (
            52 == license.checkouts_left
        )  # 52 remaining checkouts in the License Info Document but only 1 concurrent user
        assert 1 == license.checkouts_available

        # This item is an open access audiobook.
        [everglades_pool] = [
            p for p in imported_pools if p.identifier == everglades.primary_identifier
        ]
        assert True == everglades_pool.open_access
        [lpdm] = everglades_pool.delivery_mechanisms
        assert Edition.AUDIO_MEDIUM == everglades_pool.presentation_edition.medium

        assert (
            Representation.AUDIOBOOK_MANIFEST_MEDIA_TYPE
            == lpdm.delivery_mechanism.content_type
        )
        assert DeliveryMechanism.NO_DRM == lpdm.delivery_mechanism.drm_scheme

        # This is a non-open access audiobook. There is no
        # <odl:protection> tag; the drm_scheme is implied by the value
        # of <dcterms:format>.
        [dragons_pool] = [
            p for p in imported_pools if p.identifier == dragons.primary_identifier
        ]
        assert Edition.AUDIO_MEDIUM == dragons_pool.presentation_edition.medium
        assert False == dragons_pool.open_access
        [lpdm] = dragons_pool.delivery_mechanisms

        assert (
            Representation.AUDIOBOOK_MANIFEST_MEDIA_TYPE
            == lpdm.delivery_mechanism.content_type
        )
        assert (
            DeliveryMechanism.FEEDBOOKS_AUDIOBOOK_DRM
            == lpdm.delivery_mechanism.drm_scheme
        )

        # This book has two 'odl:license' tags for the same format and drm scheme
        # (this happens if the library purchases two copies).
        [canadianity_pool] = [
            p for p in imported_pools if p.identifier == canadianity.primary_identifier
        ]
        assert False == canadianity_pool.open_access
        [lpdm] = canadianity_pool.delivery_mechanisms
        assert Representation.EPUB_MEDIA_TYPE == lpdm.delivery_mechanism.content_type
        assert DeliveryMechanism.ADOBE_DRM == lpdm.delivery_mechanism.drm_scheme
        assert RightsStatus.IN_COPYRIGHT == lpdm.rights_status.uri
        assert (
            11
            == canadianity_pool.licenses_owned  # 10+1 now that concurrency is also accounted
        )  # 40 remaining checkouts + 1 perpetual license in the License Info Documents
        assert 11 == canadianity_pool.licenses_available
        [license1, license2] = sorted(
            canadianity_pool.licenses, key=lambda x: str(x.identifier)
        )
        assert "2" == license1.identifier
        assert (
            "https://loan.feedbooks.net/loan/get/{?id,checkout_id,expires,patron_id,notification_url}"
            == license1.checkout_url
        )
        assert (
            "https://license.feedbooks.net/license/status/?uuid=2"
            == license1.status_url
        )
        assert None == license1.expires
        assert 40 == license1.checkouts_left
        assert 10 == license1.checkouts_available
        assert "3" == license2.identifier
        assert (
            "https://loan.feedbooks.net/loan/get/{?id,checkout_id,expires,patron_id,notification_url}"
            == license2.checkout_url
        )
        assert (
            "https://license.feedbooks.net/license/status/?uuid=3"
            == license2.status_url
        )
        assert None == license2.expires
        assert None == license2.checkouts_left
        assert 1 == license2.checkouts_available

        # This book has two 'odl:license' tags, and they have different formats.
        # TODO: the format+license association is not handled yet.
        [midnight_pool] = [
            p for p in imported_pools if p.identifier == midnight.primary_identifier
        ]
        assert False == midnight_pool.open_access
        lpdms = midnight_pool.delivery_mechanisms
        assert 2 == len(lpdms)
        assert {Representation.EPUB_MEDIA_TYPE, Representation.PDF_MEDIA_TYPE} == {
            lpdm.delivery_mechanism.content_type for lpdm in lpdms
        }
        assert [DeliveryMechanism.ADOBE_DRM, DeliveryMechanism.ADOBE_DRM] == [
            lpdm.delivery_mechanism.drm_scheme for lpdm in lpdms
        ]
        assert [RightsStatus.IN_COPYRIGHT, RightsStatus.IN_COPYRIGHT] == [
            lpdm.rights_status.uri for lpdm in lpdms
        ]
        assert (
            2 == midnight_pool.licenses_owned
        )  # 20 + 52 remaining checkouts in corresponding License Info Documents
        assert 2 == midnight_pool.licenses_available
        [license1, license2] = sorted(
            midnight_pool.licenses, key=lambda x: str(x.identifier)
        )
        assert "4" == license1.identifier
        assert (
            "https://loan.feedbooks.net/loan/get/{?id,checkout_id,expires,patron_id,notification_url}"
            == license1.checkout_url
        )
        assert (
            "https://license.feedbooks.net/license/status/?uuid=4"
            == license1.status_url
        )
        assert None == license1.expires
        assert 20 == license1.checkouts_left
        assert 1 == license1.checkouts_available
        assert "5" == license2.identifier
        assert (
            "https://loan.feedbooks.net/loan/get/{?id,checkout_id,expires,patron_id,notification_url}"
            == license2.checkout_url
        )
        assert (
            "https://license.feedbooks.net/license/status/?uuid=5"
            == license2.status_url
        )
        assert None == license2.expires
        assert 52 == license2.checkouts_left
        assert 1 == license2.checkouts_available
