"""A tool and the filament in it: the material the firmware stores, its presets, and the
load and unload processes.

These sit below `model`, so a module that `model` imports can build them too.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any

Temperatures = tuple[int, int, int]  # nozzle, preheat and bed
EPSILON = 1e-9

# Nozzle, preheat and bed temperatures of the firmware's preset filaments, which
# `src/common/filament_presets.cpp` conditions on the build. This is the table of a build
# without a load cell, the MK3.5's; the overlays below change it for the other builds.
# `script/firmware-check` compares each model's table with its build's.
_BASE_PRESETS: dict[str, Temperatures] = {
    "PLA": (215, 170, 60),
    "PETG": (230, 170, 85),
    "ASA": (260, 170, 100),
    "PC": (275, 170, 100),
    "PVB": (215, 170, 75),
    "ABS": (255, 170, 100),
    "HIPS": (220, 170, 100),
    "PP": (240, 170, 100),
    "FLEX": (240, 170, 50),
    "PA": (285, 260, 100),
    "PVA": (210, 160, 60),
    "BVOH": (210, 160, 60),
}
# A load cell raises the PC and FLEX preheats, but INDX raises only PC's, and less.
_LOAD_CELL = {"PC": (275, 250, 100), "FLEX": (240, 210, 50)}
_INDX = {"PC": (275, 230, 100)}
# PPS and PPA exist only with the high-temperature hotend (`HAS_HT_HOTEND`).
_HT_HOTEND = {"PPS": (320, 170, 105), "PPA": (320, 170, 105)}
_MINI = {"PA": (280, 255, 100)}

# Each build's table, shared by the models that run the build.
MK3_5_PRESETS = _BASE_PRESETS
MINI_PRESETS = _BASE_PRESETS | _MINI
# The MK4, XL, XL dev kit and iX builds.
LOAD_CELL_PRESETS = _BASE_PRESETS | _LOAD_CELL
# The Core One and Core One L builds.
CORE_ONE_PRESETS = LOAD_CELL_PRESETS | _HT_HOTEND
# The two INDX builds.
INDX_PRESETS = _BASE_PRESETS | _INDX
# What `M865 R` resets them to (`FilamentTypeParameters` in `filament.hpp`).
DEFAULT_TEMPERATURES = (215, 170, 60)
# Tag names the firmware loads as another preset: the TPU workaround in
# the `FilamentParametersInfo` constructor in `src/feature/openprinttag/data_utils.cpp`.
# `script/firmware-check` compares them with the firmware source.
PRESET_ALIASES = {"TPU": "FLEX"}
# The presets with `is_flexible` set, which don't auto-retract and ram with a build's
# `*_flexible` sequence where it has one. `script/firmware-check` compares them with the
# firmware source.
FLEXIBLE_PRESETS = frozenset({"FLEX"})
# A print's filament opens the chamber vents when its chamber target temperature is at
# most this, and closes them above it (`temp_limit` in `Chamber::manage_ventilation_state`,
# `src/feature/chamber/chamber.cpp`, which the `WATCHED` row "the vent rule" guards).
VENT_LIMIT = 45
# The presets whose `chamber_target_temperature` is at most `VENT_LIMIT`, so a print with
# them opens the vents; every other preset closes them. One set for every build with
# chamber vents: `script/firmware-check` compares it with each one's targets.
OPEN_VENT_PRESETS = frozenset({"PLA", "PETG", "PVB", "FLEX", "PVA", "BVOH"})

Ramming = tuple[tuple[int, int], ...]  # steps of E in mm and feedrate in mm/min

# The standard ramming sequences each build compiles, by `StandardRammingSequence` case,
# with `<case>_flexible` where flexible filament gets another sequence
# (`src/feature/ramming/standard_ramming_sequence_<variant>.cpp`). A build without an
# `auto_retract` case doesn't auto-retract. `script/firmware-check` compares them with
# the firmware source.
_NEXTRUDER_AUTO_RETRACT: Ramming = (
    (8, 995),
    (-43, 6000),
    (-8, 3000),
    (-4, 1800),
    (20, 600),
    (-20, 470),
    (55, 1740),
    (-55, 6000),
    (20, 340),
    (-20, 210),
)
_NEXTRUDER_UNLOAD: Ramming = (*_NEXTRUDER_AUTO_RETRACT, (-50, 2000))
_NEXTRUDER_RUNOUT: Ramming = ((7, 1500), (-50, 2700), (-5, 50), (-50, 1500))
NEXTRUDER_RAMMING: dict[str, Ramming] = {
    "auto_retract": _NEXTRUDER_AUTO_RETRACT,
    "runout": _NEXTRUDER_RUNOUT,
    "unload": _NEXTRUDER_UNLOAD,
}
_INDX_UNLOAD: Ramming = (
    (8, 1500),
    (8, 1200),
    (-20, 2100),
    (-3, 60),
    (3, 120),
    (19, 1800),
    (2, 600),
    (-20, 2100),
    (-3, 120),
    (3, 120),
    (-6, 120),
    (-8, 360),
)
INDX_RAMMING: dict[str, Ramming] = {
    "auto_retract": ((8, 480), (-8, 4800), (1, 1440), (-1, 1440)),
    "runout": _INDX_UNLOAD,
    "runout_flexible": ((-50, 600),),
    "unload": _INDX_UNLOAD,
    "unload_flexible": ((-50, 600),),
}
_MINI_UNLOAD: Ramming = ((20, 1500), (-50, 2700), (-5, 50), (-50, 1500))
MK3_5_RAMMING: dict[str, Ramming] = {
    "runout": ((7, 1500), (-50, 2700), (-5, 50), (-50, 1500)),
    "unload": _MINI_UNLOAD,
}
MINI_RAMMING: dict[str, Ramming] = {"runout": _MINI_UNLOAD, "unload": _MINI_UNLOAD}


def retracted_distance(sequence: Ramming) -> int:
    """Return how far a ramming sequence leaves the filament retracted, in mm.

    As `RammingSequence::init` in `src/feature/ramming/ramming_sequence.hpp` works it out:
    a negative E retracts, a positive one pushes back, and pushing past the nozzle resets
    it to 0.
    """
    distance = 0
    for e, _feedrate in sequence:
        distance = max(0, distance - e)
    return distance


@dataclass(frozen=True)
class Lengths:
    """A build's filament change lengths in mm (`include/marlin/Configuration_<X>_adv.h`).

    The fields follow the firmware's order: `PARK_PAUSE_PRIME_LENGTH`,
    `STANDARD_RETRACT_LENGTH`, then the `FILAMENT_CHANGE_` unload, slow load, fast load
    and purge lengths. `script/firmware-check` compares them with the firmware source.
    """

    prime_mm: int
    retract_mm: int
    unload_mm: int
    slow_load_mm: int
    fast_load_mm: int
    purge_mm: int


@dataclass(frozen=True)
class Extruder:
    """A build's extruder: how it feeds, changes filament, rams and cleans the nozzle.

    `script/firmware-check` compares each model's with the firmware source.
    """

    # Default and calibrated steps per mm (`include/marlin/Configuration_<X>.h`).
    e_steps: tuple[int, int]
    lengths: Lengths
    # Left out of the hash so a `ModelInfo` stays hashable.
    ramming: dict[str, Ramming] = field(hash=False)
    # Whether the user can turn auto-retract off: `HAS_SWITCHABLE_AUTO_RETRACT`.
    auto_retract_switchable: bool = False
    # What the nozzle cleaner's `purge_clean` G-code extrudes, and whether it then
    # auto-retracts (`src/feature/nozzle_cleaner/nozzle_cleaner.cpp`). None without a
    # nozzle cleaner.
    cleaner_purge_mm: float | None = None
    cleaner_auto_retract: bool = False
    # How far an auto-retract has to have retracted for the filament to count as fully
    # retracted, and whether that lets an unload skip the ramming: `full_retract_distance`
    # and `supports_cold_unload` in `src/feature/auto_retract/auto_retract.hpp`, 20 mm and
    # true on a Nextruder, 8 mm and false on INDX. Only a build that auto-retracts uses
    # them, so `script/firmware-check` compares them for those builds only.
    full_retract_mm: float = 20.0
    cold_unload: bool = True
    # What an unload purges before the ramming: 2 mm on INDX (`unload_purge_process` in
    # `src/marlin_stubs/pause/pause.cpp`).
    unload_purge_mm: float = 0.0
    # Whether a power cut during a print retracts `STANDARD_RETRACT_LENGTH`:
    # `power_panic_retracts` in `src/common/power_panic.cpp`, false where the build has a
    # Dwarf (`HAS_DWARF`, the XL builds).
    panic_retract: bool = True
    # What the nozzle cleaner's `power_panic_purge` G-code extrudes on a power-panic resume,
    # with no auto-retract after; None where the resume runs no purge. Where it purges, the
    # resume doesn't feed the cut's retract back: `power_panic_deretracts` and
    # `ResumeState::WaitForHeaters` in `src/common/power_panic.cpp`, and
    # `src/feature/nozzle_cleaner/nozzle_cleaner.cpp`.
    panic_purge_mm: float | None = None

    @property
    def feed_ratio(self) -> float:
        """How much filament an E move feeds per mm commanded (`planner.cpp`)."""
        default, calibrated = self.e_steps
        return default / calibrated

    @property
    def auto_retracts(self) -> bool:
        """Whether the build auto-retracts at all: it has the sequence for it."""
        return "auto_retract" in self.ramming


_NEXTRUDER_STEPS = (380, 400)
_NEXTRUDER_LENGTHS = Lengths(4, 8, 105, 30, 50, 27)
_CORE_ONE_LENGTHS = Lengths(4, 8, 105, 40, 20, 40)

# Each build's extruder, shared by the models that run the build. The Core One and Core
# One L have the same one, and so do the two INDX builds.
MK4_EXTRUDER = Extruder(
    _NEXTRUDER_STEPS, _NEXTRUDER_LENGTHS, NEXTRUDER_RAMMING, auto_retract_switchable=True
)
# The XL's is the MK4's, but its Dwarf doesn't retract at a power cut.
XL_EXTRUDER = replace(MK4_EXTRUDER, panic_retract=False)
# The dev kit build lacks HAS_AUTO_RETRACT, which compiles the auto_retract case out.
XL_DEV_KIT_EXTRUDER = Extruder(
    _NEXTRUDER_STEPS,
    _NEXTRUDER_LENGTHS,
    {k: v for k, v in NEXTRUDER_RAMMING.items() if k != "auto_retract"},
    panic_retract=False,
)
IX_EXTRUDER = Extruder(
    _NEXTRUDER_STEPS,
    Lengths(4, 8, 110, 40, 45, 40),
    NEXTRUDER_RAMMING,
    auto_retract_switchable=True,
    cleaner_purge_mm=0.0,
)
CORE_ONE_EXTRUDER = Extruder(
    _NEXTRUDER_STEPS, _CORE_ONE_LENGTHS, NEXTRUDER_RAMMING, auto_retract_switchable=True
)
INDX_EXTRUDER = Extruder(
    (550, 576),
    Lengths(4, 8, 55, 15, 25, 40),
    INDX_RAMMING,
    cleaner_purge_mm=25.0,
    cleaner_auto_retract=True,
    full_retract_mm=8.0,
    cold_unload=False,
    unload_purge_mm=2.0,
    panic_purge_mm=25.0,
)
MK3_5_EXTRUDER = Extruder((266, 280), Lengths(4, 8, 105, 30, 50, 21), MK3_5_RAMMING)
MINI_EXTRUDER = Extruder((325, 325), Lengths(4, 8, 400, 40, 320, 50), MINI_RAMMING)


# What the firmware takes for a tag with no density or diameter (`data_utils.cpp:55-56`).
DEFAULT_DENSITY = 1.24  # g/cm3
FILAMENT_DIAMETER = 1.75  # mm


@dataclass(frozen=True)
class TagAmounts:
    """The amounts a tag load's tag holds, which PrusaLink reports as the tool's `tag`.

    The type's write assigns the tag to the tool. The firmware's usage tracker notices on a
    later server cycle, reads the amounts, and reports the remaining weight less what the
    tool has counted since, at the tag's grams per millimeter (`FilamentUsageTracker::step`,
    `filament_report` and `tool_init_async`, `src/feature/openprinttag/
    filament_usage_tracker/filament_usage_tracker.cpp:53-68, 125-152, 237-264`). Without a
    full length on the tag, the grams per millimeter come from its density, 1.24 g/cm3 when
    it has none, and a 1.75 mm diameter (`AmountsInfo`, `data_utils.cpp:50-74`); a tag's
    full length isn't modeled. The tracker takes its base, the counter, when it notices the
    tool's tag (`filament_usage_tracker.cpp:127-135`), and reads the amounts after. The
    cycle it notices on is a matter of timing; the simulator takes it after the purge,
    which the printer's readings fit (F4). `since` is that counter, None until the
    tracker notices the tag, and nothing is reported until then. A counter below the base
    counts nothing (`uncommited_consumption_mm_nolock`, `:48-51`).

    The tracker's state is in RAM and its base goes with the tag's assignment, so a boot or
    an unload drops `since`, and the next notice takes it again. `remaining_weight` is the
    tag's: what the tracker read, less what it has written back since.
    """

    full_weight: float
    remaining_weight: float
    density: float = DEFAULT_DENSITY
    full_weight_is_nominal: bool = False
    since: float | None = None

    @property
    def grams_per_mm(self) -> float:
        return self.density * FILAMENT_DIAMETER**2 * math.pi / 4 / 1000

    def remaining(self, extruded: float) -> float:
        """The remaining weight the firmware reports once the tool has counted `extruded`."""
        assert self.since is not None, "only amounts the tracker has read count down"
        used = max(0, int(extruded) - int(self.since))
        return max(0.0, self.remaining_weight - used * self.grams_per_mm)

    def written(self, extruded: float) -> TagAmounts:
        """The tag once the tracker has written what it counted up to `extruded` and let it
        go: the tag's remaining weight is what the tracker reported, and nothing counts
        until the tracker notices the tag again."""
        return replace(self, remaining_weight=self.remaining(extruded), since=None)

    def forgotten(self) -> TagAmounts:
        """The tag once the tracker has lost its count unwritten, as at a boot."""
        return replace(self, since=None)


@dataclass
class Material:
    name: str
    color: str | None = None
    instance_uuid: str | None = None
    # A preset has no color or UUID and ignores edits; tag loads, loads with a picked color,
    # and M865 X writes are ad-hoc. The page shows the flag; PrusaLink doesn't.
    adhoc: bool = True
    # Set when the material is built, as the firmware does: from the preset, the tag or
    # M865. Without them, the firmware's defaults.
    nozzle: int = DEFAULT_TEMPERATURES[0]
    preheat: int = DEFAULT_TEMPERATURES[1]
    bed: int = DEFAULT_TEMPERATURES[2]
    # Set by a tag load only. M865 X R starts afresh without them; edits and runout
    # reloads keep them.
    material_uuid: str | None = None
    package_uuid: str | None = None
    # The tag's amounts, for a tag load whose tag holds all three; kept and dropped as the
    # UUIDs are, since the firmware keeps the tag's link in the type's parameters.
    tag: TagAmounts | None = None

    def temperatures(self) -> tuple[int, int, int]:
        """Return the nozzle, preheat and bed temperatures the printer reports."""
        return self.nozzle, self.preheat, self.bed


def color555(color: str | None) -> str | None:
    """Round `#rrggbb` to what the firmware stores: 5 bits a channel, widened back to 8.

    `Color555::from_rgb` keeps each channel's top 5 bits, and `to_color` widens them as
    `(v << 3) | (v >> 2)` (`src/common/utils/color555.hpp:23-54` at 2db93db5).
    """
    if color is None:
        return None
    channels = (int(color[i : i + 2], 16) >> 3 for i in (1, 3, 5))
    return "#" + "".join(f"{(v << 3) | (v >> 2):02x}" for v in channels)


def is_flexible(material: Material | None) -> bool:
    """Whether the firmware treats `material` as flexible: a flexible preset by name, or a
    name in `PRESET_ALIASES` for one. An `M865` flexible flag isn't modeled."""
    if material is None:
        return False
    return PRESET_ALIASES.get(material.name, material.name) in FLEXIBLE_PRESETS


