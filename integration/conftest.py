"""Fixtures that run the bridge, the simulator and a real Spoolman together, in lockstep.

Nothing here waits on the wall clock. The simulator's time moves only when a test ticks
it, and the bridge polls only when a test calls `poll()`, so every scenario reads the
same way each run. Spoolman is the one external piece: script/integration starts one
for each run and passes its URL in `INTEGRATION_SPOOLMAN_URL`, and every test without
it is skipped.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import httpx
import pytest

from integration.faults import SpoolmanFaults
from integration.printers import FIRST, PLA_WHITE, SECOND, Load, Spec, Station, start
from integration.station import SETTINGS
from simulator.config import tool_location
from simulator.mmu import MMU_SLOTS
from simulator.model import (
    MODELS,
    PrintSpec,
    Segment,
    Settings,
    SimPrinter,
    SimTool,
    Simulation,
    State,
)
from simulator.prusalink import Hook
from spoolman_prusalink.app import Bridge
from spoolman_prusalink.config import Config
from spoolman_prusalink.db import read_ledger

FLAG_FIELD = "bridge_flag"
UUID_FIELD = "instance_uuid"
CLAIM_FIELD = "bridge_claim"

# What a menu load after an unload counts, by model: the slow and fast load past the full
# retraction gap, then the purge under the new material, then the auto-retract, times the
# feed ratio.
LOADS = {
    # Core One L: 40 mm gap; 40 slow + 20 fast, 20 past the gap; 80 purge, the 40 doubled by
    # the high-flow nozzle its build has by default; an 8 mm retract, which the auto-retract
    # feeds back before its ramming counts 23 and leaves 55 mm retracted.
    # (20 + 80 + 23) * 0.95 = 116.85, so the whole-mm counter moves by 116 or 117.
    "8.1.0": (20 + 80 + 23) * 0.95,
    # Core One L INDX: 27 mm gap; 15 slow + 25 fast, 13 past the gap; the cleaner's 25 mm
    # purge, leaving no gap; its auto-retract counts its 8 mm feed and leaves 8 mm
    # retracted. (13 + 25 + 8) * 550 / 576 = 43.92, so the counter moves by 43 or 44.
    "8.10.0": (13 + 25 + 8) * 550 / 576,
    # MK4S: 40 mm gap; 30 slow + 50 fast, 40 past the gap; 54 purge, the 27 doubled by the
    # high-flow nozzle its build's first run sets; an 8 mm retract, which the auto-retract
    # feeds back before its 23. (40 + 54 + 23) * 0.95 = 111.15.
    "1.4.1": (40 + 54 + 23) * 0.95,
}

PLA = ("PLA", "#73737b")
PETG = ("PETG", "#186bb5")
ASA = ("ASA", "#de3129")
# Spool D's, in tool 1 of a multi-tool world: PETG in a color B doesn't share.
PETG_GREEN = ("PETG", "#299c4a")

# The printer `world` simulates unless a test names one: a Core One L with one tool, or a
# Core One L INDX (no tag reader, no UUIDs, a 27 mm gap) with more.
SINGLE_TOOL_MODEL, MULTI_TOOL_MODEL = "8.1.0", "8.10.0"


@pytest.fixture(scope="session")
def spoolman_url() -> str:
    """The Spoolman under test, or a skip that says how to provide one."""
    url = os.environ.get("INTEGRATION_SPOOLMAN_URL")
    if not url:
        pytest.skip(
            "integration tests need a Spoolman of their own: run script/integration "
            "(see integration/README.md)"
        )
    return url.rstrip("/")


class SpoolmanHelper:
    """Creates this test's Spoolman records and removes them afterwards.

    Every record carries the test's prefix: spools in `comment`, the vendor and filaments
    in their names. Teardown deletes only what this helper created, so a Spoolman shared
    with a running bridge is left as it was.
    """

    def __init__(self, client: httpx.AsyncClient, prefix: str) -> None:
        self.client = client
        self.prefix = prefix
        self.spools: list[int] = []
        self.filaments: list[int] = []
        self.vendors: list[int] = []
        # Extra field keys this test owns, deleted at teardown. Only per-test keys go
        # here: deleting a field drops its values on every spool.
        self.fields: list[str] = []

    async def _post(self, path: str, body: dict) -> dict:
        resp = await self.client.post(path, json=body)
        resp.raise_for_status()
        return resp.json()

    async def ensure_field(self, key: str, name: str, field_type: str) -> None:
        """Register an extra field if it's missing, as the bridge would on first use.

        Spoolman refuses an extra value for a field it doesn't know, and spool A is
        created with an instance UUID before the bridge has run.
        """
        resp = await self.client.get("/api/v1/field/spool")
        resp.raise_for_status()
        if any(f.get("key") == key for f in resp.json()):
            return
        await self._post(f"/api/v1/field/spool/{key}", {"name": name, "field_type": field_type})

    async def ensure_text_field(self, key: str, name: str) -> None:
        await self.ensure_field(key, name, "text")

    async def fields_by_key(self) -> dict[str, str]:
        """Every spool extra field Spoolman has, as key -> field type."""
        resp = await self.client.get("/api/v1/field/spool")
        resp.raise_for_status()
        return {f["key"]: f["field_type"] for f in resp.json()}

    async def create_field(self, key: str, name: str, field_type: str) -> None:
        """Register one of this test's own fields, which teardown deletes."""
        self.fields.append(key)
        await self._post(f"/api/v1/field/spool/{key}", {"name": name, "field_type": field_type})

    async def vendor(self) -> int:
        data = await self._post("/api/v1/vendor", {"name": f"{self.prefix} vendor"})
        self.vendors.append(data["id"])
        return data["id"]

    async def filament(self, vendor_id: int, material: str, color: str, **kw) -> int:
        body = {
            "name": f"{self.prefix} {material}",
            "vendor_id": vendor_id,
            "material": material,
            "density": 1.24,
            "diameter": 1.75,
            "weight": 1000,
            "color_hex": color.lstrip("#"),
            "settings_extruder_temp": 220,
            "settings_bed_temp": 60,
            **kw,
        }
        data = await self._post("/api/v1/filament", body)
        self.filaments.append(data["id"])
        return data["id"]

    async def spool(
        self, filament_id: int, location: str, label: str, instance_uuid: str | None = None
    ) -> int:
        body: dict = {
            "filament_id": filament_id,
            "location": location,
            "comment": f"{self.prefix} {label}",
        }
        if instance_uuid is not None:
            body["extra"] = {UUID_FIELD: json.dumps(instance_uuid)}
        data = await self._post("/api/v1/spool", body)
        self.spools.append(data["id"])
        return data["id"]

    async def get(self, spool_id: int) -> dict:
        resp = await self.client.get(f"/api/v1/spool/{spool_id}")
        resp.raise_for_status()
        return resp.json()

    async def move(self, spool_id: int, location: str | None) -> None:
        resp = await self.client.patch(f"/api/v1/spool/{spool_id}", json={"location": location})
        resp.raise_for_status()

    async def edit_filament(self, spool_id: int, **fields) -> None:
        """Change the spool's filament, as the user would edit it in Spoolman."""
        filament_id = (await self.get(spool_id))["filament"]["id"]
        resp = await self.client.patch(f"/api/v1/filament/{filament_id}", json=fields)
        resp.raise_for_status()

    async def claim(self, spool_id: int) -> None:
        """Tick the spool's Claim held usage box, as the user would in Spoolman."""
        await self.ensure_field(CLAIM_FIELD, "Claim held usage", "boolean")
        resp = await self.client.patch(
            f"/api/v1/spool/{spool_id}", json={"extra": {CLAIM_FIELD: "true"}}
        )
        resp.raise_for_status()

    async def used(self, spool_id: int) -> float:
        return float((await self.get(spool_id)).get("used_weight") or 0.0)

    async def extra(self, spool_id: int, key: str) -> str | bool | None:
        """Decode an extra field; None if it's unset, empty or false."""
        raw = (await self.get(spool_id)).get("extra", {}).get(key)
        value = json.loads(raw) if raw else None
        return value or None

    async def location(self, spool_id: int) -> str | None:
        return (await self.get(spool_id)).get("location") or None

    async def tagged(self) -> list[dict]:
        """Every spool whose comment carries this prefix, archived ones included."""
        resp = await self.client.get("/api/v1/spool", params={"allow_archived": True})
        resp.raise_for_status()
        return [s for s in resp.json() if (s.get("comment") or "").startswith(self.prefix)]

    async def cleanup(self) -> None:
        # Spools hold filaments and filaments hold the vendor, so delete in that order.
        # A spool missing from the list is picked up by its comment, in case a test failed
        # between creating it and recording its id.
        spools = set(self.spools) | {s["id"] for s in await self.tagged()}
        for path, ids in (
            ("spool", sorted(spools)),
            ("filament", self.filaments),
            ("vendor", self.vendors),
        ):
            for i in ids:
                resp = await self.client.delete(f"/api/v1/{path}/{i}")
                if resp.status_code != 404:
                    resp.raise_for_status()
        # Only this test's own fields: a test that let the bridge register them records
        # the keys whether or not the bridge got that far.
        for key in self.fields:
            resp = await self.client.delete(f"/api/v1/field/spool/{key}")
            if resp.status_code != 404:
                resp.raise_for_status()


