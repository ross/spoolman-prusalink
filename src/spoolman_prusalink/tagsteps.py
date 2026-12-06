"""The tag station's steps: scan, import, attach and write, with their Spoolman updates.

Each step reads the tag on the station, makes every decision, and returns a typed result
that renders its own message. A step asks its yes-or-no questions through a callable it's
given, so the command line holds only the prompts and the printing. See "What a scan leads
to", "Writing a tag" and "Importing a factory tag" in docs/nfc-tags.md.

A step lets every error through: a `ServiceError` from Spoolman or the station, an
`ImageError`, a `TagError` from the codec, and a `CannotTag`. `describe_error` says what
each means for the step. A step changes Spoolman in an order that a rerun completes after
a failure at any point.

The poll loop mustn't import this module: it needs the `station` extra's libraries.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from . import openprinttag as opt
from .conditions import UUID_FIELD_NAME
from .errors import ServiceError
from .models import Spool, SpoolDetail
from .spoolman import Spoolman, TagsUnsupported, TagTaken, normalize_uid
from .tagfields import CannotTag, tag_fields
from .tagstation import ImageError, TagReading, TagStation

# The first Spoolman whose scan creates a spool from a tag (D4).
IMPORT_VERSION = (0, 27, 1)


def _grams(value: float) -> str:
    return f"{value:g} g"


def _version_text(version: tuple[int, ...] | None) -> str:
    return "of an unknown version" if version is None else ".".join(map(str, version))


def ignored_weight_text(grams: float) -> str:
    return f"The tag's consumed weight, {_grams(grams)}, isn't usable and was ignored."


def spool_text(spool: Spool) -> str:
    """A spool as a step names it: its ID, its name, where it is, and whether it's archived."""
    where = f"at {spool.location}" if spool.location else "in no location"
    archived = ", archived" if spool.archived else ""
    return f"spool {spool.id}, {spool.name}, {where}{archived}"


def _spools_text(spools: tuple[Spool, ...]) -> str:
    return "\n".join(f"  {spool_text(s)}" for s in spools)


@dataclass(frozen=True)
class TagContents:
    """What a decoded OpenPrintTag says, as a step shows it."""

    uuid: str  # The instance UUID, lowercase and hyphenated.
    derived: bool  # Whether the UUID is derived from the chip's UID, not stored on the tag.
    brand: str | None = None
    material: str | None = None  # The material type, else its abbreviation.
    name: str | None = None
    nominal_weight: float | None = None
    actual_weight: float | None = None
    consumed_weight: float | None = None  # Only a usable one: finite and at least 0.
    ignored_weight: float | None = None  # The tag's consumed weight when it isn't usable.
    write_protection: str | None = None

    @classmethod
    def of(cls, tag: opt.Tag, uid: str) -> TagContents:
        main = tag.main
        material = main.get("material_type", main.get("material_abbreviation"))
        protection = main.get("write_protection")
        if "write_protection" in tag.invalid_main:
            # A value the decoder set aside is one the printer ignores, but the tag may mean
            # it as protection, so the station doesn't write the tag.
            protection = f"unreadable: {tag.invalid_main['write_protection']!r}"
        consumed = tag.aux.get("consumed_weight")
        usable = (
            isinstance(consumed, int | float)
            and not isinstance(consumed, bool)
            and math.isfinite(consumed)
            and consumed >= 0
        )
        return cls(
            uuid=str(opt.instance_uuid(tag, uid)),
            derived="instance_uuid" not in main,
            brand=main.get("brand_name"),
            material=None if material is None else str(material),
            name=main.get("material_name"),
            nominal_weight=main.get("nominal_netto_full_weight"),
            actual_weight=main.get("actual_netto_full_weight"),
            consumed_weight=consumed if usable else None,
            ignored_weight=None if usable or consumed is None else consumed,
            write_protection=None if protection is None else str(protection),
        )

    @property
    def protected(self) -> bool:
        """Whether the tag says its main region is write-protected."""
        return self.write_protection not in (None, "no")

    def __str__(self) -> str:
        how = "derived from the chip's UID" if self.derived else "stored on the tag"
        lines = [f"  instance UUID: {self.uuid}, {how}"]
        for label, value in (
            ("brand", self.brand),
            ("material", self.material),
            ("name", self.name),
        ):
            lines.append(f"  {label}: {value if value is not None else 'none'}")
        weights = [
            f"{_grams(w)} {kind}"
            for w, kind in ((self.nominal_weight, "nominal"), (self.actual_weight, "actual"))
            if w is not None
        ]
        lines.append(f"  full weight: {', '.join(weights) or 'none'}")
        used = self.consumed_weight
        lines.append(f"  consumed weight: {_grams(used) if used is not None else 'none'}")
        if self.ignored_weight is not None:
            lines.append(f"  {ignored_weight_text(self.ignored_weight)}")
        if self.protected:
            lines.append(f"  write protection: {self.write_protection}")
        return "\n".join(lines)