# Steps that move nothing and take no time. Each acts when it comes up.
TYPE_STEP = "TYPE"  # writes the type
AUTO_RETRACT_STEP = "AUTO_RETRACT"  # auto-retracts unless the firmware would skip it
DERETRACT_STEP = "DERETRACT"  # what a ramming sequence starting with a feed does first
RETRACTED_STEP = "RETRACTED"  # stores `mm` as the auto-retracted distance
TAG_STEP = "TAG"  # the usage tracker reads the stored type's tag amounts, if it has any
# An MMU's slot switch: SELECT makes the process's tool the selected slot, with its filament
# in the extruder, as the end of a tool change does; DESELECT leaves no slot selected and
# the extruder empty, as the end of an MMU unload does (`mmu2_mk4.cpp:674, 869-871`).
SELECT_STEP = "SELECT"
DESELECT_STEP = "DESELECT"
# Steps that move no filament for `mm` seconds. INSERT waits for the filament to reach the
# sensor, which reads none until it ends; ASK waits at a question with the filament in; PARK
# moves the head to where the load purges; HEAT waits for the nozzle to reach the type's
# temperature, which a tag load reads only once the filament is in.
INSERT_STEP = "INSERT"
ASK_STEP = "ASK"
PARK_STEP = "PARK"
HEAT_STEP = "HEAT"
WAITS = frozenset({INSERT_STEP, ASK_STEP, PARK_STEP, HEAT_STEP})
# A tag load's assisted insertion: the gears turn while the user pushes the filament from
# the side sensor to the extruder's, which reads none until it's over.
ASSIST_STEP = "ASSIST"
# A planned feed's feed back of a stored auto-retracted distance, which runs before the
# feed is planned.
FEED_BACK_STEP = "FEED_BACK"
UNSENSED = frozenset({INSERT_STEP, ASSIST_STEP})
MARKERS = frozenset(
    {
        TYPE_STEP,
        AUTO_RETRACT_STEP,
        DERETRACT_STEP,
        RETRACTED_STEP,
        TAG_STEP,
        SELECT_STEP,
        DESELECT_STEP,
    }
)


