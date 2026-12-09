"""A fresh tag load confirms a swap (D15) or assigns its spool (D10), through the bridge.

Rows S15 to S19, X17 and X18 in docs/scenarios.md. The accounting's own tests are in
`test_accounting.py`.
"""

import json
from dataclasses import replace

import httpx
import pytest
from harness import (
    LOC,
    drop,
    end_job,
    fill,
    ledger,
    levels,
    make,
    menu,
    restart,
    spool,
    start_job,
    two_printers,
)

from simulator.model import JobPhase, PrintSpec, Segment
from spoolman_prusalink.accounting import ToolState

U20 = "20202020-0000-4000-8000-000000000020"
U21 = "21212121-0000-4000-8000-000000000021"
SHELF = "Shelf"
A, B = "Tool a", "Tool b"


def tagged(uuid):
    """PLA loaded from a tag. Only the material UUID marks it: the bridge doesn't rely on a
    package UUID being there or not."""
    return menu("PLA", "#73737b", instance_uuid=uuid, material_uuid="m-" + uuid[:8])


def with_uuid(data, uuid, *, archived=False):
    data["extra"]["instance_uuid"] = json.dumps(uuid)
    if archived:
        data["archived"] = True
    return data


def unload(station):
    """An idle unload from the menu: the tool reads no material until the next load."""
    station.tool.unload_count += 1
    station.tool.extruded_at_unload = station.tool.extruded
    fill(station.tool, None)


def load(station, uuid, mm=50):
    fill(station.tool, tagged(uuid))
    station.tool.extruded += mm


def count(caplog, text):
    return sum(text in r.getMessage() for r in caplog.records)


def events(tmp_path, kind=None):
    found = [r for r in ledger(tmp_path) if "event" in r]
    return [r for r in found if kind is None or r["event"] == kind]


async def start_print(bridge, station):
    start_job(station)
    await bridge.poll()
    station.tool.extruded += 100
    await bridge.poll()


# A tag confirms an unconfirmed swap (S4, D15)


