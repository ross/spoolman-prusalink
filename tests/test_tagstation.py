import asyncio
import json
import socket
from pathlib import Path

import pytest
from tagstation_fake import CHIP_BYTES, UID, FakeStation, Response

from spoolman_prusalink.errors import BadAnswer, Busy, Rejected, Unreachable
from spoolman_prusalink.tagstation import (
    SETTLE_LIMIT,
    ImageError,
    TagReading,
    TagStation,
    claimed_size,
)

FACTORY = (Path(__file__).parent / "fixtures" / "prusament-factory-tag.bin").read_bytes()
KEY = "px7tsbK3C7bpXHr2OevEV2ZMg/FsNBw2+O2gNPbXqAU="
# A tag whose container already claims the factory image's size, and nothing else.
FACTORY_CONTAINER = FACTORY[:4]


def station(fake: FakeStation, sleep=None) -> TagStation:
    sleep = sleep or fake.sleep
    return TagStation("tag-station.local", KEY, client=fake, sleep=sleep, clock=fake.monotonic)


def answer(data) -> Response:
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return Response(success=True, response_data=raw)


def test_the_factory_fixture_is_the_tag_as_read():
    assert len(FACTORY) == 312
    assert FACTORY.startswith(bytes.fromhex("e1402701"))
    assert b"application/vnd.openprinttag" in FACTORY
    assert FACTORY[-1] == 0xFE


@pytest.mark.parametrize(
    ("memory", "size"),
    [
        (bytes.fromhex("e1402701"), 312),
        (bytes.fromhex("e2402801"), 320),
        (bytes.fromhex("e1400001 00000028"), 320),
        (bytes.fromhex("e1400001"), None),  # an 8-byte container cut short
        (bytes.fromhex("e14027"), None),
        (bytes.fromhex("01402701"), None),
        (bytes(8), None),
        (b"", None),
    ],
)
def test_claimed_size_reads_the_capability_container(memory, size):
    assert claimed_size(memory) == size


async def test_read_returns_the_tag_on_the_reader():
    client = station(FakeStation(FACTORY))
    assert await client.read() == TagReading(UID, FACTORY, False)


async def test_read_returns_none_with_no_tag():
    assert await station(FakeStation()).read() is None


async def test_write_image_writes_a_blank_tag_in_two_steps():
    fake = FakeStation(bytes(8))
    await station(fake).write_image(UID, FACTORY)
    assert fake.writes == [(0, FACTORY_CONTAINER), (0, FACTORY)]
    assert fake.chip[: len(FACTORY)] == FACTORY


async def test_write_image_writes_a_tag_with_the_container_in_one_step():
    fake = FakeStation(FACTORY_CONTAINER)
    await station(fake).write_image(UID, FACTORY)
    assert fake.writes == [(0, FACTORY)]
    assert fake.chip[: len(FACTORY)] == FACTORY


async def test_write_image_leaves_the_bytes_past_the_image_alone():
    marker = bytes.fromhex("a1a2a3a4 b1b2b3b4")
    fake = FakeStation(bytes.fromhex("e1402801") + bytes(308) + marker)
    # The image claims 320 bytes and is 312 long, so the reader holds the marker
    # throughout, and a client that padded the image would overwrite it.
    image = bytes.fromhex("e1402801") + FACTORY[4:]
    await station(fake).write_image(UID, image)
    assert fake.chip[:312] == image
    assert fake.chip[312:CHIP_BYTES] == marker


async def test_write_image_writes_block_0_alone_when_the_container_differs():
    fake = FakeStation(bytes.fromhex("e1402801"))
    await station(fake).write_image(UID, FACTORY)
    assert fake.writes == [(0, FACTORY_CONTAINER), (0, FACTORY)]
    assert fake.chip[: len(FACTORY)] == FACTORY


async def test_write_image_replaces_a_foreign_block_0():
    image = bytes.fromhex("e1400201") + bytes(range(12))
    fake = FakeStation(bytes.fromhex("01020304"))
    await station(fake).write_image(UID, image)
    assert fake.writes == [(0, image[:4]), (0, image)]
    assert fake.chip[:16] == image


async def test_a_container_write_reads_the_whole_chip_back():
    # On the station, a blank tag reads as 8 zero bytes, and after this container it
    # reads as 320, the last block too.
    fake = FakeStation(bytes(8))
    client = station(fake)
    assert (await client.read()).memory == bytes(8)
    await client.write_image(UID, bytes.fromhex("e1402801"))
    assert (await client.read()).memory == bytes.fromhex("e1402801") + bytes(316)


async def test_a_tag_that_claims_more_than_the_chip_reads_as_no_tag():
    assert await station(FakeStation(bytes.fromhex("e1400001 0000ffff"))).read() is None


async def test_write_image_refuses_an_8_byte_container_before_any_io():
    # Written over a 4-byte container in one write, block 0 could land without block 1,
    # and the size would come from bytes 6 and 7 of the old content.
    fake = FakeStation(FACTORY)
    image = bytes.fromhex("e1400001 00000028") + FACTORY[8:]
    with pytest.raises(ImageError, match="8-byte capability container"):
        await station(fake).write_image(UID, image)
    assert fake.connects == 0


