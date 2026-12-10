"""Prints and what happens during them: docs/scenarios.md rows P1 to P12."""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace

import pytest

from integration.conftest import (
    PETG,
    UUID_FIELD,
    World,
    baseline,
    charged,
    charges,
    event_fields,
    events,
    logged,
    print_spec,
)
from integration.faults import archive_spool
from simulator.model import JobPhase, PrintSpec, Reason, Segment, State
from spoolman_prusalink.events import StagedAtPrint, SwapAssumed


async def test_p2_runout_with_spoolman_updated_during_pause(world: World):
    """Runout mid-print, Spoolman fixed during the pause: the rest goes to the new spool."""
    w = world
    a, b = w.spools["A"], w.spools["B"]
    records = await w.poll()
    assert len(events(records, "baseline")) == 1
    start = w.tool.extruded

    # Scan, blip and preheat take 0.9 s, so this is a few tenths of a second of printing.
    # The bridge sees a print start when the counter rises more than FIRST_EXTRUSION_MM
    # past where it first saw the job, about 28 mm in the 0.3 s between these polls.
    w.printer.start_print(PrintSpec([Segment(0, 400)], duration_s=4, preheat_s=0.5))
    w.advance(1.2)
    assert w.printer.state is State.PRINTING and w.tool.extruded > start
    records = await w.poll()
    w.advance(0.3)
    records += await w.poll()
    assert w.charged(records, "A") == w.tool.extruded - start

    # The runout unloads mid-print with nearly all of A left in Spoolman.
    w.printer.runout(0)
    records = await w.poll()
    assert len(events(records, "unload")) == 1
    assert len(events(records, "swap_unconfirmed")) == 1
    flag = await w.flag("A")
    assert flag is not None and "mid-print with" in flag
    at_runout = w.tool.extruded_at_unload

    # Spoolman is updated during the pause, before the reload.
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    assert len(events(records, "swap_confirmed")) == 1

    # The reload keeps the old type, as the firmware does: the printer shows A again.
    mark = w.mark()
    w.printer.load(0)
    await w.run_until(lambda: w.printer.state is State.PRINTING, poll_every=1.0)
    assert w.material() == ("PLA", "#73737b", w.uuids["A"])
    await w.run_until(
        lambda: w.printer.state is State.FINISHED and w.printer.job is None, poll_every=1.0
    )
    records = w.since(mark) + await w.poll()
    # Everything after the runout went to B; A got nothing more.
    assert w.charged(records, "A") == 0
    assert w.charged(records, "B") == w.counter - at_runout
    assert {r["spool_id"] for r in charges(w.since(0))} == {a, b}

    # Idle with the printer still showing A: the queued write of B runs now.
    assert w.requests("PUT") != []
    w.advance(1.5)
    assert w.printer.job is None
    minted = await w.spoolman.extra(b, "instance_uuid")
    assert minted is not None
    assert w.material() == (PETG[0], PETG[1], minted)
    puts = len(w.requests("PUT"))
    records = await w.poll()
    assert len(w.requests("PUT")) == puts
    assert events(records) == []


@pytest.mark.parametrize("restart", [False, True])
async def test_p2_runout_reload_keeps_the_old_tag(
    world: World, restart: bool, caplog: pytest.LogCaptureFixture
):
    """A runout reload shows the old spool's tag: the new spool doesn't take its UUID (#66).

    The old spool is archived, so Spoolman's list no longer shows who has the UUID. The
    bridge remembers seeing it with the old spool; after a restart it didn't see the tag
    load, so it doesn't trust it.
    """
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    # A was loaded from its tag, which Spoolman's UUID for A matches.
    w.tool.material = replace(
        w.tool.material, material_uuid=str(uuid.uuid4()), package_uuid=str(uuid.uuid4())
    )
    records = await w.poll()
    assert len(events(records, "baseline")) == 1

    start = w.tool.extruded
    w.printer.start_print(PrintSpec([Segment(0, 400)], duration_s=4, preheat_s=0.5))
    w.advance(1.2)
    assert w.tool.extruded > start
    await w.poll()
    w.advance(0.3)
    await w.poll()
    w.printer.runout(0)
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1

    # A is used up and archived, and B goes in.
    await archive_spool(w.spoolman.client, a)
    await w.move("B", w.tool_location)
    records = await w.poll()
    assert len(events(records, "swap_confirmed")) == 1
    if restart:
        await w.restart()

    w.printer.load(0)
    await w.run_until(lambda: w.printer.state is State.PRINTING, poll_every=1.0)
    assert w.material() == ("PLA", "#73737b", w.uuids["A"])
    assert w.tool.material.material_uuid is not None  # The reload kept A's tag.
    await w.run_until(
        lambda: w.printer.state is State.FINISHED and w.printer.job is None, poll_every=1.0
    )
    await w.poll()
    w.advance(1.5)
    await w.poll()

    # B gets a UUID of its own, written over A's tag.
    minted = await w.spoolman.extra(b, UUID_FIELD)
    assert minted is not None and minted != w.uuids["A"]
    assert w.material() == (PETG[0], PETG[1], minted)
    assert await w.spoolman.extra(a, UUID_FIELD) == w.uuids["A"]


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


