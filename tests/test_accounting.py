import json
from dataclasses import fields, replace

import pytest

from spoolman_prusalink import events as ev
from spoolman_prusalink.accounting import (
    FIRST_EXTRUSION_MM,
    Charge,
    Provisional,
    Result,
    SwapFlag,
    ToolState,
    resolve_assignment,
    violations,
)
from spoolman_prusalink.accounting import account as _account
from spoolman_prusalink.accounting import hold_deleted as _hold_deleted
from spoolman_prusalink.events import EventKind, Report
from spoolman_prusalink.models import Material, ToolReading
from spoolman_prusalink.tags import TagOwner

# What the printer reports for the PLA preset, which `spool()` writes.
PLA_TEMPS = {"nozzle_temperature": 215, "preheat_temperature": 170, "bed_temperature": 60}

BOOT = 111
PLA = Material("PLA", "#73737b", **PLA_TEMPS)


def account(state, *args, **kwargs) -> Result:
    """Call `account()`, and check that a legal state in gives a legal state out."""
    assert violations(state) == [], state
    res = _account(state, *args, **kwargs)
    assert violations(res.state) == [], res.state
    return res


def hold_deleted(state, *args, **kwargs) -> ToolState:
    """Call `hold_deleted()`, and check that a legal state in gives a legal state out."""
    assert violations(state) == [], state
    state = _hold_deleted(state, *args, **kwargs)
    assert violations(state) == [], state
    return state


def r(extruded, material=PLA, unloads=0, at_unload=0):
    """A reading from firmware with the unload fields."""
    return ToolReading(0, extruded, material, unloads, at_unload)


def loc(*ids):
    return list(ids)


def run(steps, state=None, matches=lambda _id: False):
    """Apply (boot_id, reading, location_ids[, job_id[, printing]]) steps.

    Returns all charges, all event kinds, and the final state.
    """
    state = state or ToolState()
    charges, kinds = [], []
    for step in steps:
        boot, reading, ids, *rest = step
        job = rest[0] if rest else None
        printing = len(rest) > 1 and rest[1]
        res = account(state, boot, reading, ids, job, matches, printing=printing)
        charges += res.charges
        kinds += [e.kind for e in res.events]
        state = res.state
    return charges, kinds, state


# Counters


def test_first_poll_sets_baseline_without_charging():
    charges, kinds, state = run([(BOOT, r(4310), loc(7))])
    assert charges == []
    assert kinds == [EventKind.BASELINE]
    assert (state.charged, state.active, state.assigned) == (4310, 7, 7)


def test_steady_printing_charges_deltas():
    charges, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(150), loc(7)),
            (BOOT, r(150), loc(7)),
            (BOOT, r(400), loc(7)),
        ]
    )
    assert charges == [Charge(7, 50, "extruded"), Charge(7, 250, "extruded")]
    assert state.charged == 400


def test_reboot_restarts_from_zero_not_unknown():
    charges, _, state = run(
        [
            (BOOT, r(1000), loc(7)),
            (BOOT, r(1200), loc(7)),
            (222, r(30), loc(7)),
        ]
    )
    assert charges == [Charge(7, 200, "extruded"), Charge(7, 30, "extruded")]
    assert (state.boot_id, state.charged) == (222, 30)


def test_resumed_job_after_reboot_is_not_a_print_start():
    # Power loss mid-print with an unconfirmed swap open, then a power-panic resume
    # that keeps the job ID.
    _, kinds, state = run(
        [
            (BOOT, r(1000), loc(7), 131),
            (BOOT, r(1100, unloads=1, at_unload=1050), loc(7), 131),
            (222, r(40), loc(7), 131),
        ]
    )
    assert EventKind.SWAP_ASSUMED not in kinds
    assert state.swap is not None and state.job_id == 131


def test_reboot_resets_unload_count():
    _, _, state = run(
        [
            (BOOT, r(100, unloads=3, at_unload=50), loc(7)),
            (222, r(10), loc(7)),
        ]
    )
    assert state.unload_count == 0


def test_reboot_and_unload_in_same_poll():
    charges, _, state = run(
        [
            (BOOT, r(5000), loc(7)),
            (222, r(300, unloads=1, at_unload=100), loc(7, 8)),
        ]
    )
    assert charges == [Charge(7, 100, "before unload"), Charge(8, 200, "extruded")]
    assert (state.unload_count, state.boot_id, state.active) == (1, 222, 8)


def test_usage_held_over_reboot_goes_to_the_active_spool_at_an_unload_in_the_same_poll():
    # Usage held while the tool reported no filament, then a reboot and an unload in one
    # poll: the held usage came before the unload, so the outgoing spool takes it.
    charges, kinds, state = run(
        [
            (BOOT, r(5000), loc(7)),
            (BOOT, r(5200, material=None), loc(7)),
            (222, r(300, unloads=1, at_unload=100), loc(7, 8)),
        ]
    )
    assert charges == [
        Charge(7, 200, "held before the printer restarted"),
        Charge(7, 100, "before unload"),
        Charge(8, 200, "extruded"),
    ]
    assert EventKind.HELD_CHARGED in kinds
    assert (state.active, state.held_mm, state.evict) == (8, 0, (7,))


# Usage on an empty tool (C7, BF24)


def test_a_print_on_an_empty_tool_reports_its_usage_lost():
    res = account(
        run([(BOOT, r(100), loc(7))])[2], BOOT, r(150, material=None), loc(7), 42, printing=True
    )
    assert res.charges == [] and res.events == [ev.LostEmpty(50)]
    assert (res.state.charged, res.state.printed_empty) == (150, True)
    # The load that follows the print, with no job, is held as before and charged alone.
    charges, kinds, state = run(
        [
            (BOOT, r(150, material=None), loc(7)),
            (BOOT, r(170, material=None), loc(7)),
            (BOOT, r(200), loc(7)),
        ],
        res.state,
    )
    assert kinds == [EventKind.HOLD_EMPTY]
    assert charges == [Charge(7, 50, "extruded")] and not state.printed_empty


def test_an_empty_tool_with_no_print_holds_its_usage():
    _, _, state = run([(BOOT, r(100), loc(7))])
    for job, printing in ((None, False), (42, False)):
        res = account(state, BOOT, r(150, material=None), loc(7), job, printing=printing)
        assert res.charges == [] and res.events == [ev.HoldEmpty()]
        assert (res.state.charged, res.state.printed_empty) == (100, False)


def test_a_print_on_an_empty_tool_drops_the_usage_held_before_it():
    # `charged` is one watermark: usage held at an earlier poll of the empty tool goes
    # with the print's.
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(130, material=None), loc(7)),
            (BOOT, r(180, material=None), loc(7), 42, True),
        ]
    )
    assert charges == []
    assert kinds == [EventKind.BASELINE, EventKind.HOLD_EMPTY, EventKind.LOST_EMPTY]
    assert state.charged == 180


def test_a_print_on_an_empty_tool_keeps_usage_held_over_a_reboot():
    # The held usage was counted at the earlier boot, before the print reached the tool:
    # only the usage since the boot is lost, and the held usage still waits for a spool.
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc()),
            (BOOT, r(130, material=None), loc()),
            (222, r(40, material=None), loc(), 42, True),
        ]
    )
    assert charges == [] and state.held_mm == 30
    assert kinds[-3:] == [EventKind.REBOOT, EventKind.LOST_EMPTY, EventKind.HOLD_EMPTY]
    charges, _, _ = run([(222, r(60), loc(7))], state)
    assert charges == [
        Charge(7, 30, "held before the printer restarted"),
        Charge(7, 20, "extruded"),
    ]


def test_the_tail_of_a_print_on_an_empty_tool_is_lost_at_the_next_poll():
    # The usage between the last poll of the print and its end is first seen with no job.
    _, _, state = run([(BOOT, r(100), loc(7)), (BOOT, r(150, material=None), loc(7), 42, True)])
    res = account(state, BOOT, r(170, material=None), loc(7))
    assert res.charges == [] and res.events == [ev.LostEmpty(20)]
    assert (res.state.charged, res.state.printed_empty) == (170, False)
    # Only the one poll after the print: later usage is held.
    res = account(res.state, BOOT, r(190, material=None), loc(7))
    assert res.events == [ev.HoldEmpty()] and res.state.charged == 170


def test_the_tail_rule_waits_for_the_job_to_end():
    # A question in the print, such as a filament change: the usage may be a reload's
    # feed, so it's held, and the tail rule is over.
    _, _, printed = run([(BOOT, r(100), loc(7)), (BOOT, r(150, material=None), loc(7), 42, True)])
    res = account(printed, BOOT, r(170, material=None), loc(7), 42)
    assert res.events == [ev.HoldEmpty()]
    assert (res.state.charged, res.state.printed_empty) == (150, False)


def test_the_tail_rule_ends_with_filament_or_a_reboot():
    _, _, printed = run([(BOOT, r(100), loc(7)), (BOOT, r(150, material=None), loc(7), 42, True)])
    assert printed.printed_empty
    # Filament reported: the usage is charged, as before.
    res = account(printed, BOOT, r(170), loc(7))
    assert res.charges == [Charge(7, 20, "extruded")] and not res.state.printed_empty
    # A reboot drops the tail with the counter, so usage since the boot is held.
    res = account(printed, 222, r(20, material=None), loc(7))
    assert res.events == [ev.Reboot(BOOT, 222, 0), ev.HoldEmpty()]
    assert not res.state.printed_empty


def test_the_tail_flag_needs_the_tool_to_count_in_the_print():
    # A print on an empty tool that hasn't counted on it: no flag, so no tail. The usage
    # first seen after the print is held for the next spool, as a load's feed is.
    _, _, idle = run([(BOOT, r(100), loc(7)), (BOOT, r(100, material=None), loc(7), 42, True)])
    assert not idle.printed_empty and idle.charged == 100
    res = account(idle, BOOT, r(120, material=None), loc(7))
    assert res.events == [ev.HoldEmpty()] and res.state.charged == 100
    # The tool counts: the flag is set, and it stays through a printing poll that counts
    # nothing more.
    counted = account(idle, BOOT, r(110, material=None), loc(7), 42, printing=True).state
    assert counted.printed_empty
    res = account(counted, BOOT, r(110, material=None), loc(7), 42, printing=True)
    assert res.events == [] and res.state.printed_empty
    # The tail after it is still lost.
    res = account(res.state, BOOT, r(130, material=None), loc(7))
    assert res.events == [ev.LostEmpty(20)] and not res.state.printed_empty


def test_a_reboot_poll_sets_the_tail_flag_only_if_the_tool_counted_since_the_boot():
    # A power-panic resume first polled while it prints: the counters restart at 0, so a
    # tool the print doesn't use reads 0 and printed nothing.
    _, _, state = run([(BOOT, r(100), loc(7)), (BOOT, r(100, material=None), loc(7), 42, True)])
    res = account(state, 222, r(0, material=None), loc(7), 42, printing=True)
    assert not res.state.printed_empty
    res = account(state, 222, r(15, material=None), loc(7), 42, printing=True)
    assert res.state.printed_empty


def test_the_tail_flag_is_set_and_kept_by_an_ambiguous_poll():
    # A skipped poll that's still printing on the empty tool sets the flag when the tool
    # counted, and its usage, held by the skip, goes with the tail.
    _, _, state = run([(BOOT, r(100), loc(7)), (BOOT, r(100, material=None), loc(7), 42, True)])
    res = account(state, BOOT, r(130, material=None), loc(7, 8, 9), 42, printing=True)
    assert res.skipped and res.state.printed_empty
    kept = account(res.state, BOOT, r(130, material=None), loc(7, 8, 9), 42, printing=True)
    assert kept.skipped and kept.state.printed_empty
    res = account(kept.state, BOOT, r(150, material=None), loc(7))
    assert res.events == [ev.LostEmpty(50)]
    # A skipped poll that counted nothing in the print leaves it unset.
    res = account(state, BOOT, r(100, material=None), loc(7, 8, 9), 42, printing=True)
    assert res.skipped and not res.state.printed_empty
    # A skipped poll with no print clears it.
    res = account(kept.state, BOOT, r(130, material=None), loc(7, 8, 9))
    assert res.skipped and not res.state.printed_empty


def test_held_usage_on_an_idle_empty_tool_survives_a_print_on_another_tool():
    # A toolchanger: a menu load on this tool stopped before the type appeared, 100 -> 120
    # with no material. A print on another tool makes `printing` true for every tool, but
    # this tool's counter doesn't move, so it printed nothing and its usage stays held.
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(120, material=None), loc(7)),
            (BOOT, r(120, material=None), loc(7), 42, True),
            (BOOT, r(120, material=None), loc(7), 42, True),
            (BOOT, r(120, material=None), loc(7)),  # the print has ended
        ]
    )
    assert EventKind.LOST_EMPTY not in kinds
    assert charges == [] and state.charged == 100
    # The load finishes: the held feed goes to the spool with the rest.
    charges, _, _ = run([(BOOT, r(160), loc(7))], state)
    assert charges == [Charge(7, 60, "extruded")]


def test_held_usage_goes_with_a_print_that_counts_on_the_tool():
    # One watermark: once this tool counts during the print, the usage held before goes
    # with the print's.
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(120, material=None), loc(7)),
            (BOOT, r(120, material=None), loc(7), 42, True),
            (BOOT, r(130, material=None), loc(7), 42, True),
        ]
    )
    assert kinds[-1] is EventKind.LOST_EMPTY and state.charged == 130


def test_a_print_with_filament_leaves_no_tail():
    # The print had filament in the tool. The poll after it, with no job, sees an unload
    # and the start of a load (S1): that feed is held for the spool loaded, not lost.
    _, _, state = run([(BOOT, r(100), loc(7)), (BOOT, r(150), loc(7), 42, True)])
    assert not state.printed_empty
    res = account(state, BOOT, r(200, material=None, unloads=1, at_unload=180), loc(7))
    assert EventKind.LOST_EMPTY not in [e.kind for e in res.events]
    assert res.events[-1] == ev.HoldEmpty() and res.state.charged == 180


