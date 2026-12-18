from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from enum import Enum
from functools import cached_property
from typing import Any, Literal, TypeVar

from pydantic import (
    AwareDatetime,
    Field,
    NonNegativeInt,
    PositiveFloat,
    PositiveInt,
    ValidationInfo,
    field_validator,
)

from api.integration.license_providers.schemas.opds.accessibility import Accessibility
from api.integration.license_providers.schemas.opds.base import BaseOpdsModel
from api.integration.license_providers.schemas.opds.types.language import (
    LanguageCode,
    LanguageMap,
)
from api.integration.license_providers.schemas.opds.types.link import (
    BaseLink,
    CompactCollection,
)
from api.integration.license_providers.schemas.opds.util import (
    StrModelOrTuple,
    StrOrModel,
    StrOrTuple,
    obj_or_tuple_to_tuple,
)
from core.util.log import LoggerMixin


class Encryption(BaseOpdsModel):
    """
    The Encryption Module defines how a given resource has been encrypted or obfuscated, and provides
    relevant information for decryption by a User Agent.

    https://github.com/readium/webpub-manifest/blob/master/modules/encryption.md#encryption-object
    https://readium.org/webpub-manifest/schema/extensions/encryption/properties.schema.json
    """

    algorithm: str
    scheme: str | None = None
    profile: str | None = None
    compression: Literal["deflate"] | None = None
    original_length: PositiveInt | None = Field(None, alias="originalLength")


class PresentationProperties(BaseOpdsModel, LoggerMixin):
    """
    Presentation Hints Properties and Metadata Object.

    https://readium.org/webpub-manifest/schema/experimental/presentation/properties.schema.json
    https://readium.org/webpub-manifest/schema/experimental/presentation/metadata.schema.json
    """

    clipped: bool | None = None
    fit: Literal["contain", "cover", "width", "height"] | None = None
    orientation: Literal["auto", "landscape", "portrait"] | None = None
    layout: Literal["fixed", "reflowable", "scrolled"] | None = None

    @field_validator("layout", mode="before")
    @classmethod
    def validate_layout(cls: Any, value: Any) -> Any:
        if isinstance(value, str) and value in {"fixed", "reflowable", "scrolled"}:
            return value
        cls.logger().error("Invalid layout value: %r", value)
        return None


class EPubProperties(BaseOpdsModel):
    """
    EPub extensions to the Properties Object.

    https://readium.org/webpub-manifest/schema/extensions/epub/properties.schema.json
    """

    contains: (
        set[Literal["mathml", "onix", "remote-resources", "js", "svg", "xmp"]] | None
    ) = None
    layout: Literal["fixed", "reflowable"] | None = None


class EncryptionProperties(BaseOpdsModel):
    """
    Encryption extensions to the Properties Object.

    https://readium.org/webpub-manifest/schema/extensions/encryption/properties.schema.json
    """

    encrypted: Encryption | None = None


class DivinaProperties(BaseOpdsModel):
    """
    Divina extensions to the Properties Object.

    https://readium.org/webpub-manifest/schema/extensions/divina/properties.schema.json
    """

    break_scroll_before: bool = Field(False, alias="break-scroll-before")


class LinkProperties(
    EPubProperties,
    EncryptionProperties,
    DivinaProperties,
    PresentationProperties,
):
    """
    Each Link Object may contain a Properties Object, containing a number of relevant information.

    https://github.com/readium/webpub-manifest/blob/master/properties.md
    https://github.com/readium/webpub-manifest/blob/b43ec57fd28028316272987ccb10c326f0130280/schema/link.schema.json#L33-L54
    """

    page: Literal["left", "right", "center"] | None = None