async def stage_b(w: World) -> None:
    """Spoolman says B is in the tool with no unload: B is staged, A still charged."""
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    assert len(events(records, "swap_staged")) == 1


async def finish(w: World, state: State = State.FINISHED) -> list[dict]:
    """Run the print to its end, polling every second, and return what the polls wrote."""
    return await w.run_until(
        lambda: w.printer.state is state and w.printer.job is None, poll_every=1.0
    )


async def test_p8_cancelled_during_preheat_is_not_a_print_start(
    world: World, caplog: pytest.LogCaptureFixture
):
    """Print cancelled in preheat: not a print start, so the open swap is still confirmed."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)

    w.printer.extrude(0, 30)  # counts 30
    await w.unload()  # It rams 23 first: 1030 + 23 * 0.95 = 1051.85.
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1
    await w.swap_cycle(source="tag", name=PETG[0], color=PETG[1])
    records = await w.poll()
    # LOADS["8.1.0"], 116.85, on top of 1051.85: 1168.70, so 1168 - 1051 = 117.
    assert w.charged(records, "A") == 117
    # A is still active and the printer shows B's tag, so that poll wrote A back.
    await w.run_until(lambda: w.printer.job is None)

    # Scan and blip take 0.4 s, so at 0.5 s the printer is preheating with a job.
    start = w.tool.extruded
    w.printer.start_print(print_spec())
    w.advance(0.5)
    assert w.printer.state is State.PRINTING and w.printer.job is not None
    records = await w.poll()
    assert events(records) == []
    w.advance(0.2)
    records = await w.poll()
    assert events(records) == []
    assert w.tool.extruded == start

    # Spoolman is fixed during the preheat: the swap is still open, so this confirms it.
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    assert event_fields(records, "swap_confirmed") == [{"mm": 117, "from_spool": a, "to_spool": b}]
    assert w.charged(records, "B") == 117
    assert w.charged(records, "A") == -117

    w.printer.cancel()
    records = await finish(w, State.STOPPED)
    assert w.tool.extruded == start
    assert charges(records) == []
    assert events(w.since(0), "swap_assumed") == []
    assert not any("provisionally" in m for m in warnings(caplog))
    assert await w.flag("A") is None


async def test_p8_cancel_ramming_is_not_a_print_start(world: World):
    """A cancel's ramming in preheat isn't a print start: a later Spoolman fix confirms."""
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)

    await w.unload()  # Auto-retracted since the baseline's load: a cold unload.
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1
    await w.swap_cycle(source="preset", name="PLA")
    await w.poll()
    await w.run_until(lambda: w.printer.job is None)
    # Fed since the reload's auto-retract, so the cancel rams the whole sequence.
    w.printer.extrude(0, 30)
    await w.run_until(lambda: w.tool.process is None)
    await w.poll()

    w.printer.start_print(print_spec())
    w.advance(0.5)
    assert w.printer.state is State.PRINTING and w.printer.job is not None
    records = await w.poll()
    assert events(records) == []
    mark, start = w.mark(), w.counter
    w.printer.cancel()
    records = await w.run_until(lambda: w.printer.job is None, poll_every=0.1)
    records += await w.poll()
    # The auto-retract's 23 mm at 0.95, 21.85, counted while the job parks.
    assert w.counter - start in (21, 22)
    assert w.charged(w.since(mark), "A") == w.counter - start
    assert events(w.since(mark), "swap_assumed") == []
    assert "assumed reloaded" not in (await w.flag("A") or "")

    # Spoolman is fixed after the cancel: the swap is still open, so this confirms it.
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    confirmed = event_fields(records, "swap_confirmed")
    assert [(e["from_spool"], e["to_spool"]) for e in confirmed] == [(a, b)]


async def test_p8_preview_load_is_not_a_print_start(world: World):
    """A load at the preview, unpolled, then a cancel in preheat: no print start (BF23)."""
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    await w.unload()
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1

    # A print on the empty tool: the preview warns, then asks for a load.
    w.printer.start_print(PrintSpec([Segment(0, 400, "PLA")], duration_s=4, preheat_s=0.5))
    w.station.tick_until(lambda: w.printer.job.waits_for(Reason.PREVIEW))
    await w.poll()
    w.printer.tap_through()
    assert w.printer.job.phase is JobPhase.WAIT_LOAD
    mark = w.mark()
    # No poll during the load, which counts while the printer reads BUSY with no job.
    w.printer.load(0, source="preset", name="PLA")
    w.station.tick_until(lambda: w.printer.job.phase is JobPhase.PREHEAT)
    await w.poll()
    job = w.printer.job
    w.printer.cancel()
    await w.run_until(lambda: w.printer.job is not job, poll_every=0.1)
    assert events(w.since(mark), "swap_assumed") == []
    # The load and the cancel's ramming went to A, as usage since the unload.
    assert w.charged(w.since(mark), "A") > 0

    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    confirmed = event_fields(records, "swap_confirmed")
    assert [(e["from_spool"], e["to_spool"]) for e in confirmed] == [(a, b)]


async def test_p9_restart_after_a_failure_is_a_new_print_start(
    world: World, caplog: pytest.LogCaptureFixture
):
    """A print cancelled and started again under a new job ID is a second print start."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    await stage_b(w)
    msg = StagedAtPrint(staged=b, active=a).message

    start = w.counter
    mark = w.mark()
    records = await w.start_print(print_spec())
    assert event_fields(records, "staged_at_print") == [{"staged": b, "active": a}]
    first = w.printer.job.id

    # The print fails part way and is cancelled.
    w.advance(0.5)
    w.printer.cancel()
    await finish(w, State.STOPPED)
    w.printer.dismiss()

    records = await w.start_print(print_spec())
    assert w.printer.job.id != first
    assert event_fields(records, "staged_at_print") == [{"staged": b, "active": a}]
    await finish(w)
    records = w.since(mark) + await w.poll()

    assert len(events(w.since(0), "staged_at_print")) == 2
    starts = [r for r in caplog.records if r.levelno == logging.WARNING and msg in r.getMessage()]
    assert len(starts) == 2
    assert w.charged(records, "A") == w.counter - start
    assert w.charged(records, "B") == 0