def test_a_first_poll_on_an_empty_tool_in_a_print_leaves_the_tail_flag_unset():
    # With no last counter, the bridge can't tell whether the tool counted in the print.
    res = account(ToolState(), BOOT, r(100, material=None), loc(7), 42, printing=True)
    assert not res.state.printed_empty and res.state.charged == 100
    res = account(res.state, BOOT, r(120, material=None), loc(7))
    assert res.events == [ev.HoldEmpty()]


def test_counter_going_backwards_resyncs():
    res = account(ToolState(BOOT, 500, 0, 7, 7), BOOT, r(400), loc(7))
    assert res.charges == []
    assert res.state.charged == 400
    assert EventKind.COUNTER_ANOMALY in [e.kind for e in res.events]


def test_bad_extruded_at_unload_is_clamped():
    res = account(ToolState(BOOT, 500, 0, 7, 7), BOOT, r(900, unloads=1, at_unload=2000), loc(7))
    assert EventKind.COUNTER_ANOMALY in [e.kind for e in res.events]
    assert sum(c.mm for c in res.charges) == 400


def test_multiple_unloads_between_polls():
    charges, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(900, unloads=3, at_unload=800), loc(8)),
        ]
    )
    assert charges == [Charge(7, 700, "before unload"), Charge(8, 100, "extruded")]
    assert state.unload_count == 3


# Spoolman first: staged swaps


def test_staged_swap_keeps_charging_old_spool_until_unload():
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(200), loc(7, 8)),  # spool 8 scanned into the location
            (BOOT, r(300), loc(7, 8)),
            (BOOT, r(420, material=None, unloads=1, at_unload=350), loc(7, 8)),  # unloaded
            (BOOT, r(536, unloads=1, at_unload=350), loc(7, 8)),  # spool 8 loaded
        ]
    )
    assert charges == [
        Charge(7, 100, "extruded"),
        Charge(7, 100, "extruded"),
        Charge(7, 50, "before unload"),
        Charge(8, 186, "extruded"),
    ]
    assert kinds.count(EventKind.SWAP_STAGED) == 1
    assert EventKind.SWAP_COMMITTED in kinds
    assert (state.active, state.assigned, state.evict) == (8, 8, (7,))


def test_evicted_spool_is_ignored_then_forgotten():
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc(7, 8)),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7, 8)),
            (BOOT, r(300, unloads=1, at_unload=100), loc(7, 8)),  # 7 still in the location
        ]
    )
    assert EventKind.AMBIGUOUS not in kinds
    assert (state.active, state.evict) == (8, (7,))
    _, _, state = run([(BOOT, r(300, unloads=1, at_unload=100), loc(8))], state)
    assert state.evict == ()


def test_second_swap_keeps_the_first_eviction_pending():
    # Evictions never happen (set_location keeps failing).
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc(7, 8)),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7, 8)),  # 7 -> 8
            (BOOT, r(300, unloads=1, at_unload=100), loc(7, 8, 9)),  # 9 staged
            (BOOT, r(400, unloads=2, at_unload=300), loc(7, 8, 9)),  # 8 -> 9
            (BOOT, r(500, unloads=2, at_unload=300), loc(7, 8, 9)),
        ]
    )
    assert kinds.count(EventKind.SWAP_STAGED) == 2
    assert EventKind.AMBIGUOUS not in kinds
    assert (state.active, state.assigned, state.evict) == (9, 9, (7, 8))
    assert charges[-1] == Charge(9, 100, "extruded")
    _, _, state = run([(BOOT, r(500, unloads=2, at_unload=300), loc(8, 9))], state)
    assert state.evict == (8,)


def test_old_spool_moved_out_first_then_new_staged():
    # The user moves the old spool out, then scans the new one in, before unloading.
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(150), loc()),
            (BOOT, r(200), loc(8)),
            (BOOT, r(260, unloads=1, at_unload=230), loc(8)),
        ]
    )
    assert charges == [
        Charge(7, 50, "extruded"),
        Charge(7, 50, "extruded"),
        Charge(7, 30, "before unload"),
        Charge(8, 30, "extruded"),
    ]
    assert kinds.count(EventKind.SWAP_STAGED) == 1
    assert kinds.count(EventKind.ACTIVE_UNASSIGNED) == 1
    assert (state.active, state.evict) == (8, ())


def test_spool_moved_out_with_no_replacement_is_not_staging():
    _, _, state = run([(BOOT, r(100), loc(7))])
    res = account(state, BOOT, r(150), loc())
    assert res.events == [ev.ActiveUnassigned(7)]
    res = account(res.state, BOOT, r(200), loc())
    assert res.events == []
    # A print starts: no spool is staged, so there's nothing to warn about.
    res = account(res.state, BOOT, r(200), loc(), 42)
    res = account(res.state, BOOT, r(250), loc(), 42)
    assert res.events == [] and res.state.notice is None
    res = account(res.state, BOOT, r(260), loc(7), 42)
    assert res.events == [ev.ActiveReassigned(7)]
    assert res.charges == [Charge(7, 10, "extruded")]


def emptied_after_staging(*steps):
    """Spool 7 active; the location goes through `steps`, then empties."""
    _, _, state = run([(BOOT, r(100), loc(7))])
    for ids in steps:
        state = account(state, BOOT, r(100), ids).state
    assert state.assigned == 8
    return account(state, BOOT, r(150), loc())


STAGED_8_LEFT = [ev.StagingCancelled(staged=8, active=7), ev.ActiveUnassigned(7, staged_left=True)]


def test_staged_spool_leaving_an_emptied_location_is_reported():
    # Spool 7 is moved out, spool 8 in, then spool 8 out again.
    res = emptied_after_staging(loc(), loc(8))
    assert res.events == STAGED_8_LEFT
    assert res.charges == [Charge(7, 50, "extruded")]


def test_both_spools_leaving_the_location_is_reported():
    res = emptied_after_staging(loc(7, 8))
    assert res.events == STAGED_8_LEFT
    res = account(res.state, BOOT, r(160), loc(7))
    assert res.events == [ev.ActiveReassigned(7)]


def test_unload_after_the_location_empties_holds_usage():
    # S10: the spool stays active until the unload, then usage is held as unassigned.
    _, _, state = run([(BOOT, r(100), loc(7)), (BOOT, r(150), loc())])
    res = account(state, BOOT, r(200, unloads=1, at_unload=180), loc())
    assert res.events == [
        ev.Unload(unloads=1, mm=30, spool=7),
        ev.UnloadedUnassigned(7),
        ev.HoldUnassigned(),
    ]
    assert res.state.active is None
    # S6: the next unload with nothing assigned reports the usage before it lost.
    res = account(res.state, BOOT, r(300, unloads=2, at_unload=250), loc())
    assert res.events == [
        ev.Unload(unloads=1, mm=70, spool=None),
        ev.LostUnassigned(70),
        ev.HoldUnassigned(),
    ]
    res = account(res.state, BOOT, r(320, unloads=2, at_unload=250), loc(8))
    assert res.events == [ev.AssignmentChanged(8)]
    assert res.charges == [Charge(8, 70, "extruded")]


def test_usage_held_over_a_reboot_is_reported_each_poll_until_assigned():
    # The hold note lasts as long as the hold, with or without new usage.
    _, _, state = run([(BOOT, r(100), loc(7)), (BOOT, r(150), loc())])
    res = account(state, BOOT, r(200, unloads=1, at_unload=180), loc())
    for reading in (r(0), r(0)):
        res = account(res.state, BOOT + 1, reading, loc())
        assert ev.HoldUnassigned() in res.events
    res = account(res.state, BOOT + 1, r(0, material=None), loc())
    assert [e.kind for e in res.events] == [EventKind.HOLD_EMPTY]
    assert res.state.held_mm == 20


def test_spool_removed_from_location_stays_active_until_unload():
    charges, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(200), loc()),
            (BOOT, r(260, material=None, unloads=1, at_unload=230), loc()),
            (BOOT, r(300, material=None, unloads=1, at_unload=230), loc()),
        ]
    )
    assert charges == [Charge(7, 100, "extruded"), Charge(7, 30, "before unload")]
    assert state.active is None and state.charged == 230


def test_correction_by_uuid_switches_immediately():
    charges, kinds, state = run(
        [(BOOT, r(100), loc(7)), (BOOT, r(150), loc(7, 9)), (BOOT, r(180), loc(7, 9))],
        matches=lambda spool_id: spool_id == 9,
    )
    assert EventKind.CORRECTION in kinds
    assert charges == [Charge(9, 50, "extruded"), Charge(9, 30, "extruded")]
    assert (state.active, state.evict) == (9, (7,))


PROVISIONAL_ON_7 = [
    (BOOT, r(100), loc(7), None),
    (BOOT, r(200, unloads=1, at_unload=100), loc(7), None),
    (BOOT, r(200, unloads=1, at_unload=100), loc(7), 42),
    (BOOT, r(300, unloads=1, at_unload=100), loc(7), 42),
]


def test_correction_moves_a_provisional_charge_like_a_claim():
    # The reloaded spool was assumed at the print start, then the printer reports the
    # staged spool's UUID: that settles which spool went in, so the usage since the
    # unload moves to spool 9, as a claim would move it.
    _, _, state = run(PROVISIONAL_ON_7)
    assert state.provisional == Provisional(7, 200, 42)
    res = account(state, BOOT, r(350, unloads=1, at_unload=100), loc(7, 9), 42, lambda i: i == 9)
    assert res.events == [
        ev.Correction(9, from_spool=7, moved=((7, 200),), since="unload"),
    ]
    assert res.charges == [
        Charge(9, 200, "corrected usage since load"),
        Charge(7, -200, "moved to corrected spool"),
        Charge(9, 50, "extruded"),
    ]
    assert not res.claimed
    s = res.state
    assert (s.active, s.assigned, s.evict, s.provisional) == (9, 9, (7,), None)
    assert s.since_load == {7: 0, 9: 250}
    assert res.resync


def test_correction_of_a_provisional_charge_with_the_old_spool_moved_out():
    _, _, state = run(PROVISIONAL_ON_7)
    res = account(state, BOOT, r(300, unloads=1, at_unload=100), loc(9), 42, lambda i: i == 9)
    assert res.charges == [
        Charge(9, 200, "corrected usage since load"),
        Charge(7, -200, "moved to corrected spool"),
    ]
    assert (res.state.active, res.state.assigned, res.state.evict) == (9, 9, ())
    assert res.state.provisional is None


def test_correction_of_a_provisional_charge_moves_only_usage_since_a_reboot():
    # An unload just before a reboot can be missed, so as for a claim, only usage since
    # the reboot moves. The rest of the provisional charge stays on spool 7.
    _, _, state = run([*PROVISIONAL_ON_7, (BOOT + 1, r(40), loc(7), 42)])
    assert state.provisional == Provisional(7, 240, 42)
    res = account(state, BOOT + 1, r(40), loc(7, 9), 42, lambda i: i == 9)
    assert res.events == [ev.Correction(9, from_spool=7, moved=((7, 40),), since="reboot")]
    assert res.charges == [
        Charge(9, 40, "corrected usage since load"),
        Charge(7, -40, "moved to corrected spool"),
    ]
    assert (res.state.active, res.state.provisional) == (9, None)


def test_print_start_with_staged_swap_warns_and_keeps_old_spool():
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(100), loc(7, 8), None),
            (BOOT, r(400), loc(7, 8), 42),  # job seen; it starts at its first extrusion
            (BOOT, r(700), loc(7, 8), 42),
        ]
    )
    assert EventKind.STAGED_AT_PRINT in kinds
    assert charges == [Charge(7, 300, "extruded"), Charge(7, 300, "extruded")]
    assert state.active == 7


def test_job_cancelled_before_extruding_is_not_a_print_start():
    # Unload, then a print that's cancelled during preheat: the swap stays open, so a
    # Spoolman change afterwards still confirms it.
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), 42),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), 42),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(9), None),
        ]
    )
    assert EventKind.SWAP_ASSUMED not in kinds
    assert EventKind.SWAP_CONFIRMED in kinds
    assert (state.active, state.job_id, state.pending_job) == (9, None, None)


@pytest.mark.parametrize(("rise", "started"), [(FIRST_EXTRUSION_MM, False), (24, True)])
def test_a_pending_job_starts_only_past_a_rammings_count(rise, started):
    # BF10: a cancel's ramming counts up to FIRST_EXTRUSION_MM while the job shows. The
    # rise is charged either way; only the start waits.
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7)),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), 42),
        ]
    )
    res = account(state, BOOT, r(200 + rise, unloads=1, at_unload=100), loc(7), 42)
    assert res.charges == [Charge(7, rise, "extruded")]
    assert (EventKind.SWAP_ASSUMED in [e.kind for e in res.events]) is started
    assert (res.state.job_id, res.state.pending_job) == ((42, None) if started else (None, 42))


SWAPPED = [(BOOT, r(100), loc(7)), (BOOT, r(200, unloads=1, at_unload=100), loc(7))]


def test_a_load_while_the_job_is_pending_takes_its_start_again():
    # BF23: the job appears on an empty tool, the preview's load counts 57 mm, and only a
    # rise past the poll that sees the material starts the print.
    empty = dict(material=None, unloads=1, at_unload=200)
    _, _, state = run(
        [
            *SWAPPED[:1],
            (BOOT, r(200, **empty), loc(7)),
            (BOOT, r(200, **empty), loc(7), 42),
        ]
    )
    assert (state.pending_job, state.pending_at, state.pending_empty) == (42, 200, True)
    # Still empty, with the load's feed counted: the start is taken from here.
    res = account(state, BOOT, r(220, **empty), loc(7), 42)
    assert (res.state.pending_at, res.state.pending_empty) == (220, True)
    # The material appears: the load's count isn't the print's first extrusion.
    res = account(res.state, BOOT, r(257, unloads=1, at_unload=200), loc(7), 42)
    assert (res.state.pending_job, res.state.pending_at, res.state.pending_empty) == (
        42,
        257,
        False,
    )
    assert res.charges == [Charge(7, 57, "extruded")] and res.state.swap == SwapFlag(7, 57)
    res = account(res.state, BOOT, r(281, unloads=1, at_unload=200), loc(7), 42)
    assert EventKind.SWAP_ASSUMED in [e.kind for e in res.events]
    assert (res.state.job_id, res.state.pending_job) == (42, None)
    assert res.state.provisional == Provisional(7, 81, 42)


