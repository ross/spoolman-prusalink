"""Watch the firmware source of the copied rules the check can't rebuild.

A few copies come from firmware that states its rule as control flow or across several
files, not as a table. For each, `WATCHED` records a fingerprint of the source text the
copy was read from, and the check fails when that text changes. A fingerprint says
nothing about whether the copy is right, only that its source changed since someone last
read it.

A region is one of four kinds, each found exactly once in its file:

- "function": a C++ function definition, by its name as the definition spells it, from
  the start of its line to its closing brace.
- "statement": a C++ statement, by the start of its first line: to its `;`, or, where a
  brace block comes first, to the block's closing brace. One with an `else` can't be read.
- "directive": a preprocessor line, by its start. A conditional branch (`#if`, `#elif`,
  `#else` and the like) runs to the next directive of the same conditional.
- "cmake": a CMake command, by its start. An `if()` runs to its `endif()`.

The fingerprint hashes the region with comments removed and each run of whitespace made
one space, so only a change to the code itself trips it.
"""

from __future__ import annotations

import functools
import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from firmware import read
from firmware.source import Source, Unreadable

Kind = Literal["function", "statement", "directive", "cmake"]


@dataclass(frozen=True)
class Watched:
    name: str
    path: str  # the firmware file
    kind: Kind
    anchor: str  # the function's name, or the start of the statement, directive or command
    copy: str  # what was copied from the region, and where
    fingerprint: str
    commit: str  # the full hash of the firmware commit the region was last read at


# The upstream commit most fingerprints were read at.
UPSTREAM_7D8BF685 = "7d8bf6858b363c453c0617bceab5e66997d8fc25"
UPSTREAM_B1043D68 = "b1043d68be188ad27ea72a14e160140e30e589f0"
UPSTREAM_7D9A6F1E = "7d9a6f1e13e723d64ddd2cb475d33060731418a8"