async def test_p11_pause_and_resume_changes_nothing(world: World, caplog: pytest.LogCaptureFixture):
    """Pause and resume with no filament change: one print start, and the counter carries on."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    await baseline(w)
    # A print start on its own writes nothing, so stage B first: then a start writes
    # staged_at_print, and a resume counted as a second start would write it again.
    await stage_b(w)
    start = w.counter

    mark = w.mark()
    await w.start_print(print_spec())
    w.printer.pause()
    await w.poll()
    paused = w.mark()
    w.advance(2.0)
    assert w.printer.state is State.PAUSED
    assert await w.poll() == []
    assert w.since(paused) == []

    w.printer.resume()
    await finish(w)
    records = w.since(mark) + await w.poll()
    assert [e["event"] for e in events(records)] == ["staged_at_print"]
    assert w.charged(records, "A") == w.counter - start
    assert {r["spool_id"] for r in charges(records)} == {w.spools["A"]}
    # Counted by text: a bridge on a shared Spoolman also warns about other suites' claims.
    assert len([m for m in warnings(caplog) if "print started" in m]) == 1


async def test_p10_spoolman_changed_mid_print_is_staged(world: World):
    """Spoolman changed mid-print with no unload: staged, the old spool charged until unload."""
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    start = w.counter

    mark = w.mark()
    await w.start_print(print_spec())
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    assert len(events(records, "swap_staged")) == 1

    await finish(w)
    records = w.since(mark) + await w.poll()
    assert w.charged(records, "A") == w.counter - start
    assert w.charged(records, "B") == 0
    w.printer.dismiss()

    # 1000, the print's 380 and its end's 23 mm ram, 21.85: 1401.85. The ram left the
    # filament 55 mm retracted, so the extrude feeds 15 past the gap first, then counts the
    # 10 dialed, and the unload rams 23: (15 + 23) * 0.95 + 10 = 46.1, so 1447.95.
    w.printer.extrude(0, 10)
    await w.unload()
    records = await w.poll()
    assert event_fields(records, "swap_committed") == [{"from_spool": a, "to_spool": b}]
    assert w.charged(records, "A") == 46

    records = await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1])
    records += await w.poll()
    # LOADS["8.1.0"], 116.85, on top of 1447.95: 1564.80, so 1564 - 1447 = 117.
    assert w.charged(records, "B") == 117
    assert w.charged(records, "A") == 0


async def test_p12_power_panic_resume_keeps_the_job(world: World, caplog: pytest.LogCaptureFixture):
    """Power loss mid-print and resume: a reboot with the same job, so no new print start."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    await stage_b(w)

    mark = w.mark()
    records = await w.start_print(print_spec())
    assert len(events(records, "staged_at_print")) == 1
    job = w.printer.job.id
    before_cut = charged(w.since(mark), a)

    # Some printing the bridge never sees, then the power goes.
    w.advance(0.2)
    w.printer.set_power("off")
    assert await w.poll() == []
    assert logged(caplog, logging.WARNING, "unreachable")
    w.advance(3.0)

    old_boot = w.printer.boot_id
    w.printer.set_power("on", resume=True)
    # The printer boots IDLE with no job and resumes the print 1.5 s later.
    assert w.printer.state is State.IDLE and w.printer.job is None
    records = await w.run_until(lambda: w.printer.state is State.BUSY, poll_every=0.5)
    # Recovery: BUSY, PAUSED while unparking, PRINTING. The end of BUSY feeds back the 8 mm
    # the cut retracted, which counts 8 * 0.95 = 7.6 from 0.
    records += await w.run_until(lambda: w.printer.state is not State.BUSY, poll_every=0.5)
    assert w.printer.state is State.PAUSED and w.counter == 7
    records += await w.run_until(lambda: w.printer.state is State.PRINTING, poll_every=0.5)
    assert w.printer.job.id == job
    # The printing the bridge never saw is lost with the counter, not held.
    assert event_fields(records, "reboot") == [
        {"from_boot": old_boot, "to_boot": w.printer.boot_id, "kept_mm": 0}
    ]
    assert logged(caplog, logging.WARNING, "reachable again")
    assert events(records, "staged_at_print") == []
    # The reboot flags the staged spool, as row S9 says.
    assert event_fields(records, "staged_at_reboot") == [{"staged": b, "active": a}]

    # After the reboot A is charged the counter from 0, the feed-back included.
    await finish(w)
    records = w.since(mark) + await w.poll()
    assert len(events(records, "staged_at_print")) == 1
    assert w.charged(records, "B") == 0
    assert w.charged(records, "A") == before_cut + w.counter