def test_a_tool_emptied_while_the_job_is_pending_takes_its_start_again():
    # A tool reporting no material counts no print start, such as one printed through
    # with the sensors off, and its counter is the start once the material is back.
    _, _, state = run([*SWAPPED, (BOOT, r(200, unloads=1, at_unload=100), loc(7), 42)])
    res = account(state, BOOT, r(300, material=None, unloads=1, at_unload=100), loc(7), 42)
    assert (res.state.pending_job, res.state.pending_at, res.state.pending_empty) == (
        42,
        300,
        True,
    )
    assert res.state.swap is not None and res.state.job_id is None


def test_a_job_that_ends_while_pending_clears_its_empty_tool():
    _, _, state = run(
        [
            *SWAPPED[:1],
            (BOOT, r(200, material=None, unloads=1, at_unload=100), loc(7), 42),
            (BOOT, r(200, material=None, unloads=1, at_unload=100), loc(7)),
        ]
    )
    assert (state.pending_job, state.pending_empty) == (None, False)


def test_an_unload_in_a_pending_job_starts_it_without_the_start():
    # BF27: a runout in the preheat, its ramming counted. The print is under way: the
    # swap the unload opened stays open, the unload is a runout, and the reload and the
    # rest of the print don't close the swap as assumed.
    _, _, state = run([(BOOT, r(100), loc(7)), (BOOT, r(100), loc(7), 42)])
    assert state.pending_job == 42
    res = account(state, BOOT, r(130, material=None, unloads=1, at_unload=130), loc(7), 42)
    kinds = [e.kind for e in res.events]
    assert kinds[:2] == [EventKind.UNLOAD, EventKind.SWAP_UNCONFIRMED]
    assert EventKind.SWAP_ASSUMED not in kinds
    assert res.runout == 7 and res.charges == [Charge(7, 30, "before unload")]
    swap = SwapFlag(7)
    assert (res.state.job_id, res.state.pending_job, res.state.swap) == (42, None, swap)
    res = account(res.state, BOOT, r(300, unloads=1, at_unload=130), loc(7), 42)
    assert EventKind.SWAP_ASSUMED not in [e.kind for e in res.events]
    assert res.state.swap == SwapFlag(7, 170)
    # A Spoolman change after the print still confirms it, as P3 says.
    res = account(res.state, BOOT, r(300, unloads=1, at_unload=130), loc(9))
    assert EventKind.SWAP_CONFIRMED in [e.kind for e in res.events]
    assert res.state.active == 9


def test_an_unload_in_a_pending_job_on_an_empty_tool_clears_it():
    # The idle sensor clear while the tools-mapping screen shows a job, on a tool that
    # read empty, counts as during the print too.
    _, _, state = run(
        [
            *SWAPPED[:1],
            (BOOT, r(100, material=None), loc(7), 42),
        ]
    )
    assert state.pending_empty
    res = account(state, BOOT, r(100, material=None, unloads=1, at_unload=100), loc(7), 42)
    assert res.runout == 7
    assert (res.state.job_id, res.state.pending_job, res.state.pending_empty) == (
        42,
        None,
        False,
    )


def test_an_unload_at_a_jobs_first_sight_is_a_swap_before_the_print():
    # The job and an unload seen together, the tool empty after it: an idle unload and a
    # print started on the emptied tool, or a runout in the preheat that no poll saw
    # pending. They look the same, and the first is far more common, so it's a swap
    # before the print: no runout, the job pending on an empty tool, the reload's count
    # not a start, and the print's start closing the swap as assumed.
    _, _, state = run([(BOOT, r(100), loc(7))])
    res = account(state, BOOT, r(107, material=None, unloads=1, at_unload=107), loc(7), 42)
    assert res.runout is None
    assert (res.state.job_id, res.state.pending_job, res.state.pending_empty) == (
        None,
        42,
        True,
    )
    assert res.state.swap == SwapFlag(7)
    res = account(res.state, BOOT, r(167, unloads=1, at_unload=107), loc(7), 42)
    assert (res.state.job_id, res.state.pending_at, res.state.pending_empty) == (
        None,
        167,
        False,
    )
    res = account(res.state, BOOT, r(197, unloads=1, at_unload=107), loc(7), 42)
    assert EventKind.SWAP_ASSUMED in [e.kind for e in res.events]
    assert res.state.job_id == 42 and res.state.provisional == Provisional(7, 90, 42)


def test_an_unload_and_a_load_before_a_jobs_first_sight_leave_it_pending():
    # S1 or S2 between two polls, then a print: the job isn't under way at the unload.
    _, _, state = run([(BOOT, r(100), loc(7))])
    res = account(state, BOOT, r(180, unloads=1, at_unload=100), loc(7), 42)
    assert res.runout is None
    assert (res.state.job_id, res.state.pending_job, res.state.pending_at) == (None, 42, 180)
    assert res.state.swap == SwapFlag(7, 80)


def test_spoolman_fixed_during_preheat_confirms_swap():
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), 42),  # preheating
            (BOOT, r(200, unloads=1, at_unload=100), loc(9), 42),  # user fixes Spoolman
            (BOOT, r(260, unloads=1, at_unload=100), loc(9), 42),  # purge line
        ]
    )
    assert EventKind.SWAP_CONFIRMED in kinds
    assert EventKind.SWAP_ASSUMED not in kinds
    assert (state.active, state.job_id) == (9, 42)


def test_two_spools_neither_active_is_ambiguous():
    res = account(ToolState(BOOT, 100, 0, 7, 7), BOOT, r(200), loc(8, 9))
    assert res.skipped and res.charges == []
    assert res.state == ToolState(BOOT, 100, 0, 7, 7, extruded=200)  # Held usage.


def test_resolve_assignment():
    s = ToolState(active=7, evict=(5,))
    assert resolve_assignment(s, []) is None
    assert resolve_assignment(s, [5]) is None
    assert resolve_assignment(s, [7]) == 7
    assert resolve_assignment(s, [7, 8]) == 8
    assert resolve_assignment(s, [5, 7, 8]) == 8
    assert resolve_assignment(s, [8, 9]) == [8, 9]
    assert resolve_assignment(s, [7, 8, 9]) == [7, 8, 9]


# Filament first: unconfirmed swaps


def test_unload_without_spoolman_change_opens_swap():
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(900, unloads=1, at_unload=600), loc(7)),
        ]
    )
    assert charges == [Charge(7, 500, "before unload"), Charge(7, 300, "extruded")]
    assert EventKind.SWAP_UNCONFIRMED in kinds
    assert state.swap == SwapFlag(7, 300)


def test_confirming_swap_before_print_moves_post_swap_usage():
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(900, unloads=1, at_unload=600), loc(7)),  # 300 to 7, flagged
            (BOOT, r(1000, unloads=1, at_unload=600), loc(7)),  # 100 more to 7
            (BOOT, r(1050, unloads=1, at_unload=600), loc(7, 9)),  # user scans 9 in
        ]
    )
    assert charges[-3:] == [
        Charge(9, 400, "usage since unconfirmed swap"),
        Charge(7, -400, "moved to confirmed swap spool"),
        Charge(9, 50, "extruded"),
    ]
    assert EventKind.SWAP_CONFIRMED in kinds
    assert (state.swap, state.active, state.evict) == (None, 9, (7,))


def test_print_start_closes_swap_as_same_spool():
    # Unload to clear a jam, reload the same spool, print. A later scan is a new swap.
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(220, unloads=1, at_unload=100), loc(7), None),
            (BOOT, r(5000, unloads=1, at_unload=100), loc(7), 42),
            (BOOT, r(9000, unloads=1, at_unload=100), loc(7), 42),
            (BOOT, r(9000, unloads=1, at_unload=100), loc(7, 9), None),
        ]
    )
    assert EventKind.SWAP_ASSUMED in kinds
    assert EventKind.SWAP_CONFIRMED not in kinds
    assert EventKind.SWAP_STAGED in kinds
    assert all(c.mm > 0 and c.spool_id == 7 for c in charges)
    assert (state.active, state.assigned, state.swap) == (7, 9, None)


def test_same_job_still_running_does_not_close_swap():
    # A runout mid-print: the job id doesn't change, so the window stays open.
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7), 42),
            (BOOT, r(900, unloads=1, at_unload=600), loc(7), 42),
            (BOOT, r(1200, unloads=1, at_unload=600), loc(7), 42),
        ]
    )
    assert EventKind.SWAP_ASSUMED not in kinds
    assert state.swap == SwapFlag(7, 600)


def test_next_unload_supersedes_open_swap():
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(300, unloads=1, at_unload=200), loc(7)),
            (BOOT, r(500, unloads=2, at_unload=400), loc(7)),
        ]
    )
    assert state.swap == SwapFlag(7, 100)


def test_swap_kept_open_when_spool_removed():
    # The old spool leaves the location first: the swap stays open and usage is held.
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(900, unloads=1, at_unload=600), loc(7)),
            (BOOT, r(950, unloads=1, at_unload=600), loc()),
        ]
    )
    assert charges == [Charge(7, 500, "before unload"), Charge(7, 300, "extruded")]
    assert EventKind.SWAP_CONFIRMED not in kinds
    assert kinds[-2:] == [EventKind.SWAP_UNASSIGNED, EventKind.HOLD_UNASSIGNED]
    assert (state.swap, state.active, state.charged) == (SwapFlag(7, 300), None, 900)


# The old spool moved out of the location, then the new one moved in (S3 in S7's order).
TWO_STEP = [
    (BOOT, r(100), loc(7)),
    (BOOT, r(900, unloads=1, at_unload=600), loc(7)),
    (BOOT, r(950, unloads=1, at_unload=600), loc()),
]


def test_two_step_swap_moves_usage_since_unload_to_new_spool():
    charges, _, state = run(TWO_STEP)
    res = account(state, BOOT, r(1000, unloads=1, at_unload=600), loc(9))
    assert res.charges == [
        Charge(9, 300, "usage since unconfirmed swap"),
        Charge(7, -300, "moved to confirmed swap spool"),
        Charge(9, 100, "extruded"),
    ]
    totals = {}
    for c in charges + res.charges:
        totals[c.spool_id] = totals.get(c.spool_id, 0) + c.mm
    assert totals == {7: 500, 9: 400}
    assert ev.SwapConfirmed(mm=300, from_spool=7, to_spool=9) in res.events
    assert (res.state.swap, res.state.active, res.state.evict) == (None, 9, ())
    assert res.state.since_load == {7: 0, 9: 400}


def test_old_spool_moved_back_keeps_swap_open():
    _, _, state = run(TWO_STEP)
    charges, kinds, state = run([(BOOT, r(1000, unloads=1, at_unload=600), loc(7))], state)
    assert charges == [Charge(7, 100, "extruded")]
    assert kinds == [EventKind.ACTIVE_REASSIGNED]
    assert (state.swap, state.active) == (SwapFlag(7, 400), 7)
    # A different spool later still takes everything since the unload.
    charges, _, _ = run([(BOOT, r(1000, unloads=1, at_unload=600), loc(7, 9))], state)
    assert charges == [
        Charge(9, 400, "usage since unconfirmed swap"),
        Charge(7, -400, "moved to confirmed swap spool"),
    ]


def test_old_spool_back_after_print_start_closes_swap_as_of_that_start():
    # Moved back mid-print: the swap closes as it would have had spool 7 never left.
    _, _, state = run([(*step, None) for step in TWO_STEP])
    charges, kinds, state = run(
        [
            (BOOT, r(950, unloads=1, at_unload=600), loc(), 42),
            (BOOT, r(1000, unloads=1, at_unload=600), loc(), 42),  # print start
            (BOOT, r(1000, unloads=1, at_unload=600), loc(7), 42),  # spool 7 back
            (BOOT, r(5000, unloads=1, at_unload=600), loc(7), 42),
            (BOOT, r(5000, unloads=1, at_unload=600), loc(7), None),
        ],
        state,
    )
    assert charges == [Charge(7, 100, "extruded"), Charge(7, 4000, "extruded")]
    assumed = [e for e in kinds if e == EventKind.SWAP_ASSUMED]
    assert len(assumed) == 1
    assert (state.swap, state.provisional, state.active) == (None, Provisional(7, 4400, 42), 7)
    # Spoolman first: spool 9 is staged, and nothing moves.
    charges, kinds, state = run([(BOOT, r(5000, unloads=1, at_unload=600), loc(7, 9))], state)
    assert charges == []
    assert EventKind.SWAP_STAGED in kinds
    assert (state.active, state.assigned) == (7, 9)


def test_print_start_with_location_emptied_keeps_swap_open():
    _, _, state = run([(*step, None) for step in TWO_STEP])
    charges, kinds, state = run(
        [
            (BOOT, r(950, unloads=1, at_unload=600), loc(), 42),
            (BOOT, r(3000, unloads=1, at_unload=600), loc(), 42),
            (BOOT, r(3000, unloads=1, at_unload=600), loc(9), None),
        ],
        state,
    )
    assert EventKind.SWAP_ASSUMED not in kinds
    assert EventKind.PROVISIONAL_KEPT not in kinds
    assert charges == [
        Charge(9, 300, "usage since unconfirmed swap"),
        Charge(7, -300, "moved to confirmed swap spool"),
        Charge(9, 2100, "extruded"),
    ]
    assert (state.swap, state.provisional, state.active) == (None, None, 9)