# The regions the copies come from. Each row's commit is the one its region was last read
# at, not the last one checked: a region whose text is the same at a newer commit stays as
# it is. When one changes, read the diff the check prints, fetching upstream first if the
# checkout lacks the newer commit, check the copy it names, and then record the
# fingerprint and commit the check prints. When the check says the recorded fingerprint is
# wrong, there's no diff to read: re-read the region at the recorded commit and the copy it
# names, then record the fingerprint the check found and keep the commit.
WATCHED = (
    # The upgrade paths: `UPGRADES` in simulator/compatibility.py.
    Watched(
        "the compatibility upgrades",
        "src/common/printer_model.cpp",
        "function",
        "gcode_compatibility_report_constexpr",
        "UPGRADES in simulator/compatibility.py",
        "bf8dbaf2d07d79c5",
        UPSTREAM_7D8BF685,
    ),
    # The next two guard `GCodeChecks.required` in simulator/compatibility.py. The first
    # requires the Input Shaper and INDX lock flags; the conditions sit among other checks in
    # this function, and nothing narrower can be found reliably. It also sets the "not enough
    # tools" check that `print_checks` in simulator/preview.py copies.
    Watched(
        "the required features",
        "src/feature/compatibility_checks/gcode_compatibility.cpp",
        "function",
        "CompatibilityReport::generate_without_toolmapping",
        "GCodeChecks.required in simulator/compatibility.py and print_checks in"
        " simulator/preview.py",
        "b3cf2415e667a40b",
        UPSTREAM_7D8BF685,
    ),
    # The second decides which `M862.6` name sets which flag. It parses every `M862` line, so
    # it also trips on unrelated changes: 8 commits touched it in 2026 up to 7d8bf6858.
    Watched(
        "the M862 parser",
        "src/common/gcode/gcode_info.cpp",
        "function",
        "GCodeInfo::parse_m862",
        "GCodeChecks.required in simulator/compatibility.py, and the MMU3 check that only an"
        " Active MMU passes in preview in simulator/preview.py",
        "7e4c129c699f5571",
        UPSTREAM_7D8BF685,
    ),
    # The INDX lock's question is a warning on every build, set in the file's check table.
    Watched(
        "the INDX lock's severity",
        "src/feature/compatibility_checks/gcode_compatibility.cpp",
        "statement",
        "GeneralCheck::indx_lock,",
        "the fixed warning in preview in simulator/preview.py, and INDX_CHECKS in"
        " simulator/compatibility.py",
        "0bce2e674b37d3ec",
        UPSTREAM_7D8BF685,
    ),
    # The per-tool checks of a print: the disabled tool, the missing filament and the wrong
    # type in `print_checks` and `wrong_types` in simulator/preview.py. The function runs
    # every per-tool check, nozzles and spool join among them, so it also trips on unrelated
    # changes: about 20 commits touched it in 2026 up to 7d8bf6858.
    Watched(
        "the tool checks",
        "src/feature/compatibility_checks/gcode_compatibility.cpp",
        "function",
        "CompatibilityReport::generate_toolmapping_only_noclear",
        "print_checks and wrong_types in simulator/preview.py, and the filament check an"
        " Active MMU skips in print_checks' loaded_checked and SimPrinter._loaded_checked in"
        " simulator/model.py",
        "57407f963fde6b8d",
        UPSTREAM_7D8BF685,
    ),
    # When a print goes through the tools-mapping screen: `tool_mapping` in
    # simulator/preview.py.
    Watched(
        "the tool mapping condition",
        "src/common/tools_mapping.cpp",
        "function",
        "is_tool_mapping_possible",
        "tool_mapping in simulator/preview.py and Mmu.maps_tools in simulator/feed.py",
        "136be5698acb0b96",
        UPSTREAM_7D8BF685,
    ),
    # The main boards besides the buddy boards: `OTHER_MAIN_BOARDS` in firmware/compare.py.
    Watched(
        "the main board condition",
        read.OPTIONS_FILE,
        "cmake",
        "if(BOARD IN_LIST BUDDY_BOARDS OR",
        "OTHER_MAIN_BOARDS in firmware/compare.py",
        "c6120ac728f42a92",
        UPSTREAM_7D8BF685,
    ),
    # The next six guard `BOARD_DEFINES` in firmware/compare.py: of the main boards, only
    # XLBUDDY and XL_DEV_KIT_XLB define `BOARD_IS_XLBUDDY()`, none defines
    # `BOARD_IS_DWARF()`, and both macros are 0 where no board defines them.
    Watched(
        "the XLBUDDY board's macros",
        "include/device/board.h",
        "directive",
        "#elif BOARD() == BOARD_XLBUDDY()",
        "BOARD_DEFINES in firmware/compare.py",
        "1b5878d336656cec",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the XL dev kit board's macros",
        "include/device/board.h",
        "directive",
        "#elif BOARD() == BOARD_XL_DEV_KIT_XLB()",
        "BOARD_DEFINES in firmware/compare.py",
        "8d2733394e9e16e1",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the BUDDY board's macros",
        "include/device/board.h",
        "directive",
        "#elif BOARD() == BOARD_BUDDY()",
        "BOARD_DEFINES in firmware/compare.py",
        "34ada32dca12a264",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the XBUDDY board's macros",
        "include/device/board.h",
        "directive",
        "#elif BOARD() == BOARD_XBUDDY()",
        "BOARD_DEFINES in firmware/compare.py",
        "b366077de8f45a00",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the BOARD_IS_XLBUDDY default",
        "include/device/board.h",
        "directive",
        "#ifndef BOARD_IS_XLBUDDY",
        "BOARD_DEFINES in firmware/compare.py",
        "6bacb277dac47d33",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the BOARD_IS_DWARF default",
        "include/device/board.h",
        "directive",
        "#ifndef BOARD_IS_DWARF",
        "BOARD_DEFINES in firmware/compare.py",
        "04c9261a6da4db2d",
        UPSTREAM_7D8BF685,
    ),
    # The load's purge: the high-flow doubling in `SimPrinter._load_lengths`, and the
    # override and that the minimum applies in `SimPrinter._load_steps`, in
    # simulator/model.py. The minimum's value is compared as `MINIMAL_PURGE_MM`.
    Watched(
        "the purge length",
        "src/marlin_stubs/pause/pause_settings.cpp",
        "function",
        "pause::Settings::purge_length",
        "SimPrinter._load_lengths and _load_steps in simulator/model.py",
        "eebdf064fe4b03fc",
        UPSTREAM_7D8BF685,
    ),
    # The next six guard the power cut and its resume: `Extruder.panic_retract` and
    # `panic_purge_mm` in simulator/tool.py, and `SimPrinter._reboot`, `_unpark` and
    # `_nozzle_clean` in simulator/model.py. The purge's length is compared as
    # `panic_purge_mm`. Which builds retract: the Dwarf builds don't.
    Watched(
        "the power-panic retract rule",
        "src/common/power_panic.cpp",
        "statement",
        "constexpr bool power_panic_retracts",
        "Extruder.panic_retract in simulator/tool.py",
        "8c0d0a81c1b75d9e",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the Dwarf builds",
        read.OPTIONS_FILE,
        "cmake",
        "set(PRINTERS_WITH_DWARF",
        "Extruder.panic_retract in simulator/tool.py",
        "261e96818ab33f70",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the HAS_DWARF condition",
        read.OPTIONS_FILE,
        "cmake",
        "if(${PRINTER} IN_LIST PRINTERS_WITH_DWARF",
        "Extruder.panic_retract in simulator/tool.py",
        "b27257412fa97fed",
        UPSTREAM_7D8BF685,
    ),
    # Which builds feed the cut's retract back: those that retract and don't purge.
    Watched(
        "the power-panic feed-back rule",
        "src/common/power_panic.cpp",
        "statement",
        "constexpr bool power_panic_deretracts",
        "Extruder.panic_purge_mm in simulator/tool.py and SimPrinter._unpark in simulator/model.py",
        "56342b3966db2f01",
        UPSTREAM_7D8BF685,
    ),
    # The cut's retract, which a paused print skips.
    Watched(
        "the power cut's retract",
        "src/common/power_panic.cpp",
        "statement",
        "if (power_panic_retracts &&",
        "SimPrinter._reboot in simulator/model.py: the retract, which a paused, a crashed or"
        " a nested cut skips",
        "86c46876b2341282",
        UPSTREAM_7D8BF685,
    ),
    # The resume: which builds purge or wipe, where the feed-back runs, and that a paused
    # print skips both. The function runs every step of the resume, so it also trips on
    # unrelated changes: about 24 commits touched it in 2026 up to 7d8bf6858.
    Watched(
        "the power-panic resume",
        "src/common/power_panic.cpp",
        "function",
        "resume_loop",
        "SimPrinter._recover, _unpark and _nozzle_clean in simulator/model.py, which have no"
        " MMU step",
        "1c614228e7ef6377",
        UPSTREAM_7D8BF685,
    ),
    # The saved print lasts through the resume: the resume's start marks any cut until its
    # end a nested one, which keeps the saved state and skips the retract, and the bed
    # decides at each boot. The end erases the saved state and makes the next cut an
    # ordinary one.
    Watched(
        "the power-panic resume's start",
        "src/common/power_panic.cpp",
        "function",
        "resume_print",
        "SimPrinter._reboot in simulator/model.py: a cut in RECOVER or AWAIT_RESUME keeps the"
        " print and doesn't retract, and the bed decides at each boot",
        "2dce16ddb75affc1",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the power-panic resume's end",
        "src/common/power_panic.cpp",
        "function",
        "atomic_finish",
        "SimPrinter._reboot and _end_phase in simulator/model.py: the resume ends at the end"
        " of RECOVER, in UNPARK or, for a paused print, PAUSED",
        "e7ecd2111c784d2d",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the saved print erased",
        "src/common/power_panic.cpp",
        "function",
        "atomic_reset",
        "SimPrinter._reboot in simulator/model.py: a cut after the resume's end is an ordinary one",
        "8143e538e0643ae1",
        UPSTREAM_7D8BF685,
    ),
    # A nested cut is handled even when the printer reads idle, and saves none of the cut's
    # flags, tool, temperatures or file position anew. The function saves everything the cut
    # keeps, so it also trips on unrelated changes.
    Watched(
        "the power cut's save",
        "src/common/power_panic.cpp",
        "function",
        "ac_fault_isr",
        "the nested branch of SimPrinter._reboot in simulator/model.py: a cut in RECOVER or"
        " AWAIT_RESUME keeps what the first cut saved",
        "232a3f88615927c0",
        UPSTREAM_7D8BF685,
    ),
    # After the resume's end the crash recovery unparks the head, so a cut in UNPARK counts
    # as crashed: the cut doesn't retract.
    Watched(
        "the power-panic resume's unpark",
        "src/common/marlin_server.cpp",
        "function",
        "powerpanic_finish_recovery",
        "SimPrinter._reboot in simulator/model.py: a cut in UNPARK doesn't retract",
        "bc229b21963522e7",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the cut's crashed flag",
        "src/common/power_panic.cpp",
        "statement",
        "state_buf.planner.was_crashed = crash_s.did_trigger();",
        "SimPrinter._reboot in simulator/model.py: a cut in UNPARK doesn't retract",
        "4d938eebff7464cd",
        UPSTREAM_7D8BF685,
    ),
    # A cut is a paused one only in the pause state, which a filament change dialog never
    # enters.
    Watched(
        "the cut's paused flag",
        "src/common/power_panic.cpp",
        "statement",
        "state_buf.planner.was_paused = marlin_server::printer_paused();",
        "UserJob.parked, which only SimPrinter.pause sets, and SimPrinter._reboot in"
        " simulator/model.py",
        "819d4b9c1252a004",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the paused check",
        "src/common/marlin_server.cpp",
        "function",
        "printer_paused",
        "UserJob.parked, which only SimPrinter.pause sets, in simulator/model.py",
        "d9f410744f8b4a07",
        UPSTREAM_7D8BF685,
    ),
    # The autostart resumes the print at its first try, 1.5 s after the boot.
    Watched(
        "the autostart",
        "src/common/print_utils.cpp",
        "function",
        "print_utils_loop",
        "PANIC_RETRY_SECONDS, Settings.panic_idle_seconds and SimPrinter._tick_resume in"
        " simulator/model.py",
        "193aecf1fa1646ba",
        UPSTREAM_7D8BF685,
    ),
    # INDX boots with the last picked tool, which a tool parked during a print that uses
    # several tools marks invalid.
    Watched(
        "the INDX last picked tool",
        "lib/Marlin/Marlin/src/module/prusa/toolchanger_indx.cpp",
        "function",
        "PrusaToolChanger::persist_last_picked_tool",
        "SimPrinter._forget_pick in simulator/model.py",
        "b3d82a09aa3c9607",
        UPSTREAM_7D8BF685,
    ),
    # Neither the power-panic window nor the tools-mapping screen counts as printing, so the
    # idle sensor clear runs in both.
    Watched(
        "the printing check",
        "src/common/marlin_server.cpp",
        "function",
        "is_printing",
        "SimPrinter._idle_clear_selected and boot in simulator/model.py",
        "742ade182c318980",
        UPSTREAM_7D8BF685,
    ),
    # The MMU3. Which slots the printer lists: all five while the MMU's setting is on.
    Watched(
        "the listed MMU slots",
        "src/common/tool_index.cpp",
        "function",
        "VirtualToolIndex::is_enabled",
        "SimPrinter.listed in simulator/model.py",
        "014fb6a7f83f64d0",
        UPSTREAM_7D8BF685,
    ),
    # The slot an E move counts on: slot 0 until the MMU is Active, then the selected one.
    Watched(
        "the MMU's selected slot",
        "src/common/tool_index.cpp",
        "function",
        "PhysicalExtension::currently_selected_virtual_tool",
        "Mmu.credited and Mmu.head_tool in simulator/feed.py, and the slot that reads the"
        " extruder's sensor in SimPrinter._sensing_slot in simulator/model.py",
        "77f6c47bb051be3d",
        UPSTREAM_7D8BF685,
    ),
    # The fork's `filament_present` in `filament_renderer.cpp` (F48) reads upstream code the
    # rows below watch. The renderer itself is the fork's code, which this check can't
    # read: docs/printer-behaviors.md records it under "Behaviors that rest on one flag or
    # function".
    # A sensor is enabled only with the sensors setting on, and then by its own bit;
    # the MMU's setting forces it on.
    Watched(
        "whether a sensor is enabled",
        "src/feature/filament_sensor/filament_sensors_handler.cpp",
        "function",
        "should_enable",
        "SimPrinter.filament_present in simulator/model.py: no reading with the sensors off",
        "b029dfc35266ef82",
        UPSTREAM_7D8BF685,
    ),
    # A sensor that isn't enabled reads `Disabled`, which the renderer leaves out.
    Watched(
        "a disabled sensor's state",
        "src/feature/filament_sensor/filament_sensor.cpp",
        "function",
        "IFSensor::force_set_enabled",
        "SimPrinter.filament_present in simulator/model.py: no reading with the sensors off",
        "91717c75e7de17b7",
        UPSTREAM_7D8BF685,
    ),
    # Every enabled sensor is evaluated on every loop, a docked tool's too.
    Watched(
        "the sensors' cycle",
        "src/feature/filament_sensor/filament_sensors_handler.cpp",
        "function",
        "FilamentSensors::step",
        "SimPrinter.filament_present in simulator/model.py: a docked tool reads its sensor",
        "270ab95cef08dc15",
        UPSTREAM_7D8BF685,
    ),
    # On the XL, `step()` evaluates a docked Dwarf's sensors on fresh samples because this
    # loop feeds both sensors of every enabled Dwarf, not only the picked one. The Dwarf's
    # own sensor value reaches it through the puppy task's slow refresh of each Dwarf that
    # isn't selected (`puppy_task_loop` in `src/puppies/puppy_task.cpp`, and
    # `Dwarf::refresh` and `Dwarf::read_general_status` in `src/puppies/Dwarf.cpp`). That
    # loop isn't watched: its `if` blocks have an `else`, and only the whole function, 192
    # lines and 30 commits in 2026, could hold it.
    Watched(
        "the XL's sensor samples",
        "src/common/appmain.cpp",
        "function",
        "filament_sensor_irq",
        "SimPrinter.filament_present in simulator/model.py: a docked XL tool reads its sensor",
        "54fbddcacdb22de2",
        UPSTREAM_7D8BF685,
    ),
    # INDX has no extruder sensor, so the renderer reads each tool's side sensor.
    Watched(
        "the INDX extruder sensor",
        "src/feature/filament_sensor/filament_sensors_handler_INDX.cpp",
        "function",
        "GetExtruderFSensor",
        "SimPrinter.filament_present in simulator/model.py: an INDX tool reads its side"
        " sensor, as the IndxToolchanger docstring in simulator/feed.py says",
        "aed845e93d323f88",
        UPSTREAM_7D8BF685,
    ),
    # An E move with no slot selected runs and counts on no slot.
    Watched(
        "the counted E move",
        "lib/Marlin/Marlin/src/module/planner.cpp",
        "statement",
        "if(tools.virtual_tool.has_value())",
        "SimPrinter._count in simulator/model.py, which leaves an MMU print's start and its"
        " first tool change uncounted (Mmu.prime in simulator/feed.py); and that a move"
        " counts when it's planned, which SimPrinter._plan copies",
        "ecec270c18660d34",
        UPSTREAM_7D8BF685,
    ),
    # Move E: with a tool picked, the menu scales E by calibrated over stored steps per mm,
    # so the tracker counts the mm dialed; with none picked, it sends no E.
    Watched(
        "the Move E scaling",
        "src/gui/screen_menu_move.cpp",
        "function",
        "ScreenMenuMove::plan_moves",
        "SimPrinter._dialed, extrude and retract in simulator/model.py",
        "84b136b99b31523d",
        UPSTREAM_7D9A6F1E,
    ),
    # The menu switch, `M709 S1` and `S0`.
    Watched(
        "the MMU switched on",
        "src/marlin_stubs/pause/M70X_mmu.cpp",
        "function",
        "filament_gcodes::mmu_on",
        "SimPrinter.set_mmu and _start_mmu in simulator/model.py",
        "278917ea3aa4ec0f",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU switched off",
        "src/marlin_stubs/pause/M70X_mmu.cpp",
        "function",
        "filament_gcodes::mmu_off",
        "SimPrinter.set_mmu and _mmu_off in simulator/model.py",
        "1b7cb90c7e30979f",
        UPSTREAM_7D8BF685,
    ),
    # What PrusaLink reports: the flow with no slot selected, and the MMU's setting. The
    # setting's statement ends in an `#else`, so the whole `/api/v1/info` renderer is watched.
    Watched(
        "the status flow",
        "lib/WUI/nhttp/status_renderer.cpp",
        "statement",
        'JSON_FIELD_INT(" ", VirtualToolIndex::currently_selected_opt()',
        "_flow in simulator/prusalink.py",
        "041e4cccda4bc85c",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the info mmu field",
        "lib/WUI/link_content/basic_gets.cpp",
        "function",
        "get_info",
        "info in simulator/prusalink.py",
        "77e99b5297d36f30",
        UPSTREAM_7D8BF685,
    ),
    # The MMU menu's operations: Load To Nozzle, Unload Filament, Preload and Preload All.
    Watched(
        "the MMU tool change",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::ToolChangeCommonOnce",
        "_mmu_change_steps in simulator/model.py, its -80 mm with a slot selected, and"
        " change_feed and UNLOAD_FINISH_MM in simulator/mmu.py",
        "5f3fa79cacb9939c",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU tool change's retries",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::ToolChangeCommon",
        "_mmu_change_steps in simulator/model.py",
        "b8ec90350bb2a3a0",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU sensor feed",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::OnMMUProgressMsgChanged",
        "change_feed in simulator/mmu.py",
        "ba54a190af028218",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU feed past the sensor",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::OnMMUProgressMsgSame",
        "change_feed in simulator/mmu.py",
        "7e6730b54b77bff0",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU E-stall feed",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::FeedWithEStallDetection",
        "change_feed in simulator/mmu.py",
        "568ec1eba95ef338",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU unload's auto-retract check",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::UnloadObeyAutoRetracted",
        "_mmu_unload_steps in simulator/model.py",
        "9b0b7e7ca888dfbe",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU unload",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::UnloadInner",
        "_mmu_unload_steps in simulator/model.py and RELIEVE_MM in simulator/mmu.py",
        "7a00acf172574eb1",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU menu unload",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::unload",
        "SimPrinter.unload in simulator/model.py and Mmu.end_unload in simulator/feed.py",
        "bae1f87859a3ff48",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU load to the nozzle",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::load_filament_to_nozzle",
        "SimPrinter.load_to_nozzle in simulator/model.py",
        "2127d8d4ebf0be03",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU nozzle load sequence",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::execute_load_to_nozzle_sequence",
        "nozzle_load in simulator/mmu.py",
        "9a3e45aed3673e53",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU nozzle load lengths",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_config.h",
        "directive",
        "#define MMU2_LOAD_TO_NOZZLE_SEQUENCE"
        " { { MMU2_EXTRUDER_HEATBREAK_LENGTH - MMU2_FEED_DISTANCE",
        "nozzle_load in simulator/mmu.py",
        "5d9e81fdae9368a4",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the change all",
        "src/common/multi_filament_change.cpp",
        "function",
        "Config::execute",
        "SimPrinter.change_all and _next_queued in simulator/model.py",
        "cafa08a104863377",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU Preload All",
        "src/gui/screen/screen_menu_mmu_preload_all.cpp",
        "function",
        "MI_FILAMENT::click",
        "SimPrinter.preload_all in simulator/model.py",
        "553a3e68fe311176",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU menu's loaded-filament guard",
        "src/gui/screen_menu_filament_mmu.cpp",
        "function",
        "ScreenMenuFilamentMMU::windowEvent",
        "_check_mmu_unloaded in simulator/model.py",
        "38b8373e3e2c0bb9",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU Load To Nozzle item",
        "src/gui/MItem_mmu.cpp",
        "function",
        "MI_MMU_LOAD_TO_NOZZLE_I::click",
        "SimPrinter.load_to_nozzle in simulator/model.py",
        "edf1d82dd8e36773",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU Load To Nozzle item's type guard",
        "src/gui/MItem_mmu.cpp",
        "statement",
        "set_enabled(filament_type_ != FilamentType::none)",
        "_check_load_to_nozzle in simulator/model.py",
        "203c1dce15628a64",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU menu's load start",
        "src/marlin_stubs/pause/pause.cpp",
        "function",
        "Pause::mmu_load_start_process",
        "SimPrinter.load_to_nozzle in simulator/model.py, and the wait for a load into the"
        " MMU in SimPrinter._filament_change",
        "c5e0dd0a8e90e05f",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU menu's unload start",
        "src/marlin_stubs/pause/pause.cpp",
        "function",
        "Pause::mmu_unload_start_process",
        "SimPrinter.unload and the MMU's unload and eject in SimPrinter._filament_change in"
        " simulator/model.py, and Mmu.end_unload in simulator/feed.py",
        "11258212d7c70ba0",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the unload's end",
        "src/marlin_stubs/pause/pause.cpp",
        "function",
        "Pause::unload_process",
        "FeedSystem.end_unload in simulator/feed.py: a menu unload leaves the filament in"
        " the sensor on a build with human interactions, and waits for it to clear on others",
        "1aa1a60757ac6494",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU eject",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::eject_filament",
        "SimPrinter.eject and _mmu_operation in simulator/model.py",
        "d31efdaa24c7212a",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU cut",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::cut_filament",
        "SimPrinter.cut and _mmu_operation in simulator/model.py",
        "b84fc4701fc2b489",
        UPSTREAM_7D8BF685,
    ),
    # A boot starts an MMU whose setting is on. `MMU2::Start` itself, which `_start_mmu`
    # copies, has a stub of the same name in its file's `#else`, so no region can hold it.
    Watched(
        "the MMU started at boot",
        "src/common/appmain.cpp",
        "statement",
        "if (config_store().mmu2_enabled.get())",
        "SimPrinter.boot in simulator/model.py",
        "e782e040640e03d2",
        UPSTREAM_7D8BF685,
    ),
    # Turning the sensors off turns the MMU off, and the MMU forces the sensors on.
    Watched(
        "the sensors switched off with the MMU on",
        "src/feature/filament_sensor/filament_sensors_handler.cpp",
        "function",
        "FilamentSensors::process_enable_state_update",
        "SimPrinter.set_sensors in simulator/model.py",
        "80238e64a5268e34",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the sensors the MMU forces on",
        "src/feature/filament_sensor/filament_sensors_handler.cpp",
        "function",
        "should_enable",
        "SimPrinter.set_sensors and _mmu_off in simulator/model.py",
        "b029dfc35266ef82",
        UPSTREAM_7D8BF685,
    ),
    # The idle sensor clear is off while the setting is on. The setting's statement ends in an
    # `#else`, so its function is watched.
    Watched(
        "the sensors' MMU setting",
        "src/feature/filament_sensor/filament_sensors_handler.cpp",
        "function",
        "FilamentSensors::reconfigure_sensors_if_needed",
        "Mmu.idle_clear_tool in simulator/feed.py",
        "7700e1f5554bf978",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the idle sensor clear with an MMU",
        "src/feature/filament_sensor/filament_sensors_handler.cpp",
        "statement",
        "if (!has_mmu && no_filament_surely(LogicalFilamentSensor::closest_to_nozzle)",
        "Mmu.idle_clear_tool in simulator/feed.py",
        "4d2b4c8ab15e9e2d",
        UPSTREAM_7D8BF685,
    ),
    # A print's end skips the auto-retract while the MMU is Active, and a stop or a
    # single-tool file unloads instead. The branch has an `else`.
    Watched(
        "the end of a print with an MMU",
        "src/common/marlin_server.cpp",
        "function",
        "pre_finalize_print",
        "SimPrinter._end_of_print in simulator/model.py: the auto-retract skipped, and the"
        " unload of a stopped job or a finished single-tool file",
        "12f5dc375c32c406",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the end of a print's MMU unload",
        "src/common/marlin_server.cpp",
        "function",
        "safely_unload_filament_from_nozzle_to_mmu",
        "SimPrinter._end_of_print in simulator/model.py: no unload with the extruder empty",
        "4833bcc6699b4461",
        UPSTREAM_7D8BF685,
    ),
    # Which file is single-tool: tool 0 used, and no other tool given in the metadata at
    # all. An MMU3 profile file lists every slot, so only a file sliced without it is one.
    Watched(
        "the single-tool file",
        "src/common/gcode/gcode_info.cpp",
        "function",
        "GCodeInfo::is_singletool_gcode",
        "PrintSpec.single_tool_file and SimPrinter._check_single_tool_file in"
        " simulator/model.py, and the single-tool tests in Mmu.prime in simulator/feed.py"
        " and SimPrinter._end_of_print, and the preview's shortcut in SimPrinter._mmu_shortcut",
        "e37dbf978f89ee82",
        UPSTREAM_7D8BF685,
    ),
    # The firmware's load at the start of a single-tool file with no slot selected.
    Watched(
        "the single-tool file's start",
        "src/common/marlin_server.cpp",
        "statement",
        "if (MMU2::mmu2.Enabled() && GCodeInfo::getInstance().is_singletool_gcode()",
        "Mmu.prime in simulator/feed.py and SINGLE_TOOL_LOAD in simulator/mmu.py",
        "6ece29d270dd8ac3",
        UPSTREAM_7D8BF685,
    ),
    # Preload All writes slots 0 and 1 at once, and slot k's type when slot k - 2's preload
    # ends: the menu waits while the G-code queue holds more than one command. The queue's
    # length counts a command until it returns, and the menu reads it after each request it
    # sends, refreshed before the acknowledgement.
    Watched(
        "the G-code queue's length for a client",
        "src/common/marlin_server.cpp",
        "statement",
        "marlin_vars().gqueue = queue.length",
        "the two preloads ahead in SimPrinter.preload_all and Queued.writes in simulator/model.py",
        "b8cd11a967bc2844",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the refresh before a request's acknowledgement",
        "src/common/marlin_server.cpp",
        "function",
        "_process_server_request",
        "the two preloads ahead in SimPrinter.preload_all and Queued.writes in simulator/model.py",
        "d6e59c11bbbc65ca",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the G-code queue's advance",
        "lib/Marlin/Marlin/src/gcode/queue.cpp",
        "function",
        "GCodeQueue::advance",
        "the two preloads ahead in SimPrinter.preload_all and Queued.writes in simulator/model.py",
        "433710015bf001df",
        UPSTREAM_7D8BF685,
    ),
    # A tool is given in a file's metadata when it lists any filament used for it, zero
    # too: the single-tool rule leans on it.
    Watched(
        "a tool given in the metadata",
        "src/common/gcode/gcode_info.hpp",
        "statement",
        "inline bool given() const",
        "the single-tool rule: PrintSpec.single_tool_file in simulator/model.py and"
        " Mmu.prime in simulator/feed.py",
        "a23abdb1628d7363",
        UPSTREAM_7D8BF685,
    ),
    # A `T` while the MMU connects waits, and its feed counts on no slot, only once
    # `MMU2::Start` has handed over to the protocol. A build whose MMU talks UART, the MK4
    # family's, runs the MMU's bootloader first, and there a `T`'s request goes out at once
    # and its wait ends at the first pass. That phase isn't modeled. `MMU2::Start` itself
    # can't be watched (see "the MMU started at boot").
    Watched(
        "the builds with the MMU on UART",
        read.OPTIONS_FILE,
        "cmake",
        'if(${BOARD} STREQUAL "XBUDDY" AND HAS_MMU2)',
        "SimPrinter._mmu_change in simulator/model.py: a `T` waits while the MMU connects",
        "c0faba2142c463c6",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the builds that run the MMU's bootloader",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.h",
        "directive",
        "#elif HAS_MMU2_OVER_UART()",
        "SimPrinter._mmu_change in simulator/model.py: a `T` waits while the MMU connects",
        "07c135661af13830",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU's bootloader phase",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::mmu_loop_inner",
        "SimPrinter._mmu_change in simulator/model.py: a `T` waits while the MMU connects",
        "727d1bf0385f9c87",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU request sent at once",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/protocol_logic.cpp",
        "function",
        "ProtocolLogic::PlanGenericRequest",
        "SimPrinter._mmu_change in simulator/model.py: a `T` waits while the MMU connects",
        "d87749532e5d2649",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU request activated",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/protocol_logic.cpp",
        "function",
        "ProtocolLogic::ActivatePlannedRequest",
        "SimPrinter._mmu_change in simulator/model.py: a `T` waits while the MMU connects",
        "3e7e32a59e5138de",
        UPSTREAM_7D8BF685,
    ),
    # A print's `T` to the slot already selected changes nothing. The name has two
    # overloads, so the definition is read as a statement.
    Watched(
        "the MMU tool change in a print",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "statement",
        "bool MMU2::tool_change(uint8_t slot)",
        "SimPrinter._mmu_change in simulator/model.py",
        "045f566761af0f0a",
        UPSTREAM_7D8BF685,
    ),
    # The print preview with an MMU: the question to unload first, unless FINDA's sensor
    # reads no filament, so while the MMU connects too, and the single-tool shortcut past
    # it; then its answers. The answers sit in the preview's whole state machine, so that
    # row also trips on unrelated changes. No is `Result::Inactive`, which the server
    # starts like Print.
    Watched(
        "the MMU's preview question",
        "src/common/marlin_print_preview.cpp",
        "function",
        "PrintPreview::stateFromFilamentPresence",
        "SimPrinter._ask_mmu_unload and _mmu_shortcut in simulator/model.py: asked with the"
        " MMU on, while it connects whatever FINDA sees",
        "e6e4aab68afb170b",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU's preview answers",
        "src/common/marlin_print_preview.cpp",
        "function",
        "PrintPreview::Loop",
        "SimPrinter.tap_through, unload_first and _process_done in simulator/model.py: No"
        " prints with no mapping screen, Yes unloads and then the checks are done",
        "f19a65b3c6c48c0a",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU preview's No",
        "src/common/marlin_server.cpp",
        "statement",
        "case PrintPreview::Result::Print:",
        "SimPrinter.tap_through in simulator/model.py: No at the MMU's question prints",
        "be51a6c5eecc7226",
        UPSTREAM_7D8BF685,
    ),
    # The menu turns the MMU on only with a working extruder sensor.
    Watched(
        "the MMU menu switch",
        "src/gui/MItem_mmu.cpp",
        "function",
        "MI_MMU_ENABLE::OnChange",
        "SimPrinter._check_mmu in simulator/model.py",
        "b07a63f0acf7542e",
        UPSTREAM_7D8BF685,
    ),
    # The tag reader is off while the setting is on.
    Watched(
        "the tag radio with the MMU on",
        "src/feature/openprinttag/request_manager.cpp",
        "directive",
        "#if (HAS_MMU2() && !HAS_ANFC_FOR_MULTIPLE_TOOLS())",
        "SimPrinter._new_material in simulator/model.py",
        "d915a8eed6ae6179",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the tag reader with the MMU on",
        "src/feature/openprinttag/tool_tag_buddy.cpp",
        "function",
        "has_tool_openprinttag_reader",
        "SimPrinter._new_material in simulator/model.py",
        "ca43809fc54c58c2",
        UPSTREAM_7D8BF685,
    ),
    # Only tool 0 reads its UUIDs: the one-slot array's size isn't held. "The stored
    # parameters" holds the write.
    Watched(
        "the tag UUIDs' read",
        "src/common/filament.cpp",
        "statement",
        "i == 0 ? config_store().adhoc_filament_parameters_6.get(i)",
        "ModelInfo.holds_uuid and UUID_TOOL in simulator/model.py",
        "77c7f259a0c8a355",
        UPSTREAM_7D8BF685,
    ),
    # The MMU's filament menu has no plain Load.
    Watched(
        "the MMU's filament menu",
        "src/gui/screen_menu_filament_mmu.hpp",
        "statement",
        "using ScreenMenuFilamentMMU__ =",
        "SimPrinter._check_load in simulator/model.py",
        "b907808f273c2844",
        UPSTREAM_7D8BF685,
    ),
    # A runout with the MMU on is FINDA's, and names the selected slot or injects nothing.
    Watched(
        "the runout",
        "src/feature/filament_sensor/filament_sensors_handler.cpp",
        "function",
        "FilamentSensors::process_events",
        "SimPrinter.runout and _check_finda_runout in simulator/model.py",
        "0435ba7d6327d7f8",
        UPSTREAM_7D8BF685,
    ),
    # `M600` with no tool named and none selected does nothing.
    Watched(
        "the M600 with no tool",
        "src/marlin_stubs/pause/M600.cpp",
        "function",
        "M600_manual",
        "the color change with no slot selected in SimPrinter._print_step in simulator/model.py",
        "23d374077fddf0c9",
        UPSTREAM_7D8BF685,
    ),
    # A filament change given no type reloads the one the tool had: the stored type, else
    # the file's, else the one the last unload left.
    Watched(
        "the filament change",
        "src/marlin_stubs/pause/M600.cpp",
        "function",
        "M600_execute",
        "SimPrinter.load with no source, change_filament and _type_to_load in simulator/model.py",
        "e69d3671b0373194",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the filament change's type",
        "src/common/filament_tools.cpp",
        "function",
        "FilamentType::for_tool_heuristic",
        "SimPrinter._type_to_load, _flexible and vent_opens in simulator/model.py",
        "3de732fdc5d2fc6c",
        UPSTREAM_7D8BF685,
    ),
    # INDX docks the tool after a menu load, unless it resumes a print, and after every
    # menu unload.
    Watched(
        "the menu load",
        "src/marlin_stubs/pause/M701_2.cpp",
        "function",
        "filament_gcodes::M701_load",
        "IndxToolchanger.rest in simulator/feed.py",
        "6df797d4b6519cb5",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the menu unload",
        "src/marlin_stubs/pause/M701_2.cpp",
        "function",
        "filament_gcodes::M702_unload",
        "IndxToolchanger.rest in simulator/feed.py",
        "b0dd81c0b84bd2e6",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "Tune's Change filament",
        "src/gui/screen/screen_m600.cpp",
        "function",
        "MI_M600::click",
        "SimPrinter.change_filament and _check_change_filament in simulator/model.py",
        "c3da1d65dc0f9887",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU filament change's reload",
        "src/marlin_stubs/pause/pause.cpp",
        "function",
        "Pause::mmu_load_process",
        "SimPrinter._mmu_reload_steps in simulator/model.py",
        "96e209d63c1c2a8a",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the MMU spool join",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::tool_change_full",
        "SimPrinter._mmu_join in simulator/model.py",
        "221be9b97aae93e2",
        UPSTREAM_7D8BF685,
    ),
    # A `T` while the MMU connects goes ahead and waits for the MMU's answer.
    Watched(
        "the MMU's readiness wait",
        "lib/Marlin/Marlin/src/feature/prusa/MMU2/mmu2_mk4.cpp",
        "function",
        "MMU2::WaitForMMUReady",
        "SimPrinter._mmu_change in simulator/model.py: a T while the MMU connects",
        "21e2e2aaec06103b",
        UPSTREAM_7D8BF685,
    ),
    # A spool join on an MMU: no G-code tool mapped falls back to `M600`, and the MMU's
    # branch has no dialog, purge or restore.
    Watched(
        "the spool join",
        "lib/Marlin/Marlin/src/module/prusa/spool_join.cpp",
        "function",
        "SpoolJoin::do_join",
        "SimPrinter._mmu_join in simulator/model.py",
        "b92f5b6187f3791e",
        UPSTREAM_7D8BF685,
    ),
    # FINDA's sensor reads not initialized while the MMU connects.
    Watched(
        "FINDA's sensor",
        "src/feature/filament_sensor/filament_sensor_mmu.cpp",
        "function",
        "FSensorMMU::cycle",
        "SimPrinter._check_finda_runout (the Busy while the MMU connects) and"
        " SimPrinter._ask_mmu_unload (the question while it connects) in simulator/model.py",
        "ddbb10b71cb63b1f",
        UPSTREAM_7D8BF685,
    ),
    # With the MMU on, only its questions and errors read ATTENTION in a print.
    Watched(
        "the filament change's state in a print",
        "src/state/printer_state.cpp",
        "function",
        "load_unload_attention_while_printing",
        "SimPrinter._mmu_reloading in simulator/model.py: PRINTING while the MMU's reload runs",
        "50948269e679c31f",
        UPSTREAM_7D8BF685,
    ),
    # When PrusaLink shows a job: in PRINTING and PAUSED, and in ATTENTION only with the
    # print's or the preview's screen open, so never in BUSY. The status renderer and the
    # `/api/v1/job` handler both ask it. The handler's `if` has an `else`, so the whole
    # `/api/v1/` handler is watched, and it also trips on unrelated changes.
    Watched(
        "the job check",
        "src/state/printer_state.cpp",
        "function",
        "has_job",
        "JOB_STATES and SimPrinter.job_visible in simulator/model.py: no job in BUSY, as in the"
        " power-panic resume's RECOVER",
        "8104ed3d38c6f21a",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the status job",
        "lib/WUI/nhttp/status_renderer.cpp",
        "statement",
        "if (printer_state::has_job())",
        "status in simulator/prusalink.py, which writes the job only when"
        " SimPrinter.job_visible is true",
        "6abc56885c76ed8e",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the job endpoint",
        "lib/WUI/link_content/prusa_link_api_v1.cpp",
        "function",
        "PrusaLinkApiV1::accept",
        "job and _job_answer in simulator/prusalink.py: 204 when SimPrinter.job_visible is false",
        "67baa91f2a9b19cc",
        UPSTREAM_7D8BF685,
    ),
    # `M865` and what it calls: the type a line picks, the values it reads and skips, the
    # name it refuses, and the load. No line stops the job.
    Watched(
        "the M865 command",
        "src/marlin_stubs/M865.cpp",
        "function",
        "PrusaGcodeSuite::M865",
        "SetFilament and _set_filament in simulator/gcode.py, and _apply_filament and _edited"
        " in simulator/sync.py",
        "d6e5056810ff9507",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the filament rename rule",
        "src/common/filament_common.cpp",
        "function",
        "FilamentType::can_be_renamed_to",
        "rename_error in simulator/sync.py",
        "7c032d58905d9967",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the type's name lookup",
        "src/common/filament_common.cpp",
        "function",
        "FilamentType::from_name",
        "the S type in _apply_filament in simulator/sync.py: a build's preset by its exact name",
        "9e467b8d470fa857",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the type parameter",
        "src/common/filament.cpp",
        "function",
        "FilamentType::from_gcode_param",
        "the S type in _apply_filament in simulator/sync.py: # is the pending ad-hoc type",
        "7212cc1c9e31e0c8",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the M865 parameter split",
        "src/common/gcode/gcode_parser.cpp",
        "function",
        "GCodeParser2::parse",
        "_params in simulator/gcode.py: a line that doesn't parse is Rejected",
        "28c070d37691fbe3",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the M865 parameter value",
        "src/common/gcode/gcode_parser.cpp",
        "function",
        "GCodeParser2::parse_option_value",
        "_params and NAME_BUFFER in simulator/gcode.py: a value longer than its buffer doesn't"
        " read",
        "8e4e96cf005912a6",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "an M865 flag",
        "src/common/gcode/gcode_parser.cpp",
        "statement",
        "GCodeParser2::StoreOptionResult GCodeParser2::store_option_if_present(char key, bool"
        " &target)",
        "_flag in simulator/gcode.py",
        "8630c940fa99c0b6",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "an M865 integer",
        "src/common/gcode/gcode_parser.cpp",
        "statement",
        "GCodeParser2::StoreOptionResult GCodeParser2::store_option_if_present(char key,"
        " LargestInteger &target",
        "_integer in simulator/gcode.py",
        "577ef0a85a50f2d1",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the parser's error report",
        "src/common/gcode/gcode_parser_helper.cpp",
        "function",
        "GCodeParserHelper::report_error",
        "the values SetFilament leaves out without a word in simulator/gcode.py: M865's"
        " parser has no error callback",
        "fd4d474b1e6c92b3",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the command body",
        "src/common/gcode/gcode_basic_parser.cpp",
        "function",
        "GCodeBasicParser::parse",
        "the body _set_filament cuts at ; or *, and the space before the number that"
        " _command rejects for M865, in simulator/gcode.py",
        "abb8647555a4f328",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the color parameter",
        "src/common/utils/color.cpp",
        "function",
        "Color::from_string",
        "_color in simulator/gcode.py",
        "2312c69ed3d09ecc",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the UUID parameter",
        "src/module/utils/uuid/include/uuid/uuid_constexpr.hpp",
        "function",
        "UUID::from_string_constexpr",
        "_uuid in simulator/gcode.py",
        "5dd966a108fd2b1d",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the UUID buffer",
        "src/module/utils/uuid/include/uuid/uuid.hpp",
        "statement",
        "static constexpr size_t string_length",
        "_UUID_BUFFER in simulator/gcode.py",
        "36dc044a778f6da6",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the name buffer",
        "src/common/filament.hpp",
        "statement",
        "constexpr size_t filament_name_buffer_size",
        "NAME_BUFFER in simulator/gcode.py, one less than the size",
        "2304dffcc7be2608",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the stored parameters",
        "src/common/filament.cpp",
        "function",
        "FilamentType::set_parameters",
        "the bed kept in a byte in _edited, and the UUIDs only tool 0 keeps in _landed, in"
        " simulator/sync.py",
        "1f0953720efc5051",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the loaded type",
        "src/persistent_stores/store_instances/config_store/store_definition.cpp",
        "function",
        "CurrentStore::set_filament_type",
        "the load in _apply_filament in simulator/sync.py: the pending ad-hoc type becomes the"
        " tool's, and a type of none counts an unload",
        "1839c9b86521e073",
        UPSTREAM_7D8BF685,
    ),
    # Marlin runs a line whose command it doesn't know as nothing, and the print goes on.
    Watched(
        "Marlin's command letter",
        "lib/Marlin/Marlin/src/gcode/parser.cpp",
        "function",
        "GCodeParser::parse",
        "_RUN_LINE_NUMBER and _COMMAND in simulator/gcode.py: the line number skipped, and an"
        " uppercase G, M or T, spaces, then the number",
        "c0186090b4461db6",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the unknown command",
        "lib/Marlin/Marlin/src/gcode/parser.cpp",
        "function",
        "GCodeParser::unknown_command_error",
        "the Ignored lines in apply in simulator/sync.py: the job goes on",
        "b191705b6db6d965",
        UPSTREAM_7D8BF685,
    ),
    # The chamber vents at a print's start and end. `PrintInit` takes the highest chamber
    # target among the print's used tools, each by the type heuristic ("the filament
    # change's type" watches it), and hands it to the vent rule. The automatic move homes
    # if needed, moves the lever and parks, inside the server's loop. The stale state
    # PrusaLink reads meanwhile comes from `cycle` in `marlin_server.cpp`, which is too
    # broad to watch.
    Watched(
        "the print's vent target",
        "src/common/marlin_server.cpp",
        "statement",
        "GCodeInfo::getInstance().for_each_used_extruder(",
        "SimPrinter._move_vents in simulator/model.py: the print's tools, a sync job none",
        "64cf0af2eb433f69",
        UPSTREAM_B1043D68,
    ),
    Watched(
        "the vent rule",
        "src/feature/chamber/chamber.cpp",
        "function",
        "Chamber::manage_ventilation_state",
        "VENT_LIMIT in simulator/tool.py, and SimPrinter._move_vents in simulator/model.py:"
        " a move only when the vents must change, a warning under manual control",
        "58b37a6e76562172",
        UPSTREAM_B1043D68,
    ),
    Watched(
        "the vent move",
        "src/marlin_stubs/feature/automatic_chamber_vents/automatic_chamber_vents.cpp",
        "function",
        "execute_control",
        "the VENTS phase in simulator/model.py: a G28 if needed, the lever and a park",
        "b8ad6819adc28843",
        UPSTREAM_B1043D68,
    ),
    Watched(
        "the vents after a print",
        "src/feature/chamber/chamber.cpp",
        "function",
        "Chamber::close_vents_after_print",
        "SimPrinter._end_of_print in simulator/model.py: automatic control closes open vents",
        "3054cd415cb3b2f9",
        UPSTREAM_B1043D68,
    ),
    Watched(
        "the Core One vent default",
        "src/common/printer_variant/coreone.cpp",
        "statement",
        "constexpr EnumArray<PrinterVariant, Features, PrinterVariant::_cnt> variant_features",
        "ModelInfo.vents in simulator/model.py: the Core One's base variant is manual",
        "b701f20dca60e125",
        UPSTREAM_B1043D68,
    ),
    Watched(
        "the Core One factory-reset variant",
        "src/common/printer_variant/coreone.hpp",
        "statement",
        "static constexpr PrinterVariant printer_variant_after_factory_reset",
        "ModelInfo.vents in simulator/model.py: a fresh or reset Core One is plus_gen2, automatic",
        "13cf67c760ed02fe",
        UPSTREAM_B1043D68,
    ),
    Watched(
        "the Core One vent migration",
        "src/persistent_stores/store_instances/config_store/store_definition.cpp",
        "statement",
        "if (should_migrate<5>())",
        "ModelInfo.vents in simulator/model.py: an upgraded Core One is manual",
        "7abe963364177aa3",
        UPSTREAM_B1043D68,
    ),
    Watched(
        "the Core One L vent default",
        "src/common/printer_variant/coreonel.cpp",
        "statement",
        "constexpr EnumArray<PrinterVariant, Features, PrinterVariant::_cnt> variant_features",
        "ModelInfo.vents in simulator/model.py: automatic on the Core One L builds",
        "59a94c1eb0a8994a",
        UPSTREAM_B1043D68,
    ),
    # The tag load (F4). The autoload's order: the load to the gears, then the tag's preheat
    # with no question when the tag's hash came with the command, then the autoload's own
    # load, which waits for the temperature with no Continue and no move to the purge.
    Watched(
        "the autoload",
        "src/marlin_stubs/pause/M1700_1_parse.cpp",
        "function",
        "PrusaGcodeSuite::M1701",
        "SimPrinter._autoload_steps in simulator/model.py",
        "cba724dea7d5da24",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the load's start",
        "src/marlin_stubs/pause/pause.cpp",
        "function",
        "Pause::load_start_process",
        "SimPrinter._autoload_steps in simulator/model.py: the assisted insertion when the"
        " extruder's sensor reads none, and the autoload's wait with no Continue",
        "d25bb7f10954d200",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the assisted insertion",
        "src/marlin_stubs/pause/pause.cpp",
        "function",
        "Pause::assist_insertion_process",
        "the ASSIST step in SimPrinter._autoload_steps in simulator/model.py, and UNSENSED in"
        " simulator/tool.py",
        "934be36a34a0577b",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the tag's UUIDs",
        "src/feature/openprinttag/data_utils.cpp",
        "function",
        "UUIDInfo::UUIDInfo",
        "_tag_uuids and the namespaces in simulator/model.py",
        "46f6996c7b9ea50e",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the tag's amounts",
        "src/feature/openprinttag/data_utils.cpp",
        "function",
        "AmountsInfo::AmountsInfo",
        "TagAmounts in simulator/tool.py: grams per millimeter from the density",
        "eaec07c4c7173de6",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the tag's report",
        "src/feature/openprinttag/filament_usage_tracker/filament_usage_tracker.cpp",
        "function",
        "FilamentUsageTracker::filament_report",
        "TagAmounts.remaining in simulator/tool.py and _tag in simulator/prusalink.py",
        "ba9a1811d9dc9375",
        UPSTREAM_7D8BF685,
    ),
    Watched(
        "the tracker's base",
        "src/feature/openprinttag/filament_usage_tracker/filament_usage_tracker.cpp",
        "function",
        "FilamentUsageTracker::step",
        "SimTool.clear_type in simulator/tool.py and _read_tag and boot in simulator/model.py",
        "fec1d321e53fff8b",
        UPSTREAM_7D8BF685,
    ),
    # When a load's moves count. The tracker counts a move when it's planned ("the counted E
    # move"); these say when the pause plans each move.
    Watched(
        "the pause's E move",
        "src/marlin_stubs/pause/pause.cpp",
        "function",
        "Pause::do_e_move_notify_progress",
        "LoadStep.planned in simulator/tool.py, and SimPrinter._plan in simulator/model.py:"
        " one move, planned whole, after a stored auto-retracted distance is fed back"
        " (PAUSE_MOVES and FEED_BACK_STEP)",
        "8f733a086b159b59",
        UPSTREAM_7D9A6F1E,
    ),
    Watched(
        "the load's purge",
        "src/marlin_stubs/pause/pause.cpp",
        "function",
        "Pause::standard_purge_sequence",
        "SimPrinter._purge_steps in simulator/model.py: the purge as one planned move, then"
        " the retract planned once it has run",
        "5c28782f4e9a19c1",
        UPSTREAM_7D9A6F1E,
    ),
    Watched(
        "the ramming's one pass",
        "src/feature/ramming/ramming_sequence.cpp",
        "function",
        "RammingSequence::execute",
        "SimPrinter._ram_steps in simulator/model.py: every move planned before any runs"
        " (with_next)",
        "630c53b54df4bdf0",
        UPSTREAM_7D9A6F1E,
    ),
    Watched(
        "the load's end",
        "src/marlin_stubs/pause/pause.cpp",
        "function",
        "Pause::load_finalize_process",
        "SimPrinter._prime_steps in simulator/model.py: a print's prime and retract planned"
        " together; and the auto-retract after a load outside a print in _purge_steps",
        "f6d4fce2255617e0",
        UPSTREAM_7D9A6F1E,
    ),
)


