"""Rebuild the firmware's tables per printer model and compare them with the copies.

The bridge (`spoolman_prusalink.printer_sync`) and the simulator (`simulator.model`,
`simulator.tool`) each hold hand-copied tables from Prusa-Firmware-Buddy: the printer
models, the preset filaments, the reset defaults and the tag aliases. This module reads
the same tables from the firmware source for each firmware build and lists every place
a copy differs. A difference on `EXPECTED` is reported but doesn't fail the check.

Each build also carries its preset filaments, its extruder numbers (steps per mm,
filament change lengths, ramming sequences, the nozzle cleaner's purge, the auto-retract's
threshold and cold unload, the purge before an unload, the power-panic resume's purge,
and what its first run and its variants do to the high-flow nozzle) and what its G-code
checks know (the compatibility mode and the `M862.6` feature names), which the
simulator's models copy, the nozzle per model, as a factory-fresh printer has it.
The simulator's `GROUPS` copies every name a file's `M862.3` can carry, with its
compatibility group, and its `MINIMAL_PURGE_MM` copies the shortest purge a load runs. Its
`simulator.mmu` copies the MMU3's tool-change and load lengths and its ramming, which the
MK4, Core One and Core One L builds share.
This module's `MAIN_BOARDS`, which `BOARD_IS` follows, copies each build's main board.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from typing import Any

from firmware import read, watch
from firmware.source import Source, Unreadable

# Printer type code (`/api/version`'s `printer`) to the firmware build that runs it: the
# `PRINTER` value in `CMakeLists.txt` and `ProjectOptions.cmake`. No file maps one to the
# other directly: the MK4 and MK3.5 builds pick their model at runtime from
# `extended_printer_type.hpp`, as does the XL build for the XLP (`xls`), and the Core One
# Oak is the COREONE build with `SIGNATURE_OAK` (`printer_model.cpp`). The MK3 and MK3S
# (1.3.0, 1.3.1) are listed for G-code compatibility only; no build runs them. A code in
# `printer_model_data.hpp` that's missing here fails the read.
MODEL_BUILDS: dict[str, str | None] = {
    "1.3.0": None,
    "1.3.1": None,
    "1.3.5": "MK3.5",
    "1.3.6": "MK3.5",
    "1.3.9": "MK4",
    "1.3.10": "MK4",
    "1.4.0": "MK4",
    "1.4.1": "MK4",
    "2.1.0": "MINI",
    "3.1.0": "XL",
    "3.1.1": "XL",
    "5.1.0": "XL_DEV_KIT",
    "4.1.0": "iX",
    "7.1.0": "COREONE",
    "7.2.0": "COREONE",
    "8.1.0": "COREONEL",
    "7.10.0": "COREONE_INDX",
    "8.10.0": "COREONEL_INDX",
}

# The builds each `PRINTER_IS_PRUSA_<X>()` is true for, as `include/printers.h` defines
# them: COREONE and COREONEL also cover their INDX builds, and XL covers the dev kit.
PRINTER_IS = {
    "MK4": {"MK4"},
    "MK3_5": {"MK3.5"},
    "MINI": {"MINI"},
    "XL": {"XL", "XL_DEV_KIT"},
    "iX": {"iX"},
    "XL_DEV_KIT": {"XL_DEV_KIT"},
    "COREONE": {"COREONE", "COREONE_INDX"},
    "COREONEL": {"COREONEL", "COREONEL_INDX"},
}

# Each build's main board: the BOARD of the printer's board the bridge talks to. The check
# compares it with the main boards of the build's images in `utils/presets/presets.json`,
# where a main board is one of `BUDDY_BOARDS` in `ProjectOptions.cmake` or one of
# `OTHER_MAIN_BOARDS`.
MAIN_BOARDS = {
    "MK3.5": "XBUDDY",
    "MK4": "XBUDDY",
    "MINI": "BUDDY",
    "XL": "XLBUDDY",
    "XL_DEV_KIT": "XL_DEV_KIT_XLB",
    "iX": "XBUDDY",
    "COREONE": "XBUDDY",
    "COREONEL": "XBUDDY",
    "COREONE_INDX": "XBUDDY",
    "COREONEL_INDX": "XBUDDY",
}
# The main boards besides the buddy boards, as the `BOARD_IS_MASTER_BOARD` condition in
# `ProjectOptions.cmake` names them. The "main board condition" row of `WATCHED` in
# `firmware/watch.py` guards it.
OTHER_MAIN_BOARDS = frozenset({"XL_DEV_KIT_XLB"})

# The boards that define each `BOARD_IS_<X>()` used here, as `include/device/board.h`
# defines them: the dev kit's board defines `BOARD_IS_XLBUDDY()` too, and the DWARF is the
# XL tool head's own board. Every other main board leaves both at 0. The `WATCHED` rows in
# `firmware/watch.py` that name `BOARD_DEFINES` guard this.
BOARD_DEFINES = {
    "XLBUDDY": {"XLBUDDY", "XL_DEV_KIT_XLB"},
    "DWARF": {"DWARF"},
}
# The builds each `BOARD_IS_<X>()` is true for, on the main board. A macro missing here
# fails the read.
BOARD_IS: dict[str, set[str]] = {
    macro: {build for build, board in MAIN_BOARDS.items() if board in boards}
    for macro, boards in BOARD_DEFINES.items()
}

# The `ProjectOptions.cmake` features the comparison, the readers and the simulator's
# printer profiles use. A macro outside this list fails the read.
FEATURES = (
    "HAS_LOADCELL",
    "HAS_INDX",
    "HAS_INDX_HEAD",
    "HAS_TOOLCHANGER",
    "HAS_FILAMENT_TRACKER",
    "HAS_ANFC",
    "HAS_NEXTRUDER",
    "HAS_CHAMBER_API",
    "HAS_CHAMBER_FILTRATION_API",
    "HAS_HT_HOTEND",
    "HAS_FILAMENT_HEATBREAK_PARAM",
    "HAS_PAUSE",
    "HAS_AUTO_RETRACT",
    "HAS_SWITCHABLE_AUTO_RETRACT",
    "HAS_NOZZLE_CLEANER",
    "HAS_MMU2",
    "HAS_GCODE_COMPATIBILITY",
    "HAS_POWER_PANIC",
    "HAS_HUMAN_INTERACTIONS",
    "HAS_CHAMBER_VENTS",
)

Ramming = tuple[read.Step, ...]

# The MMU3 constants `simulator.mmu` copies, by file. A build feeding with E-stall
# detection, one with a load cell, declares each once; the try-load build has others.
MMU_CONSTANTS = {
    read.MMU_CONFIG_FILE: (
        "MMU2_TOOL_CHANGE_LOAD_LENGTH",
        "MMU2_RETRY_UNLOAD_FINISH_LENGTH",
        "MMU2_FEED_DISTANCE",
        "MMU2_EXTRUDER_HEATBREAK_LENGTH",
        "MMU2_EXTRUDER_NOZZLE_LENGTH",
    ),
    read.MMU_FILE: ("maximumAllowedExtruderMove",),
    read.MMU_HEADER_FILE: ("nominalEMotorFSOff",),
}


def retracted_distance(sequence: Iterable[read.Step]) -> int:
    """Return how far a ramming sequence leaves the filament retracted, in mm.

    As `RammingSequence::init` in `ramming_sequence.hpp` works it out: a negative E
    retracts, a positive one pushes back, and pushing past the nozzle resets it to 0.
    """
    distance = 0
    for e, _feedrate in sequence:
        distance = max(0, distance - e)
    return distance


@dataclass(frozen=True)
class Pause:
    """A build's filament change lengths in `Configuration_<X>_adv.h`, in mm.

    The fields follow `read.PAUSE_LENGTHS`.
    """

    prime_mm: int
    retract_mm: int
    unload_mm: int
    slow_load_mm: int
    fast_load_mm: int
    purge_mm: int


@dataclass(frozen=True)
class CleanerPurge:
    """What a nozzle cleaner purge sequence, `purge_clean` or `power_panic_purge`, does to
    the filament."""

    e_mm: float
    auto_retract: bool  # whether it runs M1705 after extruding


@dataclass(frozen=True)
class AutoRetract:
    """A build's `AutoRetract` constants in `auto_retract.hpp`."""

    full_retract_mm: float  # `full_retract_distance`
    cold_unload: bool  # `supports_cold_unload`