@pytest.mark.parametrize(
    "tag",
    [
        pytest.param(bytes.fromhex("e1400001 00000028"), id="8-byte container"),
        pytest.param(bytes.fromhex("01020004 12345678"), id="foreign block 0, byte 2 is 0"),
    ],
)
async def test_write_image_resends_block_0_alone_when_it_doesnt_land(tag):
    # Had block 1 landed without block 0, the 8-byte container's size would come from the
    # factory image's bytes 6 and 7, 2,424 bytes, and the reader could never read the tag.
    fake = FakeStation(tag, drop={0})
    await station(fake).write_image(UID, FACTORY)
    assert fake.writes == [(0, FACTORY_CONTAINER), (0, FACTORY_CONTAINER), (0, FACTORY)]
    assert fake.chip[: len(FACTORY)] == FACTORY


async def test_write_image_fails_when_block_0_doesnt_take():
    fake = FakeStation(bytes(8), stuck={0: bytes(4)})
    with pytest.raises(BadAnswer, match="differs from the image at byte 0 after 3 writes"):
        await station(fake).write_image(UID, FACTORY)
    assert fake.writes == [(0, FACTORY_CONTAINER)] * 3


async def test_write_image_fails_when_the_reader_holds_too_little_for_the_image():
    fake = FakeStation(bytes(8))
    sleep = fake.sleep

    async def short_read(seconds):
        await sleep(seconds)
        if not fake.write_pending:
            fake.held = fake.held[:300]

    client = station(fake, sleep=short_read)
    with pytest.raises(BadAnswer, match="holds 300 bytes .* 312-byte image"):
        await client.write_image(UID, FACTORY)
    assert fake.writes == [(0, FACTORY_CONTAINER)]


@pytest.mark.parametrize(
    ("image", "message"),
    [
        (bytes(312), "doesn't start with a capability container"),
        (bytes.fromhex("e1402901") + bytes(4), "claims 328 bytes, and the chip has 320"),
        (bytes.fromhex("e1400101") + bytes(8), "is 12 bytes, past the 8 it claims"),
    ],
)
async def test_write_image_refuses_an_image_before_any_io(image, message):
    fake = FakeStation(bytes(8))
    with pytest.raises(ImageError, match=message):
        await station(fake).write_image(UID, image)
    assert fake.connects == 0


async def test_write_image_checks_the_image_against_the_chip_size_given():
    with pytest.raises(ImageError, match="the chip has 256"):
        await station(FakeStation(bytes(8))).write_image(UID, FACTORY, chip_bytes=256)


async def test_write_image_refuses_another_tag():
    fake = FakeStation(bytes(8))
    with pytest.raises(Rejected, match="tag E0-OTHER isn't on the reader"):
        await station(fake).write_image("E0-OTHER", FACTORY)
    assert fake.writes == []


async def test_write_image_refuses_with_no_tag():
    with pytest.raises(Rejected, match="isn't on the reader"):
        await station(FakeStation()).write_image(UID, FACTORY)


async def test_write_image_waits_for_a_pending_write_first():
    fake = FakeStation(FACTORY_CONTAINER)
    fake.write_pending = True
    await station(fake).write_image(UID, FACTORY)
    assert fake.writes == [(0, FACTORY)]


async def test_write_image_retries_a_busy_reader():
    fake = FakeStation(FACTORY_CONTAINER, busy=4)
    await station(fake).write_image(UID, FACTORY)
    assert fake.writes == [(0, FACTORY)]
    assert fake.clock == pytest.approx(0.4 + 0.75)  # four retries, then three settle polls


async def test_write_image_gives_up_on_a_reader_that_stays_busy():
    fake = FakeStation(FACTORY_CONTAINER, busy=5)
    with pytest.raises(Busy, match="busy 5 times"):
        await station(fake).write_image(UID, FACTORY)
    assert fake.writes == []


async def test_write_image_reports_another_refusal():
    fake = FakeStation(FACTORY_CONTAINER, refusals=["the last write hasn't been read back"])
    with pytest.raises(Rejected, match="refused the write: the last write hasn't been read back"):
        await station(fake).write_image(UID, FACTORY)
    assert fake.writes == []


async def test_write_image_resends_a_torn_write():
    fake = FakeStation(FACTORY_CONTAINER, drop={10, 11, 40})
    await station(fake).write_image(UID, FACTORY)
    assert fake.writes == [(0, FACTORY), (0, FACTORY)]
    assert fake.chip[: len(FACTORY)] == FACTORY


async def test_write_image_fails_when_the_tag_never_matches():
    fake = FakeStation(FACTORY_CONTAINER, stuck={2: b"\xff" * 4})
    with pytest.raises(BadAnswer, match="differs from the image at byte 8 after 3 writes"):
        await station(fake).write_image(UID, FACTORY)
    assert len(fake.writes) == 3