@dataclass(frozen=True)
class Change:
    watched: Watched
    now: str  # the region's fingerprint now
    commit: str  # the full hash of the commit checked

    def __str__(self) -> str:
        w = self.watched
        if self.commit == w.commit:
            return (
                f"{w.name} in {w.path} has fingerprint {self.now} at {_short(w.commit)}, its"
                f" recorded commit, not {w.fingerprint}: the recorded fingerprint is wrong; check"
                f" {w.copy}"
            )
        return (
            f"{w.name} in {w.path} changed since {_short(w.commit)}: check {w.copy} against"
            f" the diff, then record fingerprint {self.now} and commit {self.commit}\n"
            f"    in a firmware checkout, after git fetch if it lacks {_short(self.commit)}:"
            f" git diff {_short(w.commit)}..{_short(self.commit)} -- {w.path}"
        )


def _short(commit: str) -> str:
    return commit[:12]


def changes(source: Source, watched: Iterable[Watched] = WATCHED) -> list[Change]:
    """Return each watched region whose fingerprint isn't the recorded one."""
    text = functools.cache(source.read)
    found = []
    for w in watched:
        now = fingerprint(region(text(w.path), w))
        if now != w.fingerprint:
            found.append(Change(w, now, source.commit))
    return found


def fingerprint(region: str) -> str:
    """Return the first 16 hex digits of the SHA-256 of `region` with its whitespace
    runs made single spaces. `region` is already free of comments."""
    normal = " ".join(region.split())
    return hashlib.sha256(normal.encode()).hexdigest()[:16]


