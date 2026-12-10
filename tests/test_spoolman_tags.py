"""The Spoolman client's calls for the tag station's steps: a spool's detail, the version,
the used weight, a UUID lookup, and the tag routes."""

from __future__ import annotations

import base64
import json

import httpx
import pytest
from harness import FakeSpoolman, spool

from spoolman_prusalink.errors import BadAnswer, NotFound, Rejected
from spoolman_prusalink.spoolman import (
    READER_ID,
    READER_NAME,
    ScanAnswer,
    Spoolman,
    TagsUnsupported,
    TagTaken,
)

UID = "E0-04-01-08-66-2F-6F-BC"
NORMAL_UID = "E0040108662F6FBC"
IMAGE = b"\xe1\x40\x27\x01image"


def client(fake: FakeSpoolman, **fields) -> Spoolman:
    return Spoolman("http://spoolman", transport=httpx.MockTransport(fake.handle), **fields)


def answering(status: int, body: object) -> Spoolman:
    """A client whose Spoolman answers every request with `status` and `body`."""
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
    return Spoolman("http://spoolman", transport=transport)


def full_spool(id: int = 7) -> dict:
    """A spool as Spoolman returns it with every field a tag reads."""
    data = spool(id)
    data.update(
        used_weight=12.5,
        initial_weight=1010.0,
        spool_weight=190.0,
        tags=[{"uid": "E0AA", "format": "openprinttag", "added": "2026-12-05T10:00:00"}],
    )
    data["filament"].update(
        name="Galaxy Black",
        vendor={"id": 3, "name": "Prusament", "empty_spool_weight": 201.0},
        weight=1000.0,
        spool_weight=195.0,
        article_number="8594173675100",
        multi_color_hexes="111111, 222222,,",
    )
    return data


# detail


async def test_detail_reads_what_a_tag_needs():
    sm = client(FakeSpoolman([full_spool()]), uuid_field="instance_uuid")
    detail = await sm.detail(7)
    assert detail is not None
    assert detail.spool.id == 7
    assert detail.spool.name == "Prusament Galaxy Black"
    assert detail.spool.used_weight == 12.5
    assert detail.vendor == "Prusament"
    assert detail.filament_name == "Galaxy Black"
    assert detail.article_number == "8594173675100"
    assert detail.filament_weight == 1000.0
    assert detail.initial_weight == 1010.0
    assert detail.tare == 190.0
    assert detail.multi_color_hexes == ("111111", "222222")
    assert detail.tag_uids == ("E0AA",)
    await sm.aclose()


@pytest.mark.parametrize(
    ("drop", "tare"),
    [
        ((), 190.0),
        (("spool",), 195.0),
        (("spool", "filament"), 201.0),
        (("spool", "filament", "vendor"), None),
    ],
)
async def test_detail_tare_falls_back_from_the_spool_to_the_filament_to_the_vendor(drop, tare):
    data = full_spool()
    if "spool" in drop:
        del data["spool_weight"]
    if "filament" in drop:
        del data["filament"]["spool_weight"]
    if "vendor" in drop:
        del data["filament"]["vendor"]["empty_spool_weight"]
    sm = client(FakeSpoolman([data]))
    assert (await sm.detail(7)).tare == tare
    await sm.aclose()


async def test_detail_of_a_bare_spool_has_no_fallbacks():
    """No vendor, name, weights or tags: each is None or empty, and the name isn't the
    merged one `Spool` has."""
    data = spool(7)
    del data["filament"]["name"]
    data["filament"]["article_number"] = 12345  # Read as text, whatever its JSON type.
    sm = client(FakeSpoolman([data]))
    detail = await sm.detail(7)
    assert detail.spool.name == "PLA"
    assert (detail.vendor, detail.filament_name) == (None, None)
    assert detail.article_number == "12345"
    assert (detail.filament_weight, detail.initial_weight, detail.tare) == (None, None, None)
    assert (detail.multi_color_hexes, detail.tag_uids) == ((), ())
    await sm.aclose()