@dataclass(frozen=True)
class MmuBuild:
    """What an MMU3 build's firmware does with the MMU, as `simulator.mmu` copies it."""

    try_load: bool  # `USE_TRY_LOAD`: the feed without a load cell, the MK3.5's
    constants: Mapping[str, float]  # `MMU_CONSTANTS`; empty on a try-load build
    ramming: Ramming  # `FILAMENT_MMU2_RAMMING_SEQUENCE`

    @property
    def feed(self) -> str:
        return "try-load" if self.try_load else "E-stall"


@dataclass(frozen=True)
class Build:
    name: str
    features: frozenset[str]
    tools: int
    gap_mm: float | None  # None where the filament tracker can't build
    presets: Mapping[str, Mapping[str, read.Value]]
    e_steps: tuple[int, int]  # the extruder's default and calibrated steps per mm
    pause: Pause
    # By `StandardRammingSequence` case, with `<case>_flexible` where flexible filament
    # gets another sequence.
    ramming: Mapping[str, Ramming]
    cleaner_purge: CleanerPurge | None  # None without HAS_NOZZLE_CLEANER
    # The power-panic resume's `G12 S21`: None where `ResumeState::WaitForHeaters` doesn't
    # run it, every build but those with HAS_NOZZLE_CLEANER on a Core One or Core One L.
    panic_purge: CleanerPurge | None
    auto_retract: AutoRetract | None  # None without HAS_AUTO_RETRACT
    unload_purge_mm: float  # what an unload purges before the ramming
    # The default `nozzle_is_high_flow`: a bitset of the physical tools with a high-flow
    # nozzle, which doubles a load's purge.
    high_flow_nozzles: int
    feature_names: frozenset[str]  # the `M862.6` names it knows
    extruders: int | None  # `EXTRUDERS`, read on HAS_MMU2 builds only
    mmu: MmuBuild | None  # read on HAS_MMU2 builds only
    # What the first run does to `nozzle_is_high_flow`, in order (`read.first_run_high_flow`).
    first_run_high_flow: tuple[tuple[str, str | int], ...] = ()
    # The variants `change_extended_printer_type` picks from, and what it does to the
    # setting, None where it leaves it alone.
    extended_types: tuple[str, ...] = ()
    variant_high_flow: read.VariantHighFlow | None = None

    @property
    def counters(self) -> bool:
        return "HAS_FILAMENT_TRACKER" in self.features

    @property
    def uuids(self) -> bool:
        return "HAS_ANFC" in self.features

    def factory_high_flow(self, member: str | None) -> int:
        """Return the `nozzle_is_high_flow` bitset of a factory-fresh printer of the model
        `member` (its `PrinterModel` member) on this build: the default, then the first
        run's steps, then `change_extended_printer_type` to the model where the build has
        it as a variant, as the build's type detection or the user's pick does."""
        bits = self.high_flow_nozzles
        every = (1 << self.tools) - 1

        def pick(variant: str) -> int:
            rule = self.variant_high_flow
            if rule is None:
                return bits
            value = rule.when if variant == rule.member else rule.otherwise
            return every if value == read.ALL_TOOLS else int(value)

        for step, value in self.first_run_high_flow:
            bits = pick(str(value)) if step == "variant" else int(value)
        if member in self.extended_types:
            bits = pick(member)
        return bits

    @property
    def feed_ratio(self) -> float:
        """How much filament an E move feeds per mm commanded (`planner.cpp`)."""
        default, calibrated = self.e_steps
        return default / calibrated