def region(text: str, watched: Watched) -> str:
    """Return the text of `watched`'s region in its file's `text`, without comments."""
    try:
        if watched.kind == "cmake":
            return _cmake(_strip_cmake_comments(text), watched.anchor)
        text = read._strip_comments(text)
        if watched.kind == "function":
            return _function(text, watched.anchor)
        if watched.kind == "statement":
            return _statement(text, watched.anchor)
        return _directive(text, watched.anchor)
    except ValueError as e:
        raise Unreadable(watched.path, f"{e}, for {watched.name}") from None


def _function(text: str, name: str) -> str:
    masked = _mask_literals(text)
    parts = (re.escape(p) for p in name.split("::"))
    head = re.compile(r"(?<![\w:.>~])" + r"\s*::\s*".join(parts) + r"\s*\(")
    # Between the parameters and the body only qualifiers such as `const` may stand, so a
    # call such as `if (name(x)) {` isn't taken for the definition.
    qualifiers = re.compile(r"[\w\s:&*<>,]*\{")
    found = []
    for m in head.finditer(masked):
        body = qualifiers.match(masked, _closing(masked, m.end() - 1, "(", ")"))
        if body:
            found.append((m.start(), body.end() - 1))
    if len(found) != 1:
        raise ValueError(f"{len(found)} definitions of {name}")
    start, brace = found[0]
    start = masked.rfind("\n", 0, start) + 1
    return text[start : _closing(masked, brace, "{", "}")]


