"""The tag station's steps: scan, import, attach and write, over a fake station and a fake
Spoolman, with a scripted answer to each question."""

from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path

import httpx
import pytest
from harness import FakeSpoolman, spool
from tagstation_fake import UID, FakeStation

from spoolman_prusalink import openprinttag as opt
from spoolman_prusalink.errors import BadAnswer, Rejected, Unreachable
from spoolman_prusalink.spoolman import FieldTypeError, Spoolman
from spoolman_prusalink.tagfields import CannotTag
from spoolman_prusalink.tagstation import ImageError, TagStation
from spoolman_prusalink.tagsteps import (
    AlreadyImported,
    Attached,
    AttachTag,
    Created,
    Declined,
    HeldByFilament,
    ImportUnsupported,
    Known,
    Link,
    NoSuchSpool,
    NoTag,
    NotBlank,
    NotCreated,
    NotOpenPrintTag,
    Overwrite,
    SetUsedWeight,
    TagContents,
    TagHeld,
    TagSteps,
    Unknown,
    UuidTaken,
    WriteProtected,
    Written,
    describe_error,
    spool_text,
)

ROOT = Path(__file__).resolve().parents[1]
FACTORY = (ROOT / "tests" / "fixtures" / "prusament-factory-tag.bin").read_bytes()
KEY = "px7tsbK3C7bpXHr2OevEV2ZMg/FsNBw2+O2gNPbXqAU="
FIELD = "instance_uuid"
NORMAL_UID = UID.replace("-", "")
# The factory tag stores no instance UUID, so the printer derives it from the chip's UID.
DERIVED = str(opt.derive_instance_uuid(UID))
OTHER = "0c6b9a4e-58b4-4d39-9d0e-3c6f0e0b2a17"
BLANK = bytes(8)
NOT_A_TAG = b"\xe1\x40\x27\x01\x03\x00\xfe"


class Answers:
    """Answers each question with the next of `answers`, and records the questions."""

    def __init__(self, *answers: bool) -> None:
        self.answers = list(answers)
        self.questions: list = []

    def __call__(self, question) -> bool:
        self.questions.append(question)
        assert self.answers, f"not expected: {question}"
        return self.answers.pop(0)


class Rig:
    """A fake station and a fake Spoolman, with the steps over both."""

    def __init__(self, memory: bytes | None, spools=(), *answers: bool, handle=None) -> None:
        self.station = FakeStation(memory)
        self.fake = FakeSpoolman(list(spools))
        self.fake.strict_extra = True  # Spoolman refuses a field that isn't registered.
        self.ask = Answers(*answers)
        client = TagStation(
            "tag-station.local",
            KEY,
            client=self.station,
            sleep=self.station.sleep,
            clock=self.station.monotonic,
        )
        transport = httpx.MockTransport(handle or (lambda request: self.fake.handle(request)))
        self.spoolman = Spoolman("http://spoolman", uuid_field=FIELD, transport=transport)
        self.steps = TagSteps(client, self.spoolman, self.ask)

    def uuid(self, spool_id: int) -> str | None:
        raw = self.fake.spools[spool_id].get("extra", {}).get(FIELD)
        return None if raw is None else json.loads(raw)

    def register(self) -> None:
        self.fake.fields.append({"key": FIELD, "name": "Instance UUID", "field_type": "text"})

    @property
    def changes(self) -> list:
        """What the steps changed in Spoolman and on the tag."""
        return [w for w in self.fake.writes if w[0] != "field"] + self.station.writes


def with_uuid(data: dict, value: str) -> dict:
    data.setdefault("extra", {})[FIELD] = json.dumps(value)
    return data


def writable(id: int = 7, **fields) -> dict:
    """A spool with every field a tag needs, in no location."""
    data = spool(id, location=None)
    data.update(used_weight=12.5, initial_weight=1010.0, spool_weight=190.0)
    data["filament"].update(
        name="Galaxy Black",
        vendor={"id": 3, "name": "Prusament"},
        weight=1000.0,
        article_number="8594173675100",
    )
    data.update(fields)
    return data


def image(consumed: float | None = None, instance: str | None = None, **main) -> bytes:
    """An OpenPrintTag image, by default with no instance UUID and no consumed weight."""
    fields = {"material_class": "FFF", "brand_name": "Acme", "material_type": "PLA", **main}
    if instance is not None:
        fields["instance_uuid"] = uuid.UUID(instance)
    return opt.encode(fields, {} if consumed is None else {"consumed_weight": consumed})


def bent(half: str, **main) -> bytes:
    """An image whose aux consumed weight, 1.5 g, is replaced by the half float `half`."""
    good = image(consumed=1.5, **main)
    old = bytes.fromhex("f93e00")
    assert good.count(old) == 1
    return good.replace(old, bytes.fromhex("f9" + half))


def with_protection(value: str, **main) -> bytes:
    """An image whose write protection is the raw CBOR value `value`."""
    good = image(write_protection="irreversible", **main)
    assert good.count(bytes.fromhex("0d01")) == 1
    return good.replace(bytes.fromhex("0d01"), bytes.fromhex("0d" + value))


UNUSABLE = [("nan", "7e00", "nan g"), ("infinity", "7c00", "inf g"), ("negative", "bc00", "-1 g")]


# TagSteps


def test_the_steps_need_the_uuid_field():
    with pytest.raises(ValueError, match="uuid_field"):
        TagSteps(None, Spoolman("http://spoolman"), Answers())  # type: ignore[arg-type]


# scan


async def test_scan_with_no_tag():
    rig = Rig(None)
    result = await rig.steps.scan()
    assert result == NoTag(required=False)
    assert result.ok
    assert str(result) == "No tag on the reader."


async def test_scan_of_a_blank_tag_says_write_can_write_it():
    result = await Rig(BLANK).steps.scan()
    assert result == NotOpenPrintTag(UID, True, result.reason, required=False)
    assert result.ok
    assert str(result) == f"Tag {UID} is blank. `write SPOOL` can write it."


