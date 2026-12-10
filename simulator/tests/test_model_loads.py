"""Loads and manual moves on each extruder, counted as the firmware's filament tracker counts.

The expected numbers are worked by hand from the firmware's lengths: what goes past the
retraction gap counts, times the feed ratio, 380/400 = 0.95 on a Nextruder and 550/576 on
INDX.
"""

from __future__ import annotations

import pytest

from simulator.model import (
    Busy,
    Invalid,
    JobPhase,
    Material,
    PrintSpec,
    Segment,
    SimTool,
    State,
)
from simulator.tests.test_model import reload_ends
from simulator.tests.util import loaded, make, make_mmu

INDX_RATIO = 550 / 576
PLA = Material("PLA", adhoc=False)


def menu_load(sim, p) -> tuple[float, float]:
    """Load tool 0 from the menu; return what it counted before and after the type appeared."""
    at_type = []
    sim.listeners.append(
        lambda e: at_type.append(p.tools[0].extruded) if "type set" in e.text else None
    )
    base = p.tools[0].extruded
    p.load(0, source="preset", name="PETG")
    sim.advance(100)
    assert p.tools[0].path.loaded and p.tools[0].process is None and p.state is State.IDLE
    (typed,) = at_type
    return typed - base, p.tools[0].extruded - typed


def unloaded(model: str, **settings):
    """A printer whose tool 0 was just unloaded from the menu, so its gap is full."""
    sim, p = make(model, [loaded(0, PLA)], **settings)
    p.unload(0)
    sim.advance(10)
    assert p.tools[0].path.gap == p.model.gap_mm
    return sim, p


# A Nextruder's auto-retract from gap 0: +8 counts 8 (gap 0); -43, -8, -4 reach the
# 40 mm limit (invalid); +20 gap 20; -20 gap 40; +55 refills 40 and counts 15 (gap 0,
# valid); -55 gap 40 (invalid); +20 gap 20; -20 gap 40. 23 counted, 55 stored.
NEXTRUDER_AUTO_RETRACT = 23

# From a full gap: (slow + fast - gap) before the type; then the purge and the
# auto-retract; then the gap, whether the tracker trusts it, and the stored distance.
FULL_GAP = {
    # MK4S: 40 mm gap; 30 slow + 50 fast = 80, 40 past the gap; the 27 mm purge doubled by
    # the high-flow nozzle its build's first run sets; the 8 mm retract (gap 8), which the
    # auto-retract feeds back first (gap 0), then 23.
    "1.4.1": (40 * 0.95, (54 + 23) * 0.95, 40, False, 55),
    # XL: the MK4's lengths, with a standard nozzle.
    "3.1.0": (40 * 0.95, (27 + 23) * 0.95, 40, False, 55),
    # Core One L: 40 slow + 20 fast = 60, 20 past the gap; the 40 mm purge doubled by its
    # high-flow nozzle; retract, then 23.
    "8.1.0": (20 * 0.95, (80 + 23) * 0.95, 40, False, 55),
    # iX: 40 slow + 45 fast = 85, 45 past the gap; the 40 mm purge doubled by its high-flow
    # nozzle, no retract, then 23.
    "4.1.0": (45 * 0.95, (80 + 23) * 0.95, 40, False, 55),
    # Core One L INDX: 27 mm gap; 15 slow + 25 fast = 40, 13 past it; the cleaner's
    # 25 mm purge (gap 0); its M1705 auto-retract: +8 counts 8, -8 gap 8, +1 gap 7, -1
    # gap 8, 8 stored. The load's own auto-retract then finds it fully retracted.
    "8.10.0": (13 * INDX_RATIO, (25 + 8) * INDX_RATIO, 8, True, 8),
}


@pytest.mark.parametrize("model", FULL_GAP)
def test_a_menu_load_from_a_full_gap(model):
    before, after, gap, valid, stored = FULL_GAP[model]
    sim, p = unloaded(model)
    assert menu_load(sim, p) == pytest.approx((before, after))
    t = p.tools[0]
    assert (t.path.gap, t.path.gap_valid, t.path.auto_retracted) == (gap, valid, stored)