async def to_mid_print(w: World) -> tuple[int, list[dict]]:
    """Baseline, then start a print and poll until it's counted: the counter at baseline."""
    await baseline(w)
    start = w.counter
    records = await w.start_print(print_spec())
    assert events(records) == []
    return start, records


async def reload_after_runout(w: World) -> list[dict]:
    """Reload the type the unload left, as a runout's reload does. The print resumes by itself.

    Polls every second, as during a real pause, and returns what the polls wrote.
    """
    w.printer.load(0)
    records = await w.run_until(lambda: w.tool.process is None, poll_every=1.0)
    assert w.material() == ("PLA", "#73737b", w.uuids["A"])
    return records


async def test_p1_normal_print(world: World):
    """Normal print: each poll charges the active spool the counter's change since the last."""
    w = world
    a = w.spools["A"]
    start, records = await to_mid_print(w)
    assert w.charged(records, "A") == w.counter - start

    mark = w.mark()
    last = w.counter
    while w.printer.state is not State.FINISHED:
        w.advance(1.0)
        records = await w.poll()
        assert w.charged(records, "A") == w.counter - last
        assert events(records) == []
        last = w.counter
    assert w.printer.job is None

    assert w.charged(w.since(mark), "A") > 0
    assert {r["spool_id"] for r in charges(w.since(0))} == {a}
    assert w.charged(w.since(0), "A") == w.counter - start
    assert await w.used("A") > 0
    assert await w.flag("A") is None
    assert w.requests("PUT") == []