class Link(BaseLink):
    """
    Link to another resource.

    https://github.com/readium/webpub-manifest/blob/master/README.md#23-links
    https://readium.org/webpub-manifest/schema/link.schema.json
    """

    title: str | None = None
    height: PositiveInt | None = None
    width: PositiveInt | None = None
    bitrate: PositiveFloat | None = None
    duration: PositiveFloat | None = None
    language: StrOrTuple[LanguageCode] | None = None

    @cached_property
    def languages(self) -> Sequence[LanguageCode]:
        return obj_or_tuple_to_tuple(self.language)

    alternate: CompactCollection[Link] = Field(default_factory=CompactCollection)
    children: CompactCollection[Link] = Field(default_factory=CompactCollection)

    properties: LinkProperties = Field(default_factory=LinkProperties)


class AltIdentifier(BaseOpdsModel):
    """
    An identifier for the publication.

    https://github.com/readium/webpub-manifest/tree/master/contexts/default#identifier
    https://github.com/readium/webpub-manifest/blob/master/schema/altIdentifier.schema.json
    """

    value: str
    scheme: str | None = None


class Named(BaseOpdsModel, LoggerMixin):
    """
    An object with a required translatable name.
    """

    name: LanguageMap

    # E-kirjasto specific validation
    @field_validator("name", mode="before")
    def validate_name(cls: Any, value: Any) -> Any:
        if value is None or value == "":
            cls.logger().info("Name is missing or empty, defaulting to '[Unknown]'")
            return "[Unknown]"
        return value


class Contributor(Named):
    """
    A contributor to the publication.

    https://github.com/readium/webpub-manifest/tree/master/contexts/default#contributors
    https://github.com/readium/webpub-manifest/blob/master/schema/contributor-object.schema.json
    """

    sort_as: str | None = Field(None, alias="sortAs")
    identifier: str | None = None
    alt_identifier: list[StrOrModel[AltIdentifier]] = Field(
        default_factory=list, alias="altIdentifier"
    )

    @cached_property
    def alt_identifiers(self) -> Sequence[AltIdentifier]:
        return [
            AltIdentifier(value=alt_id) if isinstance(alt_id, str) else alt_id
            for alt_id in self.alt_identifier
        ]

    position: NonNegativeInt | None = None
    links: CompactCollection[Link] = Field(default_factory=CompactCollection)


class ContributorWithRole(Contributor):
    """
    A generic contributor, where an optional role can be included.
    """

    # TODO: Add some validation for the roles that we accept here.
    #   We might want to make role required here, or default it to
    #   something generic like "contributor".
    role: StrOrTuple[str] | None = None

    @cached_property
    def roles(self) -> Sequence[str]:
        return obj_or_tuple_to_tuple(self.role)


class SubjectScheme(str, Enum):
    """
    https://github.com/readium/webpub-manifest/tree/master/contexts/default#subjects
    """

    BISAC = "https://www.bisg.org/#bisac"
    Thema = "https://ns.editeur.org/thema/"


class Subject(Named):
    """
    A subject of the publication.

    https://github.com/readium/webpub-manifest/tree/master/contexts/default#subjects
    https://github.com/readium/webpub-manifest/blob/master/schema/subject-object.schema.json
    """

    sort_as: str | None = Field(None, alias="sortAs")
    code: str | None = None
    scheme: str | None = None
    links: CompactCollection[Link] = Field(default_factory=CompactCollection)


class SeriesEntry(BaseOpdsModel):
    name: str
    position: str | None = None