async def test_scan_of_a_tag_that_is_not_an_openprinttag():
    result = await Rig(b"\xe1\x40\x27\x01\x03\x00\xfe").steps.scan()
    assert isinstance(result, NotOpenPrintTag)
    assert (result.blank, result.ok) == (False, True)
    assert "has no NDEF message" not in str(result)
    assert "isn't an OpenPrintTag: the NDEF message has no" in str(result)
    assert "`write SPOOL --overwrite`" in str(result)


async def test_scan_of_a_tag_spoolman_lacks_offers_import_and_attach():
    rig = Rig(FACTORY, [with_uuid(spool(7), OTHER)])
    result = await rig.steps.scan()
    assert isinstance(result, Unknown)
    assert result.ok
    contents = result.contents
    assert (contents.uuid, contents.derived) == (DERIVED, True)
    assert (contents.brand, contents.material, contents.name) == (
        "Prusament",
        "PLA",
        "PLA Prusa Galaxy Black",
    )
    assert (contents.nominal_weight, contents.actual_weight) == (1000, 1074)
    assert contents.consumed_weight is None
    text = str(result)
    assert f"  instance UUID: {DERIVED}, derived from the chip's UID" in text
    assert "  full weight: 1000 g nominal, 1074 g actual" in text
    assert "  consumed weight: none" in text
    assert "`import` adds it" in text and "`attach SPOOL` gives it" in text
    # Spoolman's scan route registers a reader and announces the scan, so it isn't used.
    assert rig.fake.scans == [] and rig.changes == []


async def test_scan_finds_the_spool_archived_or_not():
    archived = {**with_uuid(spool(7), DERIVED.upper()), "archived": True}
    result = await Rig(FACTORY, [archived, spool(8)]).steps.scan()
    assert isinstance(result, Known)
    assert result.ok
    assert [s.id for s in result.spools] == [7]
    assert str(result).startswith(f"Tag {UID} is spool 7, ")
    assert str(result).endswith(", at Core One L+, archived.")


async def test_scan_of_a_uuid_on_two_spools_is_an_error_naming_both():
    spools = [with_uuid(spool(7), DERIVED), with_uuid(spool(8, location=None), DERIVED)]
    result = await Rig(FACTORY, spools).steps.scan()
    assert isinstance(result, Known)
    assert not result.ok
    text = str(result)
    assert f"instance UUID {DERIVED} is on 2 spools" in text
    assert "  spool 7, Grey, at Core One L+\n  spool 8, Grey, in no location\n" in text


# import


async def test_import_creates_the_spool_then_sets_its_used_weight_and_uuid():
    rig = Rig(image(consumed=123.5))
    result = await rig.steps.import_tag()
    assert result == Created(UID, 1, DERIVED, 123.5)
    assert result.ok
    assert rig.fake.spools[1]["used_weight"] == 123.5
    assert rig.uuid(1) == DERIVED
    assert rig.fake.writes == [
        ("field", f"/api/v1/field/spool/{FIELD}"),
        ("created", 1, NORMAL_UID),
        ("used_weight", 1, 123.5),
        ("patch", 1),
    ]
    assert rig.fake.scans[0]["create"] is True
    assert str(result) == (
        f"Spoolman created spool 1 for tag {UID} and linked the tag.\n"
        "Set its used weight to 123.5 g, from the tag.\n"
        f"Stored instance UUID {DERIVED} on it."
    )
    assert rig.station.writes == []  # An import never writes the tag.


async def test_import_of_a_tag_with_no_consumed_weight_leaves_the_used_weight():
    rig = Rig(FACTORY)
    result = await rig.steps.import_tag()
    assert result == Created(UID, 1, DERIVED, None)
    assert "used weight" not in str(result)
    assert [w[0] for w in rig.fake.writes] == ["field", "created", "patch"]


async def test_import_stores_the_uuid_the_tag_stores():
    rig = Rig(image(instance=OTHER))
    assert await rig.steps.import_tag() == Created(UID, 1, OTHER, None)
    assert rig.uuid(1) == OTHER


@pytest.mark.parametrize("version", ["0.27.0", "0.26.1"])
async def test_import_refuses_before_spoolman_0_27_1(version):
    rig = Rig(FACTORY)
    rig.fake.version = version
    result = await rig.steps.import_tag()
    assert result == ImportUnsupported(tuple(int(n) for n in version.split(".")))
    assert not result.ok
    assert str(result).startswith(f"Spoolman {version} can't create a spool from a tag.")
    assert "needs Spoolman 0.27.1 or later" in str(result)
    assert rig.fake.scans == [] and rig.fake.writes == []


async def test_import_on_a_spoolman_of_unknown_version_lets_the_scan_decide():
    """`created` None means Spoolman ignored `create`: an older Spoolman after all."""
    rig = Rig(FACTORY)
    rig.fake.version = "0.27.0"

    def handle(request):
        if request.url.path == "/api/v1/info":
            return httpx.Response(200, json={"version": "unknown"})
        return rig.fake.handle(request)

    rig.spoolman._client._transport = httpx.MockTransport(handle)
    result = await rig.steps.import_tag()
    assert result == ImportUnsupported(None)
    assert str(result).startswith("Spoolman of an unknown version can't")
    assert len(rig.fake.scans) == 1 and rig.fake.spools == {}


async def test_import_on_a_spoolman_of_unknown_version_that_creates():
    rig = Rig(FACTORY)
    rig.fake.version = "unknown"  # The fake takes it for the newest.
    assert await rig.steps.import_tag() == Created(UID, 1, DERIVED, None)


async def test_import_of_a_tag_a_spool_has_already_changes_nothing():
    rig = Rig(FACTORY, [{**with_uuid(spool(7), DERIVED), "archived": True}])
    result = await rig.steps.import_tag()
    assert isinstance(result, AlreadyImported)
    assert result.ok
    assert str(result) == f"Tag {UID} is already {spool_text(result.spools[0])}. Nothing changed."
    assert rig.fake.scans == [] and rig.fake.writes == []


