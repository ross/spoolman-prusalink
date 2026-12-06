"""The unit suite's bridge harness: a fake Spoolman, a simulated printer, and a bridge on both.

The printer is the simulator's `SimPrinter`, served in process. A test sets its state
directly, mostly tool 0's counters and filament, and time passes only when the test ticks.
"""

import json
import math
import re
from dataclasses import fields, replace
from datetime import UTC, datetime

import httpx

from integration.station import SETTINGS, Station
from simulator.config import tool_location
from simulator.mmu import MmuUnit
from simulator.model import (
    MODELS,
    Firmware,
    Material,
    PrintSpec,
    Segment,
    Settings,
    SimPrinter,
    SimTool,
    Simulation,
    State,
)
from simulator.prusalink import DROP, Answer
from spoolman_prusalink.app import Bridge
from spoolman_prusalink.config import Config, PrinterConfig
from spoolman_prusalink.db import Database, read_ledger
from spoolman_prusalink.prusalink import PrusaLink
from spoolman_prusalink.spoolman import Spoolman

LOC = "Core One L+"
# The flag on a spool whose sync job waits at a question on the printer's screen (W5).
ASKED = (
    "the printer is asking about the sync job writing this spool; answer it on the printer's screen"
)


def levels(caplog, text):
    """The level of each captured log record whose message contains `text`."""
    return [r.levelname for r in caplog.records if text in r.getMessage()]


def _version(text):
    """A Spoolman version as numbers; `unknown` counts as the newest."""
    return tuple(int(n) for n in text.split(".")) if text != "unknown" else (999,)


def _normal_uid(uid):
    """A UID as Spoolman normalizes it, or None for one it refuses."""
    text = re.sub(r"[\s:_.-]", "", uid).upper()
    return text if re.fullmatch(r"[0-9A-F]+", text) else None