def _statement(text: str, anchor: str) -> str:
    masked = _mask_literals(text)
    starts, offset = [], 0
    for line in masked.splitlines(keepends=True):
        if _starts(" ".join(line.split()), anchor):
            starts.append(offset + len(line) - len(line.lstrip()))
        offset += len(line)
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} lines start {anchor}")
    depth = 0
    for i in range(starts[0], len(masked)):
        c = masked[i]
        depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(c, 0)
        if depth == 0 and c in ";{":
            end = i + 1 if c == ";" else _closing(masked, i, "{", "}")
            # An `else` belongs to the statement, and the region would leave it out. One
            # can follow preprocessor lines.
            if re.match(r"(?:\s*#(?:\\\n|[^\n])*)*\s*else(?!\w)", masked[end:]):
                raise ValueError(f"{anchor} has an else")
            return text[starts[0] : end]
    raise ValueError(f"{anchor} isn't closed")


def _closing(text: str, start: int, opening: str, closing: str) -> int:
    """Return the index just past the `closing` that matches the `opening` at `start`."""
    depth = 0
    for i in range(start, len(text)):
        depth += {opening: 1, closing: -1}.get(text[i], 0)
        if depth == 0:
            return i + 1
    raise ValueError(f"unbalanced {opening}{closing}")