def test_reboot_with_location_emptied_keeps_swap_and_held_usage():
    _, _, state = run(TWO_STEP)
    charges, kinds, state = run(
        [
            (BOOT + 1, r(20), loc()),
            (BOOT + 1, r(30), loc(9)),
        ],
        state,
    )
    assert charges == [
        Charge(9, 300, "usage since unconfirmed swap"),
        Charge(7, -300, "moved to confirmed swap spool"),
        Charge(9, 50, "held before the printer restarted"),
        Charge(9, 30, "extruded"),
    ]
    assert EventKind.STAGED_AT_REBOOT not in kinds
    assert (state.swap, state.active, state.held_mm) == (None, 9, 0)


def test_unload_with_location_emptied_closes_swap_on_old_spool():
    # As S6: usage held with nothing assigned is lost at the unload. The next unload
    # closes the swap, so the usage since the first one stays on the old spool.
    _, _, state = run(TWO_STEP)
    res = account(state, BOOT, r(1200, unloads=2, at_unload=1100), loc())
    assert [e for e in res.events if isinstance(e, ev.LostUnassigned)] == [ev.LostUnassigned(200)]
    assert res.charges == []
    assert (res.state.swap, res.state.active, res.state.charged) == (None, None, 1100)
    charges, _, _ = run([(BOOT, r(1250, unloads=2, at_unload=1100), loc(9))], res.state)
    assert charges == [Charge(9, 150, "extruded")]


def test_claim_with_location_emptied_moves_usage_since_unload():
    _, _, state = run(TWO_STEP)
    res = account(state, BOOT, r(1000, unloads=1, at_unload=600), loc(9), claim=9)
    assert res.claimed
    assert res.charges == [
        Charge(9, 300, "claimed usage since load"),
        Charge(7, -300, "moved to claimed spool"),
        Charge(9, 100, "extruded"),
    ]
    assert (res.state.swap, res.state.active) == (None, 9)


def test_measured_reboot_then_menu_unload_and_load():
    # Sequence measured on the Core One L+ (2026-11-04): reboot, menu unload, menu load
    # of the PLA preset (color and UUID dropped), 116 mm counted by the load.
    old, new = 3308742886, 3018224650
    plain = Material("PLA", **PLA_TEMPS)
    charges, _, state = run(
        [
            (old, r(43812), loc(7)),
            (new, r(0), loc(7)),  # reboot
            (new, r(0, material=None, unloads=1, at_unload=0), loc(7)),  # unloaded
            (new, r(116, material=plain, unloads=1, at_unload=0), loc(7)),  # loaded
        ]
    )
    assert charges == [Charge(7, 116, "extruded")]
    assert state.swap == SwapFlag(7, 116)

    # The user then scans the new spool into the location: the load moves to it.
    charges, _, state = run([(new, r(116, material=plain, unloads=1), loc(7, 9))], state)
    assert charges == [
        Charge(9, 116, "usage since unconfirmed swap"),
        Charge(7, -116, "moved to confirmed swap spool"),
    ]
    assert state.swap is None


def test_several_color_changes_in_one_print_are_each_an_unload():
    # P5: two M600 color changes under one job ID. The first is confirmed in Spoolman
    # during the pause; the second isn't, and stays open for the rest of the print.
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7), 42),
            (BOOT, r(500, unloads=1, at_unload=400), loc(7), 42),  # first M600
            (BOOT, r(550, unloads=1, at_unload=400), loc(8), 42),  # Spoolman updated
            (BOOT, r(900, unloads=2, at_unload=800), loc(8), 42),  # second M600
            (BOOT, r(1000, unloads=2, at_unload=800), loc(8), 42),
        ]
    )
    assert charges == [
        Charge(7, 300, "before unload"),
        Charge(7, 100, "extruded"),
        Charge(8, 100, "usage since unconfirmed swap"),
        Charge(7, -100, "moved to confirmed swap spool"),
        Charge(8, 50, "extruded"),
        Charge(8, 250, "before unload"),
        Charge(8, 100, "extruded"),
        Charge(8, 100, "extruded"),
    ]
    assert kinds.count(EventKind.UNLOAD) == 2
    assert kinds.count(EventKind.SWAP_UNCONFIRMED) == 2
    assert kinds.count(EventKind.SWAP_CONFIRMED) == 1
    # The same job carrying on isn't a print start.
    assert EventKind.SWAP_ASSUMED not in kinds
    assert EventKind.STAGED_AT_PRINT not in kinds
    assert (state.active, state.swap, state.provisional) == (8, SwapFlag(8, 200), None)
    assert (state.job_id, state.pending_job) == (42, None)


def test_runout_confirmed_after_the_print_ends_moves_usage_since_unload():
    # P3: the swap opened mid-print stays open past the end of the job.
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7), 42),
            (BOOT, r(500, unloads=1, at_unload=400), loc(7), 42),  # runout
            (BOOT, r(800, unloads=1, at_unload=400), loc(7), 42),
            (BOOT, r(800, unloads=1, at_unload=400), loc(7), None),  # print ends
        ]
    )
    assert EventKind.SWAP_ASSUMED not in kinds
    assert state.swap == SwapFlag(7, 400)
    charges, kinds, state = run([(BOOT, r(800, unloads=1, at_unload=400), loc(9), None)], state)
    assert charges == [
        Charge(9, 400, "usage since unconfirmed swap"),
        Charge(7, -400, "moved to confirmed swap spool"),
    ]
    assert EventKind.SWAP_CONFIRMED in kinds
    assert (state.swap, state.active, state.provisional) == (None, 9, None)


def test_runout_never_confirmed_is_assumed_at_the_next_print_start():
    # P4: the swap opened in job 42 closes at job 43's first extrusion.
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7), 42),
            (BOOT, r(500, unloads=1, at_unload=400), loc(7), 42),  # runout
            (BOOT, r(800, unloads=1, at_unload=400), loc(7), 42),
            (BOOT, r(800, unloads=1, at_unload=400), loc(7), None),
            (BOOT, r(800, unloads=1, at_unload=400), loc(7), 43),  # preheat
        ]
    )
    assert EventKind.SWAP_ASSUMED not in kinds
    assert state.swap == SwapFlag(7, 400)
    _, kinds, state = run([(BOOT, r(900, unloads=1, at_unload=400), loc(7), 43)], state)
    assert kinds.count(EventKind.SWAP_ASSUMED) == 1
    assert (state.swap, state.provisional) == (None, Provisional(7, 500, 43))
    assert state.job_id == 43
    # A claim still moves it.
    res = account(state, BOOT, r(950, unloads=1, at_unload=400), loc(7, 9), 43, claim=9)
    assert res.charges == [
        Charge(9, 500, "claimed usage since load"),
        Charge(7, -500, "moved to claimed spool"),
        Charge(9, 50, "extruded"),
    ]
    assert (res.state.active, res.state.provisional) == (9, None)


def test_new_job_id_with_no_idle_poll_between_is_a_print_start():
    # P9: a failed print restarted, the job ID going 42 -> 43 between two polls.
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7), 42),
            (BOOT, r(500, unloads=1, at_unload=400), loc(7), 42),  # runout
            (BOOT, r(500, unloads=1, at_unload=400), loc(7), 43),  # restarted
        ]
    )
    assert EventKind.SWAP_ASSUMED not in kinds
    assert (state.job_id, state.pending_job) == (42, 43)
    _, kinds, state = run([(BOOT, r(600, unloads=1, at_unload=400), loc(7), 43)], state)
    assert kinds == [EventKind.SWAP_ASSUMED]
    assert (state.job_id, state.pending_job) == (43, None)
    assert (state.swap, state.provisional) == (None, Provisional(7, 200, 43))


def test_spool_staged_mid_print_waits_for_the_unload():
    # P10: spool 8 scanned in while job 42 is extruding.
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(100), loc(7), 42),
            (BOOT, r(200), loc(7), 42),  # print start
            (BOOT, r(300), loc(7, 8), 42),  # spool 8 scanned in
            (BOOT, r(500), loc(7, 8), 42),
        ]
    )
    assert kinds.count(EventKind.SWAP_STAGED) == 1
    assert EventKind.STAGED_AT_PRINT not in kinds  # The print had already started.
    assert all(c.spool_id == 7 for c in charges)
    assert (state.active, state.assigned) == (7, 8)
    charges, kinds, state = run([(BOOT, r(600, unloads=1, at_unload=550), loc(7, 8), 42)], state)
    assert charges == [Charge(7, 50, "before unload"), Charge(8, 50, "extruded")]
    assert EventKind.SWAP_COMMITTED in kinds
    assert (state.active, state.assigned, state.evict) == (8, 8, (7,))


# Holding


def test_empty_tool_holds_usage_until_material_returns():
    charges, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(700, material=None, unloads=1, at_unload=600), loc()),
            (BOOT, r(760, material=None, unloads=1, at_unload=600), loc(8)),
            (BOOT, r(800, unloads=1, at_unload=600), loc(8)),
        ]
    )
    assert charges == [Charge(7, 500, "before unload"), Charge(8, 200, "extruded")]
    assert state.charged == 800


def test_unassigned_location_holds_usage():
    charges, _, state = run(
        [
            (BOOT, r(100), loc()),
            (BOOT, r(300), loc()),
            (BOOT, r(350), loc(4)),
        ]
    )
    assert charges == [Charge(4, 250, "extruded")]
    assert state.active == 4


def test_unload_without_spool_is_reported_lost():
    res = account(
        ToolState(BOOT, 100, 0, None, None), BOOT, r(900, unloads=1, at_unload=600), loc(5)
    )
    assert EventKind.LOST_UNASSIGNED in [e.kind for e in res.events]
    assert res.charges == [Charge(5, 300, "extruded")]


def test_unassigned_usage_held_through_reboot_goes_to_next_spool():
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc()),
            (BOOT, r(5000), loc()),
            (BOOT, r(9000), loc()),
            (BOOT + 1, r(10), loc(7)),  # Reboot, then Spoolman fixed.
        ]
    )
    assert charges == [
        Charge(7, 8900, "held before the printer restarted"),
        Charge(7, 10, "extruded"),
    ]
    assert EventKind.HELD_CHARGED in kinds
    assert (state.active, state.held_mm, state.charged) == (7, 0, 10)


def test_usage_held_through_reboot_is_kept_until_a_spool_is_active():
    _, _, state = run(
        [
            (BOOT, r(100), loc()),
            (BOOT, r(900), loc()),
            (BOOT + 1, r(10), loc()),
            (BOOT + 1, r(50), loc()),
        ]
    )
    assert (state.held_mm, state.charged) == (800, 0)
    restored = ToolState.from_json(json.loads(json.dumps(state.to_json())))
    charges, _, state = run([(BOOT + 1, r(60), loc(7))], restored)
    assert charges == [
        Charge(7, 800, "held before the printer restarted"),
        Charge(7, 60, "extruded"),
    ]
    assert state.held_mm == 0


def test_empty_tool_usage_held_through_reboot_counts_toward_open_swap():
    # Unload, reboot during the load, then Spoolman is fixed: the load moves too.
    charges, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(700, material=None, unloads=1, at_unload=600), loc(7)),
            (BOOT, r(760, material=None, unloads=1, at_unload=600), loc(7)),
            (BOOT + 1, r(20), loc(7)),  # Reboot, the load done.
        ]
    )
    assert charges == [
        Charge(7, 500, "before unload"),
        Charge(7, 160, "held before the printer restarted"),
        Charge(7, 20, "extruded"),
    ]
    assert state.swap == SwapFlag(7, 180)
    charges, _, _ = run([(BOOT + 1, r(20), loc(7, 9))], state)
    assert charges == [
        Charge(9, 180, "usage since unconfirmed swap"),
        Charge(7, -180, "moved to confirmed swap spool"),
    ]


def test_usage_held_through_reboot_counts_toward_provisional_at_print_start():
    # Unload, a print queued during the load, a reboot, and the print's first
    # extrusion: the held load is part of the reloaded spool's provisional charge. The
    # load ends after the job appears, so the print starts at the first rise past the
    # poll that sees the material (BF23).
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(700, material=None, unloads=1, at_unload=600), loc(7), None),
            (BOOT, r(760, material=None, unloads=1, at_unload=600), loc(7), 42),
            (BOOT + 1, r(30), loc(7), 42),
            (BOOT + 1, r(60), loc(7), 42),
        ]
    )
    assert charges[-3:] == [
        Charge(7, 160, "held before the printer restarted"),
        Charge(7, 30, "extruded"),
        Charge(7, 30, "extruded"),
    ]
    assert kinds[-1] == EventKind.SWAP_ASSUMED
    assert state.provisional == Provisional(7, 220, 42) and state.swap is None


def test_usage_held_through_reboot_is_lost_at_unload_with_no_spool():
    _, _, state = run([(BOOT, r(100), loc()), (BOOT, r(900), loc())])
    res = account(state, BOOT + 1, r(50, unloads=1, at_unload=30), loc())
    assert [e for e in res.events if isinstance(e, ev.LostUnassigned)] == [ev.LostUnassigned(830)]
    assert res.charges == [] and res.state.held_mm == 0


def test_usage_during_ambiguous_location_survives_reboot():
    _, _, state = run([(BOOT, r(100), loc(7)), (BOOT, r(200), loc(7))])
    res = account(state, BOOT, r(700), loc(7, 8, 9))
    assert res.skipped
    charges, _, _ = run([(BOOT + 1, r(10), loc(7))], res.state)
    assert charges == [
        Charge(7, 500, "held before the printer restarted"),
        Charge(7, 10, "extruded"),
    ]