# Questions


@dataclass(frozen=True)
class AttachTag:
    """Whether to attach a tag to a spool: store the tag's UUID on it, in place of `old`
    if it has one (D16). `linked` says that Spoolman links the tag's UID to the spool."""

    uid: str
    spool: Spool
    new: str
    old: str | None
    linked: bool

    def __str__(self) -> str:
        head = (
            f"Spoolman links tag {self.uid} to {spool_text(self.spool)}."
            if self.linked
            else f"Attach tag {self.uid} to {spool_text(self.spool)}."
        )
        if self.old is None:
            return f"{head}\nStore the tag's instance UUID {self.new} on the spool?"
        return (
            f"{head}\nThe spool's instance UUID is {self.old}.\n"
            f"Replace it with the tag's, {self.new}?"
        )


@dataclass(frozen=True)
class SetUsedWeight:
    """Whether to set a spool's used weight, which is 0, to the tag's consumed weight."""

    spool_id: int
    grams: float

    def __str__(self) -> str:
        return (
            f"Spool {self.spool_id}'s used weight is 0 g, and the tag's consumed weight is "
            f"{_grams(self.grams)}.\nSet the spool's used weight to {_grams(self.grams)}?"
        )


@dataclass(frozen=True)
class Overwrite:
    """Whether to write over a tag that isn't blank. `contents` is None for a tag that
    doesn't decode, and `reason` says why."""

    uid: str
    spool_id: int
    contents: TagContents | None
    reason: str | None = None

    def __str__(self) -> str:
        if self.contents is None:
            what = "It isn't an OpenPrintTag" + (f": {self.reason}." if self.reason else ".")
        else:
            what = f"It's an OpenPrintTag:\n{self.contents}"
        return f"Tag {self.uid} isn't blank. {what}\nWrite spool {self.spool_id} over it?"


Question = AttachTag | SetUsedWeight | Overwrite
Ask = Callable[[Question], bool]


# Results


class Link(Enum):
    """What happened to the chip's UID in Spoolman."""

    LINKED = "linked the tag's UID to the spool"
    ALREADY = "the spool already had the tag's UID"
    SKIPPED = "skipped linking the tag's UID: Spoolman is older than 0.27.0, which has tags"


@dataclass(frozen=True)
class NoTag:
    """There's no tag on the reader. `required` when the command needs one."""

    required: bool = True

    @property
    def ok(self) -> bool:
        return not self.required

    def __str__(self) -> str:
        return "No tag on the reader."


@dataclass(frozen=True)
class NotOpenPrintTag:
    """The tag is blank, or holds something that isn't an OpenPrintTag."""

    uid: str
    blank: bool
    reason: str | None  # Why it doesn't decode, when it isn't blank.
    required: bool = True  # Whether the command needs an OpenPrintTag.

    @property
    def ok(self) -> bool:
        return not self.required

    def __str__(self) -> str:
        if self.blank:
            return f"Tag {self.uid} is blank. `write SPOOL` can write it."
        return (
            f"Tag {self.uid} isn't an OpenPrintTag: {self.reason}.\n"
            "`write SPOOL --overwrite` can write over it."
        )