class BelongsTo(BaseOpdsModel, LoggerMixin):
    """
    https://github.com/readium/webpub-manifest/tree/master/contexts/default#collections--series
    https://github.com/readium/webpub-manifest/blob/b43ec57fd28028316272987ccb10c326f0130280/schema/metadata.schema.json#L138-L147
    """

    series_data: tuple[SeriesEntry, ...] | None = Field(None, alias="series")

    @cached_property
    def series(self) -> Sequence[SeriesEntry]:
        return self.series_data or tuple()

    collection: str | None = None

    @field_validator("collection", mode="before")
    @classmethod
    def validate_collection(cls: Any, value: Any) -> Any:
        if value is None or isinstance(value, str):
            return value
        return None

    @field_validator("series_data", mode="before")
    @classmethod
    def validate_series(cls: Any, value: Any) -> Any:
        """Drop invalid series entries while normalizing input for Pydantic."""
        if value is None:
            return value
        if isinstance(value, dict):
            value = [value]
        if not isinstance(value, list):
            cls.logger().error("Invalid belongsTo series value: %r", value)
            return None

        valid_series = []
        for item in value:
            if not isinstance(item, dict):
                cls.logger().error("Invalid belongsTo series entry: %r", item)
                continue

            name = item.get("name")
            position = item.get("position")

            if isinstance(position, int):
                position = str(position)
                cls.logger().info("Coercing series position to string: %r", position)

            if isinstance(name, str) and (
                position is None
                or (isinstance(position, str) and position.strip().isdigit())
            ):
                valid_series.append({"name": name, "position": position})
            else:
                cls.logger().error("Invalid belongsTo series entry: %r", item)

        return valid_series


NamedT = TypeVar("NamedT", bound=Named)


def _named_or_sequence_to_sequence(
    value: str | NamedT | tuple[str | NamedT, ...] | None, cls: type[NamedT]
) -> Sequence[NamedT]:
    return tuple(
        cls(name=item) if isinstance(item, str) else item  # type: ignore[misc]
        for item in obj_or_tuple_to_tuple(value)
    )


