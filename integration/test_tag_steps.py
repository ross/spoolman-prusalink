"""The Spoolman steps of the tag station's command line, against a real Spoolman:
docs/scenarios.md rows M9 to M12.

The bridge's poll loop doesn't make these calls. They pin what the client in `spoolman.py`
relies on in Spoolman's answers. Each test links UIDs of its own, so no two tests share a
Spoolman tag.
"""

from __future__ import annotations

import json
import secrets
import uuid
from pathlib import Path

import pytest

from integration.conftest import UUID_FIELD, SpoolmanHelper
from spoolman_prusalink.errors import NotFound, Rejected
from spoolman_prusalink.spoolman import Spoolman, TagsUnsupported, TagTaken

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
FACTORY_TAG = FIXTURES / "prusament-factory-tag.bin"


def new_uid() -> tuple[str, str]:
    """A chip UID of this test's own, as the station gives it and as Spoolman normalizes it."""
    raw = bytes([0xE0]) + secrets.token_bytes(7)
    return "-".join(f"{b:02X}" for b in raw), raw.hex().upper()


@pytest.fixture
async def client(spoolman_url: str):
    sm = Spoolman(spoolman_url, uuid_field=UUID_FIELD)
    try:
        yield sm
    finally:
        await sm.aclose()


async def test_m9_detail_reads_what_a_tag_needs(spoolman: SpoolmanHelper, client: Spoolman):
    """A spool's detail: the vendor, the filament's name, the weights, the tare and the tags."""
    vendor = await spoolman.vendor()
    filament = await spoolman.filament(
        vendor, "PETG", "#3d3e3d", article_number="8594173675100", spool_weight=195
    )
    spool_id = await spoolman.spool(filament, f"{spoolman.prefix} shelf", "tagged")
    resp = await spoolman.client.patch(
        f"/api/v1/spool/{spool_id}", json={"initial_weight": 1012.5, "spool_weight": 190}
    )
    resp.raise_for_status()

    detail = await client.detail(spool_id)
    assert detail is not None
    assert detail.vendor == f"{spoolman.prefix} vendor"
    assert detail.filament_name == f"{spoolman.prefix} PETG"
    assert detail.spool.material == "PETG"
    assert detail.spool.color_hex.lower() == "3d3e3d"
    assert detail.article_number == "8594173675100"
    assert detail.filament_weight == 1000
    assert detail.initial_weight == 1012.5
    assert detail.tare == 190
    assert detail.spool.used_weight == 0
    assert (detail.multi_color_hexes, detail.tag_uids) == ((), ())
    assert await client.detail(10**9) is None


async def test_m9_detail_reads_multi_color_and_falls_back_for_the_tare(
    spoolman: SpoolmanHelper, client: Spoolman
):
    """Multi-color colors keep their order, and a cleared spool weight leaves the filament's tare.

    A new spool copies the filament's weights, so the tare falls back only after the
    spool's own is cleared."""
    vendor = await spoolman.vendor()
    filament = await spoolman.filament(
        vendor,
        "PLA",
        "",
        color_hex=None,
        multi_color_hexes="ff0000,00ff00",
        multi_color_direction="coaxial",
        spool_weight=195,
    )
    spool_id = await spoolman.spool(filament, f"{spoolman.prefix} shelf", "multi")
    raw = await spoolman.get(spool_id)
    assert (raw["initial_weight"], raw["spool_weight"]) == (1000, 195)
    resp = await spoolman.client.patch(f"/api/v1/spool/{spool_id}", json={"spool_weight": None})
    resp.raise_for_status()

    detail = await client.detail(spool_id)
    assert detail.multi_color_hexes == ("FF0000", "00FF00")
    assert detail.spool.color_hex is None
    assert detail.tare == 195


async def test_m9_version_is_read(client: Spoolman):
    """Spoolman's version is read as numbers, 0.27.1 or later in this suite."""
    version = await client.version()
    assert version is not None
    assert version >= (0, 27, 1)