class FakeSpoolman:
    """Just enough of Spoolman's API: spools, use, PATCH extra and used weight, spool
    fields, the version, the tag routes, and the lists' `tag` filter."""

    def __init__(self, spools):
        self.spools = {s["id"]: s for s in spools}
        self.version = "0.27.1"  # What /api/v1/info reports; it decides the tag routes.
        # Refuse a PATCH to an extra field that isn't registered, as Spoolman does. Off by
        # default, because most bridge tests store values without registering the field.
        self.strict_extra = False
        self.filament_tags = {}  # Normalized UID -> the filament id that holds it.
        self.scans = []  # Each tag scan's request body.
        # Whether a scan's payload decodes, and what a scan with `create` makes: a function
        # of the new spool's id that returns its data, or None to create nothing.
        self.decodes = True
        self.creates = lambda spool_id: {
            "id": spool_id,
            "used_weight": 0.0,
            "filament": {"id": 900 + spool_id, "diameter": 1.75, "density": 1.24},
        }
        self.fields = []
        self.used = {}  # spool id -> list of use_length calls applied
        self.fail_use = []  # status codes to return for upcoming use calls
        self.lose_use = 0  # Upcoming use calls to apply, then time out.
        self.writes = []
        self.down = False  # Refuse connections.
        self.fail_read = None  # Status code for spool reads.
        self.fail_archived = None  # Status code for spool reads that ask for archived ones.
        self.fail_patch = None  # Status code for spool PATCHes.
        self.fail_uuid = None  # Status code for PATCHes that store an instance UUID.
        self.fail_field = None  # Status code for field reads.
        self.fail_lookup = None  # Status code for one-at-a-time spool reads.
        self.garble_lookup = False  # Answer one-at-a-time spool reads with a body that isn't JSON.
        self.lookups = []  # Spool ids read one at a time.
        self.unlisted = set()  # Spool ids the list leaves out, as a list read a moment early.

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if self.down:
            raise httpx.ConnectError("spoolman offline")
        if path == "/api/v1/spool" and method == "GET":
            if self.fail_read:
                return httpx.Response(self.fail_read, text="oops")
            archived = request.url.params.get("allow_archived") == "true"
            if archived and self.fail_archived:
                return httpx.Response(self.fail_archived, text="oops")
            listed = [
                s
                for s in self.spools.values()
                if (archived or not s.get("archived")) and s["id"] not in self.unlisted
            ]
            return self._by_tag(request, listed)
        if path == "/api/v1/filament" and method == "GET":
            filaments = {}
            for uid, filament_id in self.filament_tags.items():
                filaments.setdefault(filament_id, {"id": filament_id, "tags": []})
                filaments[filament_id]["tags"].append({"uid": uid})
            if _version(self.version) < (0, 27, 0):  # No tags yet.
                filaments = {i: {"id": i} for i in filaments}
            return self._by_tag(request, list(filaments.values()))
        if path == "/api/v1/info" and method == "GET":
            return httpx.Response(200, json={"version": self.version})
        if path.startswith("/api/v1/spool/") and path.endswith("/tag") and method == "POST":
            return self._link_tag(int(path.split("/")[-2]), json.loads(request.content))
        if path == "/api/v1/tag/scan" and method == "POST":
            return self._scan(json.loads(request.content))
        if path.startswith("/api/v1/spool/") and method == "GET":
            spool_id = int(path.rsplit("/", 1)[1])
            self.lookups.append(spool_id)
            if self.fail_lookup:
                return httpx.Response(self.fail_lookup, text="oops")
            if self.garble_lookup:
                return httpx.Response(200, text="<html>not json</html>")
            if spool_id not in self.spools:
                return httpx.Response(404, json={"message": "not found"})
            return httpx.Response(200, json=self.spools[spool_id])
        if path == "/api/v1/field/spool" and method == "GET":
            if self.fail_field:
                return httpx.Response(self.fail_field, text="oops")
            return httpx.Response(200, json=self.fields)
        if path.startswith("/api/v1/field/spool/") and method == "POST":
            body = json.loads(request.content)
            self.fields.append({"key": path.rsplit("/", 1)[1], **body})
            self.writes.append(("field", path))
            return httpx.Response(200, json=self.fields)
        if path.endswith("/use") and method == "PUT":
            spool_id = int(path.split("/")[-2])
            if self.fail_use:
                return httpx.Response(self.fail_use.pop(0), text="nope")
            if spool_id not in self.spools:
                return httpx.Response(404, json={"message": "not found"})
            mm = json.loads(request.content)["use_length"]
            self.used.setdefault(spool_id, []).append(mm)
            self.writes.append(("use", spool_id, mm))
            data = self.spools[spool_id]
            if data.get("used_weight") is not None:  # As Spoolman works it out.
                f = data["filament"]
                grams = math.pi * (f["diameter"] / 20) ** 2 * (mm / 10) * f["density"]
                data["used_weight"] = max(data["used_weight"] + grams, 0.0)
            if self.lose_use:
                self.lose_use -= 1
                raise httpx.ReadTimeout("response lost", request=request)
            return httpx.Response(200, json=data)
        if path.startswith("/api/v1/spool/") and method == "PATCH":
            if self.fail_patch:
                return httpx.Response(self.fail_patch, text="oops")
            spool_id = int(path.rsplit("/", 1)[1])
            if spool_id not in self.spools:
                return httpx.Response(404, json={"message": "not found"})
            body = json.loads(request.content)
            if self.fail_uuid and "instance_uuid" in body.get("extra", {}):
                return httpx.Response(self.fail_uuid, text="oops")
            known = {f["key"] for f in self.fields}
            unknown = [k for k in body.get("extra", {}) if k not in known]
            if self.strict_extra and unknown:
                return httpx.Response(400, json={"message": f"Unknown extra field {unknown[0]}."})
            if body.get("used_weight") is not None and body["used_weight"] < 0:
                return httpx.Response(422, json={"detail": "used_weight must be at least 0"})
            if "used_weight" in body:
                self.spools[spool_id]["used_weight"] = body["used_weight"]
                self.writes.append(("used_weight", spool_id, body["used_weight"]))
            if "location" in body:
                self.spools[spool_id]["location"] = body["location"]
                self.writes.append(("location", spool_id, body["location"]))
            extra = self.spools[spool_id].setdefault("extra", {})
            for k, v in body.get("extra", {}).items():
                if v is None:
                    extra.pop(k, None)
                else:
                    extra[k] = v
            if "extra" in body:
                self.writes.append(("patch", spool_id))
            return httpx.Response(200, json=self.spools[spool_id])
        raise AssertionError(f"unexpected {method} {path}")

    def _by_tag(self, request, items):
        """Answer a list, filtered by its `tag` parameter from Spoolman 0.27.0 on. An older
        Spoolman ignores the parameter."""
        tag = request.url.params.get("tag")
        if tag is not None and _version(self.version) >= (0, 27, 0):
            uid = _normal_uid(tag)
            if uid is None:
                return httpx.Response(400, json={"message": "bad UID"})
            items = [i for i in items if uid in (t["uid"] for t in i.get("tags", []))]
        return httpx.Response(200, json=items)

    def _tags_missing(self):
        """Spoolman before 0.27.0 has no tag routes, so FastAPI answers for them."""
        if _version(self.version) < (0, 27, 0):
            return httpx.Response(404, json={"detail": "Not Found"})
        return None

    def _holder(self, uid):
        """The spool id and the filament id that hold `uid`, either or both None."""
        spool_id = next(
            (i for i, s in self.spools.items() if uid in (t["uid"] for t in s.get("tags", []))),
            None,
        )
        return spool_id, self.filament_tags.get(uid)

    def _link_tag(self, spool_id, body):
        if missing := self._tags_missing():
            return missing
        uid = _normal_uid(body["uid"])
        if uid is None:
            return httpx.Response(400, json={"message": "bad UID"})
        if spool_id not in self.spools:
            return httpx.Response(404, json={"message": f"No spool with ID {spool_id} found."})
        holder, filament_id = self._holder(uid)
        if filament_id is not None or holder not in (None, spool_id):
            message = f"Tag {uid} is already linked."
            return httpx.Response(
                409, json={"message": message, "spool_id": holder, "filament_id": filament_id}
            )
        tag = {"uid": uid, "added": datetime.now(UTC).isoformat()}
        if body.get("format"):
            tag["format"] = body["format"]
        tags = self.spools[spool_id].setdefault("tags", [])
        if holder is None:
            tags.append(tag)
            self.writes.append(("tag", spool_id, uid))
        return httpx.Response(201, json=next(t for t in tags if t["uid"] == uid))

    def _scan(self, body):
        if missing := self._tags_missing():
            return missing
        self.scans.append(body)
        uid = _normal_uid(body["uid"])
        spool_id, filament_id = self._holder(uid)
        newer = _version(self.version) >= (0, 27, 1)
        decoded = newer and self.decodes and body.get("format") == "openprinttag"
        created = False
        if newer and body.get("create") and decoded and spool_id is filament_id is None:
            new_id = max(self.spools, default=0) + 1
            data = self.creates(new_id)
            if data is not None:
                data["tags"] = [{"uid": uid, "format": "openprinttag", "added": "now"}]
                self.spools[new_id] = data
                self.writes.append(("created", new_id, uid))
                spool_id, created = new_id, True
            else:
                decoded = False  # Spoolman answers a refused create as not decoded.
        answer = {"uid": uid, "matched_spool_id": spool_id, "matched_filament_id": filament_id}
        if spool_id is not None:
            answer["spool"] = self.spools[spool_id]
        if decoded:
            answer["decoded"] = {"material_class": "FFF"}
        if newer:
            answer["created"] = created
        return httpx.Response(200, json=answer)

    def flag(self, spool_id):
        raw = self.spools[spool_id].get("extra", {}).get("bridge_flag")
        return None if raw is None else json.loads(raw)