@dataclass
class LoadStep:
    """One step of a load or unload: a signed E move in commanded mm, or a marker."""

    # A move's phase is ASSIST, SLOW, FAST, PURGE, PRIME, RETRACT, RAM, UNLOAD or FEED_BACK,
    # or on an MMU FEED, the firmware's tool-change feed, or LOAD, its load to the nozzle; a
    # marker's is one of MARKERS, and a wait's one of WAITS.
    phase: str
    # What's left of the move: positive feeds, negative retracts. For a wait, its seconds.
    mm: float = 0.0
    # Whether the move counts whole when it comes up, as the planner counts a move it plans
    # (`Planner::buffer_segment`, `planner.cpp:2206-2222`), and then only takes its time.
    # A move without it counts as it runs.
    planned: bool = False
    # Whether the firmware plans the next move together with this one, before this one
    # runs: a ramming sequence's moves, and a print's prime and its retract.
    with_next: bool = False
    # Whether a planned move has counted.
    counted: bool = False


@dataclass
class LoadProcess:
    """A load as the steps left to run, the current one first. It ends with its last step."""

    steps: list[LoadStep]
    material: Material | None  # written at the TYPE step; None restores the unload's type
    kind: str = "load"

    @property
    def phase(self) -> str:
        return self.steps[0].phase

    @property
    def remaining(self) -> float:
        """What's left of the current step: mm for a move, seconds for a wait."""
        return abs(self.steps[0].mm)

    @property
    def typed(self) -> bool:
        """Whether the type has been written."""
        return all(s.phase != TYPE_STEP for s in self.steps)


