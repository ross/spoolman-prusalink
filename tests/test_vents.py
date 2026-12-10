"""A write that comes due as a print starts and the chamber vents move: BF30.

On a Core One L, a print whose vents must move reads `IDLE` with no job for about 13 s
while the head moves them, after a preview that asked nothing (F5, F15). The bridge's
idle wait and its re-check both pass, so it uploads, gets 201, and the firmware drops
the job. The write waits for the print's end, as any write due at a print start does
(W2, W14), the dropped job counts as one of W5's two, and the bridge doesn't give up
while it waits for a job that never shows (W6). BF30 is an accepted limit: these tests
keep the behavior as it is.

The bridge's clock follows the simulator's, with a real `sync_delay`, so the time the
printer reads idle before and during the start is what lets the write run in the move.
Polls come `poll_printing` apart, as after an upload or during a print.
"""

import pytest
from harness import LOC, jobs, make, refused, spool, swap_to_spool_20

from simulator.model import JobPhase, PrintSpec, Segment, State

SYNC_DELAY = 30
POLL = 30  # `poll_printing`'s default: the next poll after an upload, and during a print.
MOVE = 13.0  # the traced Core One L's vent move (F5)
DIDNT_TAKE = "writing this spool to the printer didn't take"


def charged(fake, spool_id):
    return sum(fake.used.get(spool_id, []))


def puts(station):
    """The status of every upload the printer answered."""
    return [e.data["status"] for e in station.requests("PUT")]


def print_spec(material=None):
    """A 60 s print on tool 0, for `material` as the file names it."""
    return PrintSpec([Segment(0, 200, material)], duration_s=60, preheat_s=0)


async def due(tmp_path, edit=False):
    """A Core One L whose vents move, with a write of spool 20 due and not yet run.

    The write is a swap's (W2), or with `edit` an edit in Spoolman after the swap's
    write has run (W14), which the next poll sees. The printer has been idle since the
    swap.
    """
    bridge, fake, station = make(tmp_path, [spool(19)], sync_delay=SYNC_DELAY)
    station.sim.settings.vents_seconds = MOVE
    bridge.clock = lambda: station.sim.now
    await swap_to_spool_20(bridge, fake, station)
    if edit:
        station.advance(SYNC_DELAY + 1)
        await bridge.poll()
        assert len(jobs(station)) == 1
        station.finish_job()
        assert station.printer.vents_open is None  # a sync job moves no vents
        await bridge.poll()
        assert not bridge.printers[0].writes[0].due
        fake.spools[20]["filament"]["color_hex"] = "00ff00"
    else:
        write = bridge.printers[0].writes[0]
        assert write.due and write.attempts == 0
    return bridge, fake, station


async def poll_in_the_move(bridge, station):
    """Let the printer idle most of `sync_delay`, as at the preview, then start a print
    that asks nothing and poll in its vent move, once the delay has passed."""
    printer = station.printer
    station.advance(SYNC_DELAY - 5)
    station.begin_print(print_spec())
    assert printer.job.phase is JobPhase.VENTS
    station.advance(10)
    assert printer.job.phase is JobPhase.VENTS
    assert printer.state is State.IDLE and not printer.job_visible()
    await bridge.poll()


async def print_to_the_end(bridge, station):
    """Poll every `POLL` seconds until the print is over, then once more."""
    printer = station.printer
    station.advance(POLL)
    await bridge.poll()
    assert printer.job.kind == "user" and printer.state is State.PRINTING
    while printer.job is not None:
        station.advance(POLL)
        await bridge.poll()
    assert printer.state is State.FINISHED


async def writes_after_the_print(bridge, fake, station):
    """Wait one idle poll after the print, past `sync_delay`, and check that the write
    runs and settles."""
    written = len(jobs(station))
    station.advance(bridge.config.poll_idle)
    await bridge.poll()
    assert len(jobs(station)) == written + 1
    station.finish_job()
    await bridge.poll()
    write = bridge.printers[0].writes[0]
    assert not write.due and write.attempts == 0
    assert fake.flag(20) is None