def test_usage_during_ambiguous_location_survives_two_reboots():
    _, _, state = run([(BOOT, r(100), loc(7)), (BOOT, r(200), loc(7))])
    kinds = []
    for boot, extruded in ((BOOT, 700), (BOOT + 1, 300), (BOOT + 1, 3000)):
        res = account(state, boot, r(extruded), loc(7, 8, 9))
        assert res.skipped and res.charges == []
        kinds += [e.kind for e in res.events]
        state = res.state
    assert kinds.count(EventKind.REBOOT) == 1
    assert (state.boot_id, state.held_mm) == (BOOT + 1, 500)
    charges, kinds, _ = run([(BOOT + 2, r(10), loc(7))], state)
    assert charges == [
        Charge(7, 3500, "held before the printer restarted"),
        Charge(7, 10, "extruded"),
    ]
    assert EventKind.LOST_UNASSIGNED not in kinds


def test_hold_messages_stay_the_same_while_holding():
    _, _, state = run([(BOOT, r(100), loc())])
    first = account(state, BOOT, r(200), loc())
    second = account(first.state, BOOT, r(300), loc())
    assert first.events == second.events
    _, _, state = run([(BOOT, r(100), loc(7))])
    first = account(state, BOOT, r(200, material=None), loc(7))
    second = account(first.state, BOOT, r(300, material=None), loc(7))
    assert first.events == second.events


# Persistence


def test_state_round_trip():
    s = ToolState(
        boot_id=BOOT,
        charged=123,
        unload_count=2,
        active=7,
        assigned=8,
        evict=(5, 6),
        swap=SwapFlag(7, 40, 41),
        job_id=42,
        pending_job=43,
        pending_at=120,
        pending_empty=True,
        notice=ev.StagedAtPrint(8, 7),
        held_mm=30,
        deleted_spool=19,
        staged_notice=ev.StagedAtReboot(8, 7),
        provisional=Provisional(7, 400, 42),
        since_load={7: 400, 9: 0},
        extruded=150,
        reboot_pending=True,
        printed_empty=True,
        # These three never stand together; the round trip doesn't mind.
        fresh=True,
        tagged=9,
        refused=ev.TagShared("u", (9, 10)),
    )
    # Every field is set, so a field left out of to_json or from_json fails here.
    defaults = ToolState()
    assert all(getattr(s, f.name) != getattr(defaults, f.name) for f in fields(ToolState))
    assert ToolState.from_json(json.loads(json.dumps(s.to_json()))) == s


def test_state_saved_before_printed_empty_loads():
    # A deployed bridge's database has no `printed_empty` yet.
    data = ToolState(boot_id=BOOT, charged=100).to_json()
    del data["printed_empty"]
    assert ToolState.from_json(data) == ToolState(boot_id=BOOT, charged=100)


@pytest.mark.parametrize("refused", [ev.TagShared("u", (9, 10)), ev.TagArchived("u", 9)])
def test_each_refused_tag_round_trips(refused):
    s = ToolState(boot_id=BOOT, active=7, assigned=7, refused=refused)
    assert ToolState.from_json(json.loads(json.dumps(s.to_json()))) == s


def test_state_saved_before_the_tag_fields_loads():
    # A deployed bridge's database has none of the fields for tags, on the tool or the swap.
    state = ToolState(boot_id=BOOT, active=7, assigned=7, swap=SwapFlag(7, 20))
    data = state.to_json()
    for key in ("fresh", "tagged", "refused"):
        del data[key]
    # The tool isn't known to be fresh, so no tag confirms the swap or assigns a spool.
    assert ToolState.from_json(data) == state


def test_state_saved_before_pending_empty_loads():
    # A deployed bridge's database has no `pending_empty` yet.
    data = ToolState(boot_id=BOOT, charged=100, pending_job=43).to_json()
    del data["pending_empty"]
    assert ToolState.from_json(data) == ToolState(boot_id=BOOT, charged=100, pending_job=43)


def test_restart_from_saved_state_neither_double_charges_nor_drops():
    _, _, state = run([(BOOT, r(100), loc(7)), (BOOT, r(200), loc(7))])
    restored = ToolState.from_json(state.to_json())
    charges, _, _ = run([(BOOT, r(260), loc(7))], restored)
    assert charges == [Charge(7, 60, "extruded")]


def test_unstaging_before_unload_is_logged_and_keeps_active():
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(19)),
            (BOOT, r(150), loc(19, 18)),
            (BOOT, r(200), loc(19)),
        ]
    )
    assert kinds.count(EventKind.STAGING_CANCELLED) == 1
    assert all(c.spool_id == 19 for c in charges)
    assert (state.active, state.assigned) == (19, 19)


# Deleted active spool (M3, Q7)


def deleted(extruded=200, ids=(), held=0):
    """State after spool 19 was active at `extruded`, then deleted with `held` mm rejected."""
    _, _, state = run([(BOOT, r(100), loc(19)), (BOOT, r(extruded), loc(19, *ids))])
    return hold_deleted(state, 19, held)


def test_hold_deleted_clears_the_active_spool():
    state = deleted(held=50)
    assert (state.active, state.assigned, state.deleted_spool, state.held_mm) == (
        None,
        None,
        19,
        50,
    )
    assert hold_deleted(state, 19, 30).held_mm == 80  # Another rejected charge.


def test_deletion_drops_the_staged_notice():
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(19)),
            (BOOT, r(200), loc(19, 20)),
            (BOOT + 1, r(10), loc(19, 20)),  # Reboot with spool 20 staged.
        ]
    )
    assert EventKind.STAGED_AT_REBOOT in kinds
    assert state.staged_notice is not None and state.staged_notice.staged == 20
    state = hold_deleted(state, 19)
    assert state.staged_notice is None
    _, kinds, state = run([(BOOT + 1, r(20), loc(20))], state)
    assert EventKind.STAGED_AT_REBOOT not in kinds and state.staged_notice is None


def test_reboot_after_deletion_has_no_staged_notice():
    _, kinds, state = run([(BOOT + 1, r(10), loc(20))], deleted(ids=(20,)))
    assert EventKind.STAGED_AT_REBOOT not in kinds
    assert state.staged_notice is None and state.active is None


def test_usage_after_deletion_is_held_through_reboot_and_unload():
    charges, kinds, state = run(
        [
            (BOOT, r(300), loc()),
            (BOOT + 1, r(40), loc()),  # Reboot: held usage survives.
            (BOOT + 1, r(90, unloads=1, at_unload=60), loc()),  # Unload with nothing assigned.
        ],
        deleted(held=50),
    )
    assert charges == []
    assert EventKind.LOST_UNASSIGNED not in kinds
    assert EventKind.HOLD_DELETED in kinds
    assert (state.held_mm, state.deleted_spool, state.charged) == (50 + 100 + 40 + 50, 19, 90)


def test_held_usage_goes_to_the_next_assigned_spool():
    charges, kinds, state = run([(BOOT, r(300), loc()), (BOOT, r(350), loc(20))], deleted(held=50))
    assert charges == [
        Charge(20, 150, "held after spool 19 was deleted"),
        Charge(20, 50, "extruded"),
    ]
    assert EventKind.HELD_CHARGED in kinds
    assert (state.active, state.held_mm, state.deleted_spool) == (20, 0, None)


def test_staged_spool_waits_for_unload_then_takes_held_usage():
    charges, _, state = run([(BOOT, r(300), loc(20))], deleted(ids=(20,)))
    assert charges == [] and state.active is None and state.held_mm == 100
    charges, _, state = run([(BOOT, r(400, unloads=1, at_unload=350), loc(20))], state)
    assert charges == [
        Charge(20, 150, "held after spool 19 was deleted"),
        Charge(20, 50, "extruded"),
    ]
    assert (state.active, state.held_mm) == (20, 0)


def test_staged_spool_takes_held_usage_at_print_start():
    _, _, state = run([(BOOT, r(300), loc(20))], deleted(ids=(20,)))
    # The job appears at 320 (pending, so those 20 mm are held too) and starts at its
    # first extrusion.
    charges, _, state = run([(BOOT, r(320), loc(20), 77), (BOOT, r(350), loc(20), 77)], state)
    assert charges == [
        Charge(20, 120, "held after spool 19 was deleted"),
        Charge(20, 30, "extruded"),
    ]
    assert state.active == 20


@pytest.mark.parametrize(
    ("reports_uuid", "active", "charges", "held"),
    [
        (
            True,
            20,
            [Charge(20, 50, "held after spool 19 was deleted"), Charge(20, 100, "extruded")],
            0,
        ),
        (False, None, [], 150),
    ],
)
def test_correction_by_uuid_after_deletion(reports_uuid, active, charges, held):
    # S12 with the active spool deleted: spool 20 was already staged, so it's made
    # active only if the printer reports its UUID.
    res = account(
        deleted(ids=(20,), held=50),
        BOOT,
        r(300),
        loc(20),
        matches=lambda spool_id: reports_uuid and spool_id == 20,
    )
    assert (EventKind.CORRECTION in [e.kind for e in res.events]) == reports_uuid
    assert res.charges == charges
    assert (res.state.active, res.state.held_mm) == (active, held)
    assert res.state.deleted_spool == (None if reports_uuid else 19)


# Provisional charges and claims


def claim_run(steps, state=None):
    """Like run(), with (boot, reading, location_ids, job_id, claim) steps."""
    state = state or ToolState()
    charges, kinds = [], []
    for boot, reading, ids, job, claim in steps:
        res = account(state, boot, reading, ids, job, claim=claim)
        charges += res.charges
        kinds += [e.kind for e in res.events]
        state = res.state
    return charges, kinds, state


def test_print_start_records_provisional_charge_that_grows_until_unload():
    charges, kinds, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(216, unloads=1, at_unload=100), loc(7), None),  # 116 mm load purge
            (BOOT, r(216, unloads=1, at_unload=100), loc(7), 42),
            (BOOT, r(300, unloads=1, at_unload=100), loc(7), 42),  # first extrusion
        ]
    )
    assert EventKind.SWAP_ASSUMED in kinds
    assert state.swap is None and state.notice is None
    assert state.provisional == Provisional(7, 200, 42)

    _, _, state = run(
        [
            (BOOT, r(500, unloads=1, at_unload=100), loc(7), 42),
            (BOOT, r(500, unloads=1, at_unload=100), loc(7), None),
            (BOOT, r(600, unloads=1, at_unload=100), loc(7), 43),  # next print, no unload
            (BOOT, r(700, unloads=1, at_unload=100), loc(7), 43),
        ],
        state,
    )
    assert state.provisional == Provisional(7, 600, 42)

    charges, kinds, state = run([(BOOT, r(750, unloads=2, at_unload=720), loc(7), None)], state)
    assert EventKind.PROVISIONAL_KEPT in kinds
    assert state.provisional is None
    assert all(c.mm > 0 and c.spool_id == 7 for c in charges)


def test_claim_on_staged_spool_moves_usage_since_unload():
    # S5: a different spool is loaded with no Spoolman change, and a print runs.
    _, _, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(500, unloads=1, at_unload=400), loc(7), None),  # 300 before unload
            (BOOT, r(500, unloads=1, at_unload=400), loc(7), 42),
            (BOOT, r(900, unloads=1, at_unload=400), loc(7), 42),
        ]
    )
    assert state.provisional == Provisional(7, 500, 42)
    assert state.since_load == {7: 500}

    # The user moves spool 9 into the location (staged) and claims it.
    _, kinds, state = run([(BOOT, r(950, unloads=1, at_unload=400), loc(7, 9), 42)], state)
    assert EventKind.SWAP_STAGED in kinds
    res = account(state, BOOT, r(1000, unloads=1, at_unload=400), loc(7, 9), 42, claim=9)
    assert res.claimed
    assert res.charges == [
        Charge(9, 550, "claimed usage since load"),
        Charge(7, -550, "moved to claimed spool"),
        Charge(9, 50, "extruded"),
    ]
    assert ev.Claimed(9, replaced=7, deleted_spool=None, moved=((7, 550),), since="unload") in (
        res.events
    )
    s = res.state
    assert (s.active, s.assigned, s.evict) == (9, 9, (7,))
    assert (s.provisional, s.swap, s.staged_notice) == (None, None, None)
    assert res.resync
    assert s.since_load == {7: 0, 9: 600}


def test_claim_moves_only_usage_since_reboot():
    # A spool staged across a reboot: the unload may have been lost with the reboot.
    charges, kinds, state = claim_run(
        [
            (BOOT, r(100), loc(7), None, None),
            (BOOT, r(300), loc(7, 9), None, None),  # 200 to 7, then 9 staged
            (222, r(40), loc(7, 9), None, None),  # reboot
            (222, r(90), loc(7, 9), None, 9),
        ]
    )
    assert EventKind.STAGED_AT_REBOOT in kinds
    assert charges[-3:] == [
        Charge(9, 40, "claimed usage since load"),
        Charge(7, -40, "moved to claimed spool"),
        Charge(9, 50, "extruded"),
    ]
    assert (state.active, state.evict, state.staged_notice) == (9, (7,), None)


def test_swap_confirmed_after_reboot_leaves_usage_before_it_out_of_since_load():
    # #164: the swap's usage from before the reboot moves to the new spool, but a later
    # claim moves only usage since the reboot, as it does with no swap.
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(400, unloads=1, at_unload=100), loc(7)),  # Swap open, 300 to 7
            (222, r(0), loc(7)),  # reboot
        ]
    )
    assert (state.swap, state.since_load) == (SwapFlag(7, 300), {})
    res = account(state, 222, r(0), loc(9, 7))
    assert res.charges == [
        Charge(9, 300, "usage since unconfirmed swap"),
        Charge(7, -300, "moved to confirmed swap spool"),
    ]
    assert res.state.since_load == {}
    _, _, state = run([(222, r(0), loc(9)), (222, r(0), loc(9, 7))], res.state, lambda i: i == 7)
    assert state.active == 7
    _, _, state = run([(222, r(100), loc(7))], state)
    assert state.since_load == {7: 100}
    res = account(state, 222, r(100), loc(7, 10), claim=10)
    assert res.charges == [
        Charge(10, 100, "claimed usage since load"),
        Charge(7, -100, "moved to claimed spool"),
    ]