@dataclass(frozen=True)
class Known:
    """Scan: spools in Spoolman have the tag's instance UUID. More than one is an error."""

    uid: str
    contents: TagContents
    spools: tuple[Spool, ...]

    @property
    def ok(self) -> bool:
        return len(self.spools) == 1

    def __str__(self) -> str:
        if self.ok:
            return f"Tag {self.uid} is {spool_text(self.spools[0])}."
        return (
            f"Tag {self.uid}'s instance UUID {self.contents.uuid} is on {len(self.spools)} "
            f"spools:\n{_spools_text(self.spools)}\n"
            "Clear it from every spool but the tag's own in Spoolman."
        )


@dataclass(frozen=True)
class Unknown:
    """Scan: an OpenPrintTag whose instance UUID no spool in Spoolman has."""

    uid: str
    contents: TagContents
    ok = True

    def __str__(self) -> str:
        return (
            f"Tag {self.uid} is an OpenPrintTag that no spool in Spoolman has:\n"
            f"{self.contents}\n"
            "`import` adds it as a new spool. `attach SPOOL` gives it to a spool already in "
            "Spoolman."
        )


@dataclass(frozen=True)
class ImportUnsupported:
    """Import: Spoolman is older than 0.27.1, or ignored the request to create a spool."""

    version: tuple[int, ...] | None
    ok = False

    def __str__(self) -> str:
        need = ".".join(map(str, IMPORT_VERSION))
        return (
            f"Spoolman {_version_text(self.version)} can't create a spool from a tag. "
            f"An import needs Spoolman {need} or later. `attach SPOOL` works on this Spoolman."
        )


@dataclass(frozen=True)
class AlreadyImported:
    """Import: spools in Spoolman already have the tag's instance UUID, so nothing's
    imported. One spool is a finished import; more than one is an error."""

    uid: str
    uuid: str
    spools: tuple[Spool, ...]

    @property
    def ok(self) -> bool:
        return len(self.spools) == 1

    def __str__(self) -> str:
        if self.ok:
            return f"Tag {self.uid} is already {spool_text(self.spools[0])}. Nothing changed."
        return (
            f"Tag {self.uid}'s instance UUID {self.uuid} is on {len(self.spools)} spools:\n"
            f"{_spools_text(self.spools)}\n"
            "Nothing changed. Clear it from every spool but the tag's own in Spoolman."
        )


@dataclass(frozen=True)
class Created:
    """Import: Spoolman created the spool and linked the UID; the step set the used weight,
    if the tag has one, and stored the instance UUID."""

    uid: str
    spool_id: int
    uuid: str
    used_weight: float | None
    ignored_weight: float | None = None  # The tag's consumed weight, when it isn't usable.
    ok = True

    def __str__(self) -> str:
        lines = [f"Spoolman created spool {self.spool_id} for tag {self.uid} and linked the tag."]
        if self.used_weight is not None:
            lines.append(f"Set its used weight to {_grams(self.used_weight)}, from the tag.")
        if self.ignored_weight is not None:
            lines.append(ignored_weight_text(self.ignored_weight))
        lines.append(f"Stored instance UUID {self.uuid} on it.")
        return "\n".join(lines)


@dataclass(frozen=True)
class HeldByFilament:
    """Import: Spoolman links the tag's UID to a filament, not a spool."""

    uid: str
    filament_id: int
    ok = False

    def __str__(self) -> str:
        return (
            f"Spoolman links tag {self.uid} to filament {self.filament_id}, so it created no "
            "spool. Unlink the tag from the filament in Spoolman to import it."
        )


@dataclass(frozen=True)
class NotCreated:
    """Import: Spoolman created nothing for the tag."""

    uid: str
    # Whether Spoolman's answer has the decoded fields. Spoolman clears them when it
    # refuses the tag's values, so only a tag that isn't for FFF filament keeps them.
    decoded: bool
    ok = False

    def __str__(self) -> str:
        why = (
            "It read the tag, which isn't for FFF filament."
            if self.decoded
            else "It couldn't read the tag's payload, or it refused the tag's values."
        )
        return (
            f"Spoolman created no spool for tag {self.uid}. {why} No spool was created or changed."
        )