@pytest.mark.parametrize("edit", [False, True], ids=["swap", "edit"])
async def test_a_write_in_the_vent_move_is_dropped_and_made_after_the_print(tmp_path, edit):
    """A write due as a plain-preview print starts is uploaded in the vent move, and the
    printer drops it: the upload gets 201, no sync job runs, and the user's print goes
    on. The dropped job uses one attempt and flags nothing (W5), the bridge waits through
    the print for a job that never shows (W6), and the print is charged as usual. Once
    the printer has been idle for `sync_delay` after the print, the write runs and
    settles. For a swap's write (W2) and an edit's (W14), BF30."""
    bridge, fake, station = await due(tmp_path, edit)
    printer = station.printer
    written, uploads = len(jobs(station)), len(puts(station))
    mark, before = station.tool.extruded, charged(fake, 20)

    await poll_in_the_move(bridge, station)
    assert puts(station)[uploads:] == [201]
    assert len(jobs(station)) == written
    assert printer.job.kind == "user" and printer.job.phase is JobPhase.VENTS
    assert bridge.printers[0].writes[0].attempts == 1
    assert fake.flag(20) is None

    await print_to_the_end(bridge, station)
    assert puts(station)[uploads:] == [201]
    assert bridge.printers[0].writes[0].attempts == 1
    assert fake.flag(20) is None
    assert charged(fake, 20) - before == pytest.approx(station.tool.extruded - mark, abs=1)

    await writes_after_the_print(bridge, fake, station)
    await bridge.aclose()


async def test_two_drops_in_a_row_flag_the_spool(tmp_path):
    """The write after the first print comes due as the next print starts with a vent
    move, so it's dropped too. That's two jobs, so the spool is flagged "didn't take"
    and the bridge stops writing it (W5), even after the second print. An edit in
    Spoolman starts the write again, and it runs and clears the flag. BF30."""
    bridge, fake, station = await due(tmp_path)
    await poll_in_the_move(bridge, station)
    await print_to_the_end(bridge, station)  # the vents close at the end
    station.printer.dismiss()

    await poll_in_the_move(bridge, station)
    assert puts(station) == [201, 201] and jobs(station) == []
    assert station.printer.job.kind == "user"
    assert bridge.printers[0].writes[0].attempts == 2

    await print_to_the_end(bridge, station)
    assert fake.flag(20).startswith(f"{LOC}: {DIDNT_TAKE}: color printer=None")
    station.advance(bridge.config.poll_idle)
    await bridge.poll()
    assert puts(station) == [201, 201]
    assert fake.flag(20).startswith(f"{LOC}: {DIDNT_TAKE}")

    fake.spools[20]["filament"]["color_hex"] = "00ff00"
    await bridge.poll()
    assert len(jobs(station)) == 1 and 'O"#00ff00"' in jobs(station)[0]
    station.finish_job()
    await bridge.poll()
    assert fake.flag(20) is None
    await bridge.aclose()


async def test_after_a_preview_question_the_move_holds_the_write(tmp_path):
    """After a preview question, the vent move reads `ATTENTION` with the user's job, so
    the bridge doesn't upload: no request, no 409, and the write keeps both attempts and
    flags nothing. It runs after the print (W2, W5, BF30)."""
    bridge, fake, station = await due(tmp_path)
    printer = station.printer
    station.advance(SYNC_DELAY - 5)
    station.begin_print(print_spec("PETG"))  # PLA is loaded: the wrong-filament question
    assert printer.state is State.ATTENTION
    await bridge.poll()
    printer.tap_through()
    assert printer.job.phase is JobPhase.VENTS and printer.state is State.ATTENTION
    station.advance(10)
    assert printer.job.phase is JobPhase.VENTS and printer.job_visible()
    await bridge.poll()
    assert puts(station) == [] and refused(station) == 0
    write = bridge.printers[0].writes[0]
    assert write.due and write.attempts == 0
    assert fake.flag(20) is None

    await print_to_the_end(bridge, station)
    assert puts(station) == []
    await writes_after_the_print(bridge, fake, station)
    await bridge.aclose()


async def test_a_write_in_the_start_blip_is_dropped_too(tmp_path):
    """With the vents already in place, a print starts with a moment of `IDLE` with no
    job instead of the move. A poll that lands in it uploads, and the printer drops the
    job, as in the move: one attempt, no flag, and the write runs after the print (W2,
    W5, W6, BF30)."""
    bridge, fake, station = await due(tmp_path)
    printer = station.printer
    printer.vents_open = True
    station.advance(SYNC_DELAY + 5)
    station.begin_print(print_spec())
    assert printer.job.phase is JobPhase.BLIP and printer.state is State.IDLE
    await bridge.poll()
    assert puts(station) == [201] and jobs(station) == []
    assert printer.job.kind == "user"
    assert bridge.printers[0].writes[0].attempts == 1
    assert fake.flag(20) is None

    await print_to_the_end(bridge, station)
    assert puts(station) == [201] and fake.flag(20) is None
    await writes_after_the_print(bridge, fake, station)
    await bridge.aclose()