@pytest.mark.parametrize(
    ("model", "before"),
    [
        ("8.1.0", 60 * 0.95),  # 40 slow + 20 fast, all counted
        ("1.4.1", 80 * 0.95),  # 30 slow + 50 fast
        ("8.10.0", 40 * INDX_RATIO),  # 15 slow + 25 fast
    ],
)
def test_a_load_after_a_boot_counts_from_the_first_mm(model, before):
    sim, p = make(model, [SimTool(0)])
    p.reboot()
    assert p.tools[0].path.gap == 0
    assert menu_load(sim, p)[0] == pytest.approx(before)


@pytest.mark.parametrize(
    ("model", "after"),
    [
        ("8.1.0", (80 + 23) * 0.95),  # the 40 mm purge doubled, then the auto-retract
        ("1.4.1", (54 + 23) * 0.95),  # the 27 mm purge doubled
        ("4.1.0", (80 + 23) * 0.95),  # the 40 mm purge doubled
        ("8.10.0", (25 + 8) * INDX_RATIO),  # the cleaner's 25 mm, not doubled
    ],
)
def test_a_high_flow_nozzle_doubles_the_purge_except_on_indx(model, after):
    sim, p = unloaded(model)
    p.high_flow = True
    assert menu_load(sim, p)[1] == pytest.approx(after)


@pytest.mark.parametrize("model", ["8.1.0", "4.1.0"])
def test_a_standard_nozzle_purges_the_builds_length(model):
    # A user who fitted a standard nozzle to a model that ships with a high-flow one.
    sim, p = unloaded(model)
    p.high_flow = False
    assert menu_load(sim, p)[1] == pytest.approx((40 + 23) * 0.95)


def test_the_overrides_apply_and_unset_back_to_the_models():
    sim, p = unloaded("8.1.0", slow_load_mm=10, fast_load_mm=50, purge_mm=5, feed_ratio=1.0)
    # 10 slow leaves 30 of the 40 mm gap, so 20 of the 50 fast count; the 5 mm purge; the
    # retract and the auto-retract's 23.
    assert menu_load(sim, p) == pytest.approx((20, 5 + 23))
    assert p.feed_ratio == 1.0
    sim.settings.update(
        {"slow_load_mm": None, "fast_load_mm": None, "purge_mm": None, "feed_ratio": None}
    )
    p.unload(0)  # auto-retracted: a cold unload, which counts nothing
    sim.advance(10)
    # The model's: the high-flow purge of 80 mm.
    assert menu_load(sim, p) == pytest.approx((20 * 0.95, (80 + 23) * 0.95))
    assert p.feed_ratio == 0.95


def test_an_override_of_0_skips_the_step():
    sim, p = unloaded("8.1.0", slow_load_mm=0, fast_load_mm=0)
    # Nothing feeds before the type; the 80 mm high-flow purge fills the 40 mm gap and
    # counts the other 40, then the auto-retract's 23.
    assert menu_load(sim, p) == pytest.approx((0, (40 + 23) * 0.95))


@pytest.mark.parametrize(("setting", "call"), [(0, None), (None, 0.5)])
def test_a_purge_is_never_shorter_than_1_mm(setting, call):
    # 40 slow refills the full gap, so the purge counts all it feeds.
    sim, p = unloaded("8.1.0", slow_load_mm=40, fast_load_mm=0, purge_mm=setting)
    p.auto_retract = False
    p.load(0, source="preset", name="PETG", purge_mm=call)
    before = p.tools[0].extruded
    sim.advance(100)
    # The override, 0 or 0.5, is raised to 1; the 8 mm retract then only grows the gap.
    assert p.tools[0].extruded - before == pytest.approx(1 * 0.95)