async def test_import_of_a_uuid_on_two_spools_is_an_error():
    rig = Rig(FACTORY, [with_uuid(spool(7), DERIVED), with_uuid(spool(8), DERIVED)])
    result = await rig.steps.import_tag()
    assert isinstance(result, AlreadyImported)
    assert not result.ok
    assert "is on 2 spools" in str(result) and "Nothing changed." in str(result)
    assert rig.fake.scans == []


@pytest.mark.parametrize(("name", "half", "grams"), UNUSABLE)
async def test_import_ignores_a_consumed_weight_that_is_not_usable(name, half, grams):
    rig = Rig(bent(half))
    result = await rig.steps.import_tag()
    assert isinstance(result, Created) and result.ok
    assert result.used_weight is None
    assert f"The tag's consumed weight, {grams}, isn't usable and was ignored." in str(result)
    assert rig.fake.spools[1]["used_weight"] == 0.0
    assert rig.uuid(1) == DERIVED
    assert [w[0] for w in rig.fake.writes] == ["field", "created", "patch"]


@pytest.mark.parametrize(("name", "half", "grams"), UNUSABLE)
async def test_import_of_a_linked_spool_ignores_a_consumed_weight_that_is_not_usable(
    name, half, grams
):
    rig = Rig(bent(half), [linked(7)], True)
    rig.register()
    result = await rig.steps.import_tag()
    assert isinstance(result, Attached) and result.used_weight is None
    assert len(rig.ask.questions) == 1  # The weight isn't offered.
    assert f"The tag's consumed weight, {grams}, isn't usable and was ignored." in str(result)
    assert rig.uuid(7) == DERIVED


@pytest.mark.parametrize(("name", "half", "grams"), UNUSABLE)
async def test_scan_says_a_consumed_weight_that_is_not_usable_was_ignored(name, half, grams):
    rig = Rig(bent(half))
    result = await rig.steps.scan()
    assert isinstance(result, Unknown)
    assert result.contents.consumed_weight is None
    assert "  consumed weight: none\n" in str(result)
    assert f"  The tag's consumed weight, {grams}, isn't usable and was ignored." in str(result)


async def test_a_usable_consumed_weight_is_kept_and_zero_is_usable():
    rig = Rig(image(consumed=0.0))
    result = await rig.steps.import_tag()
    assert result == Created(UID, 1, DERIVED, 0.0)
    assert "ignored" not in str(result)


def linked(id: int, used: float = 0.0, instance: str | None = None) -> dict:
    """A spool that Spoolman links the station's tag to."""
    data = spool(id)
    data["used_weight"] = used
    data["tags"] = [{"uid": NORMAL_UID}]
    return with_uuid(data, instance) if instance else data


async def test_import_of_a_linked_spool_attaches_and_offers_the_tags_weight():
    rig = Rig(image(consumed=40.0), [linked(7)], True, True)
    rig.register()
    result = await rig.steps.import_tag()
    assert result == Attached(UID, 7, DERIVED, None, True, Link.ALREADY, 40.0)
    assert result.ok
    attach, offer = rig.ask.questions
    assert attach == AttachTag(UID, attach.spool, DERIVED, None, linked=True)
    assert str(attach) == (
        f"Spoolman links tag {UID} to spool 7, Grey, at Core One L+.\n"
        f"Store the tag's instance UUID {DERIVED} on the spool?"
    )
    assert offer == SetUsedWeight(7, 40.0)
    assert str(offer) == (
        "Spool 7's used weight is 0 g, and the tag's consumed weight is 40 g.\n"
        "Set the spool's used weight to 40 g?"
    )
    assert rig.fake.spools[7]["used_weight"] == 40.0
    assert rig.uuid(7) == DERIVED
    assert str(result) == (
        f"Tag {UID} is now spool 7: the spool already had the tag's UID.\n"
        f"Stored instance UUID {DERIVED} on it.\n"
        "Set its used weight to 40 g, from the tag."
    )


async def test_import_of_a_linked_spool_with_the_weight_declined():
    rig = Rig(image(consumed=40.0), [linked(7)], True, False)
    rig.register()
    result = await rig.steps.import_tag()
    assert result == Attached(UID, 7, DERIVED, None, True, Link.ALREADY, None)
    assert rig.fake.spools[7]["used_weight"] == 0.0
    assert rig.uuid(7) == DERIVED


async def test_import_of_a_linked_spool_declined_changes_nothing():
    rig = Rig(image(consumed=40.0), [linked(7)], False)
    rig.register()
    result = await rig.steps.import_tag()
    assert isinstance(result, Declined)
    assert not result.ok
    assert str(result) == "Declined. No spool or tag was changed."
    assert result.question == rig.ask.questions[0]
    assert rig.changes == [] and rig.uuid(7) is None


@pytest.mark.parametrize(
    ("used", "instance", "consumed"),
    [(5.0, None, 40.0), (0.0, OTHER, 40.0), (0.0, None, None)],
)
async def test_import_offers_the_weight_only_for_a_bare_spool_and_a_tag_weight(
    used, instance, consumed
):
    """The plan's condition: no instance UUID, a used weight of 0, and a consumed weight."""
    rig = Rig(image(consumed=consumed), [linked(7, used, instance)], True)
    rig.register()
    result = await rig.steps.import_tag()
    assert isinstance(result, Attached)
    assert result.used_weight is None
    assert len(rig.ask.questions) == 1
    assert rig.fake.spools[7]["used_weight"] == used


async def test_import_of_a_linked_spool_with_another_uuid_shows_both():
    rig = Rig(FACTORY, [linked(7, instance=OTHER)], True)
    rig.register()
    result = await rig.steps.import_tag()
    assert result == Attached(UID, 7, DERIVED, OTHER, True, Link.ALREADY)
    assert str(rig.ask.questions[0]) == (
        f"Spoolman links tag {UID} to spool 7, Grey, at Core One L+.\n"
        f"The spool's instance UUID is {OTHER}.\n"
        f"Replace it with the tag's, {DERIVED}?"
    )
    assert f"Replaced instance UUID {OTHER} with {DERIVED}." in str(result)
    assert rig.uuid(7) == DERIVED