def spool(id, location=LOC, flag=None):
    extra = {} if flag is None else {"bridge_flag": json.dumps(flag)}
    return {
        "id": id,
        "location": location,
        "extra": extra,
        "filament": {
            "id": 1,
            "name": "Grey",
            "material": "PLA",
            "color_hex": "73767d",
            "diameter": 1.75,
            "density": 1.24,
        },
    }


# Every station is a Core One L.
MODEL = MODELS["8.1.0"]
PLA = Material("PLA", "#73737b", **MODEL.preset_temperatures("PLA"))


def menu(name="PLA", color=None, **fields):
    """A material loaded from the printer's menu: the preset's temperatures and no UUID.

    `fields` are `Material` fields that differ, such as `bed=70` for an edit on the
    printer's screen.
    """
    values = {**MODEL.preset_temperatures(name), **fields}
    return Material(name, color, adhoc=color is not None, **values)


def fill(tool, material):
    """Leave `tool` as a finished load of `material` leaves it, or a finished unload for None.

    Only the filament and its stored type change. The test sets the counters itself.
    """
    tool.fill(material)


def add_station(sim, name="default", model="8.1.0", tools=1, *, auto_retract=False, mmu=False):
    """Add a printer to `sim`, by default a Core One L with one tool.

    `tools` is a count, or the `SimTool`s themselves, indexed from 0. With a count, tool
    0 is loaded with grey PLA and 1000 mm on its counter, and the others are empty. A
    model with no usage counters reports none.

    The auto-retract is off by default: most tests move the counter by hand, and the
    auto-retract at the end of each job would add a count of its own. A test that runs
    the simulator's own loads, unloads and prints turns it on.

    With `mmu` the printer has an MMU3, switched on and Active, with no slot selected and
    nothing in the extruder. Its tools are the slots, and tool 0's filament is only the
    type stored for slot 0.
    """
    if isinstance(tools, int):
        tools = [SimTool.loaded_with(0, PLA, extruded=1000.0)] + [
            SimTool(index) for index in range(1, tools)
        ]
    info = MODELS[model]
    printer = SimPrinter(
        name,
        0,
        "k",
        info,
        firmware=Firmware.FULL if info.counters else Firmware.NO_COUNTERS,
        boot_id=1,
        tools={tool.index: tool for tool in tools},
        selected_tool=None if mmu else info.first_tool(sum(tool.enabled for tool in tools)),
        auto_retract=auto_retract,
        mmu=MmuUnit() if mmu else None,
    )
    sim.add(printer)
    return Station(sim, printer)