@pytest.mark.parametrize(("setting", "call"), [(5, None), (None, 5)])
def test_indx_purges_the_cleaners_25_mm_whatever_the_override(setting, call):
    sim, p = unloaded("8.10.0", purge_mm=setting)
    before = p.tools[0].extruded
    p.load(0, source="preset", name="PETG", purge_mm=call)
    sim.advance(100)
    # 15 slow + 25 fast - 27 gap = 13 before the type; then the cleaner's 25, not 5, and
    # its auto-retract's 8.
    assert p.tools[0].extruded - before == pytest.approx((13 + 25 + 8) * INDX_RATIO)


@pytest.mark.parametrize(("purge", "purged"), [(12, 15), (15, 15), (0, 5)])
def test_the_ix_purges_in_5_mm_steps(purge, purged):
    # 40 slow refills the full gap, and no auto-retract follows.
    sim, p = unloaded("4.1.0", slow_load_mm=40, fast_load_mm=0, purge_mm=purge)
    p.auto_retract = False
    assert menu_load(sim, p) == pytest.approx((0, purged * 0.95))


def test_a_jam_reload_purges_its_extra_on_top_of_the_minimum():
    sim, p = make("8.1.0", [loaded(0, PLA)], slow_load_mm=40, fast_load_mm=0, purge_mm=0)
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=0))
    sim.tick(0.8 + 1)
    p.jam(0)
    before, fed = p.tools[0].extruded, p.job.fed_mm
    p.load(0)
    reload_ends(sim, p)
    # The jam left the gap full and 40 slow refills it. The purge of 0 is raised to 1, and
    # the jam adds its 60: 61 counted. The prime of 4 and retract of 8 only move the gap.
    # The reload ends the change, and the tick that ends it prints a little.
    assert p.job.phase is JobPhase.PRINTING
    ran = p.job.fed_mm - fed
    assert p.tools[0].extruded - before == pytest.approx((61 + ran) * 0.95)


def test_the_load_purge_override_wins_over_the_setting():
    sim, p = unloaded("8.1.0", purge_mm=5)
    at = p.tools[0]
    p.load(0, source="preset", name="PETG", purge_mm=10)
    sim.advance(100)
    # The unload rammed first and counted 23; then 20 of the fast load, the 10 mm purge
    # and the auto-retract's 23.
    assert at.extruded == pytest.approx((23 + 20 + 10 + 23) * 0.95)


def test_manual_moves_count_past_the_gap_and_retracts_stop_at_its_limit():
    sim, p = make("8.10.0", [loaded(0, PLA)])
    # Move E commands the mm dialed over the ratio, and the gap keeps commanded mm.
    p.retract(0, 5)
    p.retract(0, 5)
    assert p.tools[0].path.gap == pytest.approx(10 / INDX_RATIO)
    p.extrude(0, 4)  # inside the gap: nothing counts
    assert p.tools[0].path.gap == pytest.approx(6 / INDX_RATIO)
    assert p.tools[0].extruded == 0
    p.retract(0, 100)  # the gap stops at INDX's 27 mm
    assert p.tools[0].path.gap == 27
    p.extrude(0, 30)  # 27 commanded refill it, and the rest counts
    assert p.tools[0].path.gap == 0
    assert p.tools[0].extruded == pytest.approx(30 - 27 * INDX_RATIO)


def test_purge_filament_purges_and_auto_retracts_with_the_type_kept():
    # F11: the high-flow Core One L's 80 mm purge from gap 0 counts in full; the 8 mm
    # retract, which the auto-retract feeds back first, then its 23.
    sim, p = make("8.1.0", [loaded(0, PLA)])
    p.high_flow = True
    p.purge(0)
    assert p.state is State.BUSY
    sim.advance(100)
    t = p.tools[0]
    assert t.extruded == pytest.approx((80 + 23) * 0.95)
    assert (t.material, t.unload_count, t.path.loaded) == (PLA, 0, True)
    assert t.path.auto_retracted == 55 and p.state is State.IDLE


