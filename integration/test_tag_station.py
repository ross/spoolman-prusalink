"""The tag station's steps against a real Spoolman, with a fake station: docs/scenarios.md
rows M13 to M15.

The bridge's poll loop doesn't run these steps. Each test reads its own fake tag with a
UID of its own, so no two tests share a Spoolman tag.
"""

from __future__ import annotations

import secrets
import uuid
from pathlib import Path

import pytest

from integration.conftest import UUID_FIELD, SpoolmanHelper
from integration.test_tags import scan
from spoolman_prusalink import openprinttag as opt
from spoolman_prusalink.spoolman import Spoolman
from spoolman_prusalink.tagstation import TagStation
from spoolman_prusalink.tagsteps import (
    AlreadyImported,
    Attached,
    Created,
    Link,
    SetUsedWeight,
    TagSteps,
    UuidTaken,
    Written,
)
from tests.tagstation_fake import FakeStation

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
FACTORY_TAG = (FIXTURES / "prusament-factory-tag.bin").read_bytes()
KEY = "px7tsbK3C7bpXHr2OevEV2ZMg/FsNBw2+O2gNPbXqAU="


def new_uid() -> tuple[str, str]:
    """A chip UID of this test's own, as the station gives it and as Spoolman normalizes it."""
    raw = bytes([0xE0]) + secrets.token_bytes(7)
    return "-".join(f"{b:02X}" for b in raw), raw.hex().upper()


class Answers:
    def __init__(self, *answers: bool) -> None:
        self.answers = list(answers)
        self.questions: list = []

    def __call__(self, question) -> bool:
        self.questions.append(question)
        return self.answers.pop(0)


def station(memory: bytes, uid: str) -> tuple[FakeStation, TagStation]:
    fake = FakeStation(memory, uid=uid)
    return fake, TagStation("fake", KEY, client=fake, sleep=fake.sleep, clock=fake.monotonic)


@pytest.fixture
async def client(spoolman_url: str):
    sm = Spoolman(spoolman_url, uuid_field=UUID_FIELD)
    try:
        yield sm
    finally:
        await sm.aclose()


async def forget_on_cleanup(spoolman: SpoolmanHelper, spool_id: int) -> None:
    """Have the helper delete what Spoolman's create made, which carries no test prefix."""
    raw = await spoolman.get(spool_id)
    for ids, value in (
        (spoolman.spools, spool_id),
        (spoolman.filaments, raw["filament"]["id"]),
        (spoolman.vendors, raw["filament"]["vendor"]["id"]),
    ):
        if value not in ids:
            ids.append(value)


async def test_m13_import_the_factory_tag(spoolman: SpoolmanHelper, client: Spoolman):
    """Import: Spoolman creates and links the spool, then the UUID is stored; again, no change."""
    uid, normal = new_uid()
    _, tag_station = station(FACTORY_TAG, uid)
    steps = TagSteps(tag_station, client, Answers())

    result = await steps.import_tag()
    assert isinstance(result, Created)
    await forget_on_cleanup(spoolman, result.spool_id)
    derived = str(opt.derive_instance_uuid(uid))
    assert result == Created(uid, result.spool_id, derived, None)
    detail = await client.detail(result.spool_id)
    assert detail.tag_uids == (normal,)
    assert detail.spool.instance_uuid == derived
    assert detail.spool.used_weight == 0
    assert detail.vendor == "Prusament"

    again = await steps.import_tag()
    assert isinstance(again, AlreadyImported) and again.ok
    assert [s.id for s in again.spools] == [result.spool_id]


async def test_m13_import_finishes_one_that_stopped_after_the_create(
    spoolman: SpoolmanHelper, client: Spoolman
):
    """An import stopped after the create: a rerun offers the tag's weight and stores the UUID."""
    uid, _ = new_uid()
    main = {
        "material_class": "FFF",
        "brand_name": f"{spoolman.prefix} brand",
        "material_type": "PETG",
        "material_name": f"{spoolman.prefix} PETG",
        "primary_color": bytes.fromhex("3d3e3d"),
        "nominal_netto_full_weight": 1000,
    }
    image = opt.encode(main, {"consumed_weight": 250.5})
    made = await client.scan_tag(uid, image, create=True)
    assert made.created
    await forget_on_cleanup(spoolman, made.spool_id)

    _, tag_station = station(image, uid)
    answers = Answers(True, True)
    result = await TagSteps(tag_station, client, answers).import_tag()
    derived = str(opt.derive_instance_uuid(uid))
    assert result == Attached(uid, made.spool_id, derived, None, True, Link.ALREADY, 250.5)
    assert answers.questions[1] == SetUsedWeight(made.spool_id, 250.5)
    detail = await client.detail(made.spool_id)
    assert detail.spool.used_weight == 250.5
    assert detail.spool.instance_uuid == derived


async def test_m14_attach_a_factory_tag_to_a_hand_made_spool(
    spoolman: SpoolmanHelper, client: Spoolman
):
    """Attach: the UID is linked and the tag's UUID stored; a second spool can't take the tag."""
    vendor = await spoolman.vendor()
    filament = await spoolman.filament(vendor, "PLA", "#3d3e3d")
    spool_id = await spoolman.spool(filament, f"{spoolman.prefix} shelf", "by hand")
    other = await spoolman.spool(filament, f"{spoolman.prefix} shelf", "other")
    uid, normal = new_uid()
    _, tag_station = station(FACTORY_TAG, uid)
    steps = TagSteps(tag_station, client, Answers())

    result = await steps.attach(spool_id)
    derived = str(opt.derive_instance_uuid(uid))
    assert result == Attached(uid, spool_id, derived, None, True, Link.LINKED)
    detail = await client.detail(spool_id)
    assert (detail.tag_uids, detail.spool.instance_uuid) == ((normal,), derived)
    assert await client.tag_holder(uid) == (spool_id, None)

    taken = await steps.attach(other)
    assert isinstance(taken, UuidTaken)
    assert [s.id for s in taken.spools] == [spool_id]
    assert (await client.detail(other)).tag_uids == ()


async def test_m15_write_a_spool_to_a_blank_tag(
    spoolman: SpoolmanHelper, client: Spoolman, spoolman_url: str
):
    """Write: UUID, image and link, and Spoolman's own decoder reads the image as the spool."""
    vendor = await spoolman.vendor()
    filament = await spoolman.filament(vendor, "PETG", "#3d3e3d", article_number="8594173675100")
    spool_id = await spoolman.spool(filament, f"{spoolman.prefix} shelf", "to tag")
    await client.set_used_weight(spool_id, 120.5)
    uid, normal = new_uid()
    fake, tag_station = station(bytes(8), uid)

    result = await TagSteps(tag_station, client, Answers()).write(spool_id)
    assert isinstance(result, Written)
    assert (result.minted, result.wrote, result.link) == (True, True, Link.LINKED)
    detail = await client.detail(spool_id)
    assert detail.spool.instance_uuid == result.uuid
    assert detail.tag_uids == (normal,)

    image = bytes(fake.chip[: opt.DEFAULT_SIZE])
    decoded = scan(spoolman_url, image, uid)
    assert decoded["instance_uuid"] == result.uuid
    assert decoded["vendor_name"] == f"{spoolman.prefix} vendor"
    assert decoded["name"] == f"{spoolman.prefix} PETG"
    assert decoded["material"] == "PETG"
    assert decoded["color_hex"] == "3d3e3d"
    assert decoded["used_weight"] == pytest.approx(120.5, abs=1e-3)
    assert decoded["article_number"] == "8594173675100"
    assert uuid.UUID(result.uuid).version == 4