@pytest.fixture
def prefix() -> str:
    return f"it-{uuid.uuid4().hex[:6]}"


@pytest.fixture
async def spoolman(spoolman_url: str, prefix: str):
    async with httpx.AsyncClient(base_url=spoolman_url, timeout=30.0) as client:
        helper = SpoolmanHelper(client, prefix)
        try:
            yield helper
        finally:
            await helper.cleanup()


def sim_clock(sim: Simulation) -> Callable[[], float]:
    """The bridge's clock: simulated time, offset so that it starts large, as a monotonic
    clock does. An outage reminder measured from zero would show up in the tests."""
    return lambda: sim.now + 1e6


def print_spec() -> PrintSpec:
    """A 400 mm print that takes 4 s after a 0.5 s preheat."""
    return PrintSpec([Segment(0, 400)], duration_s=4, preheat_s=0.5)


def messages(caplog: pytest.LogCaptureFixture, level: int | None, text: str) -> list[str]:
    """The bridge's log lines that contain `text`, at `level` unless it's None."""
    return [
        r.getMessage()
        for r in caplog.records
        if text in r.getMessage() and level in (None, r.levelno)
    ]


def logged(caplog: pytest.LogCaptureFixture, level: int, text: str) -> bool:
    """Whether the bridge logged `text` at `level`."""
    return messages(caplog, level, text) != []