async def test_import_of_a_linked_spool_deleted_since_the_scan():
    rig = Rig(FACTORY, [linked(7)])

    def handle(request):
        if request.method == "GET" and request.url.path == "/api/v1/spool/7":
            return httpx.Response(404, json={"message": "gone"})
        return rig.fake.handle(request)

    rig.spoolman._client._transport = httpx.MockTransport(handle)
    result = await rig.steps.import_tag()
    assert result == NoSuchSpool(7)
    assert str(result) == "Spoolman has no spool 7. No spool or tag was changed."


async def test_import_of_a_uid_on_a_filament_stops():
    rig = Rig(FACTORY)
    rig.fake.filament_tags[NORMAL_UID] = 4
    result = await rig.steps.import_tag()
    assert result == HeldByFilament(UID, 4)
    assert not result.ok
    assert str(result).startswith(f"Spoolman links tag {UID} to filament 4, so it created no")


@pytest.mark.parametrize("decodes", [True, False])
async def test_import_that_spoolman_creates_nothing_for_stops(decodes):
    rig = Rig(FACTORY)
    rig.fake.creates = lambda spool_id: None
    rig.fake.decodes = decodes
    result = await rig.steps.import_tag()
    assert not result.ok
    # Spoolman clears the decoded fields of a create it refuses, as the fake does.
    assert result == NotCreated(UID, False)
    assert "couldn't read the tag's payload, or it refused the tag's values" in str(result)
    assert "isn't for FFF filament" in str(NotCreated(UID, True))
    assert rig.fake.spools == {}


@pytest.mark.parametrize("memory", [None, BLANK])
async def test_import_needs_an_openprinttag(memory):
    rig = Rig(memory)
    result = await rig.steps.import_tag()
    assert isinstance(result, NoTag | NotOpenPrintTag)
    assert not result.ok
    assert rig.fake.scans == []


async def test_import_stops_before_the_create_when_the_field_cant_be_set_up():
    rig = Rig(FACTORY)
    rig.fake.fields.append({"key": FIELD, "name": "Instance UUID", "field_type": "integer"})
    with pytest.raises(FieldTypeError):
        await rig.steps.import_tag()
    assert rig.fake.scans == [] and rig.fake.spools == {}


async def test_import_rerun_after_the_used_weight_failed_finishes_it():
    """The create made the spool, and then the used weight failed: the spool has no UUID
    and a used weight of 0. A rerun offers the tag's weight and stores the UUID."""
    rig = Rig(image(consumed=40.0), [], True, True)
    rig.fake.fail_patch = 500
    with pytest.raises(BadAnswer):
        await rig.steps.import_tag()
    assert rig.fake.spools[1]["used_weight"] == 0.0 and rig.uuid(1) is None
    rig.fake.fail_patch = None
    result = await rig.steps.import_tag()
    assert result == Attached(UID, 1, DERIVED, None, True, Link.ALREADY, 40.0)
    assert rig.fake.spools[1]["used_weight"] == 40.0 and rig.uuid(1) == DERIVED


async def test_import_rerun_after_the_uuid_failed_stores_it():
    rig = Rig(image(consumed=40.0), [], True)
    rig.fake.fail_uuid = 500
    with pytest.raises(BadAnswer):
        await rig.steps.import_tag()
    assert rig.fake.spools[1]["used_weight"] == 40.0 and rig.uuid(1) is None
    rig.fake.fail_uuid = None
    result = await rig.steps.import_tag()
    assert result == Attached(UID, 1, DERIVED, None, True, Link.ALREADY)
    assert len(rig.ask.questions) == 1  # The weight isn't 0, so it isn't offered.
    assert rig.uuid(1) == DERIVED


async def test_import_rerun_after_a_complete_import_changes_nothing():
    rig = Rig(FACTORY)
    await rig.steps.import_tag()
    writes = list(rig.fake.writes)
    result = await rig.steps.import_tag()
    assert isinstance(result, AlreadyImported) and result.ok
    assert rig.fake.writes == writes


# attach


async def test_attach_links_the_uid_and_stores_the_uuid():
    rig = Rig(FACTORY, [spool(7)])
    result = await rig.steps.attach(7)
    assert result == Attached(UID, 7, DERIVED, None, True, Link.LINKED)
    assert rig.ask.questions == []
    assert rig.fake.spools[7]["tags"][0]["uid"] == NORMAL_UID
    assert rig.fake.spools[7]["tags"][0]["format"] == "openprinttag"
    assert rig.uuid(7) == DERIVED
    assert [w[0] for w in rig.fake.writes] == ["tag", "field", "patch"]
    assert str(result) == (
        f"Tag {UID} is now spool 7: linked the tag's UID to the spool.\n"
        f"Stored instance UUID {DERIVED} on it."
    )
    assert rig.station.writes == []  # An attach never writes the tag.


async def test_attach_replaces_a_uuid_after_showing_both():
    rig = Rig(FACTORY, [with_uuid(spool(7), OTHER)], True)
    rig.register()
    result = await rig.steps.attach(7)
    assert result == Attached(UID, 7, DERIVED, OTHER, True, Link.LINKED)
    (question,) = rig.ask.questions
    assert str(question) == (
        f"Attach tag {UID} to spool 7, Grey, at Core One L+.\n"
        f"The spool's instance UUID is {OTHER}.\n"
        f"Replace it with the tag's, {DERIVED}?"
    )
    assert rig.uuid(7) == DERIVED


async def test_attach_declined_changes_nothing():
    rig = Rig(FACTORY, [with_uuid(spool(7), OTHER)], False)
    rig.register()
    result = await rig.steps.attach(7)
    assert isinstance(result, Declined) and not result.ok
    assert rig.changes == [] and rig.uuid(7) == OTHER


async def test_attach_to_a_spool_with_the_tags_uuid_only_links():
    rig = Rig(FACTORY, [with_uuid(spool(7), DERIVED.upper())])
    result = await rig.steps.attach(7)
    assert result == Attached(UID, 7, DERIVED, None, False, Link.LINKED)
    assert rig.ask.questions == []
    assert [w[0] for w in rig.fake.writes] == ["tag"]
    assert f"The spool already had instance UUID {DERIVED}." in str(result)