async def test_detail_of_a_missing_spool_is_none():
    sm = client(FakeSpoolman([]))
    assert await sm.detail(7) is None
    await sm.aclose()


async def test_detail_that_cant_be_read_is_a_bad_answer():
    sm = answering(200, {"id": 7, "tags": [{"no uid": 1}]})
    with pytest.raises(BadAnswer, match="can't read spool 7"):
        await sm.detail(7)
    await sm.aclose()


async def test_detail_error_is_raised():
    sm = answering(500, {})
    with pytest.raises(BadAnswer):
        await sm.detail(7)
    await sm.aclose()


async def test_detail_500_with_a_readable_spool_body_is_still_an_error():
    sm = answering(500, full_spool())
    with pytest.raises(BadAnswer) as raised:
        await sm.detail(7)
    assert raised.value.status == 500
    await sm.aclose()


async def test_detail_reads_the_uuid_flag_and_claim_fields():
    data = full_spool()
    data["extra"] = {
        "instance_uuid": json.dumps("0c6b9a4e-58b4-4d39-9d0e-3c6f0e0b2a17"),
        "bridge_flag": json.dumps("check me"),
        "claim": json.dumps(True),
    }
    sm = client(
        FakeSpoolman([data]),
        uuid_field="instance_uuid",
        flag_field="bridge_flag",
        claim_field="claim",
    )
    got = (await sm.detail(7)).spool
    assert got.instance_uuid == "0c6b9a4e-58b4-4d39-9d0e-3c6f0e0b2a17"
    assert got.flag == "check me"
    assert got.claim is True
    await sm.aclose()


async def test_detail_keeps_a_tare_of_zero():
    data = full_spool()
    data["spool_weight"] = 0
    sm = client(FakeSpoolman([data]))
    assert (await sm.detail(7)).tare == 0
    await sm.aclose()


# version


@pytest.mark.parametrize(
    ("text", "version"),
    [
        ("0.27.1", (0, 27, 1)),
        ("0.22", (0, 22)),
        ("v0.27.0-rc1", (0, 27, 0)),
        ("unknown", None),
        (None, None),
    ],
)
async def test_version_is_read_as_numbers(text, version):
    fake = FakeSpoolman([])
    fake.version = text
    sm = client(fake)
    assert await sm.version() == version
    await sm.aclose()


async def test_version_without_a_version_is_a_bad_answer():
    sm = answering(200, {"debug_mode": False})
    with pytest.raises(BadAnswer, match="can't read Spoolman's info"):
        await sm.version()
    await sm.aclose()


async def test_version_error_is_raised():
    sm = answering(500, {"version": "0.27.1"})
    with pytest.raises(BadAnswer) as raised:
        await sm.version()
    assert raised.value.status == 500
    await sm.aclose()


# set_used_weight


async def test_set_used_weight_patches_the_spool():
    fake = FakeSpoolman([spool(7)])
    sm = client(fake)
    await sm.set_used_weight(7, 120.5)
    assert fake.spools[7]["used_weight"] == 120.5
    assert fake.writes == [("used_weight", 7, 120.5)]
    with pytest.raises(NotFound):
        await sm.set_used_weight(8, 1.0)
    await sm.aclose()


# spools_with_uuid


async def test_spools_with_uuid_finds_archived_spools_ignoring_case():
    value = "0c6b9a4e-58b4-4d39-9d0e-3c6f0e0b2a17"
    held = spool(7)
    held["extra"] = {"instance_uuid": json.dumps(value.upper())}
    archived = {**spool(8), "archived": True, "extra": {"instance_uuid": json.dumps(value)}}
    other = {**spool(9), "extra": {"instance_uuid": json.dumps(str(value[::-1]))}}
    sm = client(FakeSpoolman([held, archived, other, spool(10)]), uuid_field="instance_uuid")
    assert [s.id for s in await sm.spools_with_uuid(value)] == [7, 8]
    await sm.aclose()