async def test_p3_runout_with_spoolman_updated_after_the_print(world: World):
    """Runout, Spoolman fixed after the print: the swap stays open, then moves the rest."""
    w = world
    a, b = w.spools["A"], w.spools["B"]
    start, _ = await to_mid_print(w)

    w.printer.runout(0)
    records = await w.poll()
    assert len(events(records, "unload")) == 1
    assert len(events(records, "swap_unconfirmed")) == 1
    flag = await w.flag("A")
    assert flag is not None and "mid-print with" in flag
    at_runout = w.tool.extruded_at_unload

    # The reload and the rest of the print, with Spoolman left alone: the same job carries
    # on, so it isn't a print start and the swap stays open.
    mark = w.mark()
    await reload_after_runout(w)
    await finish(w)
    records = w.since(mark) + await w.poll()
    assert events(records) == []
    assert events(w.since(0), "swap_assumed") == []
    assert w.charged(w.since(0), "A") == w.counter - start
    assert w.charged(w.since(0), "B") == 0

    # Spoolman is updated after the print: the usage since the runout moves to B.
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    since_runout = w.counter - at_runout
    assert event_fields(records, "swap_confirmed") == [
        {"mm": since_runout, "from_spool": a, "to_spool": b}
    ]
    assert w.charged(records, "B") == since_runout
    assert w.charged(records, "A") == -since_runout
    assert w.charged(w.since(0), "A") == at_runout - start

    # Idle with the printer still showing A: the bridge writes B.
    w.advance(1.5)
    assert w.printer.job is None
    minted = await w.spoolman.extra(b, "instance_uuid")
    assert minted is not None
    assert w.material() == (PETG[0], PETG[1], minted)