async def test_m10_link_tag_once_and_refused_for_a_second_spool(
    spoolman: SpoolmanHelper, client: Spoolman
):
    """Linking a UID twice to one spool is no change; to a second spool, a 409 names the first."""
    vendor = await spoolman.vendor()
    filament = await spoolman.filament(vendor, "PLA", "#73737b")
    first = await spoolman.spool(filament, f"{spoolman.prefix} shelf", "first")
    second = await spoolman.spool(filament, f"{spoolman.prefix} shelf", "second")
    uid, normal = new_uid()

    assert await client.link_tag(first, uid, "openprinttag") == normal
    assert await client.link_tag(first, uid.lower()) == normal
    assert (await client.detail(first)).tag_uids == (normal,)
    with pytest.raises(TagTaken) as raised:
        await client.link_tag(second, normal)
    assert (raised.value.spool_id, raised.value.filament_id) == (first, None)
    assert (await client.detail(second)).tag_uids == ()

    with pytest.raises(NotFound) as missing:
        await client.link_tag(10**9, new_uid()[0])
    assert not isinstance(missing.value, TagsUnsupported)
    with pytest.raises(Rejected) as bad:
        await client.link_tag(first, "not hex")
    assert bad.value.status == 400


async def test_m11_import_a_factory_tag(spoolman: SpoolmanHelper, client: Spoolman):
    """Import: Spoolman creates and links the spool once, then takes its used weight and UUID."""
    image = FACTORY_TAG.read_bytes()
    uid, normal = new_uid()

    looked = await client.scan_tag(uid, image)
    assert (looked.uid, looked.spool_id, looked.filament_id) == (normal, None, None)
    assert (looked.created, looked.decoded) == (False, True)

    made = await client.scan_tag(uid, image, create=True)
    assert made.spool_id is not None
    # Spoolman's records carry no test prefix, so this test removes them itself.
    raw = await spoolman.get(made.spool_id)
    spoolman.spools.append(made.spool_id)
    spoolman.filaments.append(raw["filament"]["id"])
    spoolman.vendors.append(raw["filament"]["vendor"]["id"])
    assert (made.uid, made.filament_id, made.created, made.decoded) == (normal, None, True, True)

    detail = await client.detail(made.spool_id)
    assert detail.tag_uids == (normal,)
    assert detail.spool.used_weight == 0
    assert detail.spool.location is None
    assert detail.vendor == "Prusament"

    await client.set_used_weight(made.spool_id, 42.5)
    await spoolman.ensure_text_field(UUID_FIELD, "Instance UUID")
    instance = str(uuid.uuid4())
    await client.set_extra(made.spool_id, UUID_FIELD, instance)
    detail = await client.detail(made.spool_id)
    assert detail.spool.used_weight == 42.5
    assert detail.spool.instance_uuid == instance
    assert [s.id for s in await client.spools_with_uuid(instance.upper())] == [made.spool_id]

    again = await client.scan_tag(uid, image, create=True)
    assert (again.spool_id, again.created, again.decoded) == (made.spool_id, False, True)


async def test_m11_spools_with_uuid_finds_an_archived_spool(
    spoolman: SpoolmanHelper, client: Spoolman
):
    """The UUID lookup finds a spool that's archived, which Spoolman's list leaves out."""
    await spoolman.ensure_text_field(UUID_FIELD, "Instance UUID")
    vendor = await spoolman.vendor()
    filament = await spoolman.filament(vendor, "PLA", "#73737b")
    instance = str(uuid.uuid4())
    spool_id = await spoolman.spool(filament, f"{spoolman.prefix} shelf", "archived", instance)
    resp = await spoolman.client.patch(f"/api/v1/spool/{spool_id}", json={"archived": True})
    resp.raise_for_status()
    assert spool_id not in [s.id for s in await client.spools()]
    assert [s.id for s in await client.spools_with_uuid(instance)] == [spool_id]


async def test_m12_extra_field_that_is_not_registered_is_refused(
    spoolman: SpoolmanHelper, client: Spoolman
):
    """A value for an extra field Spoolman doesn't have is refused with a 400."""
    vendor = await spoolman.vendor()
    filament = await spoolman.filament(vendor, "PLA", "#73737b")
    spool_id = await spoolman.spool(filament, f"{spoolman.prefix} shelf", "unregistered")
    key = f"{spoolman.prefix.replace('-', '_')}_none"
    with pytest.raises(Rejected) as raised:
        await client.set_extra(spool_id, key, "x")
    assert raised.value.status == 400
    assert f"Unknown extra field {key}." in str(raised.value)
    assert json.dumps("x") not in (await spoolman.get(spool_id)).get("extra", {}).values()