@dataclass(frozen=True)
class Firmware:
    commit: str
    models: Mapping[str, read.PrinterModel]  # by type code, built or not
    mmu_variants: Mapping[str, str]  # name to the base model's type code
    builds: Mapping[str, Build]
    defaults: tuple[int, int, int]  # what `M865 R` resets nozzle, preheat and bed to
    aliases: Mapping[str, str]
    minimal_purge_mm: float  # the shortest purge a load runs, on every build
    main_boards: Mapping[str, frozenset[str]]  # by build, the main boards of its images
    # By type code, its `PrinterModel` member, such as mk4s.
    members: Mapping[str, str] = field(default_factory=dict)

    def groups(self) -> dict[str, str]:
        """Return every name a file's `M862.3` can carry, with its compatibility group.

        Where two entries share a name, the first that `PrinterModelInfo::from_id_str`
        tries wins: the MMU variants, then the models in order.
        """
        groups: dict[str, str] = {}
        for name, code in self.mmu_variants.items():
            groups.setdefault(name, self.models[code].group)
        for model in self.models.values():
            groups.setdefault(model.name, model.group)
        return groups

    def built(self) -> dict[str, Build]:
        """Return each type code some build runs, with that build."""
        return {
            code: self.builds[build]
            for code in self.models
            if (build := MODEL_BUILDS[code]) is not None
        }


def tools(features: frozenset[str]) -> int:
    """Return how many tools a build drives.

    Mirrors `EXTRUDERS` in `include/marlin/Configuration_*.h`, less the "no tool" entry.
    The MMU3 is ignored on purpose: it's a runtime add-on to a single-tool build, and the
    copies treat those builds as single-tool.
    """
    if "HAS_INDX" in features:
        return 8
    if "HAS_TOOLCHANGER" in features:
        return 5
    return 1


def feed_of(features: frozenset[str]) -> str:
    """Return a build's feed system, as `simulator.feed.Feed` names it.

    `HAS_INDX` builds pick tools from docks onto one head, and the other `HAS_TOOLCHANGER`
    builds are the XL's (`ProjectOptions.cmake`). Every other build feeds one tool directly.
    """
    if "HAS_INDX" in features:
        return "indx"
    if "HAS_TOOLCHANGER" in features:
        return "xl"
    return "direct"


def high_flow_of(bits: int, tools: int) -> bool | str:
    """Return what a build's default `nozzle_is_high_flow` bitset gives its tools, as the
    simulator's one flag for every tool: True when every tool's bit is set, False when none
    is, and the high-flow tools' numbers, which the flag can't hold, when only some are."""
    every = (1 << tools) - 1
    set_ = bits & every
    if set_ in (0, every):
        return set_ == every
    return "tools " + ", ".join(str(i) for i in range(tools) if set_ >> i & 1)


def macros(build: str, features: Mapping[str, frozenset[str]]) -> read.Macros:
    """Return the macro values for `build`; an unknown macro raises KeyError."""

    def value(name: str) -> bool:
        if name.startswith("PRINTER_IS_PRUSA_"):
            return build in PRINTER_IS[name.removeprefix("PRINTER_IS_PRUSA_")]
        if name.startswith("BOARD_IS_"):
            return build in BOARD_IS[name.removeprefix("BOARD_IS_")]
        return build in features[name]

    return value