async def test_spools_with_uuid_wants_the_whole_uuid():
    value = "0c6b9a4e-58b4-4d39-9d0e-3c6f0e0b2a17"
    near = [value[:-1], value + "0", "x" + value, value[1:]]
    spools = [
        {**spool(7 + i), "extra": {"instance_uuid": json.dumps(text)}}
        for i, text in enumerate(near)
    ]
    sm = client(FakeSpoolman(spools), uuid_field="instance_uuid")
    assert await sm.spools_with_uuid(value) == []
    await sm.aclose()


async def test_spools_with_uuid_needs_the_uuid_field():
    sm = client(FakeSpoolman([]))
    with pytest.raises(ValueError, match="no uuid_field"):
        await sm.spools_with_uuid("x")
    await sm.aclose()


# link_tag


async def test_link_tag_links_once_and_returns_the_normalized_uid():
    fake = FakeSpoolman([spool(7)])
    sm = client(fake, uuid_field="instance_uuid")
    assert await sm.link_tag(7, UID, "openprinttag") == NORMAL_UID
    assert await sm.link_tag(7, UID.lower()) == NORMAL_UID
    assert fake.writes == [("tag", 7, NORMAL_UID)]
    assert (await sm.detail(7)).tag_uids == (NORMAL_UID,)
    await sm.aclose()


async def test_link_tag_sends_the_format_only_when_given_and_stores_it():
    fake = FakeSpoolman([spool(7), spool(8)])
    bodies = []

    def handle(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return fake.handle(request)

    sm = Spoolman("http://spoolman", transport=httpx.MockTransport(handle))
    await sm.link_tag(7, UID, "openprinttag")
    await sm.link_tag(8, "E0AA")
    assert bodies == [{"uid": UID, "format": "openprinttag"}, {"uid": "E0AA"}]
    assert fake.spools[7]["tags"][0]["format"] == "openprinttag"
    assert "format" not in fake.spools[8]["tags"][0]
    await sm.aclose()


async def test_link_tag_held_by_another_spool_names_it():
    fake = FakeSpoolman([spool(7), spool(8)])
    sm = client(fake)
    await sm.link_tag(7, UID)
    with pytest.raises(TagTaken) as raised:
        await sm.link_tag(8, UID)
    assert (raised.value.spool_id, raised.value.filament_id) == (7, None)
    assert raised.value.status == 409
    assert "409 Conflict for POST /api/v1/spool/8/tag" in str(raised.value)
    await sm.aclose()


async def test_link_tag_held_by_a_filament_names_it():
    fake = FakeSpoolman([spool(7)])
    fake.filament_tags[NORMAL_UID] = 4
    sm = client(fake)
    with pytest.raises(TagTaken) as raised:
        await sm.link_tag(7, UID)
    assert (raised.value.spool_id, raised.value.filament_id) == (None, 4)
    await sm.aclose()


@pytest.mark.parametrize("body", ["not json", ["a list"], {"message": "taken", "spool_id": "7"}])
async def test_link_tag_conflict_with_an_odd_body_names_no_holder(body):
    if body == "not json":
        transport = httpx.MockTransport(lambda request: httpx.Response(409, text=body))
        sm = Spoolman("http://spoolman", transport=transport)
    else:
        sm = answering(409, body)
    with pytest.raises(TagTaken) as raised:
        await sm.link_tag(7, UID)
    assert (raised.value.spool_id, raised.value.filament_id) == (None, None)
    await sm.aclose()


async def test_link_tag_to_a_missing_spool_is_not_found():
    sm = client(FakeSpoolman([]))
    with pytest.raises(NotFound) as raised:
        await sm.link_tag(7, UID)
    assert not isinstance(raised.value, TagsUnsupported)
    await sm.aclose()


async def test_link_tag_with_a_bad_uid_is_rejected():
    sm = client(FakeSpoolman([spool(7)]))
    with pytest.raises(Rejected) as raised:
        await sm.link_tag(7, "not a uid")
    assert raised.value.status == 400
    await sm.aclose()


@pytest.mark.parametrize("version", ["0.26.1", "0.22"])
async def test_tag_routes_before_0_27_0_are_unsupported_not_a_missing_spool(version):
    fake = FakeSpoolman([spool(7)])
    fake.version = version
    sm = client(fake)
    with pytest.raises(TagsUnsupported) as raised:
        await sm.link_tag(7, UID)
    assert not isinstance(raised.value, NotFound)
    assert raised.value.status == 404
    with pytest.raises(TagsUnsupported):
        await sm.scan_tag(UID, IMAGE)
    await sm.aclose()


async def test_link_tag_answer_without_a_uid_is_a_bad_answer():
    sm = answering(201, {"added": "now"})
    with pytest.raises(BadAnswer, match="can't read spool 7's tag"):
        await sm.link_tag(7, UID)
    await sm.aclose()


# tag_holder


async def test_tag_holder_names_the_spool_archived_or_not_and_the_filament():
    held = {**spool(7), "archived": True, "tags": [{"uid": NORMAL_UID}]}
    fake = FakeSpoolman([spool(6), held])
    sm = client(fake)
    assert await sm.tag_holder(UID) == (7, None)
    assert await sm.tag_holder("E0-00-00-00-00-00-00-01") == (None, None)
    del fake.spools[7]
    fake.filament_tags[NORMAL_UID] = 4
    assert await sm.tag_holder(UID.lower()) == (None, 4)
    await sm.aclose()


async def test_tag_holder_on_a_spoolman_without_tags_finds_nothing():
    """Spoolman before 0.27.0 ignores the filter and lists everything, with no tags."""
    fake = FakeSpoolman([spool(7)])
    fake.filament_tags[NORMAL_UID] = 4
    fake.version = "0.26.1"
    sm = client(fake)
    assert await sm.tag_holder(UID) == (None, None)
    await sm.aclose()


async def test_tag_holder_filters_the_list_itself():
    """A Spoolman before 0.27.0 ignores the filter and lists every spool and filament,
    here with tags of other chips."""

    def handle(request):
        return httpx.Response(200, json=[{"id": 9, "tags": [{"uid": "E0BB"}]}, {"id": 10}])

    sm = Spoolman("http://spoolman", transport=httpx.MockTransport(handle))
    assert await sm.tag_holder("e0:aa") == (None, None)
    assert await sm.tag_holder("e0:bb") == (9, 9)


async def test_tag_holder_sends_the_filter():
    seen = []

    def handle(request):
        seen.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=[{"id": 9, "tags": [{"uid": "E0AA"}]}])

    sm = Spoolman("http://spoolman", transport=httpx.MockTransport(handle))
    assert await sm.tag_holder("e0:aa") == (9, 9)
    assert seen == [
        ("/api/v1/spool", {"tag": "e0:aa", "allow_archived": "true"}),
        ("/api/v1/filament", {"tag": "e0:aa"}),
    ]
    await sm.aclose()