async def test_attach_of_a_uuid_another_spool_has_stops():
    rig = Rig(FACTORY, [spool(7), {**with_uuid(spool(8), DERIVED), "archived": True}])
    result = await rig.steps.attach(7)
    assert isinstance(result, UuidTaken) and not result.ok
    assert [s.id for s in result.spools] == [8]
    assert "is already on:\n  spool 8, Grey, at Core One L+, archived\nNothing changed." in str(
        result
    )
    assert rig.changes == []


async def test_attach_of_a_uid_another_spool_holds_stops_naming_it():
    rig = Rig(FACTORY, [spool(7), linked(8)])
    result = await rig.steps.attach(7)
    assert result == TagHeld(UID, 8, None)
    assert not result.ok
    assert str(result) == (
        f"Spoolman links tag {UID} to spool 8. Nothing changed. Unlink it there in Spoolman, "
        "then run this again."
    )
    assert rig.changes == []


async def test_attach_of_a_uid_a_filament_holds_stops_naming_it():
    rig = Rig(FACTORY, [spool(7)])
    rig.fake.filament_tags[NORMAL_UID] = 4
    result = await rig.steps.attach(7)
    assert result == TagHeld(UID, None, 4)
    assert f"links tag {UID} to filament 4." in str(result)
    assert rig.changes == []


async def test_attach_of_a_uid_taken_since_the_check_stops_before_the_uuid():
    rig = Rig(FACTORY, [spool(7), spool(8)])

    async def nobody(uid):
        rig.fake.spools[8]["tags"] = [{"uid": NORMAL_UID}]  # Linked by someone else now.
        return None, None

    rig.spoolman.tag_holder = nobody
    result = await rig.steps.attach(7)
    assert result == TagHeld(UID, 8, None)
    assert rig.changes == [] and rig.uuid(7) is None


async def test_attach_on_a_spoolman_without_tags_skips_the_link():
    rig = Rig(FACTORY, [spool(7)])
    rig.fake.version = "0.26.1"
    result = await rig.steps.attach(7)
    assert result == Attached(UID, 7, DERIVED, None, True, Link.SKIPPED)
    assert "skipped linking the tag's UID: Spoolman is older than 0.27.0" in str(result)
    assert rig.uuid(7) == DERIVED


async def test_attach_to_a_spool_already_linked():
    rig = Rig(FACTORY, [linked(7)])
    result = await rig.steps.attach(7)
    assert result == Attached(UID, 7, DERIVED, None, True, Link.ALREADY)
    assert [w[0] for w in rig.fake.writes] == ["field", "patch"]


async def test_attach_to_a_missing_spool():
    rig = Rig(FACTORY, [])
    assert await rig.steps.attach(7) == NoSuchSpool(7)


@pytest.mark.parametrize("memory", [None, BLANK])
async def test_attach_needs_an_openprinttag(memory):
    rig = Rig(memory, [spool(7)])
    result = await rig.steps.attach(7)
    assert isinstance(result, NoTag | NotOpenPrintTag) and not result.ok
    assert rig.changes == []


async def test_attach_rerun_after_the_uuid_failed_stores_it():
    rig = Rig(FACTORY, [spool(7)])
    rig.fake.fail_uuid = 500
    with pytest.raises(BadAnswer):
        await rig.steps.attach(7)
    assert rig.fake.spools[7]["tags"][0]["uid"] == NORMAL_UID and rig.uuid(7) is None
    rig.fake.fail_uuid = None
    assert await rig.steps.attach(7) == Attached(UID, 7, DERIVED, None, True, Link.ALREADY)
    assert rig.uuid(7) == DERIVED


# write


def read_back(rig: Rig) -> opt.Tag:
    return opt.decode(bytes(rig.station.chip[: opt.DEFAULT_SIZE]))


async def test_write_to_a_blank_tag_mints_the_uuid_first_then_writes_and_links():
    rig = Rig(BLANK, [writable()])
    result = await rig.steps.write(7)
    assert isinstance(result, Written)
    assert result.ok
    minted = rig.uuid(7)
    assert result == Written(UID, 7, minted, True, 12.5, True, Link.LINKED)
    assert uuid.UUID(minted).version == 4 and minted == minted.lower()
    # Two writes: the container, then the image.
    assert [len(data) for _, data in rig.station.writes] == [4, opt.DEFAULT_SIZE]
    tag = read_back(rig)
    assert tag.main["instance_uuid"] == uuid.UUID(minted)
    assert tag.main["brand_name"] == "Prusament"
    assert tag.main["material_name"] == "Galaxy Black"
    assert tag.aux == {"consumed_weight": 12.5}
    assert [w[0] for w in rig.fake.writes] == ["field", "patch", "tag"]
    assert rig.fake.spools[7]["tags"][0]["uid"] == NORMAL_UID
    assert rig.ask.questions == []
    assert str(result) == (
        f"Gave spool 7 instance UUID {minted}.\n"
        f"Wrote spool 7 to tag {UID} and read it back.\n"
        "Its consumed weight is 12.5 g.\n"
        "Spoolman: linked the tag's UID to the spool."
    )


async def test_write_keeps_the_spools_uuid():
    rig = Rig(BLANK, [with_uuid(writable(used_weight=None), OTHER.upper())])
    result = await rig.steps.write(7)
    assert result == Written(UID, 7, OTHER, False, None, True, Link.LINKED)
    assert read_back(rig).main["instance_uuid"] == uuid.UUID(OTHER)
    assert read_back(rig).aux == {}
    assert "no consumed weight" in str(result)
    assert [w[0] for w in rig.fake.writes] == ["tag"]


async def test_write_refuses_a_spool_naming_every_missing_field():
    data = writable(initial_weight=None)
    del data["filament"]["vendor"]
    del data["filament"]["weight"]
    rig = Rig(BLANK, [data])
    with pytest.raises(CannotTag) as raised:
        await rig.steps.write(7)
    assert len(raised.value.problems) == 2
    assert "no vendor" in raised.value.problems[0]
    assert "no weight of filament" in raised.value.problems[1]
    assert rig.changes == []