async def test_write_image_gives_up_on_a_tag_that_never_settles():
    fake = FakeStation(FACTORY_CONTAINER, settles=False)
    with pytest.raises(BadAnswer, match="didn't read tag .* again in 8 s"):
        await station(fake).write_image(UID, FACTORY)
    assert fake.clock == pytest.approx(SETTLE_LIMIT)


@pytest.mark.parametrize("knob", ["leave_at", "swap_at"])
async def test_write_image_notices_the_tag_leaving_while_it_waits(knob):
    fake = FakeStation(bytes(8), settles=False, **{knob: 3.0})
    with pytest.raises(Rejected, match=f"tag {UID} isn't on the reader"):
        await station(fake).write_image(UID, FACTORY)
    assert fake.clock == pytest.approx(3.0)


async def test_a_failed_connect_is_unreachable_and_the_next_call_connects_again():
    fake = FakeStation(FACTORY, fail_connect=1)
    client = station(fake)
    with pytest.raises(Unreachable, match="tag-station.local: connection refused"):
        await client.read()
    assert (await client.read()).uid == UID
    assert fake.connects == 1


async def test_a_timeout_drops_the_connection_and_the_next_call_reconnects():
    fake = FakeStation(FACTORY)
    client = station(fake)
    await client.read()
    fake.fail_execute = 1
    with pytest.raises(Unreachable, match="TimeoutError"):
        await client.read()
    assert not fake.connected
    assert (await client.read()).uid == UID
    assert fake.connects == 2


async def test_a_failed_disconnect_after_a_timeout_still_reports_the_timeout():
    fake = FakeStation(FACTORY, fail_disconnect=True)
    client = station(fake)
    await client.read()
    fake.fail_execute = 1
    with pytest.raises(Unreachable, match="TimeoutError") as raised:
        await client.read()
    assert isinstance(raised.value.__cause__, TimeoutError)
    assert fake.disconnects == 1


async def test_a_cancelled_connect_leaves_no_connection_open():
    fake = FakeStation(FACTORY, cancel_list=True)
    client = station(fake)
    with pytest.raises(asyncio.CancelledError):
        await client.read()
    assert not fake.connected
    await client.aclose()
    fake.cancel_list = False
    assert (await client.read()).uid == UID
    assert fake.connects == 2


async def test_the_real_library_reports_a_refused_connection_as_unreachable():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    client = TagStation("127.0.0.1", KEY, port=port)
    with pytest.raises(Unreachable, match="127.0.0.1"):
        await client.read()
    await client.aclose()


async def test_connecting_looks_the_actions_up_once():
    fake = FakeStation(FACTORY)
    client = station(fake)
    await client.read()
    await client.read()
    assert fake.connects == 1


async def test_a_missing_action_is_a_bad_answer():
    client = station(FakeStation(FACTORY, actions=("read_tag",)))
    with pytest.raises(BadAnswer, match="no write_tag action"):
        await client.write_image(UID, FACTORY)


@pytest.mark.parametrize(
    "response",
    [
        answer(b"not json"),
        answer(b"[]"),
        answer({"uid": UID, "write_pending": False}),
        answer({"uid": UID, "memory": "zz", "write_pending": False}),
        answer({"uid": UID, "memory": 12, "write_pending": False}),
        answer({"uid": 7, "memory": "", "write_pending": False}),
        answer({"uid": UID, "memory": "", "write_pending": "no"}),
        None,
    ],
)
async def test_read_reports_an_answer_it_cant_read(response):
    client = station(FakeStation(FACTORY, answers=[response]))
    with pytest.raises(BadAnswer, match="can't read the tag station's read_tag answer"):
        await client.read()


async def test_read_reports_a_failed_read_tag():
    fake = FakeStation(FACTORY, answers=[Response(success=False, error_message="oops")])
    with pytest.raises(BadAnswer, match="read_tag failed: oops"):
        await station(fake).read()


async def test_write_reports_an_answer_it_cant_read():
    fake = FakeStation(FACTORY_CONTAINER)
    execute = fake.execute_service

    async def no_write_answer(action, data, *, return_response=None):
        answer = await execute(action, data, return_response=return_response)
        return None if action.name == "write_tag" else answer

    fake.execute_service = no_write_answer
    with pytest.raises(BadAnswer, match="can't read the tag station's write_tag answer"):
        await station(fake).write_image(UID, FACTORY)


async def test_aclose_disconnects_a_connection():
    fake = FakeStation(FACTORY)
    client = station(fake)
    await client.read()
    await client.aclose()
    assert (fake.connected, fake.disconnects) == (False, 1)
    await client.aclose()
    assert fake.disconnects == 1


async def test_aclose_swallows_a_failed_disconnect():
    fake = FakeStation(FACTORY, fail_disconnect=True)
    client = station(fake)
    await client.read()
    await client.aclose()
    await client.aclose()
    assert fake.disconnects == 1


async def test_aclose_does_nothing_without_a_connection():
    fake = FakeStation(FACTORY)
    await station(fake).aclose()
    assert fake.disconnects == 0