@dataclass
class UnloadProcess:
    """An unload: its steps, spread evenly over its duration, after `wait` seconds with
    nothing moving. A planned step counts whole when it comes up (`LoadStep.planned`). It
    ends when the time is up, with every step run. A menu unload has no wait; a filament
    change's a filament change's waits while the head finishes its moves and parks."""

    steps: list[LoadStep]
    remaining: float  # seconds
    wait: float = 0.0  # seconds before the moves begin
    kind: str = "unload"

    @property
    def phase(self) -> str:
        return self.steps[0].phase if self.steps else "UNLOAD"


@dataclass
class MmuProcess:
    """An MMU operation that moves no printer E: the unit's own pulley and selector moves of
    a preload, an eject or a cut (`mmu2_mk4.cpp:897-1019`). It ends when the time is up,
    writing `material` when one is set, to slot `writes`, or to its own slot when that's
    None."""

    op: str  # "preload", "eject" or "cut"
    remaining: float  # seconds
    material: Material | None = None
    writes: int | None = None
    kind: str = "mmu"

    @property
    def phase(self) -> str:
        return self.op.upper()


@dataclass
class FilamentPath:
    """The physical filament path to a nozzle: whether filament is in it, where it is, and
    its sensor.

    The firmware keeps the tracker's gap and the auto-retract's stored distance per hotend,
    and the extruded distance per tool (`filament_tracker.hpp`; `filament_retracted_distances`
    in `store_definition.hpp` is indexed by `PhysicalToolIndex`). So the path holds the
    first two, and the tool keeps its counters.
    """

    loaded: bool = False
    # The firmware's filament tracker: how far the filament is retracted from the nozzle,
    # and whether it trusts that distance (`filament_tracker.cpp`).
    gap: float = 0.0
    gap_valid: bool = True
    # The auto-retract's stored distance, which survives a boot: None when unknown, 0 when
    # known not to be retracted (`auto_retract.cpp`).
    auto_retracted: float | None = None
    sensor_fault: bool = False
    # Filament a menu unload left in the extruder's sensor, out of the gears, for the user
    # to pull out: the unload doesn't wait for the sensor to clear.
    at_sensor: bool = False

    def move(self, mm: float, limit: float) -> float:
        """Track a move as the firmware's filament tracker does, and return the commanded
        mm that went past the nozzle.

        A retract grows the gap up to `limit`, and a feed fills it first. The gap becomes
        valid when it reaches 0 and invalid when it reaches the limit (`track_extruder_move`
        in `src/feature/filament_tracker/filament_tracker.cpp`).
        """
        unclamped = self.gap - mm
        self.gap = min(max(unclamped, 0.0), limit)
        # A move split into ticks can stop a rounding error short of either end.
        if self.gap <= EPSILON:
            self.gap, self.gap_valid = 0.0, True
        elif self.gap >= limit - EPSILON:
            self.gap, self.gap_valid = limit, False
        return max(-unclamped, 0.0)

    @property
    def sensed(self) -> bool:
        """Whether the sensor sees filament: filament in the path, or left at the sensor."""
        return self.loaded or self.at_sensor

    def tracked(self) -> float:
        """The tracker's gap when it's valid, else 0 (`get_retracted_distance`)."""
        return self.gap if self.gap_valid else 0.0

    def fully_retracted(self, threshold: float) -> bool:
        """`AutoRetract::is_fully_retracted`: the stored distance reaches the threshold."""
        return self.auto_retracted is not None and self.auto_retracted >= threshold

    def boot(self, limit: float) -> None:
        """The tracker starts at gap 0 and invalid; a stored auto-retract distance then sets
        it, valid below `limit` (`marlin_server::init` and
        `FilamentTracker::assume_retracted_distance`). The stored distance survives."""
        stored = self.auto_retracted
        if stored is None:
            self.gap, self.gap_valid = 0.0, False
            return
        self.gap = min(max(stored, 0.0), limit)
        self.gap_valid = self.gap != limit

    def empty(self, limit: float, *, at_sensor: bool = False) -> None:
        """Leave the path as an unload leaves it: no filament, the gap at `limit` and not
        trusted, and no auto-retract stored. `at_sensor` leaves the filament in the sensor."""
        self.loaded, self.at_sensor = False, at_sensor
        self.gap, self.gap_valid, self.auto_retracted = limit, False, None

    def fill(self, loaded: bool) -> None:
        """Set whether filament is in the path, at gap 0 and valid, with no auto-retract
        stored."""
        self.loaded, self.at_sensor = loaded, False
        self.gap, self.gap_valid, self.auto_retracted = 0.0, True, None