async def test_write_refuses_a_stored_value_that_is_not_a_uuid_with_the_other_problems():
    data = with_uuid(writable(), "not a uuid")
    del data["filament"]["vendor"]
    rig = Rig(BLANK, [data])
    with pytest.raises(CannotTag) as raised:
        await rig.steps.write(7)
    assert raised.value.problems[0].startswith("its instance UUID, 'not a uuid', isn't a UUID")
    assert "no vendor" in raised.value.problems[1]
    rig = Rig(BLANK, [with_uuid(writable(), "not a uuid")])
    with pytest.raises(CannotTag) as raised:
        await rig.steps.write(7)
    assert len(raised.value.problems) == 1
    assert rig.changes == []


async def test_write_refuses_a_value_the_codec_refuses():
    data = writable()
    data["filament"]["weight"] = 1e20
    rig = Rig(BLANK, [data])
    with pytest.raises(opt.TagError, match="nominal_netto_full_weight"):
        await rig.steps.write(7)
    assert rig.changes == []


@pytest.mark.parametrize("memory", [FACTORY, b"\xe1\x40\x27\x01\x03\x00\xfe"])
async def test_write_refuses_a_tag_that_is_not_blank_without_overwrite(memory):
    rig = Rig(memory, [writable()])
    result = await rig.steps.write(7)
    assert isinstance(result, NotBlank) and not result.ok
    assert "Pass --overwrite to write over it." in str(result)
    assert rig.changes == [] and rig.ask.questions == []


async def test_write_refuses_an_imported_factory_tag_even_with_its_spools_uuid():
    """The factory tag carries its spool's UUID after an import. That isn't a reason to
    write over it without the flag and the question."""
    rig = Rig(FACTORY, [with_uuid(writable(), DERIVED)])
    result = await rig.steps.write(7)
    assert isinstance(result, NotBlank)
    assert str(result).startswith(f"Tag {UID} isn't blank: it is an OpenPrintTag.")
    rig = Rig(FACTORY, [with_uuid(writable(), DERIVED)], False)
    result = await rig.steps.write(7, overwrite=True)
    assert isinstance(result, Declined)
    assert rig.changes == []


async def test_write_over_a_tag_asks_showing_whats_on_it():
    rig = Rig(FACTORY, [writable()], False)
    result = await rig.steps.write(7, overwrite=True)
    assert isinstance(result, Declined)
    (question,) = rig.ask.questions
    assert question == Overwrite(UID, 7, TagContents.of(opt.decode(FACTORY), UID))
    text = str(question)
    assert text.startswith(f"Tag {UID} isn't blank. It's an OpenPrintTag:\n")
    assert "  brand: Prusament\n" in text
    assert "  name: PLA Prusa Galaxy Black\n" in text
    assert DERIVED in text
    assert text.endswith("Write spool 7 over it?")
    assert rig.changes == []


async def test_write_over_a_tag_that_is_not_an_openprinttag_says_so():
    rig = Rig(b"\xe1\x40\x27\x01\x03\x00\xfe", [writable()], True)
    result = await rig.steps.write(7, overwrite=True)
    assert isinstance(result, Written)
    assert str(rig.ask.questions[0]) == (
        f"Tag {UID} isn't blank. It isn't an OpenPrintTag: the NDEF message has no "
        "application/vnd.openprinttag record.\nWrite spool 7 over it?"
    )
    assert read_back(rig).main["instance_uuid"] == uuid.UUID(rig.uuid(7))


async def test_write_over_a_tag_accepted():
    rig = Rig(FACTORY, [writable()], True)
    result = await rig.steps.write(7, overwrite=True)
    assert isinstance(result, Written) and result.wrote
    tag = read_back(rig)
    assert tag.uri is None  # The factory's URI record is gone (D18).
    assert tag.main["instance_uuid"] == uuid.UUID(rig.uuid(7))


async def test_write_never_writes_a_write_protected_tag():
    protected = image(instance=OTHER, write_protection="irreversible")
    rig = Rig(protected, [writable()])
    result = await rig.steps.write(7, overwrite=True)
    assert isinstance(result, WriteProtected) and not result.ok
    assert "write-protected (irreversible)" in str(result)
    assert "  write protection: irreversible" in str(result.contents)
    assert rig.changes == []


@pytest.mark.parametrize("value", ["irreversible", "protect_page_unlockable"])
async def test_write_never_writes_a_tag_with_any_write_protection(value):
    rig = Rig(image(write_protection=value), [writable()])
    result = await rig.steps.write(7, overwrite=True)
    assert isinstance(result, WriteProtected)
    assert f"write-protected ({value})" in str(result)
    assert rig.changes == [] and rig.ask.questions == []


async def test_write_writes_a_tag_that_says_no_write_protection():
    rig = Rig(image(write_protection="no"), [writable()], True)
    assert isinstance(await rig.steps.write(7, overwrite=True), Written)


@pytest.mark.parametrize(("value", "shown"), [("f5", "unreadable: True"), ("07", "7")])
async def test_write_never_writes_a_tag_whose_write_protection_the_table_does_not_read(
    value, shown
):
    """A value of the wrong type, or a number the table doesn't know, may still mean
    protection, so the station keeps off the tag."""
    rig = Rig(with_protection(value), [writable()])
    result = await rig.steps.write(7, overwrite=True)
    assert isinstance(result, WriteProtected)
    assert f"write-protected ({shown})" in str(result)
    assert rig.changes == [] and rig.ask.questions == []


async def test_write_over_a_tag_that_does_not_decode_shows_why():
    rig = Rig(NOT_A_TAG, [writable()], False)
    result = await rig.steps.write(7, overwrite=True)
    assert isinstance(result, Declined)
    (question,) = rig.ask.questions
    with pytest.raises(opt.TagError) as raised:
        opt.decode(NOT_A_TAG)
    reason = str(raised.value)
    assert f"It isn't an OpenPrintTag: {reason}.\nWrite spool 7 over it?" in str(question)