# A string or character literal. A digit separator, as in `8'000`, follows a word character.
_LITERAL = re.compile(r'"(?:[^"\\\n]|\\.)*"|(?<![\w\'])\'(?:[^\'\\\n]|\\.)+\'')


def _mask_literals(text: str) -> str:
    """Blank the inside of each literal, keeping every index, so its braces don't count."""
    return _LITERAL.sub(lambda m: m.group()[0] + " " * (len(m.group()) - 2) + m.group()[0], text)


_BRANCH = re.compile(r"#\s*(if|ifdef|ifndef|elif|else|endif)\b")


def _directive(text: str, anchor: str) -> str:
    lines = text.replace("\\\n", " ").splitlines()
    starts = [i for i, line in enumerate(lines) if _starts(_directive_text(line), anchor)]
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} lines start {anchor}")
    first = starts[0]
    kind = _BRANCH.match(lines[first].strip())
    if not kind or kind.group(1) == "endif":
        return lines[first]
    depth = 0
    for i in range(first + 1, len(lines)):
        m = _BRANCH.match(lines[i].strip())
        if not m:
            continue
        if m.group(1).startswith("if"):
            depth += 1
        elif depth:
            depth -= m.group(1) == "endif"
        else:
            return "\n".join(lines[first:i])
    raise ValueError(f"{anchor} isn't closed")


def _directive_text(line: str) -> str:
    return re.sub(r"^#\s*", "#", " ".join(line.split()))


def _starts(statement: str, anchor: str) -> bool:
    return re.match(re.escape(anchor) + r"(?!\w)", statement) is not None


def _cmake(text: str, anchor: str) -> str:
    commands = list(read._cmake_commands(text))
    statements = [f"{name}({' '.join(args.split())})" for name, args, _ in commands]
    starts = [i for i, s in enumerate(statements) if _starts(s, anchor)]
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} commands start {anchor}")
    first = last = starts[0]
    if commands[first][0] == "if":
        depth = 0
        for last in range(first, len(commands)):
            depth += {"if": 1, "endif": -1}.get(commands[last][0], 0)
            if depth == 0:
                break
        else:
            raise ValueError(f"{anchor} isn't closed")
    _, args, line = commands[last]
    lines = text.splitlines()
    return "\n".join(lines[commands[first][2] - 1 : line + args.count("\n")])


def _strip_cmake_comments(text: str) -> str:
    return re.sub(r'("(?:[^"\\]|\\.)*")|#[^\n]*', lambda m: m.group(1) or "", text)