def test_purge_filament_feeds_an_auto_retract_back_first():
    # Auto-retracted, as a load leaves it: the purge's feed-back of 55 into the 40 mm gap
    # counts 15, then the 80 mm high-flow purge and the auto-retract's 23.
    sim, p = make("8.1.0", [loaded(0, PLA)])
    t = p.tools[0]
    t.path.auto_retracted, t.path.gap, t.path.gap_valid = 55.0, 40.0, False
    p.purge(0)
    sim.advance(100)
    assert t.extruded == pytest.approx((15 + 80 + 23) * 0.95)


def test_purge_filament_needs_a_stored_type_and_filament():
    sim, p = make("8.1.0", [SimTool(0)])
    with pytest.raises(Invalid, match="no type"):
        p.purge(0)
    p.tools[0].fill(PLA)
    p.set_sensors(False)
    p.pull(0)  # nothing reads it, so the type stays
    with pytest.raises(Invalid, match="no filament"):
        p.purge(0)


def test_purge_filament_waits_for_an_idle_printer():
    sim, p = make("8.1.0", [loaded(0, PLA)])
    p.purge(0)
    with pytest.raises(Busy):
        p.purge(0)
    sim.advance(100)
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=0))
    with pytest.raises(Busy, match="can't purge"):
        p.purge(0)


def test_purge_filament_isnt_modeled_with_an_mmu():
    sim, p = make_mmu(slot=0)
    with pytest.raises(Invalid, match="MMU"):
        p.purge(0)


def printing_runout(model: str, **settings):
    """A print that ran 5 mm on a tool with no gap, then ran out."""
    sim, p = make(model, [loaded(0, PLA)], **settings)
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=0))
    sim.tick(0.8 + 1)
    assert p.tools[0].extruded == pytest.approx(5 * 0.95)
    p.runout(0)
    assert p.tools[0].path.gap == 40
    return sim, p


def test_a_reload_during_a_print_on_the_mk4():
    # The change ends after the head returns; hold the return open to see the reload's end.
    sim, p = printing_runout("1.4.1", change_return_seconds=10)
    before = p.tools[0].extruded
    p.load(0)
    reload_ends(sim, p)
    assert p.job.phase is JobPhase.RETURN
    # Gap 40. Slow 30: gap 10. Fast 50: 10 refill it, 40 count. Purge 54, the high-flow
    # nozzle's 27 doubled: counts. The purge's retract 8: gap 8. The prime 4: gap 4, nothing
    # counts. The retract 8: gap 12.
    assert p.tools[0].extruded - before == pytest.approx((40 + 54) * 0.95)
    assert p.tools[0].path.gap == pytest.approx(12)
    fed = p.job.fed_mm
    sim.advance(10)  # the change's end: back to the gap 0 the runout found, 12 fed
    assert p.job.phase is JobPhase.PRINTING and p.tools[0].path.gap == 0
    # The 12 fed all refill the gap; only the print since the return ended counts.
    ran = p.job.fed_mm - fed
    assert p.tools[0].extruded - before == pytest.approx((40 + 54 + ran) * 0.95)
    sim.tick(1)  # 5 mm printed, all counted
    assert p.tools[0].extruded - before == pytest.approx((40 + 54 + ran + 5) * 0.95)


def test_a_reload_during_a_print_on_the_ix():
    sim, p = printing_runout("4.1.0", change_return_seconds=10)
    before = p.tools[0].extruded
    p.load(0)
    reload_ends(sim, p)
    assert p.job.phase is JobPhase.RETURN
    # Gap 40. Slow 40: gap 0. Fast 45: counts. Purge 80, the high-flow nozzle's: counts,
    # and no retract after it.
    # The prime 4: counts. The retract 8: gap 8.
    assert p.tools[0].extruded - before == pytest.approx((45 + 80 + 4) * 0.95)
    assert p.tools[0].path.gap == pytest.approx(8)
    fed = p.job.fed_mm
    sim.advance(10)  # the change's end: back to the gap 0 the runout found, 8 fed
    assert p.job.phase is JobPhase.PRINTING and p.tools[0].path.gap == 0
    # The 8 fed all refill the gap; only the print since the return ended counts.
    ran = p.job.fed_mm - fed
    assert p.tools[0].extruded - before == pytest.approx((45 + 80 + 4 + ran) * 0.95)
    sim.tick(1)  # 5 mm printed, all counted
    assert p.tools[0].extruded - before == pytest.approx((45 + 80 + 4 + ran + 5) * 0.95)