@dataclass(frozen=True)
class NoSuchSpool:
    spool_id: int
    ok = False

    def __str__(self) -> str:
        return f"Spoolman has no spool {self.spool_id}. No spool or tag was changed."


@dataclass(frozen=True)
class UuidTaken:
    """Attach: other spools have the tag's instance UUID."""

    uid: str
    uuid: str
    spools: tuple[Spool, ...]
    ok = False

    def __str__(self) -> str:
        return (
            f"Tag {self.uid}'s instance UUID {self.uuid} is already on:\n"
            f"{_spools_text(self.spools)}\n"
            "Nothing changed. Clear it from that spool in Spoolman first, or scan the tag to "
            "see its spool."
        )


@dataclass(frozen=True)
class TagHeld:
    """Spoolman links the tag's UID to another spool or a filament. `written` says
    whether the step had already written the tag."""

    uid: str
    spool_id: int | None
    filament_id: int | None
    written: bool = False
    ok = False

    def __str__(self) -> str:
        if self.spool_id is not None:
            holder = f"spool {self.spool_id}"
        elif self.filament_id is not None:
            holder = f"filament {self.filament_id}"
        else:
            holder = "something else"
        done = (
            "The tag is written, but its UID isn't linked." if self.written else "Nothing changed."
        )
        return (
            f"Spoolman links tag {self.uid} to {holder}. {done} Unlink it there in Spoolman, "
            "then run this again."
        )


@dataclass(frozen=True)
class Declined:
    """The answer to `question` was no, so the step changed nothing."""

    question: Question
    ok = False

    def __str__(self) -> str:
        return "Declined. No spool or tag was changed."


@dataclass(frozen=True)
class Attached:
    """Attach, or an import of a tag whose UID Spoolman already links to a spool."""

    uid: str
    spool_id: int
    uuid: str
    replaced: str | None  # The UUID the spool had before, if a different one.
    stored: bool  # False when the spool already had the tag's UUID.
    link: Link
    used_weight: float | None = None  # The used weight set from the tag, if it was.
    ignored_weight: float | None = None  # The tag's consumed weight, when it isn't usable.
    ok = True

    def __str__(self) -> str:
        lines = [f"Tag {self.uid} is now spool {self.spool_id}: {self.link.value}."]
        if not self.stored:
            lines.append(f"The spool already had instance UUID {self.uuid}.")
        elif self.replaced is not None:
            lines.append(f"Replaced instance UUID {self.replaced} with {self.uuid}.")
        else:
            lines.append(f"Stored instance UUID {self.uuid} on it.")
        if self.used_weight is not None:
            lines.append(f"Set its used weight to {_grams(self.used_weight)}, from the tag.")
        if self.ignored_weight is not None:
            lines.append(ignored_weight_text(self.ignored_weight))
        return "\n".join(lines)


@dataclass(frozen=True)
class NotBlank:
    """Write: the tag isn't blank, and the command doesn't allow an overwrite."""

    uid: str
    contents: TagContents | None  # None for a tag that isn't an OpenPrintTag.
    ok = False

    def __str__(self) -> str:
        what = "isn't an OpenPrintTag" if self.contents is None else "is an OpenPrintTag"
        return (
            f"Tag {self.uid} isn't blank: it {what}. Nothing changed. Pass --overwrite to "
            "write over it."
        )


@dataclass(frozen=True)
class WriteProtected:
    """Write: the tag says its main region is write-protected."""

    uid: str
    contents: TagContents
    ok = False

    def __str__(self) -> str:
        return (
            f"Tag {self.uid} is write-protected ({self.contents.write_protection}), so the "
            "station doesn't write it. Nothing changed."
        )