def count(caplog: pytest.LogCaptureFixture, level: int, text: str) -> int:
    """How many times the bridge logged `text` at `level`."""
    return len(messages(caplog, level, text))


def logged_once(caplog: pytest.LogCaptureFixture, level: int, text: str) -> bool:
    """Whether the bridge logged `text` once at `level`, and at no other level but DEBUG.

    The bridge logs a problem once and stays quiet until it changes. Some problems
    repeat at DEBUG, which the log doesn't show by default, so those lines don't count.
    """
    levels = [r.levelno for r in caplog.records if text in r.getMessage()]
    return [found for found in levels if found != logging.DEBUG] == [level]


def ledger(cfg: Config) -> list[dict]:
    return read_ledger(cfg.db_file)


def events(records: list[dict], kind: str | None = None) -> list[dict]:
    """Event records, optionally only one `events.EventKind` value."""
    return [r for r in records if "event" in r and (kind is None or r["event"] == kind)]


# What the bridge adds to every event record beside the event's own fields.
EVENT_BOOKKEEPING = {"event", "message", "time", "printer", "tool", "location"}


def event_fields(records: list[dict], kind: str | None = None) -> list[dict]:
    """Each event's own fields, as `Event.fields()` gave them to the ledger.

    The wording is checked once, in `tests/test_events.py`. Given no kind, each record
    also keeps its `event`, so a mix of kinds reads in order. A tuple field, such as
    `Claimed.moved`, reads back as lists.
    """
    drop = EVENT_BOOKKEEPING - ({"event"} if kind is None else set())
    return [{k: v for k, v in e.items() if k not in drop} for e in events(records, kind)]


