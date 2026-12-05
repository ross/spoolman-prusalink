"""A fake tag station: an `APIClient` stand-in over a simulated reader and tag.

It follows the device as esphome/README.md and tag_station.cpp describe it. The reader
holds a copy of the tag's memory, sized from the capability container. A write that the
device accepts goes to the chip at once, but `read_tag` keeps returning the old copy with
`write_pending` true until the reader polls again, once a second. Time passes only through
`sleep`, so pass `station.sleep` and `station.monotonic` to the client.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

from aioesphomeapi import APIConnectionError

UID = "E0-04-01-08-00-00-00-01"
CHIP_BYTES = 320
BLOCK = 4
POLL = 1.0


@dataclass
class Action:
    name: str


@dataclass
class Response:
    success: bool
    error_message: str = ""
    response_data: bytes = b""


def held_size(chip: bytes) -> int:
    """How many bytes the reader reads, from block 0, as the reader component does."""
    cc = chip[0] in (0xE1, 0xE2)
    if chip[2] == 0:  # The reader also reads block 1, for an 8-byte container.
        return max(8, int.from_bytes(chip[6:8], "big") * 8) if cc else 8
    return max(BLOCK, chip[2] * 8) if cc else BLOCK


@dataclass
class FakeStation:
    memory: bytes | None = None  # The tag on the reader at the start, from block 0.
    uid: str = UID
    actions: tuple[str, ...] = ("read_tag", "write_tag")

    # Knobs.
    busy: int = 0  # Refuse this many write calls as busy.
    refusals: list[str] = field(default_factory=list)  # Refuse the next writes with these.
    drop: set[int] = field(default_factory=set)  # Blocks the next write doesn't reach.
    stuck: dict[int, bytes] = field(default_factory=dict)  # Blocks that store these bytes.
    settles: bool = True  # False: the reader never reads the tag again after a write.
    fail_connect: int = 0  # Fail this many connects.
    fail_execute: int = 0  # Time out this many action calls.
    fail_disconnect: bool = False  # Disconnecting raises, after dropping the connection.
    cancel_list: bool = False  # Listing the actions is cancelled, after connecting.
    answers: list = field(default_factory=list)  # Responses to the next read_tag calls.
    leave_at: float | None = None  # The tag leaves at the first poll at or after this.
    swap_at: float | None = None  # Another tag replaces it at the first poll after this.

    # What happened.
    clock: float = 0.0
    connected: bool = False
    connects: int = 0
    disconnects: int = 0
    writes: list[tuple[int, bytes]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.chip = bytearray(CHIP_BYTES)
        self.on_reader: str | None = None
        if self.memory is not None:
            self.chip[: len(self.memory)] = self.memory
            self.on_reader = self.uid
        self.held_uid = ""
        self.held = b""
        self.write_pending = False
        self._next_poll = POLL
        self._read_tag()

    # Time.

    def monotonic(self) -> float:
        return self.clock

    async def sleep(self, seconds: float) -> None:
        self.clock += seconds
        while self.clock >= self._next_poll:
            self._poll()
            self._next_poll += POLL

    def _poll(self) -> None:
        if self.leave_at is not None and self.clock >= self.leave_at:
            self.on_reader = None
        if self.swap_at is not None and self.clock >= self.swap_at:
            self.on_reader = "E0-04-01-08-00-00-00-02"
        if (self.on_reader or "") != self.held_uid:  # The reader reports a removal first.
            self.held_uid, self.held, self.write_pending = "", b"", False
        if not self.held_uid or (self.write_pending and self.settles):
            self._read_tag()

    def _read_tag(self) -> None:
        # A container that claims more than the chip has makes the read past its end fail,
        # so the reader keeps what it held, and tries again on the next poll.
        if self.on_reader is None or held_size(self.chip) > CHIP_BYTES:
            return
        self.held_uid = self.on_reader
        self.held = bytes(self.chip[: held_size(self.chip)])
        self.write_pending = False

    # The APIClient methods the client calls.

    async def connect(self, login: bool = False, log_errors: bool = True) -> None:
        assert login and not log_errors
        if self.connected:
            raise APIConnectionError("Already connected")
        if self.fail_connect:
            self.fail_connect -= 1
            raise APIConnectionError("connection refused")
        self.connected = True
        self.connects += 1

    async def disconnect(self, force: bool = False) -> None:
        if not self.connected:
            return
        self.connected = False
        self.disconnects += 1
        if self.fail_disconnect:
            raise APIConnectionError("disconnect failed")

    async def list_entities_services(self) -> tuple[list, list[Action]]:
        if self.cancel_list:
            raise asyncio.CancelledError
        return [], [Action(name) for name in self.actions]

    async def execute_service(self, action: Action, data: dict, *, return_response=None):
        assert self.connected and return_response is True
        if self.fail_execute:
            self.fail_execute -= 1
            raise TimeoutError
        if action.name == "read_tag":
            return self._read_answer()
        error = self._write(data["uid"], data["offset"], data["data"])
        return Response(success=not error, error_message=error)

    def _read_answer(self) -> Response:
        if self.answers:
            return self.answers.pop(0)
        pending = self.write_pending
        body = {"uid": self.held_uid, "memory": self.held.hex(), "write_pending": pending}
        return Response(success=True, response_data=json.dumps(body).encode())

    def _write(self, uid: str, offset: int, data_hex: str) -> str:
        """Apply a write as the device does, or return its refusal, from tag_station.cpp."""
        if self.refusals:
            return self.refusals.pop(0)
        if not self.held_uid or uid != self.held_uid:
            return "that tag isn't on the reader"
        if self.write_pending:
            return "the last write hasn't been read back"
        if not data_hex or len(data_hex) % 2:
            return "the data isn't hex bytes"
        if offset < 0 or offset + len(data_hex) // 2 > len(self.held):
            return "the write goes past the memory the reader holds"
        try:
            data = bytes.fromhex(data_hex)
        except ValueError:
            return "the data isn't hex bytes"
        if self.busy:
            self.busy -= 1
            return "the reader is busy, try again"
        new = bytearray(self.held)
        new[offset : offset + len(data)] = data
        for block in range(offset // BLOCK, (offset + len(data) - 1) // BLOCK + 1):
            span = slice(block * BLOCK, (block + 1) * BLOCK)
            if new[span] != self.held[span] and block not in self.drop:
                self.chip[span] = self.stuck.get(block, new[span])
        self.drop = set()
        self.writes.append((offset, data))
        self.write_pending = True
        return ""