def test_swap_confirmed_after_reboot_moves_usage_since_it_in_since_load():
    # Usage on the old spool since the reboot moves in `since_load` with the swap.
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(400, unloads=1, at_unload=100), loc(7)),  # Swap open, 300 to 7
            (222, r(50), loc(7)),  # reboot, then 50 to 7
        ]
    )
    assert (state.swap, state.since_load) == (SwapFlag(7, 350), {7: 50})
    res = account(state, 222, r(50), loc(9, 7))
    assert res.charges == [
        Charge(9, 350, "usage since unconfirmed swap"),
        Charge(7, -350, "moved to confirmed swap spool"),
    ]
    assert res.state.since_load == {7: 0, 9: 50}


def test_claim_moves_usage_from_every_spool_since_load():
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(150, unloads=1, at_unload=100), loc(7)),  # 50 to 7 after the unload
            (BOOT, r(150, unloads=1, at_unload=100), loc(7, 8)),  # confirms: 50 moves to 8
            (BOOT, r(180, unloads=1, at_unload=100), loc(8)),
        ]
    )
    assert state.since_load == {7: 0, 8: 80}
    res = account(state, BOOT, r(180, unloads=1, at_unload=100), loc(8, 9), None, claim=9)
    assert res.charges == [
        Charge(9, 80, "claimed usage since load"),
        Charge(8, -80, "moved to claimed spool"),
    ]


def test_later_claim_moves_usage_on():
    _, _, state = claim_run(
        [
            (BOOT, r(100), loc(7), None, None),
            (BOOT, r(200), loc(7, 8), None, 8),
            (BOOT, r(260), loc(8, 9), None, 9),
        ]
    )
    assert state.active == 9
    assert state.since_load == {8: 0, 9: 160}


def test_claim_on_active_spool_confirms_and_closes_provisional():
    _, _, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), 42),
            (BOOT, r(300, unloads=1, at_unload=100), loc(7), 42),
        ]
    )
    assert state.provisional is not None
    res = account(state, BOOT, r(320, unloads=1, at_unload=100), loc(7), 42, claim=7)
    assert res.claimed
    assert res.charges == [Charge(7, 20, "extruded")]
    assert [e.kind for e in res.events] == [EventKind.CLAIM_CONFIRMED]
    assert res.state.provisional is None and res.state.active == 7


def test_claim_after_unload_moves_nothing_but_switches():
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(200, material=None, unloads=1, at_unload=200), loc(7)),
        ]
    )
    assert state.swap == SwapFlag(7, 0)
    res = account(state, BOOT, r(200, material=None, unloads=1, at_unload=200), loc(7, 9), claim=9)
    assert res.charges == []
    assert (res.state.active, res.state.evict, res.state.swap) == (9, (7,), None)
    assert res.resync


def test_claim_keeps_earlier_evictions():
    # Spool 5 is still awaiting eviction (Spoolman refused the move), and
    # spool 9 was evicted too before it went back in and was claimed.
    state = ToolState(BOOT, 100, 0, 7, 7, evict=(5, 9))
    res = account(state, BOOT, r(150), loc(5, 7, 9), claim=9)
    assert res.claimed
    assert (res.state.active, res.state.assigned, res.state.evict) == (9, 9, (5, 7))


def test_claim_on_first_sight_makes_the_spool_active():
    res = account(ToolState(), BOOT, r(0), loc(5), None, lambda _id: False, claim=5)
    assert res.claimed
    assert res.charges == []
    assert [e.kind for e in res.events] == [EventKind.CLAIM_CONFIRMED, EventKind.BASELINE]
    assert (res.state.active, res.state.assigned, res.state.boot_id) == (5, 5, BOOT)
    assert res.resync


def test_claim_waits_while_location_is_ambiguous():
    res = account(ToolState(BOOT, 100, 0, 7, 7), BOOT, r(200), loc(8, 9), claim=9)
    assert res.skipped and not res.claimed


def test_staged_spool_flagged_at_print_start_and_cleared_when_loaded():
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(100), loc(7, 8), None),
            (BOOT, r(100), loc(7, 8), 42),
            (BOOT, r(200), loc(7, 8), 42),
        ]
    )
    assert EventKind.STAGED_AT_PRINT in kinds
    assert state.notice == state.staged_notice == ev.StagedAtPrint(staged=8, active=7)
    _, _, state = run([(BOOT, r(250, unloads=1, at_unload=220), loc(7, 8), None)], state)
    assert state.active == 8 and state.staged_notice is None


def test_staged_spool_flagged_after_reboot_and_cleared_when_unstaged():
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc(7, 8)),
            (222, r(0), loc(7, 8)),
        ]
    )
    assert EventKind.STAGED_AT_REBOOT in kinds
    assert state.staged_notice.staged == 8
    _, _, state = run([(222, r(0), loc(7))], state)
    assert state.staged_notice is None


def test_staged_notice_for_reboot_while_ambiguous():
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc(7, 8)),
            (222, r(0), loc(7, 8, 9)),  # Reboot while ambiguous.
            (222, r(0), loc(7, 8)),
        ]
    )
    assert EventKind.STAGED_AT_REBOOT in kinds
    assert state.staged_notice.staged == 8 and not state.reboot_pending


def test_staged_notice_for_reboot_while_ambiguous_then_another_spool():
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (222, r(0), loc(7, 8, 9)),  # Reboot while ambiguous.
            (222, r(0), loc(7, 9)),
        ]
    )
    assert EventKind.STAGED_AT_REBOOT in kinds
    assert (state.active, state.staged_notice.staged) == (7, 9)
    assert not state.reboot_pending


def test_staged_notice_for_reboot_while_ambiguous_with_neither_active():
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (222, r(0), loc(8, 9)),  # Reboot while ambiguous, spool 7 still loaded.
            (222, r(0), loc(8)),
        ]
    )
    assert EventKind.STAGED_AT_REBOOT in kinds
    assert (state.active, state.staged_notice.staged) == (7, 8)
    assert not state.reboot_pending


def test_reboot_pending_clears_without_a_staged_spool():
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7)),
            (222, r(0), loc(8, 9)),  # Reboot while ambiguous.
            (222, r(0), loc(7)),
            (222, r(0), loc(7, 8)),
        ]
    )
    assert EventKind.STAGED_AT_REBOOT not in kinds
    assert state.staged_notice is None and not state.reboot_pending


def test_reboot_without_staging_flags_nothing():
    _, kinds, state = run([(BOOT, r(100), loc(7)), (222, r(0), loc(7))])
    assert EventKind.STAGED_AT_REBOOT not in kinds
    assert state.staged_notice is None


def test_state_round_trip_with_claim_fields():
    s = ToolState(
        BOOT,
        123,
        2,
        7,
        8,
        (5,),
        None,
        42,
        staged_notice=ev.StagedAtReboot(8, 7),
        provisional=Provisional(7, 400, 42),
        since_load={7: 400, 9: 0},
        reboot_pending=True,
    )
    assert ToolState.from_json(json.loads(json.dumps(s.to_json()))) == s


def test_claim_takes_usage_held_for_a_deleted_spool():
    state = deleted(ids=(20,))
    assert state.since_load == {}  # The deleted spool's charges aren't moved.
    _, _, state = run([(BOOT, r(300), loc(20))], state)  # 20 staged: usage held
    assert (state.active, state.held_mm) == (None, 100)
    res = account(state, BOOT, r(350), loc(20), claim=20)
    assert res.claimed
    assert res.charges == [
        Charge(20, 100, "held after spool 19 was deleted"),
        Charge(20, 50, "extruded"),
    ]
    kinds = [e.kind for e in res.events]
    assert EventKind.CLAIMED in kinds and EventKind.HELD_CHARGED in kinds
    claimed = next(e for e in res.events if isinstance(e, ev.Claimed))
    assert (claimed.spool, claimed.replaced, claimed.deleted_spool) == (20, None, 19)
    s = res.state
    assert (s.active, s.held_mm, s.deleted_spool, res.resync) == (20, 0, None, True)
    assert s.since_load == {20: 150}


def test_claim_with_no_spool_active_names_none():
    _, _, state = run([(BOOT, r(100), loc())])
    assert state.active is None
    res = account(state, BOOT, r(150), loc(5), claim=5)
    assert res.claimed
    claimed = next(e for e in res.events if isinstance(e, ev.Claimed))
    assert (claimed.spool, claimed.replaced, claimed.deleted_spool) == (5, None, None)
    assert res.state.active == 5


def test_hold_deleted_drops_the_provisional_charge():
    _, _, state = run(
        [
            (BOOT, r(100), loc(19), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(19), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(19), 42),
            (BOOT, r(300, unloads=1, at_unload=100), loc(19), 42),
        ]
    )
    assert state.provisional is not None and state.since_load == {19: 200}
    state = hold_deleted(state, 19, 30)
    assert (state.provisional, state.since_load, state.held_mm) == (None, {}, 30)


def test_staged_spool_flagged_at_every_print_start():
    # S9: the staged spool is flagged again at the next print.
    _, kinds, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(100), loc(7, 8), None),
            (BOOT, r(100), loc(7, 8), 42),
            (BOOT, r(200), loc(7, 8), 42),  # first print starts
            (BOOT, r(300), loc(7, 8), None),
            (BOOT, r(300), loc(7, 8), 43),
            (BOOT, r(400), loc(7, 8), 43),  # second print starts
        ]
    )
    assert kinds.count(EventKind.STAGED_AT_PRINT) == 2
    assert (state.active, state.assigned, state.job_id) == (7, 8, 43)
    assert state.notice.active == 7
    assert state.staged_notice == ev.StagedAtPrint(staged=8, active=7)


def test_claim_in_the_same_poll_as_an_unload_moves_only_later_usage():
    # Spool 9 is staged, and spool 7 is claimed in the poll that sees the unload.
    # Handled after the unload, the claim undoes the swap to spool 9, so the usage
    # after the unload goes to spool 7. Handled first, it would only confirm spool 7,
    # and the unload would then make spool 9 active.
    charges, kinds, state = claim_run(
        [
            (BOOT, r(100), loc(7), None, None),
            (BOOT, r(200), loc(7, 9), None, None),
            (BOOT, r(500, unloads=1, at_unload=400), loc(7, 9), None, 7),
        ]
    )
    assert charges == [
        Charge(7, 100, "extruded"),
        Charge(7, 200, "before unload"),
        Charge(7, 100, "extruded"),
    ]
    assert kinds[-2:] == [EventKind.SWAP_COMMITTED, EventKind.CLAIMED]
    assert (state.active, state.evict) == (7, (9,))
    assert state.since_load == {7: 100}


def test_claim_while_a_job_waits_for_its_first_extrusion():
    _, _, state = run(
        [
            (BOOT, r(100), loc(7), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), None),
            (BOOT, r(200, unloads=1, at_unload=100), loc(7), 42),  # preheating
        ]
    )
    assert state.pending_job == 42
    res = account(state, BOOT, r(200, unloads=1, at_unload=100), loc(7, 9), 42, claim=9)
    assert res.claimed
    assert res.charges == [
        Charge(9, 100, "claimed usage since load"),
        Charge(7, -100, "moved to claimed spool"),
    ]
    assert (res.state.active, res.state.swap, res.state.pending_job) == (9, None, 42)
    # The print start then has no swap left to assume.
    _, kinds, state = run([(BOOT, r(260, unloads=1, at_unload=100), loc(9), 42)], res.state)
    assert EventKind.SWAP_ASSUMED not in kinds
    assert (state.active, state.job_id, state.provisional) == (9, 42, None)


def test_baseline_with_an_empty_location_names_no_spool():
    res = account(ToolState(), BOOT, r(100), loc())
    assert res.events == [ev.Baseline(extruded=100, spool=None)]


# Tag loads: a tag confirms a swap (D15) or assigns its spool (D10)

U7 = "77777777-0000-4000-8000-000000000007"
U9 = "99999999-0000-4000-8000-000000000009"


def tag(uuid, material_uuid="m"):
    """A load from a tag. Without `material_uuid`, a type with a UUID the bridge wrote."""
    return Material("PLA", "#73737b", uuid, material_uuid=material_uuid, **PLA_TEMPS)


def is_7(spool_id):
    """`matches` for a printer that reports spool 7's UUID."""
    return spool_id == 7


def unloaded_7(**kwargs):
    """Spool 7 active and assigned, then an idle unload the bridge watched: a swap opens."""
    _, _, state = run([(BOOT, r(100), loc(7))])
    res = account(state, BOOT, r(120, None, 1, 120), loc(7), **kwargs)
    return res.state


def kinds_of(res):
    return [e.kind for e in res.events]


def test_an_idle_unload_opens_a_watched_swap_and_a_fresh_tag_window():
    state = unloaded_7()
    assert (state.swap, state.fresh) == (SwapFlag(7), True)


def test_a_tag_with_the_spools_uuid_confirms_its_swap():
    res = account(
        unloaded_7(), BOOT, r(200, tag(U7), 1, 120), loc(7), None, is_7, tag=TagOwner(U7, (7,))
    )
    assert kinds_of(res) == [EventKind.TAG_CONFIRMED]
    assert res.events[0] == ev.TagConfirmed(7, 0)
    assert (res.state.swap, res.state.fresh, res.state.tagged) == (None, False, None)
    assert res.charges == [Charge(7, 80, "extruded")]
    # The print start finds no swap to assume, so nothing is provisional.
    _, kinds, state = run(
        [
            (BOOT, r(200, tag(U7), 1, 120), loc(7), 42),
            (BOOT, r(260, tag(U7), 1, 120), loc(7), 42),
        ],
        res.state,
        is_7,
    )
    assert EventKind.SWAP_ASSUMED not in kinds and state.provisional is None