@dataclass(frozen=True)
class Written:
    """Write: the tag holds the spool's image, read back, and its UID is linked."""

    uid: str
    spool_id: int
    uuid: str
    minted: bool  # Whether the step gave the spool its instance UUID.
    consumed_weight: float | None
    wrote: bool  # False when the tag already held the image.
    link: Link
    ok = True

    def __str__(self) -> str:
        lines = []
        if self.minted:
            lines.append(f"Gave spool {self.spool_id} instance UUID {self.uuid}.")
        if self.wrote:
            lines.append(f"Wrote spool {self.spool_id} to tag {self.uid} and read it back.")
        else:
            lines.append(f"Tag {self.uid} already holds spool {self.spool_id}'s image.")
        used = self.consumed_weight
        lines.append(
            f"Its consumed weight is {_grams(used)}."
            if used is not None
            else "It has no consumed weight: the spool has no used weight in Spoolman."
        )
        lines.append(f"Spoolman: {self.link.value}.")
        return "\n".join(lines)


ScanResult = NoTag | NotOpenPrintTag | Known | Unknown
ImportResult = (
    NoTag
    | NotOpenPrintTag
    | ImportUnsupported
    | AlreadyImported
    | Created
    | HeldByFilament
    | NotCreated
    | Declined
    | Attached
)
AttachResult = NoTag | NotOpenPrintTag | NoSuchSpool | UuidTaken | TagHeld | Declined | Attached
WriteResult = NoTag | NoSuchSpool | TagHeld | NotBlank | WriteProtected | Declined | Written


def describe_error(error: Exception) -> str:
    """What an error from a step means, for the command line."""
    if isinstance(error, CannotTag):
        problems = "\n".join(f"  - {p}" for p in error.problems)
        return (
            f"Spool {error.spool_id} can't be written to a tag. Nothing changed. Fix these "
            f"in Spoolman:\n{problems}"
        )
    if isinstance(error, opt.TagError):
        return f"The tag's image can't be made: {error}. Nothing was written to the tag."
    if isinstance(error, ImageError):
        return f"The station refused the image: {error}. Nothing was written to the tag."
    if isinstance(error, ServiceError):
        return f"{type(error).__name__}: {error}\nRun the command again once that's fixed."
    raise TypeError(f"not an error a step raises: {error!r}")


# The steps


@dataclass(frozen=True)
class _Read:
    """The tag on the reader, decoded where it can be."""

    reading: TagReading
    tag: opt.Tag | None
    reason: str | None  # Why it doesn't decode.

    @property
    def blank(self) -> bool:
        return not any(self.reading.memory)

    @property
    def uid(self) -> str:
        return self.reading.uid