def charges(records: list[dict], spool_id: int | None = None) -> list[dict]:
    """Charges Spoolman accepted, the ones `flush()` logs with `applied`."""
    return [
        r for r in records if "applied" in r and (spool_id is None or r["spool_id"] == spool_id)
    ]


def charged(records: list[dict], spool_id: int) -> float:
    return round(sum(r["use_length"] for r in charges(records, spool_id)), 1)


async def baseline(w: World) -> None:
    """The bridge's first poll: a baseline for each tool of each printer, nothing charged."""
    records = await w.poll()
    tools = [(p.name, tool) for p in w.cfg.printers for tool in sorted(p.tools)]
    assert [(e["printer"], e["tool"], e["event"]) for e in events(records)] == [
        (name, tool, "baseline") for name, tool in tools
    ]
    assert charges(records) == []


@dataclass
class World:
    """One test's printer, bridge and Spoolman records, with the moves a scenario makes.

    `mark()` and `since()` cut the ledger into the part each step of a scenario wrote.
    """

    sim: Simulation
    spoolman: SpoolmanHelper
    shelf: str
    spools: dict[str, int] = field(default_factory=dict)
    uuids: dict[str, str] = field(default_factory=dict)
    # The bridge's extra field keys: "uuid", "flag" and "claim". See `world_fields`.
    fields: dict[str, str] = field(
        default_factory=lambda: {"uuid": UUID_FIELD, "flag": FLAG_FIELD, "claim": CLAIM_FIELD}
    )
    # Every printer by name. The moves below hand to printer "it"'s station.
    stations: dict[str, Station] = field(default_factory=dict)
    # The bridge started last with its config, and the transport in front of its Spoolman
    # client, which a test can cut or make refuse requests (see `integration/faults.py`).
    cfg: Config = field(init=False)
    bridge: Bridge = field(init=False)
    spoolman_faults: SpoolmanFaults = field(init=False)
    # Every bridge this world started, the current one last; the fixture closes them all.
    bridges: list[Bridge] = field(default_factory=list)

    def at(self, name: str) -> Station:
        """One printer by name, "it" included."""
        return self.stations[name]

    @property
    def station(self) -> Station:
        return self.stations[FIRST]

    @property
    def printer(self) -> SimPrinter:
        return self.station.printer

    @property
    def tool_location(self) -> str:
        return self.station.location

    @property
    def locations(self) -> dict[int, str]:
        """Tool index -> Spoolman location, as the bridge is configured for printer "it"."""
        return self.station.locations

    @property
    def before_request(self) -> Hook | None:
        """Runs before the simulator serves each request to printer "it". See `Station`."""
        return self.station.before_request

    @before_request.setter
    def before_request(self, hook: Hook | None) -> None:
        self.station.before_request = hook

    def start_bridge(self, cfg: Config) -> Bridge:
        """Start a bridge on `cfg` and the simulator's clock; it becomes `bridge`.

        Each bridge gets its own `spoolman_faults`, with no faults set. The caller
        closes the old bridge first.
        """
        self.cfg = cfg
        self.spoolman_faults = SpoolmanFaults(httpx.AsyncHTTPTransport())
        self.bridge = Bridge.from_config(
            cfg, clock=sim_clock(self.sim), spoolman_transport=self.spoolman_faults
        )
        self.bridges.append(self.bridge)
        return self.bridge

    async def restart(self, **config) -> None:
        """Stop the bridge and start a new one on the same database, with `config` changed.

        The bridge's restart (B2) and a lost database (B4) are tested this way.
        """
        await self.bridge.aclose()
        self.start_bridge(replace(self.cfg, **config))

    @property
    def tool(self) -> SimTool:
        return self.station.tool

    @property
    def counter(self) -> int:
        """Tool 0's extrusion counter as the printer reports it, in whole millimetres."""
        return self.station.counter

    def tool_at(self, tool: int) -> SimTool:
        return self.station.tool_at(tool)

    def counter_at(self, tool: int) -> int:
        """A tool's extrusion counter as the printer reports it, in whole millimetres."""
        return self.station.counter_at(tool)

    def advance(self, seconds: float) -> None:
        self.station.advance(seconds)

    async def poll(self) -> list[dict]:
        """Poll once and return the ledger records it wrote."""
        mark = self.mark()
        await self.bridge.poll()
        return self.since(mark)

    def mark(self) -> int:
        return len(ledger(self.cfg))

    def since(self, mark: int) -> list[dict]:
        return ledger(self.cfg)[mark:]

    async def run_until(
        self, done: Callable[[], bool], *, limit: float = 30.0, poll_every: float | None = None
    ) -> list[dict]:
        """Tick until `done()`, polling every `poll_every` simulated seconds if set.

        Returns the ledger records written meanwhile. Fails rather than spin if `done()`
        never comes true within `limit` seconds.
        """
        return await self.station.run_until(done, limit=limit, poll_every=poll_every)

    async def finish_print(self) -> list[dict]:
        """Poll every second until the print ends, then once more idle; return the records."""
        mark = self.mark()
        await self.run_until(
            lambda: self.printer.state is State.FINISHED and self.printer.job is None,
            poll_every=1.0,
        )
        return self.since(mark) + await self.poll()

    async def unload(self, tool: int = 0) -> None:
        await self.station.unload(tool)

    async def swap_cycle(
        self, poll_every: float | None = None, *, tool: int = 0, **load
    ) -> list[dict]:
        """Load a tool and tick until the load is done; `load` goes to `SimPrinter.load`.

        A tag load reports `TEMPERATURES` unless `load` gives others.
        """
        return await self.station.swap_cycle(poll_every, tool=tool, **load)

    async def start_print(self, spec: PrintSpec) -> list[dict]:
        """Start a print and poll until the bridge counts it as started. See `Station`."""
        return await self.station.start_print(spec)

    async def move(self, name: str, location: str | None) -> None:
        await self.spoolman.move(self.spools[name], location)

    async def claim(self, name: str) -> None:
        await self.spoolman.claim(self.spools[name])

    async def used(self, name: str) -> float:
        return await self.spoolman.used(self.spools[name])

    async def flag(self, name: str) -> str | None:
        return await self.spoolman.extra(self.spools[name], self.fields["flag"])

    def charged(self, records: list[dict], name: str) -> float:
        return charged(records, self.spools[name])

    def requests(self, method: str = "PUT") -> list:
        return [e for e in self.sim.events if e.kind == "request" and e.text.startswith(method)]

    def material(self, tool: int = 0) -> tuple[str | None, str | None, str | None]:
        return self.station.material(tool)