class Metadata(BaseOpdsModel, LoggerMixin):
    """
    Metadata associated with a publication.

    https://github.com/readium/webpub-manifest/tree/master/contexts/default
    https://github.com/readium/webpub-manifest/blob/master/schema/metadata.schema.json
    """

    title: LanguageMap
    type: str | None = Field(None, alias="@type")
    sort_as: str | None = Field(None, alias="sortAs")
    subtitle: LanguageMap | None = None
    identifier: str | None = None
    alt_identifier: list[StrOrModel[AltIdentifier]] = Field(
        default_factory=list, alias="altIdentifier"
    )

    @cached_property
    def alt_identifiers(self) -> Sequence[AltIdentifier]:
        return [
            AltIdentifier(value=alt_id) if isinstance(alt_id, str) else alt_id
            for alt_id in self.alt_identifier
        ]

    modified: AwareDatetime | None = None
    published: AwareDatetime | date | None = None
    original_published: date | None = None

    @field_validator("published", "original_published", mode="before")
    def check_year(cls: Any, value: Any) -> Any:
        """
        Format a year into a datetime object.
        """
        if isinstance(value, str) and value.isdigit() and len(value) == 4:
            year = int(value)
            cls.logger().info("Coercing year value to datetime: %r", year)
            return datetime(year, 1, 1)
        return value

    language: StrOrTuple[LanguageCode] | None = None
    original_language: StrOrTuple[LanguageCode] | None = None
    original_title: LanguageMap | None = None

    @cached_property
    def languages(self) -> Sequence[LanguageCode]:
        return obj_or_tuple_to_tuple(self.language)

    author: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def authors(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.author, Contributor)

    translator: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def translators(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.translator, Contributor)

    editor: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def editors(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.editor, Contributor)

    artist: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def artists(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.artist, Contributor)

    illustrator: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def illustrators(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.illustrator, Contributor)

    letterer: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def letterers(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.letterer, Contributor)

    penciler: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def pencilers(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.penciler, Contributor)

    colorist: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def colorists(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.colorist, Contributor)

    inker: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def inkers(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.inker, Contributor)

    narrator: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def narrators(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.narrator, Contributor)

    contributor: StrModelOrTuple[ContributorWithRole] | None = None

    @cached_property
    def contributors(self) -> Sequence[ContributorWithRole]:
        return _named_or_sequence_to_sequence(self.contributor, ContributorWithRole)

    publisher: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def publishers(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.publisher, Contributor)

    imprint: StrModelOrTuple[Contributor] | None = None

    @cached_property
    def imprints(self) -> Sequence[Contributor]:
        return _named_or_sequence_to_sequence(self.imprint, Contributor)

    subject: StrModelOrTuple[Subject] | None = None

    @cached_property
    def subjects(self) -> Sequence[Subject]:
        return _named_or_sequence_to_sequence(self.subject, Subject)

    reading_progression: Literal["ltr", "rtl"] = Field(
        "ltr", alias="readingProgression"
    )
    description: str | None = None
    duration: float | None = None
    file_size: float | None = None
    number_of_pages: PositiveInt | None = Field(None, alias="numberOfPages")

    @field_validator("duration", "file_size", mode="before")
    @classmethod
    def validate_duration(cls: Any, value: Any, info: ValidationInfo) -> Any:
        """Validate that numeric metadata is a non-negative float."""
        field_name = info.field_name
        if value is None:
            return None
        try:
            new_value = float(value)
        except (TypeError, ValueError):
            cls.logger().error("Invalid %s value: %r", field_name, value)
            return None
        if new_value < 0:
            cls.logger().error("Invalid negative %s value: %r", field_name, value)
            return None
        return new_value

    @field_validator("number_of_pages", mode="before")
    @classmethod
    def validate_number_of_pages(cls: Any, value: Any) -> Any:
        """Normalize the number_of_pages value to an integer."""
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            try:
                cls.logger().info("Coercing numberOfPages value to integer: %r", value)
                return int(value)
            except ValueError:
                pass
        cls.logger().error("Invalid numberOfPages value: %r", value)
        return None

    abridged: bool | None = None

    @field_validator("abridged", mode="before")
    @classmethod
    def validate_abridged(cls: Any, value: Any) -> Any:
        """Normalize the abridged value to a boolean."""
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in {"true", "false"}:
            cls.logger().info("Coercing abridged value to boolean: %r", value)
            return value.lower() == "true"
        cls.logger().error("Invalid abridged value: %r", value)
        return None

    belongs_to: BelongsTo | None = Field(None, alias="belongsTo")

    layout: Literal["fixed", "reflowable", "scrolled"] | None = None

    @field_validator("layout", mode="before")
    @classmethod
    def validate_layout_value(cls: Any, value: Any) -> Any:
        if value is None or (
            isinstance(value, str) and value in {"fixed", "reflowable", "scrolled"}
        ):
            return value
        cls.logger().error("Invalid layout value: %r", value)
        return None

    @field_validator("belongs_to", mode="before")
    @classmethod
    def validate_belongs_to(cls: Any, value: Any) -> Any:
        """Normalize the belongs_to value to a dictionary."""
        if isinstance(value, dict):
            return value
        cls.logger().error("Invalid belongsTo value: %r", value)
        return None

    presentation: PresentationProperties | None = Field(None, alias="presentation")

    @field_validator("presentation", mode="before")
    @classmethod
    def validate_presentation(cls: Any, value: Any) -> Any:
        """Normalize the presentation value to a dictionary."""
        if isinstance(value, dict):
            return value
        cls.logger().error("Invalid presentation value: %r", value)
        return None

    # Ellibs provides an empty list if there's no data available.
    accessibility: Accessibility | list[Any] | None = None

    @field_validator("accessibility", mode="before")
    def check_accessibility_type(cls: Any, value: Any) -> Any:
        if isinstance(value, dict):
            return Accessibility(**value)
        cls.logger().error("Invalid accessibility value: %r", value)
        return None

    award: list[str] | str | None = None

    @field_validator("award", mode="before")
    def check_award_type(cls: Any, value: Any) -> Any:
        """Normalize the award value to a list of strings."""
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return value
        if isinstance(value, str):
            cls.logger().info("Coercing award value to list: %r", value)
            return [value]
        cls.logger().error("Invalid award value: %r", value)
        return None


class LinkRelations(str, Enum):
    """
    https://readium.org/webpub-manifest/relationships.html
    """

    alternate = "alternate"
    contents = "contents"
    cover = "cover"
    manifest = "manifest"
    search = "search"
    self = "self"