def load(source: Source) -> Firmware:
    """Read the firmware's tables from `source` and evaluate them for every build."""
    models_text = source.read(read.MODELS_FILE)
    models = read.printer_models(models_text)
    unknown = sorted(models.keys() - MODEL_BUILDS.keys(), key=_version)
    if unknown:
        listed = ", ".join(f"{code} ({models[code].name})" for code in unknown)
        raise Unreadable(read.MODELS_FILE, f"no build for {listed}; add it to MODEL_BUILDS")
    options = source.read(read.OPTIONS_FILE)
    features = read.features(options, FEATURES)
    # A build `PRINTER` can't name would read as a build with no features.
    unknown = sorted({b for b in MODEL_BUILDS.values() if b} - read.printers(options))
    if unknown:
        raise Unreadable(read.OPTIONS_FILE, f"PRINTER_VALID_OPTS doesn't list {', '.join(unknown)}")
    # `tools` and `feed_of` take an INDX build for a toolchanger.
    unknown = sorted(features["HAS_INDX"] - features["HAS_TOOLCHANGER"])
    if unknown:
        listed = ", ".join(unknown)
        raise Unreadable(read.OPTIONS_FILE, f"HAS_INDX without HAS_TOOLCHANGER on {listed}")
    presets_text = source.read(read.PRESETS_FILE)
    tracker_text = source.read(read.TRACKER_FILE)
    configurations = source.read(read.CONFIGURATION_FILE)
    advanced_configurations = source.read(read.ADVANCED_FILE)
    ramming_cmake = source.read(read.RAMMING_CMAKE_FILE)
    gcode_info = source.read(read.GCODE_INFO_FILE)
    store_definition = source.read(read.STORE_DEFINITION_FILE)
    extended_type = source.read(read.EXTENDED_TYPE_FILE)
    extended_header = source.read(read.EXTENDED_TYPE_HEADER)
    # Several builds share each of the files below.
    text = functools.cache(source.read)
    builds = {}
    for name in sorted({b for b in MODEL_BUILDS.values() if b is not None}):
        has = frozenset(f for f, printers in features.items() if name in printers)
        values = macros(name, features)
        configuration = read.configuration_file(read.configuration(configurations, values))
        advanced = read.advanced_file(read.configuration(advanced_configurations, values, True))
        ramming = read.ramming_file(read.ramming_variant(ramming_cmake, name, features))
        cleaner = None
        if "HAS_NOZZLE_CLEANER" in has:
            cleaner = CleanerPurge(*read.cleaner_purge(text(read.CLEANER_FILE), values))
        # `src/common/power_panic.cpp` purges only on these builds; the watched resume says so.
        panic = None
        if "HAS_NOZZLE_CLEANER" in has and (
            values("PRINTER_IS_PRUSA_COREONE") or values("PRINTER_IS_PRUSA_COREONEL")
        ):
            sequence = "power_panic_purge"
            panic = CleanerPurge(*read.cleaner_purge(text(read.CLEANER_FILE), values, sequence))
        # `src/feature/CMakeLists.txt` compiles the auto-retract only with HAS_AUTO_RETRACT,
        # and the header stops the other builds without a Nextruder or INDX with `#error`.
        retract = None
        if "HAS_AUTO_RETRACT" in has:
            retract = AutoRetract(*read.auto_retract(text(read.AUTO_RETRACT_FILE), values))
        variants = read.extended_types(extended_header, values)
        extruders = mmu = None
        if "HAS_MMU2" in has:
            extruders = read.extruders(text(configuration), values, configuration)
            mmu = _mmu(text, values, advanced)
        builds[name] = Build(
            name=name,
            features=has,
            tools=tools(has),
            gap_mm=read.tracker_gap(tracker_text, values),
            presets=read.presets(presets_text, values),
            e_steps=read.e_steps(text(configuration), values, configuration),
            pause=Pause(*read.pause_lengths(text(advanced), values, advanced)),
            ramming=read.ramming(text(ramming), values, ramming),
            cleaner_purge=cleaner,
            panic_purge=panic,
            auto_retract=retract,
            unload_purge_mm=read.unload_purge(text(read.PAUSE_FILE), values),
            high_flow_nozzles=read.high_flow_nozzles(text(read.DEFAULTS_FILE), values),
            feature_names=read.feature_names(gcode_info, values),
            extruders=extruders,
            mmu=mmu,
            first_run_high_flow=read.first_run_high_flow(store_definition, values),
            extended_types=variants,
            variant_high_flow=read.variant_high_flow(extended_type, values) if variants else None,
        )
    return Firmware(
        commit=source.commit,
        models=models,
        mmu_variants=read.mmu_variants(models_text),
        builds=builds,
        defaults=read.reset_defaults(source.read(read.FILAMENT_FILE)),
        aliases=read.aliases(source.read(read.ALIASES_FILE)),
        minimal_purge_mm=read.minimal_purge(source.read(read.PAUSE_SETTINGS_FILE)),
        main_boards=main_boards(source.read(read.IMAGES_FILE), read.buddy_boards(options)),
        members=read.model_members(models_text),
    )


def _mmu(text: Callable[[str], str], values: read.Macros, advanced: str) -> MmuBuild:
    """Read one MMU3 build's `MmuBuild`; `advanced` is its `_adv.h` file."""

    def plain(name: str) -> bool:
        # `UNITTEST` is defined only in the MMU code's own unit tests.
        return False if name == "UNITTEST" else values(name)

    config = read.MMU_CONFIG_FILE
    try_load = read.is_defined(text(config), "USE_TRY_LOAD", plain, config)

    def mmu_values(name: str) -> bool:
        return try_load if name == "USE_TRY_LOAD" else plain(name)

    constants: dict[str, float] = {}
    if not try_load:
        for path, names in MMU_CONSTANTS.items():
            found = read.cpp_constants(text(path), names, mmu_values, path)
            constants.update(zip(names, found, strict=True))
    return MmuBuild(try_load, constants, read.mmu_ramming(text(advanced), values, advanced))