@pytest.fixture
def world_config(request: pytest.FixtureRequest) -> dict:
    """Bridge settings `world` overrides in its `Config`, such as `flag_field`.

    None by default. A test sets them with
    `@pytest.mark.parametrize("world_config", [dict(...)], indirect=True)`.
    """
    return getattr(request, "param", {})


@pytest.fixture
def world_tools(request: pytest.FixtureRequest) -> int:
    """How many tools `world`'s printer has: 1 by default, up to the model's most.

    A test asks for two with
    `@pytest.mark.parametrize("world_tools", [2], indirect=True)`.
    """
    tools = getattr(request, "param", 1)
    assert isinstance(tools, int) and tools >= 1, "world_tools must be a count of tools"
    return tools


@pytest.fixture
def world_model(request: pytest.FixtureRequest, world_tools: int, world_mmu: bool) -> str:
    """The printer type code `world`'s printer reports, such as `1.4.0` for an MK4.

    By default it's a Core One L with one tool and a Core One L INDX with more. A test
    asks for any model the simulator has, such as an MK4 (`1.4.0`), with
    `@pytest.mark.parametrize("world_model", ["1.4.0"], indirect=True)`, and
    `world_tools` can go up to the model's most, or its MMU3's slots with `world_mmu`.
    Spool A and the printer have a UUID only on a model whose tool 0 keeps one, such as
    the Core One L, and not with `world_fields` "fresh".
    """
    default = SINGLE_TOOL_MODEL if world_tools == 1 else MULTI_TOOL_MODEL
    code = getattr(request, "param", default)
    assert code in MODELS, f"world_model {code!r} isn't a simulated model"
    assert not world_mmu or MODELS[code].takes_mmu, f"{MODELS[code].name} takes no MMU3"
    most = MMU_SLOTS if world_mmu else MODELS[code].max_tools
    assert world_tools <= most, f"{MODELS[code].name} has at most {most} tools"
    return code