async def test_p4_runout_reloaded_with_no_spoolman_change(
    world: World, caplog: pytest.LogCaptureFixture
):
    """Runout reloaded, Spoolman never changed: assumed at the next print, kept at the unload."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a = w.spools["A"]
    start, _ = await to_mid_print(w)

    w.printer.runout(0)
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1
    at_runout = w.tool.extruded_at_unload
    await reload_after_runout(w)
    await finish(w)
    await w.poll()
    w.printer.dismiss()
    assert events(w.since(0), "swap_assumed") == []

    # The next print's first extrusion closes the swap as the same spool, provisionally.
    records = await w.start_print(print_spec())
    msg = SwapAssumed(spool=a, job=None).message
    assert event_fields(records, "swap_assumed") == [
        {"spool": a, "job": w.printer.job.id, "returned": False}
    ]
    assert logged(caplog, logging.WARNING, f"[{w.tool_location}] {msg}")
    provisional = w.counter - at_runout
    flag = await w.flag("A")
    assert flag is not None
    assert f"{provisional} mm" in flag and "charged to it provisionally" in flag

    # The next unload keeps the usage on A and clears the provisional flag.
    await finish(w)
    w.printer.dismiss()
    w.printer.extrude(0, 10)
    await w.unload()
    records = await w.poll()
    assert event_fields(records, "provisional_kept") == [
        {"mm": w.tool.extruded_at_unload - at_runout, "spool": a}
    ]
    assert len(events(records, "swap_unconfirmed")) == 1
    flag = await w.flag("A") or ""
    assert "provisionally" not in flag
    assert {r["spool_id"] for r in charges(w.since(0))} == {a}
    assert w.charged(w.since(0), "A") == w.tool.extruded_at_unload - start


async def test_p5_planned_color_changes_are_unloads(world: World):
    """Two `M600` color changes: each an unload, one confirmed in Spoolman, one left open."""
    w = world
    a, b, c = w.spools["A"], w.spools["B"], w.spools["C"]
    await baseline(w)
    start = w.counter
    spec = PrintSpec([Segment(0, 400)], duration_s=4, preheat_s=0.5, color_changes_mm=[150, 300])

    mark = w.mark()
    records = await w.start_print(spec)
    assert events(records) == []
    await w.run_until(lambda: w.printer.state is State.ATTENTION, poll_every=1.0)
    records = await w.poll()
    assert len(events(w.since(mark), "unload")) == 1
    assert len(events(w.since(mark), "swap_unconfirmed")) == 1
    first = w.tool.extruded_at_unload
    assert w.charged(w.since(0), "A") == first - start

    # The first change is a new spool, and Spoolman is updated during the pause.
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    assert len(events(records, "swap_confirmed")) == 1

    # The second change isn't recorded in Spoolman, and stays open past the print.
    mark = w.mark()
    await reload_after_runout(w)
    await w.run_until(lambda: w.printer.state is State.ATTENTION, poll_every=1.0)
    await w.poll()
    assert len(events(w.since(mark), "unload")) == 1
    assert len(events(w.since(mark), "swap_unconfirmed")) == 1
    second = w.tool.extruded_at_unload
    flag = await w.flag("B")
    assert flag is not None and "mid-print with" in flag
    await reload_after_runout(w)
    await finish(w)
    await w.poll()

    records = w.since(0)
    assert len(events(records, "unload")) == 2
    assert len(events(records, "swap_unconfirmed")) == 2
    assert len(events(records, "swap_confirmed")) == 1
    # The same job carrying on is never a print start.
    assert events(records, "swap_assumed") == []
    assert events(records, "staged_at_print") == []
    assert w.charged(records, "A") == first - start
    assert w.charged(records, "B") == w.counter - first

    # Still open after the print: Spoolman updated now moves everything since the change.
    await w.move("B", w.shelf)
    await w.move("C", w.tool_location)
    records = await w.poll()
    since_second = w.counter - second
    assert event_fields(records, "swap_confirmed") == [
        {"mm": since_second, "from_spool": b, "to_spool": c}
    ]
    records = w.since(0)
    assert w.charged(records, "B") == second - first
    assert w.charged(records, "C") == since_second
    assert {r["spool_id"] for r in charges(records)} == {a, b, c}


async def test_p6_jam_is_an_unconfirmed_swap_and_its_purge_is_charged(world: World):
    """Jam with an unload: an unconfirmed swap, and the reload's longer purge is charged."""
    w = world
    a = w.spools["A"]
    start, _ = await to_mid_print(w)

    w.printer.jam(0)
    assert w.printer.state is State.ATTENTION
    records = await w.poll()
    assert len(events(records, "unload")) == 1
    assert len(events(records, "swap_unconfirmed")) == 1
    at_jam = w.tool.extruded_at_unload

    # The reload after a jam purges 60 mm more than a load. Past the 40 mm gap: the 20 mm
    # fast load and the 80 + 60 mm purge, times 0.95. The retract, prime and retract after
    # it move only within the gap. The change ends with its reload, and the print's own
    # extrusion in the rest of the tick that ends it counts too.
    fed = w.printer.job.fed_mm
    mark = w.mark()
    await reload_after_runout(w)
    ran = w.printer.job.fed_mm - fed
    assert w.counter - at_jam == int((160 + ran) * 0.95)
    records = w.since(mark) + await w.poll()
    assert w.charged(records, "A") == w.counter - at_jam

    await finish(w)
    records = w.since(0) + await w.poll()
    assert events(records, "swap_assumed") == []
    assert {r["spool_id"] for r in charges(records)} == {a}
    assert w.charged(records, "A") == w.counter - start


async def test_p7_cancel_partway_charges_what_was_extruded(world: World):
    """Print cancelled partway: what was extruded is charged, and nothing else happens."""
    w = world
    a = w.spools["A"]
    start, _ = await to_mid_print(w)

    w.advance(1.0)
    w.printer.cancel()
    await finish(w, State.STOPPED)
    stopped = w.counter
    assert start < stopped < start + 400
    records = w.since(0) + await w.poll()
    assert [e["event"] for e in events(records)] == ["baseline"]
    assert {r["spool_id"] for r in charges(records)} == {a}
    assert w.charged(records, "A") == stopped - start
    assert await w.flag("A") is None
    assert w.requests("PUT") == []

    # Dismissed and idle, nothing more is charged.
    w.printer.dismiss()
    w.advance(2.0)
    assert charges(await w.poll()) == []