def main_boards(images: str, buddy_boards: frozenset[str]) -> dict[str, frozenset[str]]:
    """Return each build's main boards: the boards of its images in `presets.json` that are
    buddy boards or in `OTHER_MAIN_BOARDS`."""
    found: dict[str, set[str]] = {b: set() for b in MODEL_BUILDS.values() if b is not None}
    for printer, board in read.images(images):
        if printer in found and (board in buddy_boards or board in OTHER_MAIN_BOARDS):
            found[printer].add(board)
    return {build: frozenset(boards) for build, boards in found.items()}


@dataclass(frozen=True)
class Copies:
    """The bridge's and the simulator's copies of the tables."""

    bridge_models: Mapping[str, Any]  # printer_sync.PrinterModel
    no_counters: str
    multi_tool: str
    bridge_presets: Mapping[str, Any]  # printer_sync.Preset
    ht_idler_door: frozenset[str]
    bridge_aliases: Mapping[str, str]
    default_preheat: int
    preset_preheat: int  # the `Preset` dataclass's preheat default
    sim_models: Mapping[str, Any]  # simulator.model.ModelInfo
    sim_groups: Mapping[str, str]
    sim_flexible: frozenset[str]
    sim_open_vents: frozenset[str]
    vent_limit: int
    sim_defaults: tuple[int, int, int]
    sim_aliases: Mapping[str, str]
    sim_minimal_purge: float
    main_boards: Mapping[str, str]
    sim_mmu: Mapping[str, float]  # `simulator.mmu`'s lengths, by firmware name
    sim_mmu_ramming: Ramming

    @classmethod
    def current(cls) -> Copies:
        from simulator import compatibility, mmu, model, tool
        from spoolman_prusalink import printer_sync as bridge

        preheat = next(f.default for f in fields(bridge.Preset) if f.name == "preheat")
        return cls(
            bridge_models=bridge.PRINTER_MODELS,
            no_counters=bridge._NO_COUNTERS,
            multi_tool=bridge._MULTI_TOOL,
            bridge_presets=bridge.PRESETS,
            ht_idler_door=bridge.HT_IDLER_DOOR,
            bridge_aliases=bridge.PRESET_ALIASES,
            default_preheat=bridge.DEFAULT_PREHEAT,
            preset_preheat=preheat,  # type: ignore[arg-type]
            sim_models=model.MODELS,
            sim_groups=compatibility.GROUPS,
            sim_flexible=tool.FLEXIBLE_PRESETS,
            sim_open_vents=tool.OPEN_VENT_PRESETS,
            vent_limit=tool.VENT_LIMIT,
            sim_defaults=tool.DEFAULT_TEMPERATURES,
            sim_aliases=tool.PRESET_ALIASES,
            sim_minimal_purge=model.MINIMAL_PURGE_MM,
            main_boards=MAIN_BOARDS,
            sim_mmu={
                "MMU2_TOOL_CHANGE_LOAD_LENGTH": mmu.EXTRA_LOAD_MM,
                "MMU2_RETRY_UNLOAD_FINISH_LENGTH": mmu.UNLOAD_FINISH_MM,
                "MMU2_FEED_DISTANCE": mmu.FEED_MM,
                "MMU2_EXTRUDER_HEATBREAK_LENGTH": mmu.HEATBREAK_MM,
                "MMU2_EXTRUDER_NOZZLE_LENGTH": mmu.NOZZLE_MM,
                "maximumAllowedExtruderMove": mmu.MAX_MOVE_MM,
                "nominalEMotorFSOff": mmu.FS_OFF_MM,
            },
            sim_mmu_ramming=mmu.MMU_RAMMING,
        )


class _Marker:
    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return self.name


# Whether a table has an entry, where the other side has or lacks it.
MISSING: Any = _Marker("missing")
PRESENT: Any = _Marker("present")
ANY: Any = _Marker("any")  # an `Expected` value that matches whatever a difference has


@dataclass(frozen=True)
class Difference:
    table: str
    model: str | None  # a type code, or None for a table not kept per model
    material: str | None
    field: str
    firmware: Any
    copy: Any

    def __str__(self) -> str:
        where = " ".join(p for p in (self.model, self.material, self.field) if p)
        return f"{where}: firmware {self.firmware!r}, copy {self.copy!r}"


# The tables compared, in report order.
TABLES = (
    "bridge PRINTER_MODELS",
    "bridge PRESETS",
    "bridge HT_IDLER_DOOR",
    "bridge DEFAULT_PREHEAT",
    "bridge PRESET_ALIASES",
    "simulator MODELS",
    "simulator GROUPS",
    "simulator presets",
    "simulator DEFAULT_TEMPERATURES",
    "simulator PRESET_ALIASES",
    "simulator MINIMAL_PURGE_MM",
    "simulator MMU",
    "firmware-check MAIN_BOARDS",
)