async def test_s4_a_reload_from_the_spools_own_tag_confirms_the_swap(tmp_path):
    bridge, fake, station = make(tmp_path, [with_uuid(spool(20), U20)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    assert "unloaded with no Spoolman change" in fake.flag(20)
    load(station, U20)
    await bridge.poll()
    assert [r["spool"] for r in events(tmp_path, "tag_confirmed")] == [20]
    assert fake.flag(20) is None
    await start_print(bridge, station)
    assert events(tmp_path, "swap_assumed") == []
    assert fake.flag(20) is None
    assert bridge.printers[0].tools[0].provisional is None
    await bridge.aclose()


async def blind_spell_then_reload(tmp_path, spell):
    """Unload, a blind spell, then a reload from the spool's tag and a print."""
    bridge, fake, station = make(tmp_path, [with_uuid(spool(20), U20)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    bridge = await spell(bridge, fake, station)
    load(station, U20)
    await bridge.poll()
    assert events(tmp_path, "tag_confirmed") == []
    assert "unloaded with no Spoolman change" in fake.flag(20)
    await start_print(bridge, station)
    assert len(events(tmp_path, "swap_assumed")) == 1  # As before D15.
    await bridge.aclose()


async def restarted(bridge, fake, station):
    return restart(bridge)


async def printer_unreachable(bridge, fake, station):
    station.before_request = drop
    await bridge.poll()
    station.before_request = None
    return bridge


async def spoolman_down(bridge, fake, station):
    fake.down = True
    await bridge.poll()
    fake.down = False
    return bridge


async def printer_rebooted(bridge, fake, station):
    station.printer.boot_id += 1
    return bridge


@pytest.mark.parametrize("spell", [restarted, printer_unreachable, spoolman_down, printer_rebooted])
async def test_s4_a_tag_after_a_blind_spell_confirms_nothing(tmp_path, spell):
    await blind_spell_then_reload(tmp_path, spell)


async def test_p4_a_tag_never_confirms_a_runout(tmp_path):
    bridge, fake, station = make(tmp_path, [with_uuid(spool(20), U20)])
    fill(station.tool, tagged(U20))
    await bridge.poll()
    await start_print(bridge, station)
    # A runout in the print, and the reload keeps the tag's UUID (F8, F9).
    unload(station)
    await bridge.poll()
    load(station, U20)
    await bridge.poll()
    station.printer.cancel()
    station.finish_job()
    await bridge.poll()
    assert events(tmp_path, "tag_confirmed") == []
    assert bridge.printers[0].tools[0].swap is not None
    await bridge.aclose()


# A tag assigns its spool (D10)


async def test_s15_a_tag_from_the_shelf_moves_its_spool_in(tmp_path, caplog):
    caplog.set_level("INFO")
    bridge, fake, station = make(tmp_path, [spool(20), with_uuid(spool(21, SHELF), U21)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    await bridge.poll()
    assert [r["spool"] for r in events(tmp_path, "tag_assigned")] == [21]
    assert fake.spools[21]["location"] == LOC
    assert count(caplog, f"[{LOC}] moved spool 21 here from 'Shelf': its tag was loaded") == 1
    # The load's usage went to spool 20 until spool 21 was in the location.
    assert fake.used == {20: [50.0]}
    station.tool.extruded += 30
    await bridge.poll()
    claimed = events(tmp_path, "tag_claimed")
    assert [(r["spool"], r["replaced"]) for r in claimed] == [(21, 20)]
    assert fake.used == {20: [50.0, -50.0], 21: [50.0, 30.0]}
    assert fake.spools[20]["location"] is None  # Evicted.
    st = bridge.printers[0].tools[0]
    assert (st.active, st.swap, st.tagged) == (21, None, None)
    assert fake.flag(20) is None and fake.flag(21) is None
    assert bridge.state.claimed == []  # Nothing for the claim box.
    await bridge.aclose()


async def test_s15_a_tag_in_an_empty_tool_assigns_its_spool(tmp_path):
    bridge, fake, station = make(tmp_path, [spool(20), with_uuid(spool(21, None), U21)])
    await bridge.poll()
    fake.spools[20]["location"] = None
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    await bridge.poll()
    assert fake.spools[21]["location"] == LOC
    await bridge.poll()
    assert bridge.printers[0].tools[0].active == 21
    assert fake.used == {21: [50.0]}  # Held while nothing was active.
    await bridge.aclose()


async def test_s16_a_tag_takes_the_staged_spools_place(tmp_path):
    bridge, fake, station = make(tmp_path, [spool(19), spool(20), with_uuid(spool(21, SHELF), U21)])
    del fake.spools[20]
    await bridge.poll()
    fake.spools[20] = spool(20)  # Staged.
    await bridge.poll()
    unload(station)
    await bridge.poll()
    assert bridge.printers[0].tools[0].active == 20
    load(station, U21)
    await bridge.poll()
    await bridge.poll()
    st = bridge.printers[0].tools[0]
    assert (st.active, st.evict) == (21, ())
    # The load's usage moved from the staged spool, which left the location.
    assert fake.used == {20: [50.0, -50.0], 21: [50.0]}
    assert fake.spools[19]["location"] is None and fake.spools[20]["location"] is None
    await bridge.aclose()


async def test_s17_a_tag_whose_spool_is_archived_is_refused(tmp_path):
    bridge, fake, station = make(
        tmp_path, [spool(20), with_uuid(spool(18, None), U21, archived=True)]
    )
    archived_reads = []
    handle = fake.handle

    def counting(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("allow_archived") == "true":
            archived_reads.append(request.url)
        return handle(request)

    bridge.spoolman._client._transport = httpx.MockTransport(counting)
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    for _ in range(3):
        await bridge.poll()
    assert [r["spool"] for r in events(tmp_path, "tag_archived")] == [18]
    assert "this spool is archived, but the tag loaded has its instance UUID" in fake.flag(18)
    assert fake.spools[18]["location"] is None and fake.spools[18]["archived"]
    assert 18 not in fake.used
    assert len(archived_reads) == 1  # Looked up once, and not adopted onto spool 20.
    assert "instance_uuid" not in fake.spools[20]["extra"]
    # The next unload ends it.
    unload(station)
    await bridge.poll()
    assert fake.flag(18) is None
    await bridge.aclose()


async def test_s18_a_tag_two_spools_have_is_refused(tmp_path):
    bridge, fake, station = make(
        tmp_path,
        [spool(20), with_uuid(spool(21, SHELF), U21), with_uuid(spool(22, None), U21)],
    )
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    await bridge.poll()
    assert "and so does spool 22" in fake.flag(21)
    assert "and so does spool 21" in fake.flag(22)
    assert fake.spools[21]["location"] == SHELF
    assert bridge.printers[0].tools[0].active == 20
    await bridge.aclose()


async def test_s19_a_tag_no_spool_has_points_to_the_tag_station(tmp_path, caplog):
    caplog.set_level("INFO")
    bridge, fake, station = make(tmp_path, [spool(20)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    await bridge.poll()
    assert count(caplog, "import its spool, or attach the tag to its spool, at the tag") == 1
    st = bridge.printers[0].tools[0]
    assert (st.active, st.swap is not None) == (20, True)  # As before D10.
    await bridge.aclose()


async def test_s15_a_tag_after_a_menu_load_assigns_nothing(tmp_path):
    bridge, fake, station = make(tmp_path, [spool(20), with_uuid(spool(21, SHELF), U21)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    fill(station.tool, menu("PLA"))
    await bridge.poll()
    station.finish_job()  # The bridge writes spool 20 over the menu load.
    # A tag after a menu load needs another unload first, so nothing more is fresh.
    fill(station.tool, tagged(U21))
    await bridge.poll()
    assert events(tmp_path, "tag_assigned") == []
    assert fake.spools[21]["location"] == SHELF
    await bridge.aclose()


async def test_s15_a_failed_lookup_waits_and_is_logged_once(tmp_path, caplog):
    caplog.set_level("INFO")
    bridge, fake, station = make(tmp_path, [spool(20), with_uuid(spool(21, SHELF), U21)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    fake.fail_archived = 500
    await bridge.poll()
    await bridge.poll()
    assert count(caplog, "can't look up the spools with the loaded tag's UUID") == 1
    assert fake.spools[21]["location"] == SHELF
    fake.fail_archived = None
    await bridge.poll()
    assert count(caplog, "can look up the loaded tag's spools again") == 1
    assert fake.spools[21]["location"] == LOC
    await bridge.aclose()


async def test_s15_a_failing_lookup_no_longer_needed_ends_its_warning(tmp_path, caplog):
    caplog.set_level("INFO")
    bridge, fake, station = make(tmp_path, [spool(20), with_uuid(spool(21, SHELF), U21)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    fake.fail_archived = 500
    await bridge.poll()
    unload(station)  # The load isn't fresh any more, while the lookup still fails.
    await bridge.poll()
    await bridge.poll()
    assert levels(caplog, "no longer needs the loaded tag's spools looked up") == ["INFO"]
    # A new outage on the next tag load is a new problem, logged as one.
    load(station, U21)
    await bridge.poll()
    failing = "can't look up the spools with the loaded tag's UUID"
    assert levels(caplog, failing) == ["WARNING", "WARNING"]
    await bridge.aclose()


async def test_s15_a_failed_move_is_logged_once_and_retried(tmp_path, caplog):
    caplog.set_level("INFO")
    bridge, fake, station = make(tmp_path, [spool(20), with_uuid(spool(21, SHELF), U21)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    fake.fail_patch = 500
    await bridge.poll()
    await bridge.poll()
    assert count(caplog, "can't move spool 21 in") == 1
    fake.fail_patch = None
    await bridge.poll()
    assert count(caplog, "moved spool 21 here from 'Shelf'") == 1
    await bridge.poll()
    assert bridge.printers[0].tools[0].active == 21
    await bridge.aclose()


async def test_s15_a_failing_move_no_longer_needed_says_so(tmp_path, caplog):
    caplog.set_level("INFO")
    bridge, fake, station = make(tmp_path, [spool(20), with_uuid(spool(21, SHELF), U21)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    fake.fail_patch = 500
    await bridge.poll()
    unload(station)  # The next unload drops the tagged spool.
    await bridge.poll()
    assert count(caplog, "spool 21 no longer needs moving in") == 1
    await bridge.aclose()


# The spool's place elsewhere, and the re-read before the move (X17, X18)


async def two(tmp_path, spools):
    """Two printers, each with a spool active, charged once."""
    bridge, fake, printers = two_printers(tmp_path, spools)
    await bridge.poll()
    for p in printers.values():
        p.tool.extruded += 100
    await bridge.poll()
    return bridge, fake, printers


async def test_x17_a_tag_takes_its_spool_from_another_printer(tmp_path):
    bridge, fake, printers = await two(tmp_path, [spool(19, A), with_uuid(spool(20, B), U20)])
    a, b = printers["a"], printers["b"]
    # The user unloads spool 20 from b and loads it in a.
    unload(b)
    unload(a)
    await bridge.poll()
    load(a, U20)
    await bridge.poll()
    assert fake.spools[20]["location"] == A
    await bridge.poll()
    tools = {p.name: p.tools[0] for p in bridge.printers}
    assert (tools["a"].active, tools["b"].active) == (20, None)
    assert fake.spools[19]["location"] is None
    assert "the next spool moved into Tool b" in fake.flag(20)  # b's open swap (S3).
    await bridge.aclose()


async def test_x18_a_tag_takes_its_spool_from_a_running_print_elsewhere(tmp_path):
    """The tag is definitive: spool 20 moves to a, whose reader saw it, while b's print
    keeps charging it with nothing assigned, and it's flagged as active in both tools."""
    bridge, fake, printers = await two(tmp_path, [spool(19, A), with_uuid(spool(20, B), U20)])
    a, b = printers["a"], printers["b"]
    start_job(b)
    await bridge.poll()
    unload(a)
    await bridge.poll()
    load(a, U20)
    await bridge.poll()
    assert fake.spools[20]["location"] == A
    b.tool.extruded += 40
    await bridge.poll()
    tools = {p.name: p.tools[0] for p in bridge.printers}
    assert (tools["a"].active, tools["b"].active, tools["b"].assigned) == (20, 20, None)
    assert fake.used[20][-1] == 40.0  # b's print, still charged to spool 20 (S10).
    assert f"active in {A} and {B} at once" in fake.flag(20)
    await bridge.aclose()


@pytest.mark.parametrize(
    "change, why",
    [
        (lambda s: s.update(location="Drawer"), "was moved to Drawer"),
        (lambda s: s.update(archived=True), "was archived"),
        (None, "was deleted"),
    ],
)
async def test_x4a_the_move_rereads_the_spool_first(tmp_path, caplog, change, why):
    bridge, fake, printers = await two(
        tmp_path, [spool(19, A), spool(20, B), with_uuid(spool(21, SHELF), U21)]
    )
    a = printers["a"]
    unload(a)
    await bridge.poll()
    load(a, U21)
    handle = fake.handle

    def racing(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v1/spool/21":
            if change is None:
                del fake.spools[21]
            else:
                change(fake.spools[21])
        return handle(request)

    fake.handle = racing
    await bridge.poll()
    fake.handle = handle
    assert count(caplog, f"not moving spool 21 in for its tag: it {why}") == 1
    assert bridge.printers[0].tools[0].tagged is None
    assert not [w for w in fake.writes if w[0] == "location"]
    await bridge.aclose()


async def test_x4a_a_spool_moved_in_since_the_list_is_left_for_the_next_poll(tmp_path):
    bridge, fake, printers = await two(
        tmp_path, [spool(19, A), spool(20, B), with_uuid(spool(21, SHELF), U21)]
    )
    a = printers["a"]
    unload(a)
    await bridge.poll()
    load(a, U21)
    handle = fake.handle

    def racing(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v1/spool/21":
            fake.spools[21]["location"] = A
        return handle(request)

    fake.handle = racing
    await bridge.poll()
    fake.handle = handle
    assert not [w for w in fake.writes if w[0] == "location"]
    await bridge.poll()
    assert bridge.printers[0].tools[0].active == 21
    await bridge.aclose()


async def test_a_tagged_spool_of_a_tool_no_longer_configured_isnt_moved(tmp_path):
    bridge, fake, station = make(tmp_path, [spool(20)])
    bridge.printers[0].tools[1] = ToolState(boot_id=1, active=5, assigned=5, tagged=9)
    assert bridge.printers[0].tag_moves() == []
    await bridge.aclose()


async def test_s15_a_tag_loaded_while_a_job_shows_waits_for_it_to_go(tmp_path):
    bridge, fake, station = make(tmp_path, [spool(20), with_uuid(spool(21, SHELF), U21)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    start_job(station)  # The preview's load, say: the job shows before it prints.
    await bridge.poll()
    await bridge.poll()
    assert fake.spools[21]["location"] == SHELF
    end_job(station)  # Cancelled before its first extrusion.
    await bridge.poll()
    assert fake.spools[21]["location"] == LOC
    await bridge.aclose()


async def test_s15_a_print_that_starts_ends_the_wait(tmp_path):
    bridge, fake, station = make(tmp_path, [spool(20), with_uuid(spool(21, SHELF), U21)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    await start_print(bridge, station)
    end_job(station)
    await bridge.poll()
    assert fake.spools[21]["location"] == SHELF
    assert len(events(tmp_path, "swap_assumed")) == 1  # Charged as before D10.
    await bridge.aclose()


async def test_s17_an_archived_spools_tag_isnt_adopted_onto_the_new_spool(tmp_path):
    bridge, fake, station = make(
        tmp_path, [spool(20), with_uuid(spool(18, None), U21, archived=True)]
    )
    await bridge.poll()
    fake.spools[22] = spool(22)  # Spoolman first (S1): spool 22 is certain after the unload.
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    for _ in range(3):
        await bridge.poll()
    assert bridge.printers[0].tools[0].active == 22
    assert "this spool is archived" in fake.flag(18)
    assert "instance_uuid" not in fake.spools[22]["extra"]
    await bridge.aclose()


async def test_s15_a_tagged_spool_waits_while_the_location_is_ambiguous(tmp_path):
    bridge, fake, station = make(
        tmp_path,
        [spool(20), with_uuid(spool(21, SHELF), U21), spool(22, SHELF), spool(23, SHELF)],
    )
    await bridge.poll()
    unload(station)
    await bridge.poll()
    load(station, U21)
    await bridge.poll()
    assert fake.spools[21]["location"] == LOC
    for i in (22, 23):
        fake.spools[i]["location"] = LOC
    await bridge.poll()  # Four spools in the location: ambiguous, so nothing is taken.
    assert bridge.printers[0].tools[0].tagged == 21
    for i in (22, 23):
        fake.spools[i]["location"] = SHELF
    await bridge.poll()
    assert bridge.printers[0].tools[0].active == 21
    await bridge.aclose()


async def test_p2_a_runout_before_any_poll_saw_the_job_confirms_nothing(tmp_path):
    """A runout in the preheat that no poll saw the job before, the reload keeping the
    spool's tag (F8), and a cancel before the first extrusion: the unload had a job
    showing, so the tag load isn't fresh and confirms nothing."""
    bridge, fake, station = make(tmp_path, [with_uuid(spool(20), U20)])
    fill(station.tool, tagged(U20))
    await bridge.poll()
    printer = station.printer
    station.begin_print(PrintSpec([Segment(0, 100)], duration_s=20, preheat_s=30))
    job = printer.job
    station.tick_until(lambda: job.phase is JobPhase.PREHEAT)
    printer.runout(0)
    station.tick_until(lambda: station.tool.process is None)
    await bridge.poll()
    assert bridge.printers[0].tools[0].swap is not None
    printer.load(0)
    station.tick_until(lambda: station.tool.process is None)
    assert station.tool.material.instance_uuid == U20
    end_job(station)
    await bridge.poll()
    await bridge.poll()
    assert events(tmp_path, "tag_confirmed") == []
    assert bridge.printers[0].tools[0].swap is not None
    assert "unloaded with no Spoolman change" in fake.flag(20)
    await bridge.aclose()


async def test_x17_the_move_runs_before_the_eviction_of_the_same_spool(tmp_path):
    """Spool 20 leaves b by an S1 swap, so b evicts it, at the poll a's tag names it: the
    move runs first, and the eviction then finds it gone from b's location. The other way
    round, the eviction would move it out and the move would give up on it."""
    bridge, fake, printers = await two(
        tmp_path, [spool(19, A), with_uuid(spool(20, B), U20), spool(21, SHELF)]
    )
    a, b = printers["a"], printers["b"]
    unload(a)
    fake.spools[21]["location"] = B  # Staged at b.
    await bridge.poll()
    unload(b)
    load(a, U20)
    await bridge.poll()
    assert fake.spools[20]["location"] == A
    assert bridge.printers[0].tools[0].tagged == 20
    await bridge.poll()
    assert bridge.printers[0].tools[0].active == 20
    assert bridge.printers[1].tools[0].evict == ()
    await bridge.aclose()


async def test_a_tool_the_printer_stops_reporting_is_a_blind_spell(tmp_path):
    """A poll whose reading leaves the tool out didn't watch it: a tag after it can't
    confirm the swap."""
    bridge, fake, station = make(tmp_path, [with_uuid(spool(20), U20)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    printer_bridge = bridge.printers[0]
    client = printer_bridge.client
    filament = client.filament

    async def without_tool_0():
        reading = await filament()
        return replace(reading, tools={})

    client.filament = without_tool_0
    await bridge.poll()
    client.filament = filament
    load(station, U20)
    await bridge.poll()
    assert events(tmp_path, "tag_confirmed") == []
    assert "unloaded with no Spoolman change" in fake.flag(20)
    await bridge.aclose()


async def test_s15_a_tag_overrides_a_move_out_since_the_unload(tmp_path):
    """Spool 20 moved to the shelf in Spoolman and loaded from its tag, both since the
    poll that saw the unload: the tag wins, and spool 20 goes back in."""
    bridge, fake, station = make(tmp_path, [with_uuid(spool(20), U20)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    fake.spools[20]["location"] = SHELF
    load(station, U20)
    await bridge.poll()
    assert [r["spool"] for r in events(tmp_path, "tag_assigned")] == [20]
    assert fake.spools[20]["location"] == LOC
    await bridge.poll()
    st = bridge.printers[0].tools[0]
    assert (st.active, st.swap, st.tagged) == (20, None, None)
    assert fake.used[20][-1] == 50.0  # The load, held while nothing was active.
    await bridge.aclose()


async def test_s16_a_tag_overrides_a_spool_moved_in_since_the_unload(tmp_path):
    """Spool 20 swapped for spool 21 in Spoolman and loaded from its tag, both since the
    poll that saw the unload: spool 21 gives way, and spool 20 goes back in."""
    bridge, fake, station = make(tmp_path, [with_uuid(spool(20), U20), spool(21, SHELF)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    fake.spools[20]["location"], fake.spools[21]["location"] = SHELF, LOC
    load(station, U20)
    await bridge.poll()
    assert fake.spools[20]["location"] == LOC
    await bridge.poll()
    st = bridge.printers[0].tools[0]
    assert (st.active, st.evict, st.tagged) == (20, (), None)
    assert fake.spools[21]["location"] is None
    assert sum(fake.used.get(21, [])) == 0  # Its charge moved to spool 20.
    assert [r["spool"] for r in events(tmp_path, "tag_claimed")] == [20]
    await bridge.aclose()


async def test_x18_a_tag_takes_a_spool_whose_print_changed_filament_elsewhere(tmp_path):
    """b's print changes filament and the old spool 20 is carried to a and loaded from its
    tag: 20 moves to a, and b's open swap takes the S3 path, holding its usage."""
    bridge, fake, printers = await two(tmp_path, [spool(19, A), with_uuid(spool(20, B), U20)])
    a, b = printers["a"], printers["b"]
    start_job(b)
    await bridge.poll()
    b.tick_until(lambda: b.printer.job.phase is JobPhase.PRINTING)
    b.printer.runout(0)
    b.tick_until(lambda: b.tool.process is None)
    unload(a)
    await bridge.poll()
    assert bridge.printers[1].tools[0].swap is not None
    load(a, U20)
    await bridge.poll()
    assert fake.spools[20]["location"] == A
    await bridge.poll()
    tools = {p.name: p.tools[0] for p in bridge.printers}
    assert (tools["a"].active, tools["b"].active) == (20, None)
    assert tools["b"].swap is not None
    flag = fake.flag(20)
    assert f"{B}: filament was unloaded, then this spool was moved out" in flag
    assert "at once" not in flag  # Not active in both tools.
    await bridge.aclose()


async def test_s16_the_old_spools_tag_beats_a_spool_staged_since_the_unload(tmp_path):
    """Spool 21 moved in beside spool 20 in Spoolman and spool 20 loaded from its tag, both
    since the poll that saw the unload: spool 20 stays, its swap is confirmed, and spool
    21 gives way."""
    bridge, fake, station = make(tmp_path, [with_uuid(spool(20), U20), spool(21, SHELF)])
    await bridge.poll()
    unload(station)
    await bridge.poll()
    fake.spools[21]["location"] = LOC
    load(station, U20)
    await bridge.poll()
    assert [r["event"] for r in events(tmp_path) if r["event"].startswith("tag_")] == [
        "tag_kept",
        "tag_confirmed",
    ]
    assert fake.spools[20]["location"] == LOC
    assert fake.spools[21]["location"] is None
    await bridge.poll()
    st = bridge.printers[0].tools[0]
    assert (st.active, st.assigned, st.evict, st.swap) == (20, 20, (), None)
    assert 21 not in fake.used
    assert fake.flag(20) is None and fake.flag(21) is None
    await bridge.aclose()
