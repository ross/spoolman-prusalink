"""The poll loop: account usage, charge it, keep flags current, and sync the printer."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from typing import NamedTuple

import httpx  # For the transport types `from_config` takes; errors come from .errors.

from . import conditions, drift, printer_sync, tags
from .accounting import ToolState, account, hold_deleted
from .archive import ArchivedSpools
from .conditions import (
    CLAIM_FIELD_NAME,
    ArchivedLoaded,
    Condition,
    Drift,
    HeldForDeleted,
    Lasting,
    LoadedWhileStaged,
    LoggedTexts,
    PrinterUnwritable,
    SensorsOff,
    SpoolUnwritable,
    StagedNotLoaded,
    TagRefused,
    ToolNotReported,
    UnloadedMovedOut,
    UnloadUnconfirmed,
    UuidConflict,
    WriteAsked,
    WriteDidntTake,
    WritePending,
    WriteWaitsForLoad,
)
from .config import Config, PrinterConfig
from .db import Database
from .errors import Busy, NotFound, Rejected, ServiceError, Unreachable, record_failure
from .events import LostEmpty, Report, TagArchived, TagShared, Unload
from .fields import SpoolFields
from .flags import Flags, FlagSync, SharedSpools
from .models import FilamentReading, Material, Spool
from .prusalink import (
    BUSY_STATES,
    IDLE_STATES,
    PRINTING_STATES,
    NoFilamentEndpoint,
    PrinterStatus,
    PrusaLink,
)
from .records import ChargeRecord, EventRecord
from .spoolman import Spoolman
from .state import PrinterState, Runout, State
from .tags import Decision, SeenTag, TagOwner
from .uuids import UuidRegistry

log = logging.getLogger("spoolman_prusalink")

# Sorts a spool that's never been used before any that has.
_NEVER = datetime.min.replace(tzinfo=UTC)
# While a service stays in trouble, remind once per this many seconds.
REACH_REMINDER = 3600


def _duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m"
    return f"{minutes // 60}h {minutes % 60:02d}m"


class Trouble(Enum):
    """What a failed read means for the log."""

    STARTED = "started"
    # Unreachable became a bad answer, or the reverse, or a bad answer is a different error.
    CHANGED = "changed"
    REMINDER = "reminder"
    REPEAT = "repeat"


class Recovery(NamedTuple):
    unreachable: bool  # The kind of trouble that ended.
    lasted: float


@dataclass
class Reachability:
    """Track whether a service can be read, and for how long it hasn't been.

    The trouble is "unreachable" (a transport error) or a "bad answer" (the service
    replied, but badly). A bad answer with a different error is a change too, since a
    wrong key and a server error need different fixes. A transport error's text isn't:
    refusals and timeouts come and go while a printer is off. A change starts the clock
    again, so a reminder or recovery line gives the length of the current trouble.

    This class holds state only. `failed()` and `ok()` report what changed, and the
    caller logs it. `clock` reads the bridge's clock.
    """

    name: str
    clock: Callable[[], float]
    since: float | None = None
    unreachable: bool = False
    error: str = ""  # The bad answer's error; unused while unreachable.
    _reminded: float = 0.0

    @property
    def down(self) -> bool:
        """Whether the service is unreachable. A bad answer still counts as up."""
        return self.since is not None and self.unreachable

    def failed(self, unreachable: bool, error: str = "") -> Trouble:
        now = self.clock()
        error = "" if unreachable else error
        if self.since is None:
            self.since = self._reminded = now
            self.unreachable, self.error = unreachable, error
            return Trouble.STARTED
        if (unreachable, error) != (self.unreachable, self.error):
            self.since = self._reminded = now  # Time and reminders measure this trouble.
            self.unreachable, self.error = unreachable, error
            return Trouble.CHANGED
        if now - self._reminded >= REACH_REMINDER:
            self._reminded = now
            return Trouble.REMINDER
        return Trouble.REPEAT

    def ok(self) -> Recovery | None:
        if self.since is None:
            return None
        recovery = Recovery(self.unreachable, self.clock() - self.since)
        self.since = None
        return recovery

    def lasting(self) -> str:
        assert self.since is not None
        return _duration(self.clock() - self.since)


def _log_failed(reach: Reachability, error: ServiceError, *, unreachable: bool) -> None:
    """Record a failed read and log what it changed."""
    trouble = reach.failed(unreachable, error.summary)
    if trouble in (Trouble.STARTED, Trouble.CHANGED):
        if unreachable:
            log.warning("%s unreachable: %s; logging again when it's back", reach.name, error)
        else:
            log.warning("%s read failed, skipping poll: %s", reach.name, error)
    elif trouble is Trouble.REMINDER:
        what = "unreachable" if unreachable else "giving bad answers"
        log.info("%s still %s after %s", reach.name, what, reach.lasting())
    else:
        if unreachable:
            log.debug("%s still unreachable: %s", reach.name, error)
        else:
            log.debug("%s read failed, skipping poll: %s", reach.name, error)


def _log_ok(reach: Reachability) -> None:
    """Record a good read and log the end of any trouble."""
    recovery = reach.ok()
    if recovery is None:
        return
    if recovery.unreachable:
        log.warning("%s reachable again after %s", reach.name, _duration(recovery.lasted))
    else:
        log.warning("%s reads working again after %s", reach.name, _duration(recovery.lasted))


# A mid-print unload with more than this fraction of the net weight left in Spoolman
# gets a flag.
RUNOUT_LEFT = 0.05
# Grams. Spoolman's weights are floats, so a smaller difference isn't an edit.
WEIGHT_EPSILON = 0.01

# Sync jobs per swap before the bridge gives up and flags the spool.
MAX_SYNC_ATTEMPTS = 2


def _outbox_outcome(sent: int, held: int, dropped: int) -> str:
    """Word what a flush did with the queued charges, e.g. "sent 2 queued charge(s)"."""
    parts = [f"sent {sent} queued charge(s)"]
    if held:
        parts.append(f"held {held} for the next spool")
    if dropped:
        parts.append(f"dropped {dropped}")
    return "; ".join(parts)


def _add_flags(flags: Flags, more: Flags) -> None:
    for spool_id, texts in more.items():
        flags.setdefault(spool_id, []).extend(texts)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class _Adoption(NamedTuple):
    """A UUID the printer shows for a spool that has none in Spoolman."""

    spool_id: int
    uuid: str
    # Whether to store it on the spool (adopt) or only keep it on the printer.
    store: bool


@dataclass
class Plan:
    """What `process()` found for a printer: what the bridge keeps now, and what's left
    to do once the poll's charges are sent."""

    writes: list[int] = field(default_factory=list)  # Tools to write when idle.
    # Per tool: the UUID the printer shows for the active spool, which has none.
    adoptions: dict[int, _Adoption] = field(default_factory=dict)
    # For the bridge to save with the printer's state: the charges to queue, the events
    # for the ledger, the runout flags to set (or None to clear), and the claims handled.
    charges: list[ChargeRecord] = field(default_factory=list)
    events: list[EventRecord] = field(default_factory=list)
    runouts: dict[int, Runout | None] = field(default_factory=dict)
    claimed: list[int] = field(default_factory=list)