def compare(firmware: Firmware, copies: Copies) -> list[Difference]:
    """Return every difference between the firmware's tables and the copies."""
    found: list[Difference] = []

    def differ(table: str, model: str | None, material: str | None, field: str, fw, copy):
        if fw != copy:
            found.append(Difference(table, model, material, field, fw, copy))

    built = firmware.built()
    _compare_bridge_models(built, firmware.models, copies, differ)
    _compare_sim_models(built, firmware.models, firmware.members, copies, differ)
    groups = firmware.groups()
    for name in sorted(groups.keys() | copies.sim_groups.keys()):
        fw, copy = groups.get(name, MISSING), copies.sim_groups.get(name, MISSING)
        differ("simulator GROUPS", None, name, "group", fw, copy)

    # The presets of each model the bridge writes to. The bridge holds one table for
    # every model; a material only some builds have (PPS and PPA) may be in it.
    supported = sorted(
        (c for c, m in copies.bridge_models.items() if m.unsupported is None and c in built),
        key=_version,
    )
    anywhere = {m for b in firmware.builds.values() for m in b.presets}
    for code in supported:
        for material, fw in built[code].presets.items():
            _compare_bridge_preset(code, material, fw, copies.bridge_presets, differ)
    for material in sorted(copies.bridge_presets.keys() - anywhere):
        differ("bridge PRESETS", None, material, "material", MISSING, PRESENT)
    # Each simulator model holds its own build's table.
    for code in sorted(built.keys() & copies.sim_models.keys(), key=_version):
        _compare_sim_presets(code, built[code], copies, differ)
    for material in sorted(copies.sim_flexible - anywhere):
        differ("simulator presets", None, material, "flexible", MISSING, PRESENT)
    door = {
        m
        for code in supported
        for m, fw in built[code].presets.items()
        if fw.get("requires_ht_idler_door")
    }
    differ(
        "bridge HT_IDLER_DOOR", None, None, "materials", sorted(door), sorted(copies.ht_idler_door)
    )

    preheat = firmware.defaults[1]
    differ("bridge DEFAULT_PREHEAT", None, None, "DEFAULT_PREHEAT", preheat, copies.default_preheat)
    differ("bridge DEFAULT_PREHEAT", None, None, "Preset.preheat", preheat, copies.preset_preheat)
    differ(
        "simulator DEFAULT_TEMPERATURES",
        None,
        None,
        "nozzle, preheat, bed",
        firmware.defaults,
        tuple(copies.sim_defaults),
    )
    for table, aliases in (
        ("bridge PRESET_ALIASES", copies.bridge_aliases),
        ("simulator PRESET_ALIASES", copies.sim_aliases),
    ):
        for name in sorted(firmware.aliases.keys() | aliases.keys()):
            differ(
                table,
                None,
                name,
                "alias",
                firmware.aliases.get(name, MISSING),
                aliases.get(name, MISSING),
            )
    fw, copy = firmware.minimal_purge_mm, copies.sim_minimal_purge
    differ("simulator MINIMAL_PURGE_MM", None, None, "minimal_purge", fw, copy)
    _compare_sim_mmu(built, copies, differ)
    # A build with no main board or several in its images can't match the one copied.
    for build in sorted(firmware.main_boards.keys() | copies.main_boards.keys()):
        fw = sorted(firmware.main_boards.get(build, ()))
        copy = [copies.main_boards[build]] if build in copies.main_boards else []
        differ("firmware-check MAIN_BOARDS", None, build, "main boards", fw, copy)
    return found


Differ = Callable[[str, str | None, str | None, str, Any, Any], None]


def _compare_bridge_models(
    built: Mapping[str, Build],
    models: Mapping[str, read.PrinterModel],
    copies: Copies,
    differ: Differ,
) -> None:
    table = "bridge PRINTER_MODELS"
    for code in sorted(built.keys() | copies.bridge_models.keys(), key=_version):
        build, model = built.get(code), copies.bridge_models.get(code)
        if build is None or model is None:
            differ(
                table,
                code,
                None,
                "model",
                models[code].name if build else MISSING,
                model.name if model else MISSING,
            )
            continue
        differ(table, code, None, "name", models[code].name, model.name)
        differ(table, code, None, "uuids", build.uuids, model.uuids)
        # The reason the bridge gives has to be true. A model the bridge can't serve has
        # to be refused, for that reason or another: it keeps one reason per model.
        reason = model.unsupported
        label = {
            copies.no_counters: "_NO_COUNTERS",
            copies.multi_tool: "_MULTI_TOOL",
            None: "supported",
        }
        shown = label.get(reason, reason)
        if reason == copies.no_counters and build.counters:
            differ(table, code, None, "unsupported", "has the filament tracker", shown)
        if reason == copies.multi_tool and build.tools == 1:
            differ(table, code, None, "unsupported", "1 tool", shown)
        if reason is None and not build.counters:
            differ(table, code, None, "unsupported", "no filament tracker", shown)
        if reason is None and build.tools > 1:
            differ(table, code, None, "unsupported", f"{build.tools} tools", shown)