async def test_tag_holder_errors_are_raised():
    sm = client(FakeSpoolman([]))
    with pytest.raises(Rejected) as raised:
        await sm.tag_holder("not hex")
    assert raised.value.status == 400
    await sm.aclose()
    sm = answering(200, [{"tags": [{"uid": NORMAL_UID}]}])
    with pytest.raises(BadAnswer, match="can't read Spoolman's spools with tag"):
        await sm.tag_holder(UID)
    await sm.aclose()


# scan_tag


async def test_scan_tag_sends_the_image_as_the_station():
    fake = FakeSpoolman([])
    sm = client(fake)
    answer = await sm.scan_tag(UID, IMAGE)
    assert answer == ScanAnswer(NORMAL_UID, None, None, created=False, decoded=True)
    assert fake.scans == [
        {
            "uid": UID,
            "reader_id": READER_ID,
            "name": READER_NAME,
            "format": "openprinttag",
            "payload_b64": base64.b64encode(IMAGE).decode("ascii"),
        }
    ]
    await sm.aclose()


async def test_scan_tag_with_create_makes_a_linked_spool_once():
    fake = FakeSpoolman([spool(7)])
    sm = client(fake)
    first = await sm.scan_tag(UID, IMAGE, create=True)
    assert first == ScanAnswer(NORMAL_UID, 8, None, created=True, decoded=True)
    assert fake.scans[0]["create"] is True
    assert (await sm.detail(8)).tag_uids == (NORMAL_UID,)
    assert (await sm.detail(8)).spool.used_weight == 0
    again = await sm.scan_tag(UID, IMAGE, create=True)
    assert again == ScanAnswer(NORMAL_UID, 8, None, created=False, decoded=True)
    await sm.aclose()


