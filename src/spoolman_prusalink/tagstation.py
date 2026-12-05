"""Tag station client: reads the tag on the station's reader and writes an image to it.

The station is the ESPHome device in esphome/. Its two API actions, `read_tag` and
`write_tag`, and the rules a caller must follow are in esphome/README.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aioesphomeapi import APIClient, APIConnectionError

from .errors import BadAnswer, Busy, Rejected, Unreachable, parsing

# An ICODE SLIX2 tag, the chip in an OpenPrintTag: 80 blocks of 4 bytes.
SLIX2_BYTES = 320

# The device's refusal while a poll is in progress, which passes. It refuses for about
# 60 ms of each second, so a retry after 100 ms normally goes through. A reader that can't
# load its RF configuration answers the same, and doesn't recover.
BUSY_MESSAGE = "the reader is busy, try again"
BUSY_TRIES = 5
BUSY_WAIT = 0.1

# How often and how long to wait for the reader to read the tag again after a write.
# A write whose 79 blocks all go unacknowledged takes about 5 s before the reader reads
# again, so the limit must stay above 6 s.
SETTLE_POLL = 0.25
SETTLE_LIMIT = 8.0

# What the library raises when the connection fails or an answer doesn't come.
_CONNECTION_ERRORS = (APIConnectionError, TimeoutError)

# The device rewrites only the blocks that differ, so a resend repairs a torn write, as
# long as the tag stays readable. `write_image` makes sure it does.
WRITE_TRIES = 3


@dataclass(frozen=True)
class TagReading:
    """The tag on the reader. `memory` is the reader's copy, which is old while
    `write_pending` is true."""

    uid: str
    memory: bytes
    write_pending: bool


class ImageError(ValueError):
    """An image that must not be written to the tag."""


def claimed_size(memory: bytes) -> int | None:
    """The tag size in bytes that the capability container at the start of `memory`
    claims, or None when there's no container or it's too short to tell."""
    if len(memory) < 4 or memory[0] not in (0xE1, 0xE2):
        return None
    if memory[2]:
        return memory[2] * 8
    if len(memory) < 8:
        return None
    return int.from_bytes(memory[6:8], "big") * 8  # an 8-byte container


def _check_image(image: bytes, chip_bytes: int) -> None:
    size = claimed_size(image)
    if size is None:
        raise ImageError("the image doesn't start with a capability container")
    # With an 8-byte container, blocks 0 and 1 set the size together, and a write that
    # lands on only one of them can leave a size the reader can't read. With the 4-byte
    # form, which an OpenPrintTag uses, block 0 alone sets it.
    if not image[2]:
        raise ImageError("the image has an 8-byte capability container; use the 4-byte form")
    # The reader reads up to the claimed size, and it can't read past the chip's end.
    if size > chip_bytes:
        raise ImageError(f"the image claims {size} bytes, and the chip has {chip_bytes}")
    if len(image) > size:
        raise ImageError(f"the image is {len(image)} bytes, past the {size} it claims")


class TagStation:
    def __init__(
        self,
        host: str,
        key: str,
        *,
        port: int = 6053,
        client: Any = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._host = host
        self._client = APIClient(host, port, None, noise_psk=key) if client is None else client
        self._sleep = sleep
        self._clock = clock
        # The device's actions by name, while connected.
        self._actions: dict[str, Any] | None = None

    async def aclose(self) -> None:
        # `_connect` leaves no connection open without the actions.
        if self._actions is not None:
            self._actions = None
            await self._disconnect()

    async def read(self) -> TagReading | None:
        """The tag on the reader, or None when there's none."""
        resp = await self._execute("read_tag", {})
        with parsing("the tag station's read_tag answer"):
            if not resp.success:
                raise BadAnswer(f"the tag station's read_tag failed: {resp.error_message}")
            data = json.loads(resp.response_data)
            uid, pending = data["uid"], data["write_pending"]
            if not isinstance(uid, str) or not isinstance(pending, bool):
                raise TypeError(f"uid is {uid!r} and write_pending is {pending!r}")
            memory = bytes.fromhex(data["memory"])
        return TagReading(uid, memory, pending) if uid else None

    async def write_image(self, uid: str, image: bytes, *, chip_bytes: int = SLIX2_BYTES) -> None:
        """Write `image` at the start of tag `uid`. Returns once the tag reads back with it.

        Raises `ImageError` before any I/O for an image the station mustn't write.
        """
        _check_image(image, chip_bytes)
        reading = await self._settle(uid)
        if reading.memory[:4] != image[:4]:
            # The reader sizes its copy of the tag from block 0, and from block 1 too when
            # byte 2 is 0. It doesn't retry a block the tag didn't acknowledge, so a write
            # that changes both can land on one and leave a size past the chip, which the
            # station can't read or repair. Block 0 on its own lands or doesn't, and once
            # it holds the image's container, no other block changes the size.
            reading = await self._write_until(uid, image[:4])
        if len(reading.memory) < len(image):
            raise BadAnswer(
                f"the reader holds {len(reading.memory)} bytes of tag {uid}, "
                f"too few for the {len(image)}-byte image"
            )
        await self._write_until(uid, image)

    async def _write_until(self, uid: str, data: bytes) -> TagReading:
        """Write `data` at the start of the tag, and resend it until the tag reads back
        with it."""
        for _ in range(WRITE_TRIES):
            reading = await self._put(uid, data)
            written = reading.memory[: len(data)]
            if written == data:
                return reading
        pairs = enumerate(zip(written, data, strict=False))
        offset = next((i for i, (a, b) in pairs if a != b), len(written))
        raise BadAnswer(
            f"tag {uid} still differs from the image at byte {offset} after {WRITE_TRIES} writes"
        )

    async def _put(self, uid: str, data: bytes) -> TagReading:
        await self._write(uid, data)
        return await self._settle(uid)

    async def _write(self, uid: str, data: bytes) -> None:
        for attempt in range(BUSY_TRIES):
            if attempt:
                await self._sleep(BUSY_WAIT)
            args = {"uid": uid, "offset": 0, "data": data.hex()}
            resp = await self._execute("write_tag", args)
            with parsing("the tag station's write_tag answer"):
                if resp.success:
                    return
                message = resp.error_message
            if message != BUSY_MESSAGE:
                raise Rejected(f"the tag station refused the write: {message}")
        raise Busy(
            f"the tag station's reader was busy {BUSY_TRIES} times; if it stays busy, "
            "see the device's log"
        )

    async def _settle(self, uid: str) -> TagReading:
        """Wait until the reader has read tag `uid` since the last write."""
        deadline = self._clock() + SETTLE_LIMIT
        while True:
            reading = await self.read()
            if reading is None or reading.uid != uid:
                raise Rejected(f"tag {uid} isn't on the reader")
            if not reading.write_pending:
                return reading
            if self._clock() >= deadline:
                raise BadAnswer(f"the reader didn't read tag {uid} again in {SETTLE_LIMIT:g} s")
            await self._sleep(SETTLE_POLL)

    async def _execute(self, name: str, data: dict[str, Any]) -> Any:
        try:
            if self._actions is None:
                self._actions = await self._connect()
            action = self._actions.get(name)
            if action is None:
                raise BadAnswer(f"the tag station has no {name} action")
            return await self._client.execute_service(action, data, return_response=True)
        except _CONNECTION_ERRORS as e:
            # The library's client allows one connection, so drop it before the next try.
            self._actions = None
            await self._disconnect(force=True)
            raise Unreachable(f"tag station {self._host}: {str(e) or type(e).__name__}") from e

    async def _connect(self) -> dict[str, Any]:
        """Connect, and return the device's actions by name."""
        try:
            await self._client.connect(login=True, log_errors=False)
            _, services = await self._client.list_entities_services()
        except BaseException:
            # Also on a cancellation: a connection left open makes the next connect fail.
            await self._disconnect(force=True)
            raise
        return {s.name: s for s in services}

    async def _disconnect(self, force: bool = False) -> None:
        with contextlib.suppress(*_CONNECTION_ERRORS):
            await self._client.disconnect(force=force)