async def test_write_of_a_tag_that_already_holds_the_image_only_links():
    """A rerun after a failed link: the tag holds the spool's image, which writing again
    wouldn't change, so it needs neither the flag nor the question."""
    rig = Rig(BLANK, [writable()])
    await rig.steps.write(7)
    rig.fake.spools[7]["tags"] = []
    rig.station.writes.clear()
    result = await rig.steps.write(7)
    assert isinstance(result, Written)
    assert (result.wrote, result.minted, result.link) == (False, False, Link.LINKED)
    assert rig.station.writes == []
    assert f"Tag {UID} already holds spool 7's image." in str(result)
    again = await rig.steps.write(7)
    assert again.link is Link.ALREADY
    assert "the spool already had the tag's UID" in str(again)


async def test_write_of_a_uid_another_spool_holds_stops_before_any_change():
    rig = Rig(BLANK, [writable(), linked(8)])
    result = await rig.steps.write(7)
    assert result == TagHeld(UID, 8, None)
    assert rig.changes == []
    rig = Rig(BLANK, [writable()])
    rig.fake.filament_tags[NORMAL_UID] = 4
    assert await rig.steps.write(7) == TagHeld(UID, None, 4)
    assert rig.changes == []


async def test_write_of_a_uid_taken_during_the_write_says_the_tag_is_written():
    rig = Rig(BLANK, [writable(), spool(8)])

    async def nobody(uid):
        rig.fake.spools[8]["tags"] = [{"uid": NORMAL_UID}]
        return None, None

    rig.spoolman.tag_holder = nobody
    result = await rig.steps.write(7)
    assert result == TagHeld(UID, 8, None, written=True)
    assert "The tag is written, but its UID isn't linked." in str(result)
    assert read_back(rig).main["instance_uuid"] == uuid.UUID(rig.uuid(7))


@pytest.mark.parametrize(("version", "link"), [("0.27.0", Link.LINKED), ("0.26.1", Link.SKIPPED)])
async def test_write_links_from_spoolman_0_27_0_and_skips_before(version, link):
    rig = Rig(BLANK, [writable()])
    rig.fake.version = version
    result = await rig.steps.write(7)
    assert isinstance(result, Written) and result.wrote
    assert result.link is link


async def test_write_to_a_missing_spool_or_with_no_tag():
    assert await Rig(BLANK, []).steps.write(7) == NoSuchSpool(7)
    result = await Rig(None, [writable()]).steps.write(7)
    assert result == NoTag() and not result.ok


async def test_write_rerun_after_the_uuid_failed():
    rig = Rig(BLANK, [writable()])
    rig.fake.fail_uuid = 500
    with pytest.raises(BadAnswer):
        await rig.steps.write(7)
    assert rig.station.writes == [] and rig.uuid(7) is None
    rig.fake.fail_uuid = None
    result = await rig.steps.write(7)
    assert isinstance(result, Written) and result.minted


async def test_write_rerun_after_the_station_refused_writes_the_same_uuid():
    rig = Rig(BLANK, [writable()])
    rig.station.refusals = ["the reader lost the tag"]
    with pytest.raises(Rejected):
        await rig.steps.write(7)
    stored = rig.uuid(7)
    assert stored is not None and not any(rig.station.chip)
    result = await rig.steps.write(7)
    assert result == Written(UID, 7, stored, False, 12.5, True, Link.LINKED)


async def test_write_rerun_after_a_torn_write_needs_the_overwrite():
    """A write that didn't read back leaves a tag that isn't blank, so the rerun needs the
    flag, and asks, showing a tag that isn't an OpenPrintTag."""
    rig = Rig(BLANK, [writable()], True)
    rig.station.stuck = {10: b"\xff\xff\xff\xff"}
    with pytest.raises(BadAnswer, match="still differs"):
        await rig.steps.write(7)
    stored = rig.uuid(7)
    rig.station.stuck = {}
    assert isinstance(await rig.steps.write(7), NotBlank)
    result = await rig.steps.write(7, overwrite=True)
    assert result == Written(UID, 7, stored, False, 12.5, True, Link.LINKED)
    assert isinstance(rig.ask.questions[0], Overwrite)


async def test_write_rerun_after_the_link_failed_only_links():
    rig = Rig(BLANK, [writable()])
    failed = []

    def handle(request):
        if request.url.path.endswith("/tag") and not failed:
            failed.append(request)
            raise httpx.ConnectError("spoolman offline")
        return rig.fake.handle(request)

    rig.spoolman._client._transport = httpx.MockTransport(handle)
    with pytest.raises(Unreachable):
        await rig.steps.write(7)
    writes = len(rig.station.writes)
    result = await rig.steps.write(7)
    assert (result.wrote, result.link) == (False, Link.LINKED)
    assert len(rig.station.writes) == writes


# Records and errors


def test_tag_contents_with_nothing_but_the_uuid():
    contents = TagContents(OTHER, derived=False)
    assert str(contents) == (
        f"  instance UUID: {OTHER}, stored on the tag\n"
        "  brand: none\n"
        "  material: none\n"
        "  name: none\n"
        "  full weight: none\n"
        "  consumed weight: none"
    )
    assert not contents.protected
    assert not TagContents(OTHER, False, write_protection="no").protected


def test_tag_contents_reads_the_abbreviation_without_a_type():
    fields = {"material_class": "FFF", "material_abbreviation": "PLAX"}
    tag = opt.decode(opt.encode(fields))
    assert TagContents.of(tag, UID).material == "PLAX"


def test_messages_of_the_results_that_other_tests_dont_render():
    assert str(TagHeld(UID, None, None)).startswith(f"Spoolman links tag {UID} to something else.")
    assert str(NotOpenPrintTag(UID, False, "bad")) == (
        f"Tag {UID} isn't an OpenPrintTag: bad.\n`write SPOOL --overwrite` can write over it."
    )
    assert str(AttachTag(UID, _spool(), DERIVED, None, linked=False)) == (
        f"Attach tag {UID} to spool 7, Grey, at Core One L+.\n"
        f"Store the tag's instance UUID {DERIVED} on the spool?"
    )