@pytest.fixture
def world_printer(request: pytest.FixtureRequest) -> dict:
    """Settings `world` overrides in printer "it"'s `PrinterConfig`, such as `sync_drift`.

    None by default, apart from `sync_delay`, which is 0 unless a test sets it, so most
    writes run at the first idle poll. A test sets them with
    `@pytest.mark.parametrize("world_printer", [dict(...)], indirect=True)`.
    """
    return getattr(request, "param", {})


@pytest.fixture
def world_fields(request: pytest.FixtureRequest) -> str:
    """Whether `world` registers the bridge's extra fields first: "shared" or "fresh".

    "shared", the default, registers the `instance_uuid` field before the bridge runs,
    because spool A is created with a UUID, and the bridge configured with the usual
    keys finds `bridge_flag` and `bridge_claim` there from earlier tests.

    "fresh" registers nothing, so the bridge's own field setup runs as on a new
    Spoolman. Spoolman's fields are shared by every spool, and deleting one drops its
    values everywhere, so the bridge gets keys of this test's own instead, such as
    `it_3fa2c1_flag`, in `World.fields`. Spool A has no UUID, in Spoolman or on the
    printer. Teardown deletes the fields, and any a test makes with
    `SpoolmanHelper.create_field`. A test asks for it with
    `@pytest.mark.parametrize("world_fields", ["fresh"], indirect=True)`.
    """
    fields = getattr(request, "param", "shared")
    assert fields in ("shared", "fresh"), "world_fields must be 'shared' or 'fresh'"
    return fields


@pytest.fixture
def world_mmu(request: pytest.FixtureRequest) -> bool:
    """Whether `world`'s printer "it" has an MMU3: off by default.

    A test on a model that takes one, named with `world_model`, asks for it with
    `@pytest.mark.parametrize("world_mmu", [True], indirect=True)`. Its tools are then the
    MMU's slots: spool A's PLA is slot 0's type, and with `world_tools` at 2 spool D's
    PETG is slot 1's. Nothing is in the extruder and no slot is selected.
    """
    return getattr(request, "param", False)


# --- Several printers (docs/scenarios.md X rows; see integration/printers.py) ---
@pytest.fixture
def world_printers(request: pytest.FixtureRequest) -> int:
    """How many printers `world` has: 1 by default, or 2 to add printer "b".

    A test asks for two with
    `@pytest.mark.parametrize("world_printers", [2], indirect=True)`.
    """
    printers = getattr(request, "param", 1)
    assert printers in (1, 2), "world_printers must be 1 or 2"
    return printers


# --- End of several printers ---