def test_a_reload_resumes_at_the_gap_the_runout_found():
    # The change ends after the head returns; hold the return open to see the reload's end.
    sim, p = make("1.4.1", [loaded(0, PLA)], change_return_seconds=10)
    p.retract(0, 9.5)  # commands 10: gap 10
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=0))
    sim.tick(0.8 + 1)  # 5 mm printed into the 10 mm gap: gap 5, nothing counts
    assert (p.tools[0].path.gap, p.tools[0].extruded) == (5, 0)
    # The park retracts 3 to gap 8; the runout ramming feeds 8 back and counts its 7.
    p.runout(0)
    assert p.tools[0].extruded == pytest.approx(7 * 0.95)
    p.load(0)
    reload_ends(sim, p)
    assert p.job.phase is JobPhase.RETURN
    # As on the MK4 above: (40 + 54) counted, gap 12.
    assert p.tools[0].extruded == pytest.approx((7 + 40 + 54) * 0.95)
    assert p.tools[0].path.gap == pytest.approx(12)
    fed = p.job.fed_mm
    sim.advance(10)  # the change's end: 12 - 5 = 7 fed, gap 5, nothing counts
    assert p.job.phase is JobPhase.PRINTING
    # The tick that ends the change prints a little of the gap's 5 away.
    ran = p.job.fed_mm - fed
    assert p.tools[0].path.gap == pytest.approx(5 - ran)
    assert p.tools[0].extruded == pytest.approx((7 + 40 + 54) * 0.95)
    sim.tick(1)  # 5 mm printed refill the rest of the gap and count what is over
    assert p.tools[0].path.gap == 0
    assert p.tools[0].extruded == pytest.approx((7 + 40 + 54 + ran) * 0.95)
    sim.tick(1)  # 5 mm printed, all counted
    assert p.tools[0].extruded == pytest.approx((7 + 40 + 54 + ran + 5) * 0.95)


def test_a_reload_in_the_preheat_resumes_at_its_gap():
    sim, p = make("1.4.1", [loaded(0, PLA)])
    p.retract(0, 9.5)  # commands 10: gap 10
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=5))
    sim.tick(0.8 + 1)
    assert p.job.phase is JobPhase.PREHEAT
    # The gap is still the 10 mm retract, past the park's 8, so the park doesn't move;
    # the runout ramming feeds the 10 back and counts its 7.
    p.runout(0)
    p.load(0)
    reload_ends(sim, p)
    # The change's end: 12 - 10 = 2 fed, gap 10, back to the preheat.
    assert p.job.phase is JobPhase.PREHEAT
    assert p.tools[0].path.gap == pytest.approx(10)
    assert p.tools[0].extruded == pytest.approx((7 + 40 + 54) * 0.95)


def test_a_power_loss_after_a_reload_drops_the_restore():
    # The cut comes while the head is still returning, before the change's end restores.
    sim, p = make("1.4.1", [loaded(0, PLA)], change_return_seconds=10)
    p.retract(0, 9.5)  # commands 10: gap 10
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=0))
    sim.tick(0.8 + 1)
    p.runout(0)  # at gap 5
    p.load(0)
    reload_ends(sim, p)
    assert p.job.phase is JobPhase.RETURN and p.job.restore == (0, 5)
    p.reboot(keep_job=True)  # the counters and gaps restart at 0
    sim.advance(p.settings.panic_idle_seconds + p.settings.recover_seconds + 0.01)
    # The dialog isn't a pause, so the print resumes on its own, and the filament change
    # never gets to its restore of gap 5. The unpark feeds the cut's 8 mm back into the
    # boot's gap 0: 8 * 0.95 counted, gap 0.
    assert p.job.phase is JobPhase.UNPARK and p.job.restore is None
    assert (p.tools[0].extruded, p.tools[0].path.gap) == (pytest.approx(8 * 0.95), 0)