@dataclass
class PrinterBridge:
    """One printer's side of the bridge: read it, account its tools, and write to it.

    Everything keyed by spool rather than by tool lives on `Bridge`, which hands this
    the parts it uses: the Spoolman client, the archived spools, and the UUID registry.
    `process()` returns the rest for the bridge to keep. `state` is this printer's part
    of the saved state.
    """

    config: PrinterConfig
    client: PrusaLink
    state: PrinterState
    spoolman: Spoolman
    archived: ArchivedSpools
    uuids: UuidRegistry
    # The bridge's clock. `Bridge` passes one that reads its own, so a clock set on the
    # bridge later reaches here too.
    clock: Callable[[], float]
    # Whether a Spoolman field is configured for claims.
    claim_field: bool = False
    # How log lines name this printer: "printer" alone when it's the only one.
    label: str = "printer"
    _printer_reach: Reachability = field(init=False)
    # What's been logged about each tool's conditions. It starts empty, so the conditions
    # standing at a restart are logged again.
    _logged: dict[int, LoggedTexts] = field(default_factory=dict)
    # What's been logged about the printer's own conditions, which aren't a tool's. They
    # come from each read and aren't saved: a restart logs those still standing again.
    _printer_logged: LoggedTexts = field(default_factory=dict)
    # Spools that can't be looked up, with the last error logged for each.
    _lookup_failing: dict[int, str] = field(default_factory=dict)
    # The sync job: waiting out the idle delay, the busy state or "409" it's waiting on,
    # and the detail of the failure that's last been logged.
    _sync_delaying: bool = False
    _sync_busy: str | None = None
    _sync_failed: str | None = None
    _last_state: str | None = None
    # A sync job is starting: poll again soon to verify it, whatever state was last read.
    _poll_soon: bool = False
    _job_names: dict[int, str | None] = field(default_factory=dict)
    _unsupported: bool = False  # The printer lacks the filament endpoint.
    # Why printer writes are off for this printer, or None. Checked once per boot.
    _model_error: str | None = None
    _model_boot: int | None = None
    _model: printer_sync.PrinterModel | None = None
    # Per tool: the deleted spool a hold was last logged for. Starts empty, so a hold
    # restored after a restart is logged once.
    _hold_logged: dict[int, int] = field(default_factory=dict)
    # When the printer was first seen idle since it was last busy, unreachable or booted,
    # the boot that clock belongs to, and when the last read was taken.
    _idle_since: float | None = None
    _idle_boot: int | None = None
    _read_at: float = 0.0
    # Whether a user's print was running at the last read that answered.
    printing: bool = field(default=False, init=False)
    # The tools accounted at the last poll, with none missed since the bridge started: a
    # tag can confirm or assign only over an unload watched this way (D15). Kept in
    # memory only, so a restart is a blind spell.
    _watched: set[int] = field(default_factory=set)
    # The archived spools with each tag UUID a fresh tag load may show, looked up once.
    _tag_archived: dict[str, tuple[Spool, ...]] = field(default_factory=dict)
    # Tools whose tag's spools can't be looked up, with the last error logged for each.
    _tag_lookup_failing: dict[int, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._printer_reach = Reachability(self.label, self.clock)

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def tools(self) -> dict[int, ToolState]:
        return self.state.tools

    @property
    def writes(self) -> dict[int, printer_sync.WriteState]:
        """Where each tool's write to the printer stands, which the database keeps."""
        return self.state.writes

    @property
    def reachable(self) -> bool:
        """Whether the printer answers, even if badly."""
        return not self._printer_reach.down

    def skipped(self) -> None:
        """The printer wasn't read this poll: restart the wait for it to be idle."""
        self._idle_since = None

    def missed(self) -> None:
        """The bridge didn't account this printer's tools this poll: a blind spell (D15)."""
        self._watched.clear()

    @property
    def busy(self) -> bool:
        """Whether to poll at the printing rate: the printer is busy, hasn't been read
        yet, or is starting a sync job."""
        return self._poll_soon or self._last_state is None or self._last_state in BUSY_STATES

    @property
    def conditions(self) -> dict[int, list[Condition]]:
        """Each tool's conditions as of its last poll, which the database keeps."""
        return self.state.conditions

    @property
    def _seen_tags(self) -> dict[int, SeenTag]:
        """What each tool's instance UUID was last seen with, which the database keeps."""
        return self.state.seen_tags

    async def read(self) -> tuple[PrinterStatus, FilamentReading] | None:
        """Read the printer's status and counters, or None if this poll can't use it.

        The status carries the user's job ID: None for the bridge's own sync job, which
        sets `sync_job` instead.
        """
        try:
            status = await self.client.status()
            self._last_state = status.state  # Known even when the counters can't be read.
            self._poll_soon = False
            reading = await self.client.filament()
            job_id = await self._user_job_id(status)
        except Unreachable as e:
            # Connection refused, timeouts and the like: most often the printer is off.
            _log_failed(self._printer_reach, e, unreachable=True)
            self._idle_since = None
            return None
        except NoFilamentEndpoint as e:
            _log_ok(self._printer_reach)
            self._idle_since = None
            if not self._unsupported:
                self._unsupported = True
                log.error(
                    "%s: %s; this firmware isn't supported, so nothing is charged. "
                    "Checking again each poll.",
                    self.label,
                    e,
                )
            return None
        except ServiceError as e:
            _log_failed(self._printer_reach, e, unreachable=False)
            self._idle_since = None
            return None
        _log_ok(self._printer_reach)
        if reading.boot_id != self._idle_boot:
            # A boot opens a power-panic window: the printer reads idle with no job until
            # it resumes the print (P12). A second cut during the resume opens another,
            # with no busy read between them, so the idle clock starts over at each boot.
            self._idle_since = None
            self._idle_boot = reading.boot_id
        self._read_at = self.clock()
        self._note_state(status.state, self._read_at)
        if self._unsupported:
            self._unsupported = False
            log.error("%s now reports filament; resuming", self.label)
        found = [SensorsOff(level=logging.WARNING)] if reading.sensors_enabled is False else []
        self._printer_logged = conditions.log_changes(
            self._printer_logged, found, self._context(self.label, {}), where=f"{self.label}:"
        )
        if self._model_boot != reading.boot_id:
            await self._check_model(reading.boot_id)
        sync_job = status.job_id is not None and job_id is None
        self.printing = job_id is not None and status.state in PRINTING_STATES
        return status._replace(job_id=job_id, sync_job=sync_job), reading

    def _note_state(self, state: str, now: float) -> None:
        """Track how long the printer has been idle, for `sync_delay`."""
        if state not in IDLE_STATES:
            self._idle_since = None
        elif self._idle_since is None:
            self._idle_since = now

    async def check_missing(self, spools: list[Spool]) -> dict[int, int]:
        """Find out why an active spool is missing from Spoolman's list.

        The list leaves out archived spools. A deleted one (404) leaves its tool with no
        active spool, holding usage for the next one. An archived one keeps being charged
        until the next unload, and is flagged. An archived spool is remembered, so it's
        looked up once, not every poll. A spool that's found but neither archived nor
        listed was unarchived after the list was read; it's charged without its filament
        data this poll, and the next poll's list has it, so nothing is remembered.

        Returns the deleted active spools, by tool, for the caller to hold with
        `hold_deleted`.
        """
        listed = {s.id for s in spools}
        missing = {
            st.active
            for st in self.tools.values()
            if st.active is not None and st.active not in listed and st.active not in self.archived
        }
        # A spool that's listed again, or unloaded, no longer needs looking up.
        for spool_id in list(self._lookup_failing):
            if spool_id not in missing:
                del self._lookup_failing[spool_id]
                log.info("%s: spool %d no longer needs looking up", self.label, spool_id)
        deleted: dict[int, int] = {}
        for tool, st in list(self.tools.items()):
            spool_id = st.active
            if spool_id not in missing:
                continue
            location = self.config.tools.get(tool, str(tool))
            try:
                found = await self.spoolman.spool(spool_id)
            except ServiceError as e:
                if record_failure(self._lookup_failing, spool_id, e):
                    log.warning(
                        "[%s] can't look up spool %d, which is missing from Spoolman's list: %s",
                        location,
                        spool_id,
                        e,
                    )
                else:
                    log.debug(
                        "[%s] still can't look up spool %d, which is missing from Spoolman's "
                        "list: %s",
                        location,
                        spool_id,
                        e,
                    )
                continue
            if self._lookup_failing.pop(spool_id, None) is not None:
                log.info("[%s] can look up spool %d again", location, spool_id)
            if found is None:
                deleted[tool] = spool_id
            elif found.archived:
                self.archived.add(found)
                log.warning(
                    "[%s] spool %d is archived but still loaded; charging it until the next unload",
                    location,
                    spool_id,
                )
        return deleted

    async def look_up_tags(self, reading: FilamentReading) -> None:
        """Look up the archived spools that have the UUID of a tag that may be a fresh load.

        Spoolman's list leaves archived spools out, and a fresh tag load needs every spool
        with its tag's UUID (D10). A tool is looked at only while its tag load may be fresh:
        it's fresh already, or has unloaded since the last poll. Each UUID is looked up once
        while that lasts. On a failure the load waits, and the next poll tries again.
        """
        shown: dict[int, str] = {}
        for tool, tool_reading in reading.tools.items():
            material, st = tool_reading.material, self.tools.get(tool)
            if (
                not self._uuid_tool(tool)
                or material is None
                or not material.from_tag
                or not material.instance_uuid
                or st is None
                or not (st.fresh or tool_reading.unload_count != st.unload_count)
            ):
                continue
            shown[tool] = material.instance_uuid.lower()
        self._tag_archived = {u: s for u, s in self._tag_archived.items() if u in shown.values()}
        for tool, uuid in shown.items():
            if uuid in self._tag_archived:
                continue
            location = self.config.tools.get(tool, str(tool))
            try:
                found = await self.spoolman.spools_with_uuid(uuid)
            except ServiceError as e:
                message = "[%s] can't look up the spools with the loaded tag's UUID %s: %s"
                if record_failure(self._tag_lookup_failing, tool, e):
                    log.warning(message, location, uuid, e)
                else:
                    log.debug(message, location, uuid, e)
                continue
            if self._tag_lookup_failing.pop(tool, None) is not None:
                log.info("[%s] can look up the loaded tag's spools again", location)
            self._tag_archived[uuid] = tuple(s for s in found if s.archived)

    def _tag_owner(
        self, material: Material | None, spools: list[Spool], busy: Mapping[int, str]
    ) -> TagOwner | None:
        """Return whose the tag a tool shows is, or None if it shows no tag with an
        instance UUID or that isn't known yet (D10)."""
        if material is None or not material.from_tag or not material.instance_uuid:
            return None
        archived = self._tag_archived.get(material.instance_uuid.lower())
        if archived is None:
            return None  # Not looked up: a fresh tag load waits for it.
        return tags.owner(material.instance_uuid, spools, archived, busy)

    def hold_deleted(self, tool: int, spool_id: int, mm: int = 0, queued: int = 0) -> bool:
        """Hold a deleted spool's usage for the tool's next spool. Returns whether it did,
        which the caller then saves.

        `mm` is a rejected charge to hold. `queued` is the usage in the tool's charges to
        the spool still queued, the rejected one included: each is held as it's
        rejected, so it's left out of any open swap's usage.
        """
        st = self.tools.get(tool)
        if st is None or spool_id not in (st.active, st.deleted_spool):
            return False
        self.tools[tool] = hold_deleted(st, spool_id, mm, queued)
        self._note_hold(tool)
        return True  # The caller saves.

    def _note_hold(self, tool: int) -> None:
        """Log when a tool's hold for a deleted spool starts, moves to another spool, or ends."""
        st = self.tools.get(tool)
        held = st.deleted_spool if st is not None else None
        logged = self._hold_logged.get(tool)
        if held == logged:
            return
        location = self.config.tools.get(tool, str(tool))
        if held is None:
            del self._hold_logged[tool]
            log.warning("[%s] no longer holding usage for a deleted spool", location)
            return
        self._hold_logged[tool] = held
        log.warning(
            "[%s] spool %d was deleted in Spoolman; holding its usage for the next spool "
            "that becomes active in %s",
            location,
            held,
            location,
        )

    async def _check_model(self, boot_id: int) -> None:
        """Look up the printer's model; if the bridge can't write to it, writes stay off."""
        try:
            printer_type = await self.client.printer_type()
        except ServiceError as e:
            # The summary, not the body: this is a flag's text too. The log has the body.
            error = f"can't read the printer model ({e.summary})"
            if error != self._model_error:
                log.warning(
                    "%s: can't read the printer model (%s); printer writes are off until it can",
                    self.label,
                    e,
                )
            self._model_error = error
            return
        self._model_boot = boot_id
        self._model = printer_sync.PRINTER_MODELS.get(printer_type or "")
        # Writes were off and said so: the line saying they're back on is its recovery.
        was_off = self._model_error is not None
        self._model_error = printer_sync.model_problem(printer_type)
        name = self._model.name if self._model else "unknown"
        if self._model_error:
            log.warning(
                "%s is %s (%s): %s; printer writes are off",
                self.label,
                name,
                printer_type,
                self._model_error,
            )
        else:
            level = logging.WARNING if was_off else logging.INFO
            log.log(level, "%s is %s (%s)", self.label, name, printer_type)

    @property
    def _tag_reader(self) -> bool:
        """Whether the model reads tags and reports their UUIDs on tool 0."""
        return self._model is not None and self._model.uuids

    def _tag_tool(self, tool: int) -> bool:
        """Whether this tool can report a tag's UUID: the tag reader's tool."""
        return self._tag_reader and tool == printer_sync.UUID_TOOL

    def _uuid_tool(self, tool: int) -> bool:
        """Whether to write and store this tool's instance UUID."""
        return self._uuids and tool == printer_sync.UUID_TOOL

    @property
    def _uuids(self) -> bool:
        """Whether to write and compare instance UUIDs: configured with a Spoolman field to
        keep them in, and the model keeps them."""
        return self.uuids.enabled and self._tag_reader

    async def _user_job_id(self, status: PrinterStatus) -> int | None:
        """Return the job id, or None for the bridge's own sync job.

        A sync job runs as a print, but it mustn't count as a print start, which would
        close an unconfirmed swap.
        """
        if status.job_id is None:
            return None
        if status.job_id not in self._job_names:
            self._job_names = {status.job_id: await self.client.job_display_name()}
        name = self._job_names[status.job_id]
        return None if name == self.config.sync_file else status.job_id

    def process(
        self,
        reading: FilamentReading,
        spools: list[Spool],
        status: PrinterStatus,
        claims: dict[int, tuple[int, list[int]]],
        busy: Mapping[int, str] | None = None,
    ) -> Plan:
        """Account one poll.

        Returns the plan: the charges, events, runout flags, and handled claims, which the
        caller saves in one transaction with the new counters and each tool's conditions,
        then the UUIDs to adopt and the tools to write.

        `claims` is this printer's share of `Bridge._claims()`, by tool. `busy` is where a
        print running on another printer charges each spool, by spool, which a fresh tag
        load won't take from it.
        """
        by_id = {s.id: s for s in spools}
        now = _now()
        plan = Plan()

        for tool, location in self.config.tools.items():
            tool_reading = reading.tools.get(tool)
            if tool_reading is None:
                self._watched.discard(tool)
                found: list[Condition] = [ToolNotReported(tool, level=logging.WARNING)]
                if tool in self.tools:
                    found += self._state_conditions(tool, self.tools[tool], status)
                self._report(tool, location, found, by_id, compared=False)
                continue
            location_ids = [s.id for s in spools if s.location == location]
            material = tool_reading.material

            def matches(spool_id: int, material=material) -> bool:
                spool = by_id.get(spool_id)
                return self._uuids and spool is not None and drift.same_instance(material, spool)

            before = self.tools.get(tool, ToolState())
            claim, others = claims.get(tool, (None, []))
            result = account(
                before,
                reading.boot_id,
                tool_reading,
                location_ids,
                job_id=status.job_id,
                matches=matches,
                claim=claim,
                # `read()` hides the sync job's ID, so the bridge's own job holds.
                printing=status.job_id is not None and status.state in PRINTING_STATES,
                watched=tool in self._watched,
                tag=self._tag_owner(material, spools, busy or {})
                if self._uuid_tool(tool)
                else None,
            )
            if result.skipped:
                self._watched.discard(tool)
            else:
                self._watched.add(tool)
            if isinstance(refused := result.state.refused, TagArchived):
                # Archived spools aren't listed: keep this one, so its flag can be set.
                for s in self._tag_archived.get(refused.uuid, ()):
                    self.archived.add(s)
            # A skipped tool's state changes only to record the counter and any reboot.
            if result.resync:
                self.writes[tool] = self._write(tool).resync()
            if not result.skipped or tool in self.tools:
                self.tools[tool] = result.state
            if result.runout is not None:
                runout = self._check_runout(location, by_id.get(result.runout))
                if runout is not None:
                    plan.runouts[result.runout] = runout
            if result.claimed:
                plan.claimed += self._claim_handled(location, claim, others)
            seen = self._seen_tags.get(tool, SeenTag())
            if any(isinstance(ev, Unload) for ev in result.events):
                # Only a runout in a print the bridge saw is reported as one.
                seen = tags.unloaded(seen, runout=result.runout is not None)

            lasting: list[Condition] = []
            for ev in result.events:
                report = ev.kind.report
                if report is Report.STATE:
                    continue
                if report is Report.LASTING:
                    # Logged only when it starts, changes, and ends.
                    lasting.append(Lasting(ev, level=logging.WARNING))
                    continue
                level = logging.WARNING if report is Report.WARNING else logging.INFO
                log.log(level, "[%s] %s", location, ev.message)
                plan.events.append(EventRecord(now, self.name, tool, location, ev))

            for c in result.charges:
                # An archived spool is still charged until the next unload, but isn't listed.
                spool = by_id.get(c.spool_id) or self.archived.get(c.spool_id)
                length = round(c.mm * self.config.length_factor, 1)
                grams = spool.mm_to_grams(length) if spool else None
                log.info(
                    "[%s] %s spool %d (%s): %+g mm%s (%s)",
                    location,
                    "CHARGE",
                    c.spool_id,
                    spool.name if spool else "unknown",
                    length,
                    f" ≈ {grams:+.2f} g" if grams is not None else "",
                    c.reason,
                )
                plan.charges.append(
                    ChargeRecord(
                        time=now,
                        printer=self.name,
                        tool=tool,
                        location=location,
                        spool_id=c.spool_id,
                        extruded_mm=c.mm,
                        use_length=length,
                        grams=None if grams is None else round(grams, 3),
                        reason=c.reason,
                        boot_id=reading.boot_id,
                        extruded=tool_reading.extruded,
                    )
                )

            st = self.tools.get(tool, ToolState())
            # Also logs a hold restored from the database after a restart, since
            # nothing is logged for it yet.
            self._note_hold(tool)
            found = self._state_conditions(tool, st, status) + lasting
            empty = conditions.printing_empty(
                any(isinstance(ev, LostEmpty) for ev in result.events),
                result.state.printed_empty,
                self.conditions.get(tool, ()),
                sensors=reading.sensors_enabled,
                level=logging.WARNING,
            )
            if empty is not None:
                found.append(empty)
            active = by_id.get(st.active) if st.active is not None else None
            if active is not None and active.id != before.active:
                plan.runouts[active.id] = None
            decision = Decision.NONE
            # While a tagged spool is on its way in, the active spool isn't the one loaded.
            comparable = (
                not result.skipped
                and material is not None
                and active is not None
                and st.tagged is None
            )
            if tool == printer_sync.UUID_TOOL and (material is None or not material.instance_uuid):
                seen = tags.without_uuid(seen)
            elif comparable and self._tag_tool(tool):
                seen, decision = tags.decide(
                    seen,
                    material,
                    active,
                    certain=st.assigned == st.active and st.swap is None and st.provisional is None,
                    spools=spools,
                    uuids=self._uuids,
                    refused=self.uuids.refused,
                    written_uuid=written.uuid if (written := self._write(tool).written) else None,
                )
            if seen != SeenTag():
                self._seen_tags[tool] = seen
            if decision is Decision.ADOPT and st.refused is not None:
                decision = Decision.NONE  # A refused tag's UUID isn't the active spool's.
            if decision is Decision.CONFLICT:
                found.append(
                    UuidConflict(
                        active.id,
                        material.instance_uuid,
                        active.instance_uuid,
                        level=logging.WARNING,
                    )
                )
                self._no_write(tool)
            elif comparable:
                if decision is not Decision.NONE:
                    # Compare as if Spoolman already had the printer's UUID: adopting it
                    # makes the tool match, and a write keeps it either way.
                    shown = material.instance_uuid.lower()
                    plan.adoptions[tool] = _Adoption(active.id, shown, decision is Decision.ADOPT)
                    active = replace(active, instance_uuid=shown)
                tagged = self._tag_tool(tool) and tags.loaded_tag(seen, material, active)
                if tagged:
                    # Never written, so only whose tag it is matters (Q11).
                    diffs, edited = (
                        drift.tag_differences(material, active, spools, self._uuids),
                        None,
                    )
                elif printer_sync.loaded_from_menu(material.name, active):
                    diffs, edited = [], None  # As the "can't write" flag asked.
                else:
                    diffs = drift.differences(tool, material, active, self._uuids)
                    # With the location emptied, the spool is leaving and won't be
                    # rewritten, so only a real printer difference is worth reporting.
                    edited = (
                        self._edited(tool, material, active) if st.assigned is not None else None
                    )
                if tagged:
                    self._no_write(tool)
                    if diffs:
                        found.append(Drift(active.id, tuple(diffs), level=logging.WARNING))
                elif not diffs and not edited:
                    self._no_write(tool)
                else:
                    mismatch, write = self._classify_mismatch(
                        tool,
                        st,
                        active,
                        (*diffs, *([edited] if edited else [])),
                        status,
                        edited=edited is not None,
                    )
                    if mismatch is not None:
                        found.append(mismatch)
                    if write:
                        plan.writes.append(tool)
            self._report(tool, location, found, by_id, compared=not result.skipped)
        return plan

    def _state_conditions(self, tool: int, st: ToolState, status: PrinterStatus) -> list[Condition]:
        """Return the conditions a tool's saved state is in."""
        found: list[Condition] = []
        if st.deleted_spool is not None and st.assigned is not None:
            found.append(HeldForDeleted(st.assigned, st.deleted_spool))
        if st.active in self.archived:
            found.append(ArchivedLoaded(st.active))
        if st.swap is not None and st.active is None:
            found.append(UnloadedMovedOut(st.swap.spool_id))
        elif st.swap is not None:
            found.append(UnloadUnconfirmed(st.swap.spool_id))
        if st.notice is not None:
            found.append(LoadedWhileStaged(st.notice))
        if st.staged_notice is not None:
            found.append(StagedNotLoaded(st.staged_notice))
        refused = st.refused
        if isinstance(refused, TagShared):
            found += [TagRefused(spool_id, refused) for spool_id in refused.spools]
        elif refused is not None:
            found.append(TagRefused(refused.spool, refused))
        if st.provisional is not None:
            p = st.provisional
            found.append(
                conditions.provisional(
                    p.spool_id,
                    p.mm,
                    p.job_id,
                    self.conditions.get(tool, ()),
                    printing=status.job_id is not None,
                )
            )
        return found

    def _context(self, location: str, by_id: Mapping[int, Spool]) -> conditions.Context:
        return conditions.Context(
            location,
            by_id,
            length_factor=self.config.length_factor,
            claim_field=self.claim_field,
            flag_drift=self.config.flag_drift,
        )

    def _report(
        self,
        tool: int,
        location: str,
        found: list[Condition],
        by_id: Mapping[int, Spool],
        *,
        compared: bool,
    ) -> None:
        """Keep the conditions a poll found for a tool, and log what changed.

        Without `compared`, the poll didn't compare the printer with the active spool,
        so the conditions about that stand as they were.
        """
        standing = conditions.standing(self.conditions.get(tool, ()), found, compared=compared)
        self._logged[tool] = conditions.log_changes(
            self._logged.get(tool, {}), standing, self._context(location, by_id)
        )
        if standing:
            self.conditions[tool] = standing
        else:
            self.conditions.pop(tool, None)

    def flags(self, by_id: Mapping[int, Spool]) -> dict[int, list[str]]:
        """Return the flag texts of the tools' conditions, by spool.

        They're the conditions as of the last poll that read the printer, so an outage
        doesn't clear its flags in Spoolman.
        """
        found: dict[int, list[str]] = {}
        for tool, location in self.config.tools.items():
            ctx = self._context(location, by_id)
            for spool_id, texts in conditions.flags(self.conditions.get(tool, ()), ctx).items():
                found.setdefault(spool_id, []).extend(texts)
        return found

    def _write(self, tool: int) -> printer_sync.WriteState:
        return self.writes.get(tool, printer_sync.WriteState())

    def _no_write(self, tool: int) -> None:
        """Drop any write still expected for a tool, so none fires later."""
        write = self._write(tool)
        if write.due or write.attempts:
            self.writes[tool] = write.settled()

    async def adopt_uuids(self, plan: Plan) -> Plan:
        """Store the UUIDs of tags `process()` found on spools that have none.

        Returns the plan that's left: the adoptions that worked, and the writes that
        don't wait on one that didn't.

        Adopted UUIDs are tags', and a tool loaded from a tag is never written (Q11). A
        kept UUID is checked against archived spools only: one an archived spool turns
        out to have is dropped, so a write this poll gives the spool its own UUID. On
        any other failure the tool's write waits for the next poll.
        """
        left = Plan(writes=list(plan.writes))
        for tool, adopt in plan.adoptions.items():
            if await self.uuids.adopt(adopt.spool_id, adopt.uuid, store=adopt.store):
                left.adoptions[tool] = adopt
            elif (adopt.spool_id, adopt.uuid) not in self.uuids.refused:
                left.writes = [t for t in left.writes if t != tool]
        return left

    def evictions(self) -> list[tuple[int, str | None, int]]:
        """Return the spools to move out of each tool's location: tool, location, spool."""
        return [
            (tool, self.config.tools.get(tool), spool_id)
            for tool, st in self.tools.items()
            for spool_id in st.evict
        ]

    def evicted(self, tool: int, spool_id: int) -> None:
        """Note that a spool was moved out of the tool's location."""
        st = self.tools[tool]
        self.tools[tool] = replace(st, evict=tuple(i for i in st.evict if i != spool_id))

    def tag_moves(self) -> list[tuple[int, str, int]]:
        """Return the spools to move into each tool's location for a fresh tag load:
        tool, location, spool."""
        return [
            (tool, self.config.tools[tool], st.tagged)
            for tool, st in self.tools.items()
            if st.tagged is not None and tool in self.config.tools
        ]

    def untag(self, tool: int) -> None:
        """Drop a tagged spool that won't be moved in: the tool's accounting goes on as
        if the tag hadn't shown it."""
        self.tools[tool] = replace(self.tools[tool], tagged=None)

    def _check_runout(self, location: str, spool: Spool | None) -> Runout | None:
        """Return a flag for a spool that unloaded mid-print with more than RUNOUT_LEFT
        remaining, or None.

        That usually means an earlier swap charged the wrong spool. A jam or tangle that
        trips the filament sensor, and a planned color change, unload mid-print too, so the
        flag allows for them.
        """
        if spool is None or not spool.net_weight or spool.remaining_weight is None:
            return None
        if spool.remaining_weight <= RUNOUT_LEFT * spool.net_weight:
            return None
        log.warning(
            "[%s] spool %d unloaded mid-print with %.0f g left in Spoolman",
            location,
            spool.id,
            spool.remaining_weight,
        )
        return Runout(location, spool.remaining_weight, spool.net_weight, spool.used_weight)

    def _claim_handled(self, location: str, claim: int, others: list[int]) -> list[int]:
        """Return a handled claim and the claims it beat, so their boxes are cleared."""
        if others:
            log.warning(
                "[%s] several spools claimed at once: chose spool %d, the most "
                "recently used, and clearing the claims on spools %s",
                location,
                claim,
                ", ".join(str(i) for i in others),
            )
        # _claims() leaves spools already in `claimed` out of the candidates.
        return [claim, *others]

    def _edited(self, tool: int, material, spool: Spool) -> drift.Difference | None:
        """Return why the printer should get Spoolman's edit of `spool`, or None.

        That's when the printer still shows the bridge's last write, but the write the
        bridge would make now differs: someone changed the spool in Spoolman, not the
        printer.
        """
        written = self._write(tool).written
        if not self._changed_since_written(tool, spool):
            return None
        if not printer_sync.printer_matches_write(material, written, self._uuids):
            return None
        return drift.Difference(drift.What.EDIT)

    def _changed_since_written(self, tool: int, spool: Spool) -> bool:
        """Whether writing `spool` now would set something other than the last write."""
        written = self._write(tool).written
        if written is None:
            return False
        try:
            want = self._filament(tool, spool, spool.instance_uuid)
        except printer_sync.CannotSync:
            # The edit can't be written, but it's still an edit, not drift:
            # _classify_mismatch flags why.
            want = None
        return want != written

    def _filament(
        self, tool: int, spool: Spool, uuid_value: str | None
    ) -> printer_sync.WrittenFilament:
        """Return what writing `spool` to `tool` would set, or raise CannotSync."""
        uuid_value = uuid_value if self._uuid_tool(tool) else None
        return printer_sync.filament_for(printer_sync.ToolWrite(tool, spool, uuid_value))

    def _cannot_write(self, tool: int, spool: Spool) -> str | None:
        """Return why `spool` can't be written to the printer, or None if it can."""
        try:
            self._filament(tool, spool, spool.instance_uuid)
        except printer_sync.CannotSync as e:
            return str(e)
        return None

    def _check_asked(
        self,
        tool: int,
        active: Spool,
        diffs: tuple[drift.Difference, ...],
        status: PrinterStatus,
    ) -> Condition | None:
        """Follow a write's sync job through a question on the printer's screen (W5).

        Returns the condition while the job waits at the question, or once it's gone
        without running, and None for the usual paths. The printer can't say why it asked,
        and a job refused under the printer's check settings also waits until someone
        presses Abort, so a declined job and a refused one end the same way.
        """
        write = self._write(tool)
        if write.due and write.attempts and status.sync_job:
            # `attempts` counts the jobs since the write became due, so this one carries it.
            asked = status.state == "ATTENTION"
            if asked != write.asked:
                self.writes[tool] = replace(write, asked=asked)
            return WriteAsked(active.id, level=logging.WARNING) if asked else None
        gave_up = write.asked or write.attempts >= MAX_SYNC_ATTEMPTS
        if gave_up and self._changed_since_written(tool, active):
            # Changed in Spoolman since the write was given up on: try the new one.
            self.writes[tool] = write.retry()
            return None
        if write.asked:
            return WriteDidntTake(
                active.id, write.attempts, diffs, asked=True, level=logging.WARNING
            )
        return None

    def _classify_mismatch(
        self,
        tool: int,
        st: ToolState,
        active: Spool,
        diffs: tuple[drift.Difference, ...],
        status: PrinterStatus,
        edited: bool = False,
    ) -> tuple[Condition | None, bool]:
        """Decide whether a printer/spool mismatch is a pending write or drift.

        Returns the condition to report, if any, and whether to write the tool.
        """
        # With the location emptied, the active spool is still loaded but is leaving:
        # don't write it, report the mismatch as drift.
        write = self._write(tool)
        expected = st.assigned is not None and (write.due or self.config.sync_drift or edited)
        # Wait while a swap is staged: the active spool is about to change. During an
        # unconfirmed swap, write the assigned spool: the printer then shows what Spoolman
        # thinks is loaded, and confirming a different spool rewrites it.
        settled = st.assigned == st.active
        if self.config.printer_sync and expected:
            asked = self._check_asked(tool, active, diffs, status)
            if asked is not None:
                return asked, False
            write = self._write(tool)
        if self.config.printer_sync and expected and write.attempts < MAX_SYNC_ATTEMPTS:
            if settled and self._model_error:
                return PrinterUnwritable(active.id, self._model_error, level=logging.WARNING), False
            if settled and (problem := self._cannot_write(tool, active)):
                # Found here, not in sync_printer, so it's logged once rather than
                # alternating with the "will be set" line on every idle poll.
                return SpoolUnwritable(active.id, problem, level=logging.WARNING), False
            if not settled:
                return WriteWaitsForLoad(active.id, st.assigned, level=logging.WARNING), False
            # After a sync job, the printer can take a poll to show it. Don't warn
            # about that wait: a retry logs its job, and giving up logs below.
            if not write.attempts or edited:
                return WritePending(active.id, diffs, level=logging.WARNING), True
            return None, True
        if self.config.printer_sync and expected:
            return (
                WriteDidntTake(active.id, write.attempts, diffs, level=logging.WARNING),
                False,
            )
        return Drift(active.id, diffs, level=logging.WARNING), False

    async def sync_printer(self, spools: list[Spool], plan: Plan) -> bool:
        """Write the plan's tools to the printer in one job.

        Returns whether it ran one, so the caller saves what it wrote.
        """
        if self._model_error:
            return False
        by_id = {s.id: s for s in spools}
        writes: list[printer_sync.ToolWrite] = []
        minting = False  # A tool's write waits for its spool's UUID to be stored.
        for tool in plan.writes:
            st = self.tools[tool]
            spool = by_id.get(st.active)
            if spool is None:
                continue
            uuid_value = None
            if self._uuid_tool(tool):
                adopted = plan.adoptions.get(tool)
                if spool.instance_uuid:
                    uuid_value = spool.instance_uuid
                elif adopted is not None and adopted.spool_id == spool.id:
                    uuid_value = adopted.uuid
                else:
                    uuid_value, wait = await self.uuids.mint(spool)
                    if wait:
                        # The spool gets its UUID first (W1): written without one, the
                        # printer would match the write and no later poll would mint
                        # again. The write stays due, and the next poll retries the mint.
                        # Only a UUID field that's unusable until someone fixes it doesn't
                        # hold the write: the spool is written without a UUID.
                        minting = True
                        continue
            writes.append(printer_sync.ToolWrite(tool, spool, uuid_value))

        if not writes and minting:
            return False  # The job is still needed: leave its waits and failures as they are.
        if not writes:
            # A wait for the delay ends silently. A job that was failing or waiting on a
            # busy printer says it's no longer needed.
            if self._sync_failed is not None:
                log.warning("%s sync job no longer needed", self.label)
            elif self._sync_busy is not None:
                log.info("%s sync job no longer needed", self.label)
            self._sync_delaying = False
            self._sync_busy = self._sync_failed = None
            return False
        delay = self.config.sync_delay
        # Measured at the read this poll acted on, not now: the time since then grows with
        # slow services and unreachable printers, and isn't idle time anyone saw.
        idle_for = 0.0 if self._idle_since is None else self._read_at - self._idle_since
        if idle_for < delay:
            # The printer may have only just become idle, with someone at it about to
            # start a print. Give them time before taking it over.
            if not self._sync_delaying:
                log.info(
                    "%s sync job waits until the printer has been idle for %gs",
                    self.label,
                    delay,
                )
            self._sync_delaying = True
            return False
        self._sync_delaying = False
        assert self._model is not None
        gcode = printer_sync.build_job(printer_sync.default_preamble(self._model), writes)
        try:
            # The state this poll acted on was read a few requests ago. Check it again
            # right before taking over the printer, in case a print started since.
            state = (await self.client.status()).state
            self._note_state(state, self.clock())
            if state not in IDLE_STATES:
                if self._sync_busy != state:
                    log.info(
                        "%s became %s; sync job waits for the next idle poll", self.label, state
                    )
                self._sync_busy = state
                return False
            await self.client.upload_and_print(
                self.config.sync_storage, self.config.sync_file, gcode
            )
        except Busy:
            if self._sync_busy != "409":
                log.info("%s busy; sync job waits for the next idle poll", self.label)
            self._sync_busy = "409"
            return False
        except ServiceError as e:
            if self._sync_failed != e.summary:
                log.warning("%s sync job failed: %s", self.label, e)
            self._sync_failed = e.summary
            return False
        if self._sync_failed is not None:
            log.warning("%s sync job working again", self.label)
        # A wait on a busy printer ends with the job; the line below says it ran.
        self._sync_busy = self._sync_failed = None
        log.info("ran %s job %s:\n%s", self.label, self.config.sync_file, gcode.rstrip())
        for w in writes:
            self.writes[w.tool] = self._write(w.tool).wrote(printer_sync.filament_for(w))
        self._poll_soon = True
        return True


@dataclass
class Bridge:
    """The poll loop and everything keyed by spool: charges, flags, claims, and evictions."""

    config: Config
    spoolman: Spoolman
    clients: dict[str, PrusaLink]  # By printer name.
    # Where the state and the ledger are saved. Closed by `aclose`.
    db: Database
    state: State = field(default_factory=State)
    printers: list[PrinterBridge] = field(init=False, default_factory=list)
    fields: SpoolFields = field(init=False)
    uuids: UuidRegistry = field(init=False)
    flag_sync: FlagSync = field(init=False)
    _spoolman_reach: Reachability = field(init=False)
    # What's failing now, by spool, with the last error logged for each.
    _unclaim_failing: dict[int, str] = field(default_factory=dict)
    _evict_failing: dict[int, str] = field(default_factory=dict)
    _move_failing: dict[int, str] = field(default_factory=dict)
    # The status or error code of a charge that's stuck in the outbox, if one is.
    _charge_failing: str | None = None
    # Active or flagged spools missing from Spoolman's list that turned out to be archived.
    archived: ArchivedSpools = field(default_factory=ArchivedSpools)
    # Claimed spools outside every tool's location, with the location each was last
    # logged in.
    _unplaced: dict[int, str | None] = field(default_factory=dict)
    shared: SharedSpools = field(default_factory=SharedSpools)
    # Loaded spools that showed a negative remaining weight last poll.
    _negative: set[int] = field(default_factory=set)
    clock: Callable[[], float] = time.monotonic

    def __post_init__(self) -> None:
        # Read through `self`, so a clock set later reaches it too.
        self._spoolman_reach = Reachability("Spoolman", lambda: self.clock())
        self.fields = SpoolFields(self.spoolman)
        self.uuids = UuidRegistry(self.spoolman, self.fields, self.config.uuid_field)
        self.flag_sync = FlagSync(
            self.spoolman, self.fields, self.archived, self.state, self.config.flag_field
        )
        several = len(self.config.printers) > 1
        self.printers = [
            PrinterBridge(
                p,
                self.clients[p.name],
                self.state.printers.setdefault(p.name, PrinterState()),
                self.spoolman,
                self.archived,
                self.uuids,
                # Read through `self`, so a clock set later reaches it too.
                lambda: self.clock(),
                claim_field=bool(self.config.claim_field),
                label=f"printer {p.name}" if several else "printer",
            )
            for p in self.config.printers
        ]
        for name in sorted(self.state.printers.keys() - {p.name for p in self.printers}):
            # Kept, not dropped: it can hold usage for a deleted spool or spools to evict.
            log.warning(
                "the database has a printer %r that isn't configured; keeping its state",
                name,
            )

    def _printer(self, name: str) -> PrinterBridge | None:
        return next((p for p in self.printers if p.name == name), None)

    @classmethod
    def from_config(
        cls,
        config: Config,
        *,
        clock: Callable[[], float] = time.monotonic,
        spoolman_transport: httpx.AsyncBaseTransport | None = None,
        printer_transports: Mapping[str, httpx.AsyncBaseTransport] | None = None,
    ) -> Bridge:
        """A bridge on the configured printers, Spoolman and database.

        It locks the database until `aclose`, and creates it if it's missing. `clock`
        times the idle wait and every outage. The transports, for Spoolman and by
        printer name, replace the network; the clients close them.
        """
        transports = printer_transports or {}
        db = Database.open(config.db_file)
        return cls(
            config=config,
            clients={
                p.name: PrusaLink(p.url, p.api_key, transport=transports.get(p.name))
                for p in config.printers
            },
            spoolman=Spoolman(
                config.spoolman_url,
                uuid_field=config.uuid_field,
                flag_field=config.flag_field,
                claim_field=config.claim_field,
                transport=spoolman_transport,
            ),
            state=db.load(),
            db=db,
            clock=clock,
        )

    def _save(self, ledger: Sequence[ChargeRecord | EventRecord] = ()) -> None:
        """Save the state and append the `ledger` records, in one transaction."""
        self.db.save(self.state, ledger)

    async def aclose(self) -> None:
        try:
            for client in self.clients.values():
                await client.aclose()
            await self.spoolman.aclose()
        finally:
            self.db.close()

    async def poll(self) -> None:
        """Poll every printer once, then reconcile Spoolman.

        A printer that can't be read is skipped for this poll, and the others carry on.
        When no printer answers, nothing is read from Spoolman either. A printer whose
        tools this poll doesn't account, for any reason, has a blind spell: a tag can't
        confirm or assign over an unload before it (D15).
        """
        plans: dict[str, Plan] = {}
        try:
            await self._poll(plans)
        finally:
            for printer in self.printers:
                if printer.name not in plans:
                    printer.missed()

    async def _poll(self, plans: dict[str, Plan]) -> None:
        """Do the work of `poll()`, putting each printer's plan in `plans` once its tools
        are accounted."""
        # Send charges left over from a failed poll or a restart before reading anything.
        if not await self.flush():
            for p in self.printers:
                p.skipped()
            return
        reads: dict[str, tuple[PrinterStatus, FilamentReading]] = {}
        for printer in self.printers:
            read = await printer.read()
            if read is not None:
                reads[printer.name] = read
        if not reads:
            return
        try:
            spools = await self.spoolman.spools()
        except Unreachable as e:
            _log_failed(self._spoolman_reach, e, unreachable=True)
            return
        except ServiceError as e:
            _log_failed(self._spoolman_reach, e, unreachable=False)
            return
        _log_ok(self._spoolman_reach)
        claims, flags = self._claims(spools)
        by_id = {s.id: s for s in spools}
        self.archived.prune(
            set(by_id),
            {st.active for p in self.printers for st in p.tools.values()} | set(self.state.flagged),
        )
        for printer in self.printers:
            if printer.name in reads:
                status, reading = reads[printer.name]
                deleted = await printer.check_missing(spools)
                held = [self._hold_deleted(printer, t, i) for t, i in deleted.items()]
                if any(held):
                    self._save()
                await printer.look_up_tags(reading)
                plan = printer.process(
                    reading, spools, status, claims.get(printer.name, {}), self._busy(printer)
                )
                self._keep(plan)
                plans[printer.name] = plan
            # An unread printer's conditions stand until it answers again.
            _add_flags(flags, printer.flags(by_id))
        _add_flags(flags, self.shared.check(self._active_where()))
        self._check_negative(spools)
        _add_flags(flags, self._runout_flags(spools))
        await self.flush()
        for printer in self.printers:
            if printer.name in plans:
                plans[printer.name] = await printer.adopt_uuids(plans[printer.name])
        # Before the evictions, which would see a tagged spool leave another tool's
        # location and stop moving it out.
        await self.move_tagged(spools)
        await self.evict(spools)
        if self.config.claim_field:
            await self.sync_claims()
        for printer in self.printers:
            idle = printer.name in plans and reads[printer.name][0].state in IDLE_STATES
            if idle and await printer.sync_printer(spools, plans[printer.name]):
                self._save()
        if self.config.flag_field:
            await self.sync_flags(
                spools, {spool_id: " | ".join(texts) for spool_id, texts in flags.items()}
            )

    def _hold_deleted(self, printer: PrinterBridge, tool: int, spool_id: int, mm: int = 0) -> bool:
        """Hold a deleted spool's usage for the tool's next spool. Returns whether it did."""
        queued = self.state.outbox.queued_mm(printer.name, tool, spool_id)
        return printer.hold_deleted(tool, spool_id, mm, queued)

    def _keep(self, plan: Plan) -> None:
        """Queue a printer's charges and keep its runout flags and handled claims, then
        save them in one transaction with its state and events."""
        for rec in plan.charges:
            self.state.outbox.push(rec)
        for spool_id, runout in plan.runouts.items():
            if runout is None:
                self.state.runouts.pop(spool_id, None)
            else:
                self.state.runouts[spool_id] = runout
        self.state.claimed += plan.claimed
        self._save(plan.events)

    def _check_negative(self, spools: list[Spool]) -> None:
        """Log a loaded spool whose remaining weight in Spoolman goes below 0, and its recovery.

        A spool that leaves the set because it's unloaded isn't logged: the unload is.
        """
        loaded = {st.active for p in self.printers for st in p.tools.values()}
        negative = {
            s.id: s.remaining_weight
            for s in spools
            if s.id in loaded and s.remaining_weight is not None and s.remaining_weight < 0
        }
        for spool_id in sorted(negative.keys() - self._negative):
            log.info(
                "spool %d shows %.0f g remaining in Spoolman but is still "
                "loaded; its weight is probably off",
                spool_id,
                negative[spool_id],
            )
        listed = {s.id for s in spools}
        for spool_id in sorted(self._negative - negative.keys()):
            if spool_id in loaded and spool_id in listed:
                log.info(
                    "spool %d no longer shows a negative weight remaining in Spoolman", spool_id
                )
        # A loaded spool the list misses (archived, say) stays, so it logs no second start.
        kept = {i for i in self._negative if i in loaded and i not in listed}
        self._negative = set(negative) | kept

    def _busy(self, printer: PrinterBridge) -> dict[int, str]:
        """Return the spools that the other printers' running prints charge, by the
        location of the tool each is active in, as the bridge's own state has them."""
        return {
            st.active: other.config.tools.get(tool, str(tool))
            for other in self.printers
            if other is not printer and other.printing
            for tool, st in other.tools.items()
            if st.active is not None
        }

    def _active_where(self) -> dict[int, list[str]]:
        """Return the locations of the tools each spool is active in."""
        where: dict[int, list[str]] = {}
        for printer in self.printers:
            for tool, st in printer.tools.items():
                if st.active is not None:
                    where.setdefault(st.active, []).append(
                        printer.config.tools.get(tool, str(tool))
                    )
        return where

    def _claims(
        self, spools: list[Spool]
    ) -> tuple[dict[str, dict[int, tuple[int, list[int]]]], Flags]:
        """Return each tool's claim to handle this poll, and the other claims for it.

        Keyed by printer name, then tool index. Also returns the flags for claims that
        can't be handled.

        A claim is handled once: the bridge then clears the box, and until Spoolman
        shows it clear, the spool stays in `State.claimed`. A claimed spool must be in a
        tool's location, which says which tool it's in. Spoolman doesn't record when a
        box was ticked, so of several claims for one tool the most recently used spool
        wins, with never-used spools oldest and ties going to the highest ID.
        """
        flags: Flags = {}
        if not self.config.claim_field:
            return {}, flags
        ticked = {s.id: s for s in spools if s.claim}
        handled = [i for i in self.state.claimed if i in ticked]
        if handled != self.state.claimed:
            for spool_id in set(self.state.claimed) - set(handled):
                if self._unclaim_failing.pop(spool_id, None) is not None:
                    log.info("spool %d no longer needs its claim cleared", spool_id)
            self.state.claimed = handled  # Boxes now clear in Spoolman.
            self._save()
        tools = {
            location: (printer.name, tool)
            for printer in self.printers
            for tool, location in printer.config.tools.items()
        }
        per_tool: dict[tuple[str, int], list[Spool]] = {}
        unplaced: dict[int, str | None] = {}
        for spool in ticked.values():
            if spool.id in handled:
                continue
            tool = tools.get(spool.location or "")
            if tool is None:
                unplaced[spool.id] = spool.location
                flags.setdefault(spool.id, []).append(
                    f"'{CLAIM_FIELD_NAME}' is ticked, but this spool isn't in a printer "
                    "tool's location. Move it into the location of the tool it's loaded in."
                )
                if spool.id not in self._unplaced or self._unplaced[spool.id] != spool.location:
                    log.warning(
                        "spool %d is claimed but isn't in a tool's location (it's in %s); "
                        "waiting until it is",
                        spool.id,
                        repr(spool.location or "no location"),
                    )
                continue
            per_tool.setdefault(tool, []).append(spool)
        for spool_id in sorted(self._unplaced.keys() - unplaced.keys()):
            log.warning("claimed spool %d is no longer waiting on a location", spool_id)
        self._unplaced = unplaced
        chosen: dict[str, dict[int, tuple[int, list[int]]]] = {}
        for (name, tool), candidates in per_tool.items():
            candidates.sort(key=lambda s: (s.last_used or _NEVER, s.id), reverse=True)
            winner, *others = candidates
            chosen.setdefault(name, {})[tool] = (winner.id, [s.id for s in others])
        return chosen, flags

    def _runout_flags(self, spools: list[Spool]) -> Flags:
        """Return the runout flags that stand, dropping the ones a weight edit answers."""
        if self._check_runout_edits({s.id: s for s in spools}):
            self._save()
        return {spool_id: [runout.flag] for spool_id, runout in self.state.runouts.items()}

    def _follow_runout_charge(self, rec: ChargeRecord, used: float | None) -> None:
        """Move a runout flag's used weight on by a charge Spoolman accepted.

        Only when the response is the stored weight plus this charge: anything else
        includes a change made in Spoolman since the last read, and leaving the stored
        weight alone lets the next read see it as an edit. When the charge's weight
        isn't known, the response is taken as the bridge's own charge.
        """
        runout = self.state.runouts.get(rec.spool_id)
        if runout is None or used is None:
            return
        grams = rec.grams
        if grams is None:
            runout.used = used
            return
        # Spoolman clamps a refund at 0.
        if abs(used - max(runout.used + grams, 0.0)) <= WEIGHT_EPSILON:
            runout.used = used

    def _check_runout_edits(self, by_id: dict[int, Spool]) -> bool:
        """Clear runout flags on spools whose weight the user edited in Spoolman.

        A corrected weight answers the flag. A charge whose response was lost also looks
        like an edit, which clears the flag early; that's rare and costs only the flag.
        Returns whether any flag was cleared.
        """
        cleared = False
        for spool_id, runout in list(self.state.runouts.items()):
            spool = by_id.get(spool_id)
            if spool is None:
                continue
            if (
                spool.net_weight is not None
                and spool.used_weight is not None
                and (
                    abs(spool.net_weight - runout.net) > WEIGHT_EPSILON
                    or abs(spool.used_weight - runout.used) > WEIGHT_EPSILON
                )
            ):
                log.info(
                    "spool %d's weight was edited in Spoolman; clearing its runout flag", spool_id
                )
                del self.state.runouts[spool_id]
                cleared = True
        return cleared

    async def sync_claims(self) -> None:
        """Clear the claim box on spools whose claim has been handled.

        Every spool in `State.claimed` is ticked in this poll's list: `_claims()` drops
        the rest, and claims handled since were ticked.
        """
        key = self.config.claim_field
        assert key
        if not await self.fields.ensure(key, CLAIM_FIELD_NAME, "boolean"):
            return
        changed = False
        for spool_id in list(self.state.claimed):
            try:
                await self.spoolman.set_extra(spool_id, key, False)
            except ServiceError as e:
                if record_failure(self._unclaim_failing, spool_id, e):
                    log.warning("can't clear the claim on spool %d: %s", spool_id, e)
                else:
                    log.debug("still can't clear the claim on spool %d: %s", spool_id, e)
                continue
            self._unclaim_failing.pop(spool_id, None)
            log.info("cleared the claim on spool %d", spool_id)
            self.state.claimed.remove(spool_id)
            changed = True
        if changed:
            self._save()

    async def flush(self) -> bool:
        """Send queued charges in order. Returns False if any are still queued.

        A charge leaves the outbox only once Spoolman accepts it, so a crash or an
        outage delays charges instead of dropping them. A 404 for the tool's active (or
        already deleted) spool means it was deleted: the charge is held for the tool's
        next spool. Any other 4xx except a timeout (408) or a rate limit (429) drops the
        charge with an error so it can't block the rest.
        """
        outbox = self.state.outbox
        sent = held = dropped = 0
        while outbox:
            rec = outbox.front()
            try:
                used = await self.spoolman.use_length(rec.spool_id, rec.use_length)
                answered = replace(rec, applied=_now())
                self._follow_runout_charge(answered, used)
                sent += 1
            except Rejected as e:
                printer = self._printer(rec.printer)
                if (
                    isinstance(e, NotFound)
                    and rec.extruded_mm > 0
                    and printer is not None
                    and self._hold_deleted(printer, rec.tool, rec.spool_id, rec.extruded_mm)
                ):
                    answered = replace(rec, failed=f"{e.status}", held=True)
                    held += 1
                else:
                    log.error(
                        "Spoolman rejected a %+g mm charge to spool %d (%s); dropping it",
                        rec.use_length,
                        rec.spool_id,
                        e,
                    )
                    answered = replace(rec, failed=f"{e.status}")
                    dropped += 1
            except ServiceError as e:
                self._charge_stuck(rec.spool_id, e, len(outbox))
                return False
            outbox.pop()
            self._save([answered])  # One transaction, so the record can't be lost.
        if self._charge_failing is not None:
            self._charge_failing = None
            log.warning("%s", _outbox_outcome(sent, held, dropped))
        return True

    def _charge_stuck(self, spool_id: int, error: ServiceError, queued: int) -> None:
        """Log a charge that's stuck, once per distinct error."""
        detail = error.summary
        if self._charge_failing != detail:
            log.warning(
                "charge to spool %d failed (%s); %d queued, retrying", spool_id, error, queued
            )
        else:
            log.debug(
                "charge to spool %d still failing (%s); %d queued, retrying",
                spool_id,
                error,
                queued,
            )
        self._charge_failing = detail

    def _evict_gone(self, location: str | None, spool_id: int) -> None:
        """End a failing eviction of a spool that's left the location some other way."""
        if self._evict_failing.pop(spool_id, None) is not None:
            log.info("[%s] spool %d is out of the location now", location, spool_id)

    async def evict(self, spools: list[Spool]) -> None:
        """Move each tool's outgoing spools out of the tool's location."""
        # An eviction dropped elsewhere, such as when the spool was moved out by hand,
        # ends any problem moving it.
        pending = {i for p in self.printers for _, _, i in p.evictions()}
        for spool_id in list(self._evict_failing):
            if spool_id not in pending:
                del self._evict_failing[spool_id]
                log.info("spool %d no longer needs moving out", spool_id)
        where = {s.id: s.location for s in spools}
        target = self.config.eviction_location or None
        for printer in self.printers:
            for tool, location, spool_id in printer.evictions():
                if where.get(spool_id) != location:
                    self._evict_gone(location, spool_id)
                    continue
                try:
                    # Read it again first: the list is from the start of the poll, and
                    # the user may have moved the spool since, such as into another
                    # printer's location. Moving it then would undo that.
                    fresh = await self.spoolman.spool(spool_id)
                    if fresh is None or fresh.location != location:
                        self._evict_gone(location, spool_id)
                        continue
                    await self.spoolman.set_location(spool_id, target)
                except ServiceError as e:
                    if record_failure(self._evict_failing, spool_id, e):
                        log.warning("[%s] can't move spool %d out: %s", location, spool_id, e)
                    else:
                        log.debug("[%s] still can't move spool %d out: %s", location, spool_id, e)
                    continue
                self._evict_failing.pop(spool_id, None)
                log.info(
                    "[%s] moved spool %d to %s",
                    location,
                    spool_id,
                    repr(target) if target else "no location",
                )
                printer.evicted(tool, spool_id)
                self._save()

    async def move_tagged(self, spools: list[Spool]) -> None:
        """Move each spool a fresh tag load showed into its tool's location (D10).

        The next poll that finds it there takes it as the tool's spool. The spool is read
        again first, as for an eviction (X4a): one deleted, archived, or moved by the user
        since this poll's list isn't moved, and the tool goes on without it.
        """
        pending = {i for p in self.printers for _, _, i in p.tag_moves()}
        for spool_id in list(self._move_failing):
            if spool_id not in pending:
                del self._move_failing[spool_id]
                log.info("spool %d no longer needs moving in", spool_id)
        where = {s.id: s.location for s in spools}
        for printer in self.printers:
            for tool, location, spool_id in printer.tag_moves():
                if where.get(spool_id) == location:
                    continue  # There already: the next poll takes it.
                try:
                    fresh = await self.spoolman.spool(spool_id)
                    if fresh is not None and fresh.location == location:
                        continue  # Moved in since the list: the next poll takes it.
                    if fresh is None:
                        why = "was deleted"
                    elif fresh.archived:
                        why = "was archived"
                    elif fresh.location != where.get(spool_id):
                        why = f"was moved to {fresh.location or 'no location'}"
                    else:
                        await self.spoolman.set_location(spool_id, location)
                        why = None
                except ServiceError as e:
                    if record_failure(self._move_failing, spool_id, e):
                        log.warning("[%s] can't move spool %d in: %s", location, spool_id, e)
                    else:
                        log.debug("[%s] still can't move spool %d in: %s", location, spool_id, e)
                    continue
                self._move_failing.pop(spool_id, None)
                if why is not None:
                    log.warning(
                        "[%s] not moving spool %d in for its tag: it %s", location, spool_id, why
                    )
                    printer.untag(tool)
                    self._save()
                    continue
                assert fresh is not None
                log.info(
                    "[%s] moved spool %d here from %s: its tag was loaded",
                    location,
                    spool_id,
                    repr(fresh.location) if fresh.location else "no location",
                )

    async def sync_flags(self, spools: list[Spool], flags: Mapping[int, str]) -> None:
        """Make the flag field match `flags`, and save the spools the bridge now flags."""
        if await self.flag_sync.sync(spools, flags):
            self._save()

    def interval(self) -> float:
        """Poll at the printing rate while any reachable printer is busy or not yet read."""
        up = [p for p in self.printers if p.reachable]
        if any(p.busy for p in up):
            return self.config.poll_printing
        return self.config.poll_idle

    async def run(self, stop: asyncio.Event) -> None:
        log.info(
            "starting: %s spoolman=%s %s",
            " ".join(f"{p.label}={p.config.url}" for p in self.printers),
            self.config.spoolman_url,
            " ".join(
                f"tools={p.config.tools}"
                if len(self.printers) == 1
                else f"{p.label} tools={p.config.tools}"
                for p in self.printers
            ),
        )
        if self.state.outbox:
            log.info("%d charge(s) queued from before the restart", len(self.state.outbox))
        while not stop.is_set():
            await self.poll()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.interval())