def _spool():
    from spoolman_prusalink.spoolman import parse_spool

    return parse_spool(spool(7))


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (
            CannotTag(7, ["it has no vendor", "it has no color"]),
            "Spool 7 can't be written to a tag. Nothing changed. Fix these in Spoolman:\n"
            "  - it has no vendor\n  - it has no color",
        ),
        (opt.TagError("too big"), "The tag's image can't be made: too big. Nothing was written"),
        (ImageError("no container"), "The station refused the image: no container. Nothing"),
        (Unreachable("down"), "Unreachable: down\nRun the command again once that's fixed."),
    ],
)
def test_describe_error(error, text):
    assert describe_error(error).startswith(text)


def test_describe_error_refuses_an_error_no_step_raises():
    with pytest.raises(TypeError):
        describe_error(KeyError("x"))


# The command line


def load_script():
    spec = importlib.util.spec_from_file_location(
        "tagstation_script", ROOT / "script/tagstation.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_script_parses_each_command():
    script = load_script()
    parse = script.parser().parse_args
    args = parse(["write", "7", "--overwrite", "--uuid-field", "f", "--spoolman-url", "u"])
    assert (args.step, args.spool, args.overwrite, args.uuid_field) == ("write", 7, True, "f")
    assert (parse(["attach", "3", "--yes"]).spool, parse(["attach", "3", "--yes"]).yes) == (3, True)
    assert parse(["scan"]).step == "scan" and parse(["import"]).step == "import"
    assert parse(["read-image", "--save", "x"]).save == "x"
    assert parse(["write-image", "x"]).command is script.write_image
    with pytest.raises(SystemExit):
        parse(["write"])


def test_script_asks_no_when_stdin_is_not_a_terminal(capsys, monkeypatch):
    script = load_script()
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    question = SetUsedWeight(7, 4.0)
    assert script.asker(False)(question) is False
    assert "Not asked: stdin isn't a terminal" in capsys.readouterr().out
    assert script.asker(True)(question) is True


def test_script_settings_come_from_its_own_names(monkeypatch):
    script = load_script()
    monkeypatch.delenv(script.URL_ENV, raising=False)
    monkeypatch.setenv("SPOOLMAN_URL", "http://bridge-setting")
    with pytest.raises(SystemExit, match="No Spoolman URL"):
        script.setting(None, script.URL_ENV, "--spoolman-url", "Spoolman URL")
    monkeypatch.setenv(script.URL_ENV, "http://mine")
    assert script.setting(None, script.URL_ENV, "--spoolman-url", "x") == "http://mine"
    assert script.setting("http://given", script.URL_ENV, "--spoolman-url", "x") == "http://given"


def test_script_asks_a_terminal_and_defaults_to_no(monkeypatch, capsys):
    script = load_script()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    question = SetUsedWeight(7, 4.0)
    for typed, answer in [
        ("y", True),
        ("yes", True),
        (" YES ", True),
        ("n", False),
        ("", False),
        ("sure", False),
    ]:
        monkeypatch.setattr("builtins.input", lambda prompt, typed=typed: typed)
        assert script.asker(False)(question) is answer, typed
    monkeypatch.setattr("builtins.input", lambda prompt: (_ for _ in ()).throw(EOFError()))
    assert script.asker(False)(question) is False


@pytest.mark.parametrize(("ok", "status"), [(True, 0), (False, 1)])
def test_script_exits_with_the_results_status(monkeypatch, ok, status):
    script = load_script()

    async def run(args):
        return ok

    monkeypatch.setattr(script, "run", run)
    monkeypatch.setattr("sys.argv", ["tag-station", "scan"])
    with pytest.raises(SystemExit) as raised:
        script.main()
    assert raised.value.code == status


def test_script_exits_with_one_line_for_an_error_a_step_lets_through(monkeypatch):
    script = load_script()

    async def run(args):
        raise Unreachable("down")

    monkeypatch.setattr(script, "run", run)
    monkeypatch.setattr("sys.argv", ["tag-station", "scan"])
    with pytest.raises(SystemExit, match="Unreachable: down"):
        script.main()


async def test_script_names_the_option_for_a_url_that_is_not_valid(monkeypatch):
    script = load_script()
    args = script.parser().parse_args(["scan", "--uuid-field", "f", "--spoolman-url", "http://h:p"])
    with pytest.raises(SystemExit) as raised:
        await script.step(None, args)
    message = str(raised.value)
    assert "--spoolman-url" in message and script.URL_ENV in message
    assert "\n" not in message


async def test_script_reports_a_file_it_cannot_use_in_one_line(tmp_path):
    script = load_script()
    station = FakeStation(FACTORY)
    client = TagStation(
        "tag-station.local",
        KEY,
        client=station,
        sleep=station.sleep,
        clock=station.monotonic,
    )
    args = script.parser().parse_args(["read-image", "--save", str(tmp_path / "no" / "x.bin")])
    with pytest.raises(SystemExit, match=r"^Can't save to .*x\.bin: ") as raised:
        await script.read_image(client, args)
    assert "\n" not in str(raised.value)
    args = script.parser().parse_args(["write-image", str(tmp_path / "missing.bin")])
    with pytest.raises(SystemExit, match=r"^Can't read .*missing\.bin: "):
        await script.write_image(client, args)


def test_script_yes_never_answers_the_overwrite_question(monkeypatch, capsys):
    script = load_script()
    overwrite = Overwrite(UID, 7, None)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    assert script.asker(True)(overwrite) is False
    out = capsys.readouterr().out
    assert "Not asked: stdin isn't a terminal" in out and "--yes" not in out
    monkeypatch.setattr("sys.stdin", None)  # As with `<&-`.
    assert script.asker(True)(overwrite) is False
    monkeypatch.undo()
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    assert script.asker(True)(SetUsedWeight(7, 4.0)) is True
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "")
    assert script.asker(True)(overwrite) is False
    assert asked == ["[y/N] "]
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert script.asker(True)(overwrite) is True