def test_a_plain_pause_and_resume_move_nothing():
    sim, p = make("1.4.1", [loaded(0, PLA)])
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=0))
    sim.tick(0.8 + 1)
    counted = p.tools[0].extruded
    p.pause()
    sim.tick(10)
    p.resume()
    assert (p.tools[0].extruded, p.tools[0].path.gap) == (counted, 0)


def test_the_page_sees_the_models_defaults():
    sim, p = make("8.10.0", [loaded(0, PLA)])
    p.high_flow = True
    m = p.to_json()["model"]
    assert m["feed_ratio"] == INDX_RATIO
    assert (m["slow_load_mm"], m["fast_load_mm"], m["purge_mm"]) == (15, 25, 25)
    assert p.to_json()["high_flow"]
    sim, p = make("8.1.0", [loaded(0, PLA)])
    p.high_flow = True
    assert p.to_json()["model"]["purge_mm"] == 80
    kinds = {f["name"]: f["kind"] for f in sim.to_json()["setting_fields"]}
    assert kinds["purge_mm"] == kinds["feed_ratio"] == "optional"
    assert (kinds["time_scale"], kinds["start_blip"]) == ("number", "bool")


def test_the_process_shows_the_step_and_what_is_left():
    sim, p = unloaded("8.1.0")
    p.load(0, source="preset", name="PETG")
    sim.tick(4.5)  # the 40 mm slow load, then 5 of the 20 mm fast load
    assert p.to_json()["tools"][0]["process"] == {
        "kind": "load",
        "phase": "FAST",
        "remaining_mm": pytest.approx(15),
    }


def test_a_load_s_wait_shows_the_seconds_left():
    sim, p = unloaded("8.1.0", insert_seconds=3.0)
    p.load(0, source="preset", name="PETG")
    sim.tick(1.0)
    assert p.to_json()["tools"][0]["process"] == {
        "kind": "load",
        "phase": "INSERT",
        "remaining_s": pytest.approx(2),
    }


def test_a_change_in_the_preheat_keeps_the_preheat_left_over_its_return():
    sim, p = make(change_return_seconds=2.0)
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=5))
    sim.tick(0.8 + 1)
    assert p.job.phase is JobPhase.PREHEAT
    left = p.job.remaining
    p.runout(0)
    p.load(0)
    while p.job.phase is not JobPhase.RETURN:
        sim.tick(0.1)
    while p.job.phase is JobPhase.RETURN:
        sim.tick(0.1)
    assert p.job.phase is JobPhase.PREHEAT
    assert p.job.remaining == pytest.approx(left - 0.1, abs=0.11)


def test_a_purge_stops_when_the_pick_clears_the_type():
    sim, p = make("3.1.0", [loaded(0, PLA), loaded(1, PLA)])
    p.set_sensor_fault(1, True)
    p.purge(1)  # the pick's idle sensor clear counts an unload and clears T1's type
    assert p.tools[1].material is None and p.tools[1].process is None
    assert p.state is State.IDLE


def test_the_jobs_timer_is_paused_through_a_changes_return():
    sim, p = printing_runout("1.4.1", change_return_seconds=10)
    p.load(0)
    reload_ends(sim, p)
    assert p.job.phase is JobPhase.RETURN
    before = p.job.time_printing
    sim.advance(5)
    assert p.job.phase is JobPhase.RETURN
    assert p.job.time_printing == before


def phases(sim, p, seconds: float) -> list[tuple[str, bool, float]]:
    """Tick tool 0's load in small steps; return each phase it shows, with whether the
    sensor read filament and what the tool had counted when the phase began."""
    t, seen = p.tools[0], []
    base = t.extruded
    for _ in range(round(seconds / 0.1)):
        if t.process is not None and (not seen or seen[-1][0] != t.process.phase):
            seen.append((t.process.phase, p.filament_present(t), t.extruded - base))
        sim.tick(0.1)
    assert t.process is None
    return seen