def tool_locations(prefix, tools):
    """Tool index -> Spoolman location for a printer with `tools` tools (a count or a list),
    named as `bridge-config` names them: `prefix` for one tool, else `<prefix> T1` and on."""
    count = tools if isinstance(tools, int) else len(tools)
    return {index: tool_location(prefix, index, count) for index in range(count)}


PRINTER_KEYS = {f.name for f in fields(PrinterConfig)}


def make(tmp_path, spools, *, model="8.1.0", tools=1, auto_retract=False, mmu=False, **cfg):
    """A bridge on a fake Spoolman and one simulated printer, "default", served in process.

    Returns the bridge, the fake Spoolman and the printer's `Station`. `model`, `tools`,
    `auto_retract` and `mmu` go to `add_station`, and the tools' locations follow
    `tool_locations(LOC, tools)`. A sync job the bridge uploads runs only as the test
    ticks: `Station.finish_job()` runs it to its end.
    """
    fake = FakeSpoolman(spools)
    sim = Simulation(Settings(**SETTINGS))
    printer = add_station(sim, "default", model, tools, auto_retract=auto_retract, mmu=mmu)
    cfg.setdefault("sync_delay", 0)  # Most write tests expect a job at the first idle poll.
    printer_cfg = PrinterConfig(
        name="default",
        url="http://printer",
        api_key="k",
        tools=tool_locations(LOC, tools),
        **{k: cfg.pop(k) for k in list(cfg) if k in PRINTER_KEYS},
    )
    config = Config(
        spoolman_url="http://spoolman",
        printers=(printer_cfg,),
        db_file=tmp_path / "bridge.db",
        **cfg,
    )
    db = Database.open(config.db_file)
    bridge = Bridge(
        config=config,
        state=db.load(),
        db=db,
        clients={"default": PrusaLink("http://printer", "k", transport=printer.transport())},
        spoolman=Spoolman(
            "http://spoolman",
            uuid_field=config.uuid_field,
            flag_field=config.flag_field,
            claim_field=config.claim_field,
            transport=httpx.MockTransport(fake.handle),
        ),
    )
    guard_polls(bridge, [printer])
    return bridge, fake, printer


def guard_polls(bridge, stations):
    """Make `bridge.poll()` fail while one of `stations` runs a sync job.

    A sync job runs only as the test ticks, and while one runs the bridge holds every
    other write. A test that forgot `finish_job()` would then pass because the printer
    was busy, not because nothing was due. `poll_during_job()` polls on purpose.
    """
    poll = bridge.poll

    async def guarded():
        for station in stations:
            job = station.printer.job
            running = job is not None and job.kind == "sync"
            assert not running, f"{station.printer.name} is still running a sync job"
        await poll()

    guarded.unguarded, guarded.stations = poll, stations
    bridge.poll = guarded


async def poll_during_job(bridge):
    """Poll while a printer runs a sync job, which `bridge.poll()` refuses in a test."""
    await bridge.poll.unguarded()


def ledger(tmp_path):
    return read_ledger(tmp_path / "bridge.db")


def spool_x(id, location=LOC, material="PLA", color="ff0000", temps=(None, None), extra=None):
    s = spool(id, location)
    s["filament"] = {
        **s["filament"],
        "material": material,
        "color_hex": color,
        "settings_extruder_temp": temps[0],
        "settings_bed_temp": temps[1],
    }
    s["extra"] = extra or {}
    return s