@dataclass
class SimTool:
    """A tool as `/api/v1/filament` lists it: its stored type, its counters, and the process
    running on it. The filament itself is in its `path`."""

    index: int
    enabled: bool = True
    material: Material | None = None
    previous: Material | None = None  # the ad-hoc slot: the last ad-hoc material written
    kept_type: Material | None = None  # the type the last unload left, for a runout reload
    extruded: float = 0.0
    unload_count: int = 0
    extruded_at_unload: int = 0
    stuck_write: bool = False
    # One process per printer, and a load types one tool, so the process stays on the tool.
    process: LoadProcess | UnloadProcess | MmuProcess | None = None
    path: FilamentPath = field(default_factory=FilamentPath)

    # The stored type, the ad-hoc slot and the kept type change only through these methods.

    @classmethod
    def loaded_with(cls, index: int, material: Material | None, **kw: Any) -> SimTool:
        """A tool as a finished load of `material` leaves it, or empty for None."""
        tool = cls(index, **kw)
        tool.fill(material)
        return tool

    def fill(self, material: Material | None) -> None:
        """Leave the tool as a finished load of `material` leaves it, or a finished unload for
        None. Nothing is counted: this is setup, such as a config or a test's starting state.

        The tracker is left at gap 0 and valid, with no auto-retract stored, whatever the
        model: a tool that has fed since its last auto-retract. A real idle load would
        leave the model's auto-retract instead, but the tool doesn't know its model.
        """
        self.path.fill(material is not None)
        self.store(material)

    def store(self, material: Material | None) -> None:
        """Write the stored type. An ad-hoc type also fills the ad-hoc slot (`previous`).

        The slot keeps a color in 5 bits per channel, so the color reads back rounded (F25).
        """
        if material is not None:
            material = replace(material, color=color555(material.color))
        self.material = material
        if material is not None and material.adhoc:
            self.previous = replace(material)

    def clear_type(self) -> None:
        """The firmware writes "none": the type goes, and a runout reload can restore it.

        Writing "none" also forgets the auto-retracted distance (`set_filament_type` in
        `store_definition.cpp`). A tag's tracking ends: the tool has no tag assigned
        (`ToolTag::for_tool_assigned`, `tool_tag_buddy.cpp:34-57`), so the tracker drops its
        count (`filament_usage_tracker.cpp:127-139`). The unload flushed that count to the tag
        first and waited for it (`unload_start_process`, `pause.cpp:1157-1175`); the
        simulator writes all the tool counted up to the clear. That's more than the firmware
        writes: its flush comes before the ramming, and a clear with no unload, such as the
        idle sensor clear, flushes nothing (F4, "Not modeled").
        """
        m = self.material
        if m is not None and m.tag is not None and m.tag.since is not None:
            m.tag = m.tag.written(self.extruded)
        self.kept_type, self.material = self.material, None
        self.path.auto_retracted = None

    def kept(self) -> Material | None:
        """The type a load without a source restores: the one the unload left, else the slot."""
        kept = self.kept_type or self.previous
        return None if kept is None else replace(kept)


def describe(m: Material | None) -> str:
    if m is None:
        return "nothing"
    extra = "".join(f" {x}" for x in (m.color, m.instance_uuid) if x)
    return m.name + extra