def test_a_tag_load_autoloads_with_no_continue():
    """The tag load traced as `F4-load-tag`: the gears turn while the filament goes in, the
    slow feed counts what they turned past the gap, then the wait for the tag's
    temperature, then a menu load's fast feed and purge, with no Continue and no park
    before the purge."""
    sim, p = unloaded(
        "8.1.0",
        insert_seconds=2,
        assist_mm=12,
        heat_seconds=5,
        continue_seconds=60,
        purge_park_seconds=60,
        color_seconds=1,
    )
    p.pull(0)  # the menu unload left the filament in the sensor
    base = p.tools[0].extruded
    p.load(0, source="tag", name="PETG")
    seen = phases(sim, p, 60)
    names = [name for name, _present, _counted in seen]
    assert names[:6] == ["INSERT", "ASSIST", "SLOW", "HEAT", "FAST", "PURGE"]
    assert "PARK" not in names and names.count("ASK") == 1  # the color question only
    by_phase = {name: (present, counted) for name, present, counted in seen[:6]}
    assert by_phase["INSERT"] == (False, 0) and by_phase["ASSIST"] == (False, 0)
    # Each move counts whole when it's planned, so a phase shows its own move counted.
    assert by_phase["SLOW"] == (True, pytest.approx(12 * 0.95))
    assert by_phase["HEAT"] == (True, pytest.approx(12 * 0.95))
    assert by_phase["FAST"] == (True, pytest.approx((12 + 20) * 0.95))
    assert by_phase["PURGE"] == (True, pytest.approx((12 + 20 + 80) * 0.95))
    # 11, 19, 76 for the 80 mm high-flow purge, and the auto-retract's 22, as the trace.
    counted = p.tools[0].extruded - base
    assert counted == pytest.approx((12 + 20 + 80 + NEXTRUDER_AUTO_RETRACT) * 0.95)


def test_a_tag_load_from_the_extruder_sensor_counts_as_a_menu_load():
    """With no assisted insertion, as when the filament goes straight into the extruder's
    sensor, the autoload counts what a menu load counts."""
    sim, p = unloaded("8.1.0")
    base = p.tools[0].extruded
    p.load(0, source="tag", name="PETG")
    sim.advance(100)
    before, after, *_ = FULL_GAP["8.1.0"]
    assert p.tools[0].extruded - base == pytest.approx(before + after)


def test_the_previews_tag_load_takes_a_menu_loads_steps():
    sim, p = make("8.1.0", [SimTool(0)], insert_seconds=1, continue_seconds=1, assist_mm=12)
    p.start_print(PrintSpec([Segment(0, 100)]))
    sim.advance(2)
    p.tap_through()  # the preview's load
    p.load(0, source="tag", name="PETG")
    assert [s.phase for s in p.tools[0].process.steps[:3]] == ["INSERT", "ASK", "SLOW"]


def test_a_runout_reload_from_a_tag_takes_a_menu_loads_steps():
    """A tag on the reader starts an autoload only outside a change (`check_autoload`); the
    reload a runout waits for runs the change's own load, a tag's type or not."""
    sim, p = make("8.1.0", [loaded(0, PLA)], assist_mm=12)
    p.start_print(PrintSpec([Segment(0, 1000)], preheat_s=0))
    sim.advance(10)
    p.runout(0)
    while p.tools[0].material is not None:
        sim.tick(0.1)
    assert p.job.wait_tool == 0
    p.load(0, source="tag", name="PETG")
    names = [s.phase for s in p.tools[0].process.steps]
    assert "ASSIST" not in names and "HEAT" not in names
    assert names[:4] == ["SLOW", "FAST", "PARK", "TYPE"]


# When a move counts: the planner counts a move when it's planned (F3), so each of the
# pause's moves counts whole as it starts, and then only takes its time.


def ticks_through(sim, t, phase: str) -> list[float]:
    """Tick tool `t`'s process 0.1 s at a time while it shows `phase`; return what it had
    counted at each tick."""
    seen = []
    while t.process is not None and t.process.phase == phase:
        seen.append(t.extruded)
        sim.tick(0.1)
    return seen