def _compare_sim_models(
    built: Mapping[str, Build],
    models: Mapping[str, read.PrinterModel],
    members: Mapping[str, str],
    copies: Copies,
    differ: Differ,
) -> None:
    table = "simulator MODELS"
    for code in sorted(built.keys() | copies.sim_models.keys(), key=_version):
        build, model = built.get(code), copies.sim_models.get(code)
        if build is None or model is None:
            differ(
                table,
                code,
                None,
                "model",
                models[code].name if build else MISSING,
                model.name if model else MISSING,
            )
            continue
        differ(table, code, None, "name", models[code].name, model.name)
        differ(table, code, None, "uuids", build.uuids, model.uuids)
        differ(table, code, None, "counters", build.counters, model.counters)
        differ(table, code, None, "max_tools", build.tools, model.max_tools)
        differ(table, code, None, "feed", feed_of(build.features), str(model.feed))
        if build.gap_mm is not None:
            differ(table, code, None, "gap_mm", build.gap_mm, model.gap_mm)
        differ(table, code, None, "mmu", "HAS_MMU2" in build.features, model.mmu)
        if build.extruders is not None:
            # The MMU's slots and `NoTool`: the tools `M865` takes, plus one.
            differ(table, code, None, "EXTRUDERS", build.extruders, model.m865_tools + 1)
        panic = "HAS_POWER_PANIC" in build.features
        differ(table, code, None, "power_panic", panic, model.power_panic)
        humans = "HAS_HUMAN_INTERACTIONS" in build.features
        differ(table, code, None, "human_interactions", humans, model.human_interactions)
        # A factory-fresh printer's, the model's own variant picked (`Build.factory_high_flow`).
        high_flow = high_flow_of(build.factory_high_flow(members.get(code)), build.tools)
        differ(table, code, None, "high_flow", high_flow, model.high_flow)
        # Whether vent control is automatic or manual by default isn't a build flag: a
        # `WATCHED` row guards each build's variant table.
        vents = "HAS_CHAMBER_VENTS" in build.features
        differ(table, code, None, "vents", vents, model.vents is not None)
        # The model's own group, as `PrinterModelInfo::current` picks it on every build.
        differ(table, code, None, "group", models[code].group, model.group)
        mode = "HAS_GCODE_COMPATIBILITY" in build.features
        differ(table, code, None, "compatibility_mode", mode, model.checks.compatibility_mode)
        names = sorted(model.checks.features)
        differ(table, code, None, "feature_names", sorted(build.feature_names), names)
        _compare_extruder(table, code, build, model.extruder, differ)


def _compare_sim_mmu(built: Mapping[str, Build], copies: Copies, differ: Differ) -> None:
    """Compare `simulator.mmu` with each build that runs a simulator model taking an MMU
    (`ModelInfo.takes_mmu`), by build name: the MK4, Core One and Core One L. The MK3.5
    build is left out: it's the try-load build, and its models take no MMU in the
    simulator, so the lengths are never used for it. The simulator models the E-stall feed,
    so a try-load build here would differ in its feed and have no constants to compare."""
    table = "simulator MMU"
    builds = {
        build.name: build.mmu
        for code, build in built.items()
        if build.mmu is not None and code in copies.sim_models and copies.sim_models[code].takes_mmu
    }
    for name, mmu in sorted(builds.items()):
        differ(table, None, name, "feed", mmu.feed, "E-stall")
        if not mmu.try_load:
            for const in sorted(mmu.constants.keys() | copies.sim_mmu.keys()):
                fw, copy = mmu.constants.get(const, MISSING), copies.sim_mmu.get(const, MISSING)
                differ(table, None, name, const, fw, copy)
        differ(table, None, name, "ramming", mmu.ramming, tuple(copies.sim_mmu_ramming))


def _compare_extruder(table: str, code: str, build: Build, extruder: Any, differ: Differ) -> None:
    """Compare one model's `simulator.tool.Extruder` with its build."""
    for i, which in enumerate(("default", "calibrated")):
        differ(table, code, None, f"e_steps {which}", build.e_steps[i], extruder.e_steps[i])
    for f in fields(Pause):
        fw, copy = getattr(build.pause, f.name), getattr(extruder.lengths, f.name)
        differ(table, code, None, f"lengths.{f.name}", fw, copy)
    for case in sorted(build.ramming.keys() | extruder.ramming.keys()):
        fw, copy = build.ramming.get(case, MISSING), extruder.ramming.get(case, MISSING)
        differ(table, code, None, f"ramming.{case}", fw, copy)
    switchable = "HAS_SWITCHABLE_AUTO_RETRACT" in build.features
    copied = extruder.auto_retract_switchable
    differ(table, code, None, "auto_retract_switchable", switchable, copied)
    purge = build.cleaner_purge
    fw_mm, fw_retract = (None, False) if purge is None else (purge.e_mm, purge.auto_retract)
    differ(table, code, None, "cleaner_purge_mm", fw_mm, extruder.cleaner_purge_mm)
    differ(table, code, None, "cleaner_auto_retract", fw_retract, extruder.cleaner_auto_retract)
    # The simulator never auto-retracts after the power-panic resume's purge.
    panic = build.panic_purge
    fw_mm, fw_retract = (None, False) if panic is None else (panic.e_mm, panic.auto_retract)
    differ(table, code, None, "panic_purge_mm", fw_mm, extruder.panic_purge_mm)
    differ(table, code, None, "panic_purge_auto_retract", fw_retract, False)
    # A build without HAS_AUTO_RETRACT has no such constants. The simulator uses its model's
    # only when the model auto-retracts, and the ramming above already checks that it
    # doesn't: it has no `auto_retract` sequence.
    retract = build.auto_retract
    if retract is not None:
        threshold = retract.full_retract_mm
        differ(table, code, None, "full_retract_mm", threshold, extruder.full_retract_mm)
        differ(table, code, None, "cold_unload", retract.cold_unload, extruder.cold_unload)
    differ(table, code, None, "unload_purge_mm", build.unload_purge_mm, extruder.unload_purge_mm)