def jobs(station):
    """The G-code of each upload that the printer started as a sync job.

    An upload the printer only stored, as without `Print-After-Upload`, doesn't count.
    The simulator logs the job's start while it serves the upload, before the request.
    """
    found, started = [], False
    for e in station.sim.events:
        if e.printer != station.printer.name:
            continue
        if e.kind == "job" and e.data and e.data["kind"] == "sync":
            started = True
        elif e.kind == "request" and e.data["method"] == "PUT":
            if started and e.data["status"] == 201:
                found.append(e.data["body"])
            started = False
    return found


def refused(station):
    """How many uploads the printer refused with 409."""
    return sum(1 for e in station.requests("PUT") if e.data["status"] == 409)


def answer(status, method=None):
    """A `Station.before_request` hook that answers `status` to every request, or to
    every request with `method`, in place of the printer."""

    def hook(request_method, path):
        if method is None or request_method == method:
            return Answer(status, {"message": f"answered by the test with {status}"})
        return None

    return hook


def drop(method, path):
    """A `Station.before_request` hook that drops every request, as a lost link does."""
    return DROP


def start_job(station, name="part.bgcode"):
    """Start a print and tick until the printer reports the job; return the job's ID.

    The print is slow enough that its own extrusion never shows in the counter, so the
    test moves the counter itself.
    """
    spec = PrintSpec([Segment(0, 1000)], duration_s=1e9, preheat_s=0, name=name)
    station.printer.start_print(spec)
    station.tick_until(
        lambda: station.printer.job_visible() and station.printer.state is State.PRINTING
    )
    return station.printer.job.id


def end_job(station):
    """Cancel the printer's job and tick until it has none.

    A job that's printing parks and ends `STOPPED`; one still at the preview, at a question
    or the scan, ends `IDLE` at once.
    """
    station.printer.cancel()
    station.finish_job()


async def swap_to_spool_20(bridge, fake, station):
    """Baseline on spool 19, then a Spoolman-first swap to spool 20 and a menu load."""
    await bridge.poll()
    fake.spools[20] = spool_x(20)
    await bridge.poll()
    station.tool.unload_count, station.tool.extruded_at_unload = 1, 1000
    fill(station.tool, None)
    await bridge.poll()
    station.tool.extruded = 1116
    fill(station.tool, menu("PLA"))
    await bridge.poll()


def restart(bridge, **cfg):
    """A new bridge on the same printers, Spoolman and database, which the old one lets go."""
    bridge.db.close()
    config = replace(bridge.config, **cfg)
    db = Database.open(config.db_file)
    restarted = Bridge(
        config=config,
        spoolman=bridge.spoolman,
        clients=bridge.clients,
        state=db.load(),
        db=db,
    )
    guard_polls(restarted, bridge.poll.stations)
    return restarted


CLAIMED = {"bridge_claim": "true"}


def two_printers(tmp_path, spools, *, model="8.1.0", tools=1, **cfg):
    """A bridge with printers "a" and "b" against one fake Spoolman.

    Each is `model` with a count of `tools` (see `add_station`), by default a Core One L
    with one tool, at `tool_locations("Tool a", tools)` and the same for "b". Returns
    the bridge, the fake Spoolman and the two printers' stations by name. They share one
    simulation, so a tick moves both.
    """
    fake = FakeSpoolman(spools)
    sim = Simulation(Settings(**SETTINGS))
    printers = {name: add_station(sim, name, model, tools) for name in ("a", "b")}
    config = Config(
        spoolman_url="http://spoolman",
        printers=tuple(
            PrinterConfig(
                name=name,
                url=f"http://{name}",
                api_key="k",
                tools=tool_locations(f"Tool {name}", tools),
                sync_delay=0,
            )
            for name in printers
        ),
        db_file=tmp_path / "bridge.db",
        **cfg,
    )
    db = Database.open(config.db_file)
    bridge = Bridge(
        config=config,
        state=db.load(),
        db=db,
        spoolman=Spoolman(
            "http://spoolman",
            uuid_field=config.uuid_field,
            flag_field=config.flag_field,
            claim_field=config.claim_field,
            # Late bound, so a test can replace `fake.handle`.
            transport=httpx.MockTransport(lambda request: fake.handle(request)),
        ),
        clients={
            name: PrusaLink(f"http://{name}", "k", transport=p.transport())
            for name, p in printers.items()
        },
    )
    guard_polls(bridge, list(printers.values()))
    return bridge, fake, printers