@pytest.fixture
async def world(
    spoolman: SpoolmanHelper,
    prefix: str,
    tmp_path: Path,
    world_config: dict,
    world_tools: int,
    world_printers: int,
    world_fields: str,
    world_model: str,
    world_printer: dict,
    world_mmu: bool,
):
    """The starting point every scenario shares.

    A Core One L whose tool 0 is loaded with spool A's PLA, A's instance UUID and some
    extrusion on the counter; spool A in the tool's location; B (PETG) and C (ASA) on
    this test's shelf. Each filament weighs 1000 g and no spool has used any, so a
    runout always leaves plenty and trips the mid-print flag. The bridge's clock is the
    simulator's, so `sync_delay` counts simulated seconds.

    With `world_tools` above 1 the printer is a Core One L INDX unless `world_model`
    names another, and tool 1 is loaded with spool D's green PETG, with D in tool 1's
    location. Tools beyond the second start empty. A tool's location is named as
    `bridge-config` names it: `<prefix>` on a single-tool printer, else `<prefix> T1`,
    `<prefix> T2` and on. The bridge's config is the same apart from the tools: the
    bridge decides from the model whether to use UUIDs.

    With `world_printers` at 2 a second Core One L, printer "b", shares the simulation:
    tool 0 loaded with spool E's white PLA and UUID, E in `<prefix> LB`. See
    integration/printers.py.

    With `world_mmu` printer "it" has an MMU3, and its tools are the slots.
    """
    locations = [tool_location(prefix, index, world_tools) for index in range(world_tools)]
    shelf = f"{prefix} shelf"
    fresh = world_fields == "fresh"
    # No UUID on spool A or the printer: a fresh Spoolman, or a tool that keeps none.
    bare = fresh or not MODELS[world_model].holds_uuid(0)
    keys = {"uuid": UUID_FIELD, "flag": FLAG_FIELD, "claim": CLAIM_FIELD}
    if fresh:
        own = prefix.replace("-", "_")
        keys = {kind: f"{own}_{kind}" for kind in keys}
        spoolman.fields.extend(keys.values())
    else:
        await spoolman.ensure_text_field(UUID_FIELD, "Instance UUID")

    it = Spec(
        FIRST,
        world_model,
        [Load("A", PLA, locations[0], 1000.0, None if bare else str(uuid.uuid4()))],
        world_printer,
        empty=locations[2:],
        mmu=world_mmu,
    )
    if world_tools > 1:
        it.loads.append(Load("D", PETG_GREEN, locations[1], 500.0))
    specs = [it]
    if world_printers == 2:
        e = Load("E", PLA_WHITE, f"{prefix} LB", 2000.0, str(uuid.uuid4()))
        specs.append(Spec(SECOND, SINGLE_TOOL_MODEL, [e]))

    w = World(Simulation(Settings(**SETTINGS)), spoolman, shelf, fields=keys)
    # Spoolman's records: A in its tool, B and C on the shelf, then every other tool's spool.
    first, *rest = [load for spec in specs for load in spec.loads]
    on_shelf = [Load("B", PETG, shelf, 0.0), Load("C", ASA, shelf, 0.0)]
    vendor = await spoolman.vendor()
    for load in (first, *on_shelf, *rest):
        filament = await spoolman.filament(vendor, *load.filament)
        w.spools[load.spool] = await spoolman.spool(filament, load.location, load.spool, load.uuid)
        if load.uuid is not None:
            w.uuids[load.spool] = load.uuid

    printers = []
    for spec in specs:
        w.stations[spec.name], config = await start(spec, w)
        printers.append(config)
    w.start_bridge(
        Config(
            spoolman_url=str(spoolman.client.base_url).rstrip("/"),
            printers=tuple(printers),
            db_file=tmp_path / "bridge.db",
            **(
                {
                    "uuid_field": keys["uuid"],
                    "flag_field": keys["flag"],
                    "claim_field": keys["claim"],
                }
                if fresh
                else {}
            ),
            **world_config,
        )
    )
    try:
        yield w
    finally:
        for started in w.bridges:
            await started.aclose()
        for made in w.stations.values():
            await made.server.close()
