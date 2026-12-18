from __future__ import annotations

import datetime
import json
import uuid
from typing import TYPE_CHECKING, Any

import pytest
from jinja2 import Template
from requests import Response

from api.integration.license_providers.odl.v1.importer import (
    BaseODLImporter,
    ODLImporter,
)
from api.integration.license_providers.odl.v2.api import ODL2API
from api.integration.license_providers.odl.v2.importer import ODL2Importer
from core.coverage import CoverageFailure
from core.metadata_layer import LicenseData
from core.model import Edition, LicensePool, Work
from tests.core.mock import MockRequestsResponse
from tests.fixtures.files import OPDS2WithODLFilesFixture, OPDSODLFilesFixture

if TYPE_CHECKING:
    from tests.fixtures.database import DatabaseTransactionFixture
    from tests.fixtures.odl import ODLTestFixture


def mirror_local_license_state(api: Any) -> None:
    """Make license refreshes return the state currently stored locally."""

    def fetch(license: Any) -> LicenseData:
        return LicenseData(
            identifier=license.identifier,
            checkout_url=license.checkout_url,
            status_url=license.status_url,
            status=license.status,
            checkouts_available=license.checkouts_available,
            expires=license.expires,
            checkouts_left=license.checkouts_left,
            terms_concurrency=license.terms_concurrency,
        )

    api._fetch_license_data = fetch


class LicenseHelper:
    """Represents an ODL license."""

    def __init__(
        self,
        identifier: str | None = None,
        checkouts: int | None = None,
        concurrency: int | None = None,
        expires: datetime.datetime | str | None = None,
    ) -> None:
        """Initialize a new instance of LicenseHelper class.

        :param identifier: License's identifier
        :param checkouts: Total number of checkouts before a license expires
        :param concurrency: Number of concurrent checkouts allowed
        :param expires: Date & time when a license expires
        """
        self.identifier: str = identifier if identifier else f"urn:uuid:{uuid.uuid1()}"
        self.checkouts: int | None = checkouts
        self.concurrency: int | None = concurrency
        if isinstance(expires, datetime.datetime):
            self.expires = expires.isoformat()
        else:
            self.expires: str | None = expires  # type: ignore


class LicenseInfoHelper:
    """Represents information about the current state of a license stored in the License Info Document."""

    def __init__(
        self,
        license: LicenseHelper,
        available: int,
        status: str = "available",
        left: int | None = None,
    ) -> None:
        """Initialize a new instance of LicenseInfoHelper class."""
        self.license: LicenseHelper = license
        self.status: str = status
        self.left: int | None = left
        self.available: int = available

    def __str__(self) -> str:
        """Return a JSON representation of a part of the License Info Document."""
        output = {
            "identifier": self.license.identifier,
            "status": self.status,
            "terms": {
                "concurrency": self.license.concurrency,
            },
            "checkouts": {
                "available": self.available,
            },
        }
        if self.license.expires is not None:
            output["terms"]["expires"] = self.license.expires  # type: ignore
        if self.left is not None:
            output["checkouts"]["left"] = self.left  # type: ignore
        return json.dumps(output)

    @property
    def json(self) -> str:
        """Return a JSON representation of the License Info Document."""
        return json.dumps(self.dict)

    @property
    def dict(self) -> dict[str, Any]:
        """Return a dictionary representation of the License Info Document."""
        output: dict[str, Any] = {
            "identifier": self.license.identifier,
            "status": self.status,
            "terms": {
                "concurrency": self.license.concurrency,
            },
            "checkouts": {
                "available": self.available,
            },
        }
        if self.license.expires is not None:
            output["terms"]["expires"] = self.license.expires
        if self.left is not None:
            output["checkouts"]["left"] = self.left
        return output


class ODLAPIFilesFixture(OPDSODLFilesFixture):
    """A fixture providing access to ODL files."""

    def __init__(self):
        super().__init__("odl")


@pytest.fixture()
def api_odl_files_fixture() -> ODLAPIFilesFixture:
    """A fixture providing access to ODL files."""
    return ODLAPIFilesFixture()


class MockGet:
    def __init__(self):
        self.responses = []

    def get(self, *args: Any, **kwargs: Any) -> Response:
        return MockRequestsResponse(200, content=self.responses.pop(0))  # type: ignore

    def add(self, item: LicenseInfoHelper | str | bytes) -> None:
        if isinstance(item, LicenseInfoHelper):
            self.responses.append(str(item).encode("utf-8"))
        elif isinstance(item, str):
            self.responses.append(item.encode("utf-8"))
        elif isinstance(item, bytes):
            self.responses.append(item)


@pytest.fixture()
def odl_mock_get() -> MockGet:
    return MockGet()


@pytest.fixture()
def odl_importer(
    db: DatabaseTransactionFixture,
    odl_test_fixture: ODLTestFixture,
    odl_mock_get: MockGet,
) -> ODLImporter:
    library = odl_test_fixture.library()
    imp = ODLImporter(
        db.session,
        collection=odl_test_fixture.collection(library),
        http_get=odl_mock_get.get,
    )
    print("imp ", imp.http_get)
    return imp


@pytest.fixture()
def odl2_importer(
    db: DatabaseTransactionFixture,
    odl_test_fixture: ODLTestFixture,
    odl_mock_get: MockGet,
) -> ODL2Importer:
    library = odl_test_fixture.library()
    return ODL2Importer(
        db.session,
        collection=odl_test_fixture.collection(library, ODL2API),
        http_get=odl_mock_get.get,
    )


class OdlImportTemplatedFixture:
    def __init__(
        self,
        odl_mock_get: MockGet,
        importer: BaseODLImporter,
        files_fixture: OPDS2WithODLFilesFixture,
        feed_template: str,
    ):
        self.mock_get = odl_mock_get
        self.importer = importer
        self.files_fixture = files_fixture
        self.feed_template = feed_template

    def __call__(
        self, licenses: list[LicenseInfoHelper]
    ) -> tuple[
        list[Edition],
        list[LicensePool],
        list[Work],
        dict[str, list[CoverageFailure]],
    ]:
        feed_licenses = [l.license for l in licenses]
        for _license in licenses:
            self.mock_get.add(_license)
        feed = self.get_templated_feed(
            files=self.files_fixture,
            filename=self.feed_template,
            licenses=feed_licenses,
        )
        return self.importer.import_from_feed(feed)

    def get_templated_feed(
        self,
        files: OPDS2WithODLFilesFixture,
        filename: str,
        licenses: list[LicenseHelper],
    ) -> str:
        """Get the test ODL feed with specific licensing information.

        :param files: Access to test files
        :param filename: Name of template to load
        :param licenses: List of ODL licenses

        :return: Test ODL feed
        """
        text = files.sample_text(filename)
        template = Template(text)
        feed = template.render(licenses=licenses)
        return feed


@pytest.fixture(params=["odl", "odl2"])
def odl_import_templated(
    request: pytest.FixtureRequest,
    odl_mock_get: MockGet,
    odl_importer: ODLImporter,
    odl2_importer: ODL2Importer,
    opds2_with_odl_files_fixture: OPDS2WithODLFilesFixture,
) -> OdlImportTemplatedFixture:
    if request.param == "odl":
        return OdlImportTemplatedFixture(
            odl_mock_get,
            odl_importer,
            opds2_with_odl_files_fixture,
            "feed_template.xml.jinja",
        )
    elif request.param == "odl2":
        return OdlImportTemplatedFixture(
            odl_mock_get,
            odl2_importer,
            opds2_with_odl_files_fixture,
            "feed_template.json.jinja",
        )

    raise ValueError("Unknown param")