class TagSteps:
    """The tag station's steps over a station and a Spoolman.

    The Spoolman client must have a `uuid_field`. `ask` answers each question; the steps
    never prompt or print themselves.
    """

    def __init__(self, station: TagStation, spoolman: Spoolman, ask: Ask) -> None:
        if not spoolman.uuid_field:
            raise ValueError("the tag station's steps need a Spoolman client with a uuid_field")
        self._station = station
        self._spoolman = spoolman
        self._key: str = spoolman.uuid_field
        self._ask = ask

    async def scan(self) -> ScanResult:
        """Say what the tag on the reader is in Spoolman. Changes nothing.

        It doesn't use Spoolman's scan route, which registers a reader and announces the
        scan.
        """
        read = await self._read()
        if read is None:
            return NoTag(required=False)
        if read.tag is None:
            return NotOpenPrintTag(read.uid, read.blank, read.reason, required=False)
        contents = TagContents.of(read.tag, read.uid)
        spools = await self._spoolman.spools_with_uuid(contents.uuid)
        if spools:
            return Known(read.uid, contents, tuple(spools))
        return Unknown(read.uid, contents)

    async def import_tag(self) -> ImportResult:
        """Add the tag's spool to Spoolman: Spoolman creates it, then the step sets its used
        weight and stores its instance UUID.

        A tag whose UID Spoolman already links to a spool offers to attach the tag to that
        spool instead, which is how a rerun finishes an import that stopped.
        """
        read = await self._read()
        if read is None:
            return NoTag()
        if read.tag is None:
            return NotOpenPrintTag(read.uid, read.blank, read.reason)
        contents = TagContents.of(read.tag, read.uid)
        version = await self._spoolman.version()
        if version is not None and version < IMPORT_VERSION:
            return ImportUnsupported(version)
        # Spoolman's create doesn't look for the UUID, so a spool that has it, archived
        # or not, would get a twin.
        spools = await self._spoolman.spools_with_uuid(contents.uuid)
        if spools:
            return AlreadyImported(read.uid, contents.uuid, tuple(spools))
        # Before the create, so a field that can't be set up stops the import with nothing
        # changed.
        await self._spoolman.ensure_field(self._key, UUID_FIELD_NAME)
        answer = await self._spoolman.scan_tag(read.uid, read.reading.memory, create=True)
        if answer.created is None:  # A Spoolman that ignores `create`.
            return ImportUnsupported(version)
        if answer.created:
            assert answer.spool_id is not None
            used = contents.consumed_weight
            if used is not None:
                await self._spoolman.set_used_weight(answer.spool_id, used)
            await self._spoolman.set_extra(answer.spool_id, self._key, contents.uuid)
            return Created(read.uid, answer.spool_id, contents.uuid, used, contents.ignored_weight)
        if answer.spool_id is not None:
            return await self._attach_linked(read.uid, answer.spool_id, contents)
        if answer.filament_id is not None:
            return HeldByFilament(read.uid, answer.filament_id)
        return NotCreated(read.uid, answer.decoded)

    async def _attach_linked(
        self, uid: str, spool_id: int, contents: TagContents
    ) -> Declined | Attached | NoSuchSpool:
        """Import, for a UID that Spoolman links to a spool: a spool linked by hand, or an
        import that stopped after the create. The two look the same."""
        detail = await self._spoolman.detail(spool_id)
        if detail is None:  # Deleted since the scan.
            return NoSuchSpool(spool_id)
        spool = detail.spool
        old = spool.instance_uuid
        question = AttachTag(uid, spool, contents.uuid, old, linked=True)
        if not self._ask(question):
            return Declined(question)
        weight = None
        used = contents.consumed_weight
        if old is None and spool.used_weight == 0 and used is not None:
            offer = SetUsedWeight(spool_id, used)
            if self._ask(offer):
                await self._spoolman.set_used_weight(spool_id, used)
                weight = used
        await self._spoolman.set_extra(spool_id, self._key, contents.uuid)
        return Attached(
            uid, spool_id, contents.uuid, old, True, Link.ALREADY, weight, contents.ignored_weight
        )

    async def attach(self, spool_id: int) -> AttachResult:
        """Give a spool already in Spoolman the tag: link its UID, then store its instance
        UUID. Replacing a different UUID asks first (D16)."""
        read = await self._read()
        if read is None:
            return NoTag()
        if read.tag is None:
            return NotOpenPrintTag(read.uid, read.blank, read.reason)
        contents = TagContents.of(read.tag, read.uid)
        detail = await self._spoolman.detail(spool_id)
        if detail is None:
            return NoSuchSpool(spool_id)
        others = [
            s for s in await self._spoolman.spools_with_uuid(contents.uuid) if s.id != spool_id
        ]
        if others:
            return UuidTaken(read.uid, contents.uuid, tuple(others))
        holder = await self._holder(read.uid, spool_id)
        if holder is not None:
            return holder
        spool = detail.spool
        old = spool.instance_uuid
        same = old is not None and old.lower() == contents.uuid
        if old is not None and not same:
            question = AttachTag(read.uid, spool, contents.uuid, old, linked=False)
            if not self._ask(question):
                return Declined(question)
        link = await self._link(read.uid, spool_id, detail.tag_uids)
        if isinstance(link, TagHeld):
            return link
        if not same:
            await self._spoolman.ensure_field(self._key, UUID_FIELD_NAME)
            await self._spoolman.set_extra(spool_id, self._key, contents.uuid)
        return Attached(read.uid, spool_id, contents.uuid, None if same else old, not same, link)

    async def write(self, spool_id: int, *, overwrite: bool = False) -> WriteResult:
        """Write a spool to the tag, in the steps of "Writing a tag" in docs/nfc-tags.md.

        A tag that isn't blank is written only with `overwrite`, and then only after a
        question that shows what's on it. A tag that already holds the spool's image, byte
        for byte, isn't written again, so a rerun after a failed link only links. A tag
        that decodes and says it's write-protected is never written. Every check and the
        question come before the first change.
        """
        read = await self._read()
        if read is None:
            return NoTag()
        contents = None if read.tag is None else TagContents.of(read.tag, read.uid)
        if contents is not None and contents.protected:
            return WriteProtected(read.uid, contents)
        detail = await self._spoolman.detail(spool_id)
        if detail is None:
            return NoSuchSpool(spool_id)
        holder = await self._holder(read.uid, spool_id)
        if holder is not None:
            return holder
        stored = detail.spool.instance_uuid
        value = _fields_uuid(detail, stored)
        main, aux = tag_fields(detail, value)
        image = opt.encode(main, aux)
        # Writing the bytes the tag already holds overwrites nothing.
        same = read.reading.memory[: len(image)] == image
        if not read.blank and not same:
            if not overwrite:
                return NotBlank(read.uid, contents)
            question = Overwrite(read.uid, spool_id, contents, read.reason)
            if not self._ask(question):
                return Declined(question)
        # The UUID goes on the spool first, so a tag never carries a UUID Spoolman lacks.
        if stored is None:
            await self._spoolman.ensure_field(self._key, UUID_FIELD_NAME)
            await self._spoolman.set_extra(spool_id, self._key, str(value))
        if not same:
            await self._station.write_image(read.uid, image)
        link = await self._link(read.uid, spool_id, detail.tag_uids)
        if isinstance(link, TagHeld):
            return TagHeld(link.uid, link.spool_id, link.filament_id, written=True)
        return Written(
            read.uid,
            spool_id,
            str(value),
            minted=stored is None,
            consumed_weight=aux.get("consumed_weight"),
            wrote=not same,
            link=link,
        )

    async def _read(self) -> _Read | None:
        reading = await self._station.read()
        if reading is None:
            return None
        try:
            return _Read(reading, opt.decode(reading.memory), None)
        except opt.TagError as e:
            return _Read(reading, None, str(e))

    async def _holder(self, uid: str, spool_id: int) -> TagHeld | None:
        """A `TagHeld` if another spool or a filament holds the UID, checked before any
        change. A Spoolman without tags holds nothing."""
        holder, filament_id = await self._spoolman.tag_holder(uid)
        if filament_id is not None or holder not in (None, spool_id):
            return TagHeld(uid, holder, filament_id)
        return None

    async def _link(self, uid: str, spool_id: int, linked: tuple[str, ...]) -> Link | TagHeld:
        if normalize_uid(uid) in linked:
            return Link.ALREADY
        try:
            await self._spoolman.link_tag(spool_id, uid, "openprinttag")
        except TagsUnsupported:
            return Link.SKIPPED
        except TagTaken as e:  # Taken since `_holder` looked.
            return TagHeld(uid, e.spool_id, e.filament_id)
        return Link.LINKED


def _fields_uuid(detail: SpoolDetail, stored: str | None) -> uuid.UUID:
    """The spool's instance UUID, or a new one for a spool that has none (D3).

    Raises `CannotTag` for a stored value that isn't a UUID, with every other problem the
    spool's tag has.
    """
    if stored is None:
        return uuid.uuid4()
    try:
        return uuid.UUID(stored)
    except ValueError:
        problem = (
            f"its instance UUID, {stored!r}, isn't a UUID; clear it in Spoolman, or set it to "
            "the UUID the spool's tag carries"
        )
    try:
        tag_fields(detail, uuid.uuid4())
    except CannotTag as e:
        raise CannotTag(detail.spool.id, [problem, *e.problems]) from None
    raise CannotTag(detail.spool.id, [problem])