def test_the_purge_counts_whole_with_the_type():
    """F3: the poll that first shows the type shows the whole purge, 76 mm, and a poll
    while the purge runs sees nothing more."""
    sim, p = unloaded("8.1.0")
    t = p.tools[0]
    base = t.extruded
    p.load(0, source="preset", name="PETG")
    while t.material is None:
        sim.tick(0.1)
    assert t.process.phase == "PURGE"
    assert t.extruded - base == pytest.approx((20 + 80) * 0.95)
    during = ticks_through(sim, t, "PURGE")
    assert len(during) > 50  # 80 mm at 10 mm/s
    assert during == [pytest.approx(base + 100 * 0.95)] * len(during)


def test_a_stored_distance_feeds_back_before_the_slow_feed_is_planned():
    """F29-sensors-off-print's menu load: the stored 55 mm is fed back, and the feed back
    runs before the slow feed is planned, so 14, 38 and 19 count apart."""
    sim, p = unloaded("8.1.0")
    t = p.tools[0]
    t.path.auto_retracted = 55.0  # as a cancelled print's end left it
    base = t.extruded
    p.load(0, source="preset", name="PETG")
    back = ticks_through(sim, t, "FEED_BACK")
    assert len(back) > 10  # 55 mm at 10 mm/s
    assert back == [pytest.approx(base + 15 * 0.95)] * len(back)
    slow = ticks_through(sim, t, "SLOW")
    assert slow == [pytest.approx(base + 55 * 0.95)] * len(slow)
    assert t.process.phase == "FAST"
    assert t.extruded - base == pytest.approx(75 * 0.95)


def test_a_cancel_mid_purge_keeps_the_whole_purge():
    """The planner counted the whole purge when it planned it, and a stop that discards the
    rest doesn't take that back (`planner.cpp:2207-2208`)."""
    sim, p = make("8.1.0", [loaded(0, PLA)])
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=0))
    sim.tick(0.8 + 1)
    p.runout(0)
    t = p.tools[0]
    p.load(0)
    while t.material is None:
        sim.tick(0.1)
    planned = t.extruded
    sim.tick(2.0)  # 20 of the 80 mm purge run
    assert t.process.phase == "PURGE" and t.process.remaining == pytest.approx(60)
    p.cancel()
    # Only the end's auto-retract counts after it: the rest of the purge counted already.
    assert t.process is None
    assert t.extruded - planned == pytest.approx(NEXTRUDER_AUTO_RETRACT * 0.95)


def test_the_ix_purges_five_mm_at_a_time():
    """The iX plans each 5 mm of its purge once the one before has run, between its nozzle
    cleaner's moves (`nozzle_cleaner_purge_sequence`)."""
    sim, p = unloaded("4.1.0")
    t = p.tools[0]
    p.load(0, source="preset", name="PETG")
    while t.material is None:
        sim.tick(0.1)
    typed = t.extruded
    sim.tick(0.25)  # halfway through the first 5 mm: it has counted
    assert t.extruded == pytest.approx(typed)
    sim.tick(0.5)  # the second 5 mm is planned
    assert t.extruded == pytest.approx(typed + 5 * 0.95)


def test_a_prints_prime_and_retract_are_planned_together():
    """After Yes at a print's color question the prime and the retract are both planned
    before either runs (`load_finalize_process`)."""
    sim, p = make("8.1.0", [loaded(0, PLA)])
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=0))
    sim.tick(0.8 + 1)
    p.runout(0)
    t = p.tools[0]
    p.load(0)
    while t.process.phase != "PRIME":
        sim.tick(0.1)
    # The purge's retract left a gap of 8; the prime fills part of it, and the retract after
    # it has grown it again, though the prime hasn't run yet.
    lengths = p.model.extruder.lengths
    gap = 2 * lengths.retract_mm - lengths.prime_mm
    assert (t.path.gap, t.process.remaining) == (gap, lengths.prime_mm)