def test_a_tag_shown_at_the_unloads_poll_confirms_the_swap():
    _, _, state = run([(BOOT, r(100), loc(7))])
    res = account(state, BOOT, r(200, tag(U7), 1, 120), loc(7), None, is_7, tag=TagOwner(U7, (7,)))
    assert kinds_of(res) == [
        EventKind.UNLOAD,
        EventKind.SWAP_UNCONFIRMED,
        EventKind.TAG_CONFIRMED,
    ]
    assert res.state.swap is None


def test_a_tag_confirms_with_no_owner_looked_up_yet():
    # The confirmation needs only the spool's UUID, which `matches` compares.
    res = account(unloaded_7(), BOOT, r(200, tag(U7), 1, 120), loc(7), None, is_7)
    assert kinds_of(res) == [EventKind.TAG_CONFIRMED]
    assert res.state.fresh  # Still waiting to learn whose the tag is.


@pytest.mark.parametrize(
    "material, matches",
    [
        (tag(U7, material_uuid=None), is_7),  # The bridge's own write, not a tag.
        (tag(U9), lambda _spool_id: False),  # Another spool's tag.
    ],
)
def test_only_a_tag_with_the_spools_own_uuid_confirms(material, matches):
    res = account(unloaded_7(), BOOT, r(200, material, 1, 120), loc(7), None, matches)
    assert EventKind.TAG_CONFIRMED not in kinds_of(res)
    assert res.state.swap is not None


def test_a_tag_shown_with_a_job_confirms_nothing():
    res = account(unloaded_7(), BOOT, r(200, tag(U7), 1, 120), loc(7), 42, is_7)
    assert EventKind.TAG_CONFIRMED not in kinds_of(res)
    assert res.state.swap is not None


def test_a_tag_never_confirms_a_runout_swap():
    # Spool 7 runs out in print 42, and the reload shows its tag again (P2, P4).
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc(7), 42),
            (BOOT, r(300), loc(7), 42),
            (BOOT, r(320, None, 1, 320), loc(7), 42),
            (BOOT, r(400, tag(U7), 1, 320), loc(7), 42),
            (BOOT, r(450, tag(U7), 1, 320), loc(7)),
        ],
        matches=is_7,
    )
    assert state.swap == SwapFlag(7, 130)
    assert not state.fresh
    # The next print assumes the same spool, as before.
    _, kinds, state = run(
        [(BOOT, r(450, tag(U7), 1, 320), loc(7), 43), (BOOT, r(500, tag(U7), 1, 320), loc(7), 43)],
        state,
        is_7,
    )
    assert EventKind.SWAP_ASSUMED in kinds and state.provisional is not None


def test_a_missed_poll_after_the_unload_is_a_blind_spell():
    state = unloaded_7()
    res = account(state, BOOT, r(150, None, 1, 120), loc(7), watched=False)
    assert res.state.swap == SwapFlag(7) and not res.state.fresh
    res = account(res.state, BOOT, r(200, tag(U7), 1, 120), loc(7), None, is_7, tag=TagOwner(U7))
    assert EventKind.TAG_CONFIRMED not in kinds_of(res)
    assert EventKind.TAG_UNKNOWN not in kinds_of(res)
    assert res.state.swap is not None


def test_an_unload_seen_after_a_blind_spell_isnt_watched():
    _, _, state = run([(BOOT, r(100), loc(7))])
    res = account(state, BOOT, r(200, tag(U7), 1, 120), loc(7), None, is_7, watched=False)
    assert kinds_of(res) == [EventKind.UNLOAD, EventKind.SWAP_UNCONFIRMED]
    assert res.state.swap == SwapFlag(7, 80) and not res.state.fresh


def test_a_reboot_after_the_unload_is_a_blind_spell():
    state = unloaded_7()
    res = account(state, BOOT + 1, r(10, tag(U7)), loc(7), None, is_7, tag=TagOwner(U7, (7,)))
    assert EventKind.TAG_CONFIRMED not in kinds_of(res)
    assert res.state.swap == SwapFlag(7, 10) and not res.state.fresh


def test_a_skipped_poll_after_the_unload_is_a_blind_spell():
    state = unloaded_7()
    res = account(state, BOOT, r(150, None, 1, 120), loc(7, 8, 9))
    assert res.skipped
    res = account(res.state, BOOT, r(200, tag(U7), 1, 120), loc(7), None, is_7)
    assert EventKind.TAG_CONFIRMED not in kinds_of(res)
    assert res.state.swap == SwapFlag(7, 80)


def test_a_fresh_tag_of_another_spool_assigns_it_once_it_is_in_the_location():
    state = unloaded_7()
    owner = TagOwner(U9, (9,))
    res = account(state, BOOT, r(200, tag(U9), 1, 120), loc(7), tag=owner)
    assert res.events == [ev.TagAssigned(9, 7)]
    assert (res.state.tagged, res.state.fresh, res.state.active) == (9, False, 7)
    assert res.charges == [Charge(7, 80, "extruded")]  # Until spool 9 is in the location.
    # Spoolman doesn't have it there yet: still waiting.
    res = account(res.state, BOOT, r(210, tag(U9), 1, 120), loc(7), tag=owner)
    assert res.state.tagged == 9 and res.events == []
    res = account(res.state, BOOT, r(230, tag(U9), 1, 120), loc(7, 9), tag=owner)
    assert res.events == [ev.TagClaimed(9, 7, None, ((7, 90),), "unload")]
    assert res.charges == [
        Charge(9, 90, "tagged usage since load"),
        Charge(7, -90, "moved to tagged spool"),
        Charge(9, 20, "extruded"),
    ]
    assert not res.claimed  # No box to clear.
    assert res.resync
    st = res.state
    assert (st.active, st.assigned, st.evict, st.swap, st.tagged) == (9, 9, (7,), None, None)


def test_a_tagged_spool_already_in_the_location_is_taken_at_once():
    res = account(unloaded_7(), BOOT, r(200, tag(U9), 1, 120), loc(7, 9), tag=TagOwner(U9, (9,)))
    assert kinds_of(res) == [EventKind.TAG_ASSIGNED, EventKind.TAG_CLAIMED]
    assert (res.state.active, res.state.tagged) == (9, None)


def test_a_fresh_tag_takes_the_place_of_the_staged_spool():
    # Spool 8 was staged, and the unload made it active; then spool 9 was loaded.
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc(7, 8)),
            (BOOT, r(120, None, 1, 120), loc(7, 8)),
        ]
    )
    assert (state.active, state.evict, state.fresh) == (8, (7,), True)
    owner = TagOwner(U9, (9,))
    res = account(state, BOOT, r(200, tag(U9), 1, 120), loc(8), tag=owner)
    assert res.events == [ev.TagAssigned(9, 8)]
    res = account(res.state, BOOT, r(210, tag(U9), 1, 120), loc(8, 9), tag=owner)
    assert res.events == [ev.TagClaimed(9, 8, None, ((8, 80),), "unload")]
    assert (res.state.active, res.state.evict) == (9, (8,))


def test_a_fresh_tag_of_the_spool_being_evicted_takes_it_back():
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc(7, 8)),
            (BOOT, r(120, None, 1, 120), loc(7, 8)),
        ]
    )
    # Spool 7 is still in the location, awaiting eviction, and its tag is loaded.
    res = account(state, BOOT, r(200, tag(U7), 1, 120), loc(7, 8), tag=TagOwner(U7, (7,)))
    assert kinds_of(res) == [EventKind.TAG_ASSIGNED, EventKind.TAG_CLAIMED]
    assert (res.state.active, res.state.assigned, res.state.evict) == (7, 7, (8,))


def test_a_fresh_tag_with_nothing_active_assigns_its_spool():
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc()),
            (BOOT, r(120, None, 1, 120), loc()),
        ]
    )
    assert (state.active, state.fresh) == (None, True)
    owner = TagOwner(U9, (9,))
    res = account(state, BOOT, r(200, tag(U9), 1, 120), loc(), tag=owner)
    assert res.events == [ev.TagAssigned(9, None), ev.HoldUnassigned()]
    res = account(res.state, BOOT, r(230, tag(U9), 1, 120), loc(9), tag=owner)
    assert res.events[0] == ev.TagClaimed(9, None, None, (), "unload")
    assert res.charges == [Charge(9, 110, "extruded")]


def test_a_fresh_tag_of_the_active_spool_does_nothing_more():
    # Spoolman first: spool 8 staged, unloaded and loaded from its own tag (S1).
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc(7, 8)),
            (BOOT, r(120, None, 1, 120), loc(7, 8)),
        ]
    )
    res = account(state, BOOT, r(200, tag(U9), 1, 120), loc(7, 8), tag=TagOwner(U9, (8,)))
    assert res.events == [] and not res.state.fresh and res.state.tagged is None


@pytest.mark.parametrize(
    "owner, refusal",
    [
        (TagOwner(U9, (9, 10)), ev.TagShared(U9, (9, 10))),
        (TagOwner(U9, (9,), (11,)), ev.TagShared(U9, (9, 11))),
        (TagOwner(U9, (), (11,)), ev.TagArchived(U9, 11)),
    ],
)
def test_a_fresh_tag_the_bridge_wont_act_on_is_refused_until_the_next_unload(owner, refusal):
    res = account(unloaded_7(), BOOT, r(200, tag(U9), 1, 120), loc(7), tag=owner)
    assert res.events == [refusal]
    assert (res.state.refused, res.state.tagged, res.state.active) == (refusal, None, 7)
    assert res.state.swap is not None  # Accounted as before.
    res = account(res.state, BOOT, r(220, tag(U9), 1, 120), loc(7), tag=owner)
    assert res.events == [] and res.state.refused == refusal
    res = account(res.state, BOOT, r(220, None, 2, 220), loc(7))
    assert res.state.refused is None


def test_a_claim_clears_a_refused_tag_and_a_tagged_spool():
    state = unloaded_7()
    res = account(state, BOOT, r(200, tag(U9), 1, 120), loc(7), tag=TagOwner(U9, (9, 10)))
    res = account(res.state, BOOT, r(210, tag(U9), 1, 120), loc(7), claim=7)
    assert res.state.refused is None
    res = account(state, BOOT, r(200, tag(U9), 1, 120), loc(7), tag=TagOwner(U9, (9,)))
    # The user claims spool 8 before spool 9 reaches the location: the user's word wins.
    res = account(res.state, BOOT, r(210, tag(U9), 1, 120), loc(7, 8), claim=8)
    assert (res.state.active, res.state.tagged) == (8, None)


def test_an_unload_drops_a_tagged_spool_still_on_its_way():
    state = unloaded_7()
    res = account(state, BOOT, r(200, tag(U9), 1, 120), loc(7), tag=TagOwner(U9, (9,)))
    res = account(res.state, BOOT, r(220, None, 2, 220), loc(7))
    assert res.state.tagged is None and res.state.fresh


def test_an_unknown_tag_is_reported_when_no_spool_is_certain():
    res = account(unloaded_7(), BOOT, r(200, tag(U9), 1, 120), loc(7), tag=TagOwner(U9))
    assert res.events == [ev.TagUnknown(U9)]
    assert res.state.refused is None and not res.state.fresh


def test_an_unknown_tag_on_a_certain_spool_is_left_to_the_uuid_checks():
    # Spool 8 is active after an S1 swap: the bridge adopts the tag's UUID or flags a
    # conflict, as for any tag (Q10).
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc(7, 8)),
            (BOOT, r(120, None, 1, 120), loc(7, 8)),
        ]
    )
    res = account(state, BOOT, r(200, tag(U9), 1, 120), loc(8), tag=TagOwner(U9))
    assert res.events == [] and not res.state.fresh


def test_a_fresh_tag_waits_for_whose_it_is():
    state = unloaded_7()
    res = account(state, BOOT, r(200, tag(U9), 1, 120), loc(7))
    assert res.events == [] and res.state.fresh
    res = account(res.state, BOOT, r(210, tag(U9), 1, 120), loc(7), tag=TagOwner(U9, (9,)))
    assert res.events == [ev.TagAssigned(9, 7)]


@pytest.mark.parametrize(
    "material",
    [
        tag(U9, material_uuid=None),  # A menu load or the bridge's write.
        Material("PLA", None, None, material_uuid="m", **PLA_TEMPS),  # A tag with no UUID.
    ],
)
def test_a_load_that_isnt_a_tags_ends_the_fresh_window(material):
    res = account(unloaded_7(), BOOT, r(200, material, 1, 120), loc(7))
    assert not res.state.fresh and res.events == []


def test_a_tag_shown_with_a_job_waits_and_a_print_start_ends_the_window():
    state = unloaded_7()
    owner = TagOwner(U9, (9,))
    res = account(state, BOOT, r(200, tag(U9), 1, 120), loc(7), 42, tag=owner)
    assert res.events == [] and res.state.fresh
    res = account(res.state, BOOT, r(260, tag(U9), 1, 120), loc(7), 42, tag=owner)
    assert EventKind.SWAP_ASSUMED in kinds_of(res)
    assert not res.state.fresh and res.state.tagged is None


def test_a_runout_unload_opens_no_fresh_window():
    _, _, state = run(
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(100), loc(7), 42),
            (BOOT, r(300), loc(7), 42),
            (BOOT, r(320, None, 1, 320), loc(7), 42),
        ]
    )
    assert state.swap == SwapFlag(7) and not state.fresh


def test_an_unload_at_the_poll_that_first_sees_a_job_opens_no_fresh_window():
    _, _, state = run([(BOOT, r(100), loc(7))])
    res = account(state, BOOT, r(120, None, 1, 120), loc(7), 42)
    assert res.state.swap == SwapFlag(7) and not res.state.fresh