def _compare_bridge_preset(
    code: str,
    material: str,
    fw: Mapping[str, read.Value],
    presets: Mapping[str, Any],
    differ: Differ,
) -> None:
    table = "bridge PRESETS"
    preset = presets.get(material)
    if preset is None:
        differ(table, code, material, "material", PRESENT, MISSING)
        return
    differ(table, code, material, "nozzle", fw["nozzle_temperature"], preset.nozzle)
    differ(table, code, material, "preheat", fw["nozzle_preheat_temperature"], preset.preheat)
    differ(table, code, material, "bed", fw["heatbed_temperature"], preset.bed)
    differ(table, code, material, "flexible", fw["is_flexible"], preset.flexible)
    # These fields exist only in builds with HAS_CHAMBER_API and HAS_CHAMBER_FILTRATION_API.
    if "chamber_target_temperature" in fw:
        chamber = tuple(fw[f"chamber_{k}_temperature"] for k in ("target", "min", "max"))
        differ(table, code, material, "chamber", chamber, tuple(preset.chamber))
    if "requires_filtration" in fw:
        differ(table, code, material, "filtration", fw["requires_filtration"], preset.filtration)


def _compare_sim_presets(code: str, build: Build, copies: Copies, differ: Differ) -> None:
    """Compare one model's `presets` with its build's, both ways."""
    table = "simulator presets"
    presets = copies.sim_models[code].presets
    for material, fw in build.presets.items():
        values = presets.get(material)
        if values is None:
            differ(table, code, material, "material", PRESENT, MISSING)
            continue
        nozzle, preheat, bed = values
        differ(table, code, material, "nozzle", fw["nozzle_temperature"], nozzle)
        differ(table, code, material, "preheat", fw["nozzle_preheat_temperature"], preheat)
        differ(table, code, material, "bed", fw["heatbed_temperature"], bed)
        # `FLEXIBLE_PRESETS` is one set for every model, compared with each build's.
        flexible = material in copies.sim_flexible
        differ(table, code, material, "flexible", fw["is_flexible"], flexible)
        if "HAS_CHAMBER_VENTS" in build.features:
            # `OPEN_VENT_PRESETS` is one set for every build with vents. A preset with no
            # chamber target leaves the vents as they are.
            target = fw.get("chamber_target_temperature")
            want = None if target is None else _vents(target <= copies.vent_limit)
            have = _vents(material in copies.sim_open_vents)
            differ(table, code, material, "vents", want, have)
    for material in sorted(presets.keys() - build.presets.keys()):
        differ(table, code, material, "material", MISSING, PRESENT)


def _vents(opens: bool) -> str:
    return "open" if opens else "closed"


@dataclass(frozen=True)
class Expected:
    """A known difference, matched by its place and, where pinned, its values.

    None in `model` or `material` matches any, and so does `ANY` in `firmware` or `copy`.
    Pin the values the reason describes, so the entry can't hide another difference at the
    same place.
    """

    table: str
    model: str | None
    material: str | None
    field: str
    reason: str
    firmware: Any = ANY
    copy: Any = ANY

    def matches(self, d: Difference) -> bool:
        return (
            (self.table, self.field) == (d.table, d.field)
            and self.model in (None, d.model)
            and self.material in (None, d.material)
            and (self.firmware is ANY or self.firmware == d.firmware)
            and (self.copy is ANY or self.copy == d.copy)
        )

    def __str__(self) -> str:
        where = " ".join(p for p in (self.model, self.material, self.field) if p)
        return f"{self.table}: {where}"


# Differences the copies keep on purpose, or haven't caught up with yet. Each entry has to
# match a difference: one that no longer occurs fails the check, so the list stays honest.
EXPECTED = (
    Expected(
        "bridge PRESETS",
        None,
        "PPS",
        "material",
        "permanent: it needs the HT idler-door setting, which M865 can't set",
        PRESENT,
        MISSING,
    ),
    Expected(
        "bridge PRESETS",
        None,
        "PPA",
        "material",
        "permanent: it needs the HT idler-door setting, which M865 can't set",
        PRESENT,
        MISSING,
    ),
)


def report(
    differences: list[Difference],
    expected: tuple[Expected, ...] | None = None,
    changes: Sequence[watch.Change] = (),
) -> tuple[list[str], bool]:
    """Return the report's lines, per table and then for the watched source, and whether
    the check passes.

    It passes when every difference is expected (on `EXPECTED` by default), every expected
    entry still occurs and no watched region has changed.
    """
    if expected is None:
        expected = EXPECTED
    lines: list[str] = []
    unexpected = 0
    used: set[Expected] = set()
    for table in TABLES:
        mine = [d for d in differences if d.table == table]
        if not mine:
            lines.append(f"{table}: ok")
            continue
        lines.append(f"{table}:")
        for d in mine:
            known = next((e for e in expected if e.matches(d)), None)
            if known is None:
                unexpected += 1
                lines.append(f"  {d}")
            else:
                used.add(known)
                lines.append(f"  {d}  (expected: {known.reason})")
    stale = [e for e in expected if e not in used]
    for e in stale:
        lines.append(f"stale expected difference, no longer found: {e}; remove it from EXPECTED")
    if changes:
        lines.append("watched source:")
        lines.extend(f"  {c}" for c in changes)
    else:
        lines.append("watched source: ok")
    matched = len(differences) - unexpected
    lines.append(
        f"{unexpected} unexpected differences, {matched} expected, "
        f"{len(stale)} stale expected entries, {len(changes)} changed watched regions"
    )
    return lines, unexpected == 0 and not stale and not changes


def _version(code: str) -> tuple[int, ...]:
    return tuple(int(p) for p in code.split("."))