async def test_scan_tag_with_create_that_spoolman_refuses_creates_nothing():
    fake = FakeSpoolman([])
    fake.creates = lambda spool_id: None
    sm = client(fake)
    assert await sm.scan_tag(UID, IMAGE, create=True) == ScanAnswer(
        NORMAL_UID, None, None, created=False, decoded=False
    )
    fake.decodes = False
    assert await sm.scan_tag(UID, IMAGE, create=True) == ScanAnswer(
        NORMAL_UID, None, None, created=False, decoded=False
    )
    assert fake.spools == {}
    await sm.aclose()


async def test_scan_tag_of_a_uid_on_a_filament_matches_the_filament():
    fake = FakeSpoolman([])
    fake.filament_tags[NORMAL_UID] = 4
    sm = client(fake)
    answer = await sm.scan_tag(UID, IMAGE, create=True)
    assert answer == ScanAnswer(NORMAL_UID, None, 4, created=False, decoded=True)
    await sm.aclose()


async def test_scan_tag_on_0_27_0_ignores_create_and_says_nothing_of_it():
    fake = FakeSpoolman([])
    fake.version = "0.27.0"
    sm = client(fake)
    answer = await sm.scan_tag(UID, IMAGE, create=True)
    assert answer == ScanAnswer(NORMAL_UID, None, None, created=None, decoded=False)
    assert fake.spools == {}
    await sm.aclose()


@pytest.mark.parametrize(
    "body",
    [
        {"matched_spool_id": None},
        {"uid": "E0AA", "matched_spool_id": "7"},
        {"uid": "E0AA", "matched_filament_id": True},
        {"uid": "E0AA", "created": "yes"},
        ["E0AA"],
    ],
)
async def test_scan_tag_answer_that_cant_be_read_is_a_bad_answer(body):
    sm = answering(200, body)
    with pytest.raises(BadAnswer, match="can't read Spoolman's tag scan"):
        await sm.scan_tag(UID, IMAGE)
    await sm.aclose()


async def test_scan_tag_other_404_is_not_found():
    """A 404 that isn't FastAPI's, such as a proxy's, isn't taken for an old Spoolman."""
    transport = httpx.MockTransport(lambda request: httpx.Response(404, text="<html>no</html>"))
    sm = Spoolman("http://spoolman", transport=transport)
    with pytest.raises(NotFound) as raised:
        await sm.scan_tag(UID, IMAGE)
    assert not isinstance(raised.value, TagsUnsupported)
    await sm.aclose()


# The fake's strict extra fields, which the integration suite checks against Spoolman


async def test_strict_fake_refuses_an_extra_field_that_isnt_registered():
    fake = FakeSpoolman([spool(7)])
    fake.strict_extra = True
    sm = client(fake)
    with pytest.raises(Rejected, match="Unknown extra field instance_uuid") as raised:
        await sm.set_extra(7, "instance_uuid", "x")
    assert raised.value.status == 400
    await sm.ensure_field("instance_uuid", "Instance UUID")
    await sm.set_extra(7, "instance_uuid", "x")
    assert fake.spools[7]["extra"]["instance_uuid"] == '"x"'
    await sm.aclose()


async def test_the_fake_refuses_a_negative_used_weight_as_spoolman_does():
    fake = FakeSpoolman([spool(7)])
    sm = client(fake)
    with pytest.raises(Rejected):
        await sm.set_used_weight(7, -1.0)
    assert fake.spools[7].get("used_weight") != -1.0
    await sm.aclose()