def test_the_old_spools_tag_after_it_left_the_location_moves_it_back_unconfirmed():
    # S3: spool 7 moved out during its open swap, then loaded from its tag. The swap isn't
    # on an active spool, so the tag doesn't confirm it: it moves spool 7 back in.
    res = account(unloaded_7(), BOOT, r(150, None, 1, 120), loc())
    assert res.state.active is None and res.state.swap is not None
    owner = TagOwner(U7, (7,))
    res = account(res.state, BOOT, r(180, tag(U7), 1, 120), loc(), None, is_7, tag=owner)
    assert res.events[0] == ev.TagAssigned(7, None)
    assert EventKind.TAG_CONFIRMED not in kinds_of(res)
    assert res.state.swap is not None and res.state.tagged == 7


def test_the_old_spools_tag_overrides_its_move_out_at_the_same_poll():
    # Spool 7 moved out in Spoolman and loaded from its tag, both since the last poll:
    # the tag wins, so spool 7 is to go back in and be taken as loaded.
    owner = TagOwner(U7, (7,))
    res = account(unloaded_7(), BOOT, r(150, tag(U7), 1, 120), loc(), None, is_7, tag=owner)
    assert res.events[0] == ev.TagAssigned(7, 7)
    assert EventKind.TAG_CONFIRMED not in kinds_of(res)
    assert (res.state.active, res.state.tagged) == (None, 7)
    # Spool 7 back in the location: taken as loaded, with the usage held since.
    res = account(res.state, BOOT, r(160, tag(U7), 1, 120), loc(7), None, is_7, tag=owner)
    assert res.events[0] == ev.TagClaimed(7, None, None, (), "unload")
    assert (res.state.active, res.state.tagged, res.state.swap) == (7, None, None)
    assert sum(c.mm for c in res.charges if c.spool_id == 7) == 40


def test_the_old_spools_tag_overrides_a_spool_moved_in_at_the_same_poll():
    # Spool 7 swapped for spool 8 in Spoolman and loaded from its tag, both since the
    # last poll: spool 8 confirms the swap, then gives way to the tag's spool (S16).
    owner = TagOwner(U7, (7,))
    res = account(unloaded_7(), BOOT, r(150, tag(U7), 1, 120), loc(8), None, is_7, tag=owner)
    assert kinds_of(res)[0] == EventKind.TAG_ASSIGNED
    assert (res.state.active, res.state.tagged) == (8, 7)
    res = account(res.state, BOOT, r(160, tag(U7), 1, 120), loc(7, 8), None, is_7, tag=owner)
    assert ev.TagClaimed(7, 8, None, ((8, 30),), "unload") in res.events
    assert (res.state.active, res.state.evict, res.state.tagged) == (7, (8,), None)


def test_a_tag_after_an_unload_with_a_job_showing_confirms_nothing():
    # A runout in the preheat before any poll saw the job, the reload keeping spool 7's
    # tag (F8), then the job cancelled before its first extrusion: no confirmation.
    _, _, state = run([(BOOT, r(100), loc(7))])
    res = account(state, BOOT, r(120, None, 1, 120), loc(7), 42)
    res = account(res.state, BOOT, r(150, tag(U7), 1, 120), loc(7), 42, is_7)
    owner = TagOwner(U7, (7,))
    res = account(res.state, BOOT, r(150, tag(U7), 1, 120), loc(7), None, is_7, tag=owner)
    assert EventKind.TAG_CONFIRMED not in kinds_of(res)
    assert res.state.swap == SwapFlag(7, 30)


# The poll that first shows a fresh tag load, cell by cell. Spool 7 was active and
# assigned at the unload (none, for the empty tool), spool 8 is another spool, and spool 9
# is elsewhere. Between the unload and the tag load, Spoolman may have moved spool 7 out
# and spool 8 in. The rule: the tag names the spool in the tool, which ends up alone in
# the location and charged from the unload; every other spool there gives way.

K = EventKind


def tag_cell(tagged, first, second, *, empty=False):
    """The poll that shows `tagged`'s tag at location `first`, then the next at `second`,
    with the caller's moves and evictions done. Returns both results."""
    if empty:
        _, _, state = run([(BOOT, r(100), loc())])
        state = account(state, BOOT, r(120, None, 1, 120), loc()).state
    else:
        state = unloaded_7()
    uuid = f"{tagged:08d}-0000-4000-8000-000000000000"
    owner = TagOwner(uuid, (tagged,))

    def mine(spool_id):
        return spool_id == tagged

    one = account(state, BOOT, r(150, tag(uuid), 1, 120), first, None, mine, tag=owner)
    two = account(one.state, BOOT, r(160, tag(uuid), 1, 120), second, None, mine, tag=owner)
    return one, two


def charged_to(*results):
    total = {}
    for res in results:
        for c in res.charges:
            total[c.spool_id] = total.get(c.spool_id, 0) + c.mm
    return {i: mm for i, mm in total.items() if mm}


# Each cell: the tag's spool, the location at the tag poll and at the next, whether the
# tool was empty at the unload, the events at the tag poll, its evictions and charges, the
# next poll's charges, and the end state: active, assigned, evict.
CELLS = {
    # The old active spool's tag.
    "7-kept-alone": (7, [7], [7], False, [K.TAG_CONFIRMED], (), {7: 30}, {7: 10}, (7, 7, ())),
    "7-kept-8-staged": (
        7,
        [7, 8],
        [7],
        False,
        [K.TAG_KEPT, K.TAG_CONFIRMED],
        (8,),
        {7: 30},
        {7: 10},
        (7, 7, ()),
    ),
    "7-moved-out": (
        7,
        [],
        [7],
        False,
        [K.TAG_ASSIGNED, K.SWAP_UNASSIGNED, K.HOLD_UNASSIGNED],
        (),
        {},
        {7: 40},
        (7, 7, ()),
    ),
    # Spool 8 confirms the swap at the tag poll and is charged, then gives way at the next.
    "7-moved-out-8-moved-in": (
        7,
        [8],
        [7, 8],
        False,
        [K.TAG_ASSIGNED, K.SWAP_CONFIRMED],
        (),
        {8: 30},
        {7: 40, 8: -30},
        (7, 7, (8,)),
    ),
    # The tag of a spool in the location that isn't the old active one.
    "8-staged-7-kept": (
        8,
        [7, 8],
        [8],
        False,
        [K.TAG_ASSIGNED, K.TAG_CLAIMED],
        (7,),
        {8: 30},
        {8: 10},
        (8, 8, ()),
    ),
    "8-moved-in-7-moved-out": (
        8,
        [8],
        [8],
        False,
        [K.TAG_ASSIGNED, K.TAG_CLAIMED],
        (),
        {8: 30},
        {8: 10},
        (8, 8, ()),
    ),
    # The tag of a spool elsewhere: the spool charged at the tag poll gives way at the next.
    "9-7-kept": (
        9,
        [7],
        [7, 9],
        False,
        [K.TAG_ASSIGNED],
        (),
        {7: 30},
        {9: 40, 7: -30},
        (9, 9, (7,)),
    ),
    "9-7-kept-8-staged": (
        9,
        [7, 8],
        [8, 9],
        False,
        [K.TAG_ASSIGNED, K.SWAP_CONFIRMED],
        (7,),
        {8: 30},
        {9: 40, 8: -30},
        (9, 9, (8,)),
    ),
    "9-7-moved-out-8-moved-in": (
        9,
        [8],
        [8, 9],
        False,
        [K.TAG_ASSIGNED, K.SWAP_CONFIRMED],
        (),
        {8: 30},
        {9: 40, 8: -30},
        (9, 9, (8,)),
    ),
    "9-7-moved-out": (
        9,
        [],
        [9],
        False,
        [K.TAG_ASSIGNED, K.SWAP_UNASSIGNED, K.HOLD_UNASSIGNED],
        (),
        {},
        {9: 40},
        (9, 9, ()),
    ),
    # An empty tool.
    "empty-9-elsewhere": (
        9,
        [],
        [9],
        True,
        [K.TAG_ASSIGNED, K.HOLD_UNASSIGNED],
        (),
        {},
        {9: 40},
        (9, 9, ()),
    ),
    "empty-8-moved-in": (
        8,
        [8],
        [8],
        True,
        [K.TAG_ASSIGNED, K.TAG_CLAIMED],
        (),
        {8: 30},
        {8: 10},
        (8, 8, ()),
    ),
    "empty-9-8-staged": (
        9,
        [8],
        [8, 9],
        True,
        [K.TAG_ASSIGNED, K.ASSIGNMENT_CHANGED],
        (),
        {8: 30},
        {9: 40, 8: -30},
        (9, 9, (8,)),
    ),
}


@pytest.mark.parametrize("cell", list(CELLS))
def test_a_fresh_tag_load_names_the_spool_left_alone_in_the_location(cell):
    tagged, first, second, empty, kinds, evict, charged, then, end = CELLS[cell]
    one, two = tag_cell(tagged, first, second, empty=empty)
    assert [k for k in kinds_of(one) if k is not K.HOLD_EMPTY] == kinds
    assert one.state.evict == evict
    assert charged_to(one) == charged
    assert charged_to(two) == then
    st = two.state
    assert (st.active, st.assigned, st.evict, st.tagged) == (*end, None)
    assert st.swap is None and st.refused is None
    # Everything since the unload, 40 mm, ends on the tag's spool.
    assert charged_to(one, two) == {tagged: 40}


# Legal states

# A state that has seen the printer, with spool 7 active and assigned.
LEGAL = ToolState(BOOT, 100, 0, 7, 7, extruded=100)
STAGED = ev.StagedAtPrint(staged=8, active=7)


def test_a_new_tool_and_a_loaded_tool_are_legal():
    assert violations(ToolState()) == []
    assert violations(LEGAL) == []


@pytest.mark.parametrize(
    "state, rule",
    [
        (ToolState(active=7), "a tool the printer hasn't reported holds nothing"),
        (replace(LEGAL, held_mm=-1), "no counter or tally is negative"),
        (replace(LEGAL, swap=SwapFlag(7, -1)), "no counter or tally is negative"),
        (replace(LEGAL, since_load={7: 5, 9: -1}), "no counter or tally is negative"),
        (
            replace(LEGAL, evict=(5, 5)),
            "a spool awaits eviction once, and it's neither the active nor the assigned spool",
        ),
        (
            replace(LEGAL, evict=(7,)),
            "a spool awaits eviction once, and it's neither the active nor the assigned spool",
        ),
        (
            replace(LEGAL, assigned=8, evict=(8,)),
            "a spool awaits eviction once, and it's neither the active nor the assigned spool",
        ),
        (
            replace(LEGAL, active=None),
            "with no spool active, a spool is assigned only while a deleted spool's usage is held",
        ),
        (
            replace(LEGAL, swap=SwapFlag(8)),
            "an unconfirmed swap is on the active spool, or no spool is active",
        ),
        (
            replace(LEGAL, swap=SwapFlag(7, started_job=42)),
            "a swap that a print start would have closed stays open only while no spool is active",
        ),
        (
            replace(LEGAL, provisional=Provisional(8, 50)),
            "a provisional charge is on the active spool",
        ),
        (
            replace(LEGAL, swap=SwapFlag(7), provisional=Provisional(7, 50)),
            "a swap and a provisional charge aren't open together",
        ),
        (
            replace(LEGAL, deleted_spool=19),
            "a deleted spool's usage is held only while no spool is active",
        ),
        (
            replace(LEGAL, active=None, deleted_spool=19, staged_notice=STAGED, assigned=8),
            "no swap, provisional charge, or staged notice is open while a deleted spool's "
            "usage is held",
        ),
        (
            replace(LEGAL, staged_notice=STAGED),
            "a staged notice is on the assigned spool, which isn't the active one",
        ),
        (
            replace(LEGAL, job_id=42, pending_job=42),
            "a pending job isn't the job that last started",
        ),
        (
            replace(LEGAL, pending_empty=True),
            "a tool is empty at a pending job only while a job is pending",
        ),
        (
            replace(LEGAL, tagged=7),
            "a tagged spool is neither the active spool nor awaiting eviction",
        ),
        (
            replace(LEGAL, tagged=8, evict=(8,)),
            "a tagged spool is neither the active spool nor awaiting eviction",
        ),
        (
            replace(LEGAL, fresh=True, tagged=8),
            "a fresh tag load, a tagged spool, and a refused tag don't stand together",
        ),
        (
            replace(LEGAL, tagged=8, refused=ev.TagArchived("u", 9)),
            "a fresh tag load, a tagged spool, and a refused tag don't stand together",
        ),
    ],
)
def test_each_rule_for_a_legal_state_is_checked(state, rule):
    assert violations(state) == [rule]


def test_hold_deleted_keeps_a_state_legal():
    # With everything open that a deletion closes: a swap after a first unload, then a
    # print start that makes it provisional while spool 8 is staged.
    for steps in (
        [(BOOT, r(100), loc(7)), (BOOT, r(300, unloads=1, at_unload=100), loc(7))],
        [
            (BOOT, r(100), loc(7)),
            (BOOT, r(300, unloads=1, at_unload=100), loc(7)),
            (BOOT, r(300, unloads=1, at_unload=100), loc(7), 42),
            (BOOT, r(350, unloads=1, at_unload=100), loc(7), 42),
            (BOOT, r(400, unloads=1, at_unload=100), loc(7, 8), 43),
            (BOOT, r(450, unloads=1, at_unload=100), loc(7, 8), 43),
        ],
    ):
        _, _, state = run(steps)
        assert state.swap is not None or state.provisional is not None
        assert hold_deleted(state, 7, 25).deleted_spool == 7


# Event kinds


def test_an_event_kind_says_how_it_is_reported():
    assert EventKind.UNLOAD.report is Report.INFO  # The default.
    assert EventKind.SWAP_UNCONFIRMED.report is Report.WARNING
    assert EventKind.AMBIGUOUS.report is Report.LASTING
    assert EventKind.HOLD_DELETED.report is Report.STATE
    # The value is the name alone, as the ledger and saved notices store it.
    assert EventKind("ambiguous") is EventKind.AMBIGUOUS
    assert json.dumps(EventKind.AMBIGUOUS) == '"ambiguous"'
