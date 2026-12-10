"""Spool swaps and claims: docs/scenarios.md rows S1 to S14, and the claim rows K1 and K2."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta

import pytest

from integration.conftest import (
    ASA,
    CLAIM_FIELD,
    PETG,
    PLA,
    UUID_FIELD,
    World,
    baseline,
    charged,
    charges,
    count,
    event_fields,
    events,
    logged,
    logged_once,
    print_spec,
)
from integration.faults import archive_spool, set_extra_text
from integration.temperatures import TEMPERATURES, WRITTEN
from simulator.model import Material, State
from spoolman_prusalink.events import (
    ActiveUnassigned,
    Correction,
    LostUnassigned,
    StagedAtPrint,
    StagedAtReboot,
    StagingCancelled,
    SwapAssumed,
    SwapStaged,
    TagArchived,
)


async def test_s1_spoolman_first_swap(world: World):
    """Spoolman updated before the unload: the swap commits there, the load is the new spool's."""
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)

    # Spoolman first: B joins A in the location. A stays active and is still charged.
    await w.move("B", w.tool_location)
    w.printer.extrude(0, 20)  # 20 * 0.95 = 19
    records = await w.poll()
    assert len(events(records, "swap_staged")) == 1
    assert w.charged(records, "A") == 19

    # 28.5 more: 1047.5. The unload rams 23 first, 21.85 more: 1069.35.
    w.printer.extrude(0, 30)
    await w.unload()
    records = await w.poll()
    assert len(events(records, "unload")) == 1
    assert event_fields(records, "swap_committed") == [{"from_spool": a, "to_spool": b}]
    assert w.charged(records, "A") == 1069 - 1019
    assert await w.spoolman.location(w.spools["A"]) is None  # Evicted to no location.

    # LOADS["8.1.0"], 116.85, on top of 1069.35: 1186.2.
    before = w.counter
    records = await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1])
    records += await w.poll()
    assert w.counter - before == 1186 - 1069
    assert w.charged(records, "B") == 1186 - 1069
    assert w.charged(records, "A") == 0
    assert await w.used("B") > 0


async def test_s1_matching_tag_writes_nothing(world: World):
    """Spoolman first, and the new spool's tag already matches: nothing is written."""
    w = world
    b = w.spools["B"]
    await baseline(w)
    uuid_b = str(uuid.uuid4())
    await set_extra_text(w.spoolman.client, b, UUID_FIELD, uuid_b)
    await w.move("B", w.tool_location)
    await w.poll()
    await w.unload()
    records = await w.poll()
    assert len(events(records, "swap_committed")) == 1

    records = await w.swap_cycle(
        poll_every=0.3, source="tag", name=PETG[0], color=PETG[1], uuid=uuid_b
    )
    records += await w.poll()
    w.advance(2.0)
    records += await w.poll()
    # The unload rams 23, 21.85: 1021.85; LOADS["8.1.0"], 116.85, on top: 1138.7.
    assert w.charged(records, "B") == 1138 - 1021
    assert w.requests("PUT") == []
    assert w.material() == (PETG[0], PETG[1], uuid_b)


async def test_s1_tag_with_other_values_is_left_alone(world: World):
    """Spoolman first, and the tag differs in name, color and temperatures: not written (Q11).

    A write would end the printer's usage tracking on the tag. The tag's UUID is still
    adopted, since storing it writes only to Spoolman.
    """
    w = world
    b = w.spools["B"]
    await s1_swap_to_b(w)

    # A tag gives the midpoint of its ranges, here 250 for the nozzle and 80 for the bed.
    tag = str(uuid.uuid4())
    temperatures = (250, 170, 80)
    load = {"source": "tag", "name": ASA[0], "color": ASA[1], "uuid": tag}
    records = await w.swap_cycle(poll_every=0.3, temperatures=temperatures, **load)
    for _ in range(3):
        records += await w.poll()
        w.advance(2.0)
    # The unload rams 23, 21.85: 1021.85; LOADS["8.1.0"], 116.85, on top: 1138.7.
    assert w.charged(records, "B") == 1138 - 1021
    assert w.requests("PUT") == []
    assert w.material() == (ASA[0], ASA[1], tag)
    assert w.printer.tools[0].material.temperatures() == temperatures
    assert w.printer.tools[0].material.material_uuid is not None  # Still linked to the tag.
    assert await w.spoolman.extra(b, UUID_FIELD) == tag
    assert await w.flag("B") is None


async def test_s1_menu_load_with_other_values_is_written(world: World):
    """Spoolman first, and a menu load of another type: Spoolman's spool is written."""
    w = world
    b = w.spools["B"]
    await s1_swap_to_b(w)
    await w.swap_cycle(poll_every=0.3, source="preset", name=ASA[0], color=ASA[1])
    await w.poll()
    puts = w.requests("PUT")
    assert len(puts) == 1 and " T220 B60 " in puts[0].data["body"]
    await w.run_until(lambda: w.printer.job is None)
    await w.poll()
    minted = await w.spoolman.extra(b, UUID_FIELD)
    assert minted is not None
    assert w.material() == (PETG[0], PETG[1], minted)
    assert w.printer.tools[0].material.temperatures() == TEMPERATURES


async def s1_swap_to_b(w: World) -> None:
    """S1 up to the load: B moved in, A unloaded, B active."""
    await baseline(w)
    await w.move("B", w.tool_location)
    await w.poll()
    await w.unload()
    records = await w.poll()
    assert len(events(records, "swap_committed")) == 1


async def test_s1_tag_uuid_is_adopted(world: World):
    """The new spool has no UUID: it takes the tag's, and nothing is written (#66)."""
    w = world
    b = w.spools["B"]
    await s1_swap_to_b(w)
    tag = str(uuid.uuid4())
    load = {"source": "tag", "name": PETG[0], "color": PETG[1], "uuid": tag}
    records = await w.swap_cycle(poll_every=0.3, **load)
    records += await w.poll()
    w.advance(2.0)
    records += await w.poll()
    # The unload rams 23, 21.85: 1021.85; LOADS["8.1.0"], 116.85, on top: 1138.7.
    assert w.charged(records, "B") == 1138 - 1021
    assert await w.spoolman.extra(b, UUID_FIELD) == tag
    assert w.requests("PUT") == []
    assert w.material() == (PETG[0], PETG[1], tag)
    assert await w.flag("B") is None

    # The next load of the same tag matches: still nothing written.
    await w.unload()
    await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1], uuid=tag)
    await w.poll()
    w.advance(2.0)
    await w.poll()
    assert w.requests("PUT") == []
    assert w.material() == (PETG[0], PETG[1], tag)


async def test_s1_untrusted_tag_is_left_alone(world: World):
    """A tag the bridge didn't see load isn't adopted, written or minted over (#66, Q11).

    The tag is loaded while the bridge restarts with no UUID seen saved, so it didn't
    watch the tag appear. Its temperatures differ from
    Spoolman's, which would make a write due for a menu load.
    """
    w = world
    b = w.spools["B"]
    await s1_swap_to_b(w)
    tag = str(uuid.uuid4())
    load = {"source": "tag", "name": PETG[0], "color": PETG[1], "uuid": tag}
    await w.swap_cycle(temperatures=(250, 170, 80), **load)
    for kept in w.bridge.state.printers.values():
        kept.seen_tags.clear()
    w.bridge.db.save(w.bridge.state)
    await w.restart()
    for _ in range(3):
        await w.poll()
        w.advance(2.0)
    assert w.requests("PUT") == []
    assert w.material() == (PETG[0], PETG[1], tag)
    assert await w.spoolman.extra(b, UUID_FIELD) is None  # Not stored or minted.

    # A reload of the same tag with no Spoolman change is an unconfirmed swap: the tag
    # may be another spool's, so it still isn't stored, and still isn't written.
    await w.unload()
    await w.poll()
    await w.swap_cycle(poll_every=0.3, temperatures=(250, 170, 80), **load)
    for _ in range(3):
        await w.poll()
        w.advance(2.0)
    assert w.requests("PUT") == []
    assert w.material() == (PETG[0], PETG[1], tag)
    assert await w.spoolman.extra(b, UUID_FIELD) is None


async def test_s1_tag_uuid_conflict_is_flagged(world: World, caplog: pytest.LogCaptureFixture):
    """The new spool has a different UUID in Spoolman: flagged, neither overwritten (#66)."""
    w = world
    b = w.spools["B"]
    theirs = str(uuid.uuid4())
    await set_extra_text(w.spoolman.client, b, UUID_FIELD, theirs)
    await s1_swap_to_b(w)
    tag = str(uuid.uuid4())
    await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1], uuid=tag)
    for _ in range(3):
        await w.poll()
        w.advance(2.0)
    assert w.requests("PUT") == []
    assert w.material() == (PETG[0], PETG[1], tag)
    assert await w.spoolman.extra(b, UUID_FIELD) == theirs
    flag = await w.flag("B") or ""
    assert f"the loaded tag's instance UUID is {tag}, but this spool's is {theirs}" in flag
    assert logged_once(caplog, logging.WARNING, f"the tag loaded has instance UUID {tag}")

    # Clearing Spoolman's UUID settles it: the spool takes the tag's.
    await set_extra_text(w.spoolman.client, b, UUID_FIELD, "")
    await w.poll()
    assert await w.spoolman.extra(b, UUID_FIELD) == tag
    await w.poll()
    assert await w.flag("B") is None
    assert w.requests("PUT") == []


async def test_s17_tag_of_an_archived_spool_is_refused(
    world: World, caplog: pytest.LogCaptureFixture
):
    """The tag's UUID belongs to an archived spool: refused and flagged, not adopted."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    b, c = w.spools["B"], w.spools["C"]
    tag = str(uuid.uuid4())
    await set_extra_text(w.spoolman.client, c, UUID_FIELD, tag)
    await archive_spool(w.spoolman.client, c)

    # Count the bridge's reads of the archived spools, where it finds the UUID's owner.
    archived_reads: list[str] = []

    async def count_archived(request):
        if request.method == "GET" and "allow_archived" in request.url.params:
            archived_reads.append(str(request.url))
        return None

    w.spoolman_faults.hook = count_archived
    await s1_swap_to_b(w)
    records = await w.swap_cycle(
        poll_every=0.3, source="tag", name=PETG[0], color=PETG[1], uuid=tag
    )
    records += await w.poll()
    # The unload rams 23, 21.85: 1021.85; LOADS["8.1.0"], 116.85, on top: 1138.7.
    assert w.charged(records, "B") == 1138 - 1021
    refused = TagArchived(tag, c).message
    assert logged_once(caplog, logging.WARNING, f"[{w.tool_location}] {refused}")
    assert len(archived_reads) == 1
    assert await w.spoolman.extra(b, UUID_FIELD) is None
    assert await w.spoolman.extra(c, UUID_FIELD) == tag
    flag = await w.flag("C")
    assert flag is not None and "this spool is archived, but the tag loaded" in flag
    assert await w.spoolman.location(c) == w.shelf
    assert charged(w.since(0), c) == 0

    # Later polls don't look again, and the tagged tool still isn't written (Q11).
    for _ in range(3):
        w.advance(2.0)
        await w.poll()
    assert len(archived_reads) == 1
    assert logged_once(caplog, logging.WARNING, f"[{w.tool_location}] {refused}")
    assert await w.spoolman.extra(b, UUID_FIELD) is None
    assert w.requests("PUT") == []
    assert w.material() == (PETG[0], PETG[1], tag)


async def test_s2_filament_first_swap(world: World):
    """Filament swapped first: the charge is held, then moves once Spoolman is updated."""
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)

    # 30 * 0.95 = 28.5, then the unload rams 23, 21.85 more: 1050.35.
    w.printer.extrude(0, 30)
    await w.unload()
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1
    assert w.charged(records, "A") == 50
    flag = await w.flag("A")
    assert flag is not None and "unloaded" in flag

    # Spoolman catches up before the next poll: A out, B in.
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    confirmed = events(records, "swap_confirmed")
    assert len(confirmed) == 1
    assert (confirmed[0]["from_spool"], confirmed[0]["to_spool"]) == (a, b)
    assert await w.flag("A") is None

    records = await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1])
    records += await w.poll()
    # LOADS["8.1.0"], 116.85, on top of 1050.35: 1167.2.
    assert w.charged(records, "B") == 1167 - 1050
    assert w.charged(records, "A") == 0


async def test_s14_several_swaps_between_polls(world: World):
    """Two swaps between polls: two unloads seen, the middle spool is charged nothing."""
    w = world
    await baseline(w)

    # A -> B -> C at the printer with the bridge not looking, then Spoolman says A -> C.
    w.printer.extrude(0, 30)
    await w.unload()
    await w.swap_cycle(source="tag", name=PETG[0], color=PETG[1])
    await w.unload()
    await w.swap_cycle(source="tag", name=ASA[0], color=ASA[1])
    await w.move("A", w.shelf)
    await w.move("C", w.tool_location)

    records = await w.poll()
    unloads = events(records, "unload")
    assert len(unloads) == 1
    assert unloads[0]["unloads"] == 2
    assert event_fields(records, "swap_committed") == [
        {"from_spool": w.spools["A"], "to_spool": w.spools["C"]}
    ]
    # Everything up to the second unload, B's load included, is A's: 30 * 0.95 = 28.5, the
    # first unload's ram, 21.85, to 1050.35, and LOADS["8.1.0"], 116.85, to 1167.2. The load left
    # the filament auto-retracted, so the second unload is cold and counts nothing.
    assert w.charged(records, "A") == 1167 - 1000

    # C's load, 116.85 on top of 1167.2: 1284.05.
    records += await w.poll()
    assert w.charged(records, "C") == 1284 - 1167
    assert w.charged(records, "B") == 0
    assert {r["spool_id"] for r in charges(records)} == {w.spools["A"], w.spools["C"]}
    assert await w.used("B") == 0


async def stage_b(w: World, caplog: pytest.LogCaptureFixture) -> None:
    """Spoolman says B is in the tool with no unload: B is staged, A still charged."""
    a, b = w.spools["A"], w.spools["B"]
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    msg = SwapStaged(staged=b, active=a).message
    assert event_fields(records, "swap_staged") == [{"staged": b, "active": a}]
    assert logged(caplog, logging.INFO, f"[{w.tool_location}] {msg}")


async def test_s5_claim_after_printing_on_the_wrong_spool(
    world: World, caplog: pytest.LogCaptureFixture
):
    """Print charged provisionally to the old spool: claiming the loaded one moves it there."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)

    # 30 * 0.95 = 28.5, then the unload rams 23, 21.85 more: 1050.35.
    w.printer.extrude(0, 30)
    await w.unload()
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1
    assert w.charged(records, "A") == 50
    unloaded = w.mark()

    # B goes in at the printer from the menu, Spoolman is forgotten, and a print starts.
    # LOADS["8.1.0"], 116.85, on top of 1050.35: 1167.2.
    await w.swap_cycle(source="preset", name=PETG[0])
    records = await w.poll()
    assert w.charged(records, "A") == 1167 - 1050
    # A is still active and the printer shows B's type, so that poll wrote A back (W11).
    assert len(w.requests("PUT")) == 1
    await w.run_until(lambda: w.printer.job is None)
    records = await w.start_print(print_spec())
    msg = SwapAssumed(spool=a, job=None).message
    assert event_fields(records, "swap_assumed") == [
        {"spool": a, "job": w.printer.job.id, "returned": False}
    ]
    assert logged(caplog, logging.WARNING, f"[{w.tool_location}] {msg}")
    flag = await w.flag("A")
    assert flag is not None
    assert "charged to it provisionally" in flag and "tick 'Claim held usage'" in flag

    # The user moves B into the location, leaving A there too, and claims B.
    await w.move("B", w.tool_location)
    await w.claim("B")
    records = await w.poll()
    claimed = events(records, "claimed")
    assert len(claimed) == 1
    assert (claimed[0]["spool"], claimed[0]["replaced"], claimed[0]["since"]) == (b, a, "unload")
    since_unload = w.since(unloaded)
    assert charged(since_unload, a) == 0
    assert charged(since_unload, b) == w.counter - w.tool.extruded_at_unload
    assert logged(caplog, logging.INFO, f"[{w.tool_location}] moved spool {a} to")
    assert await w.spoolman.location(a) != w.tool_location
    assert logged(caplog, logging.INFO, f"cleared the claim on spool {b}")
    assert await w.spoolman.extra(b, "bridge_claim") is None
    assert await w.flag("A") is None
    puts = len(w.requests("PUT"))

    # The rest of the print is B's.
    at_claim = w.counter
    records = await w.finish_print()
    assert w.charged(records, "A") == 0
    assert w.charged(records, "B") == w.counter - at_claim

    # Idle with the printer showing A: the write of B queued at the claim runs.
    assert len(w.requests("PUT")) == puts + 1
    w.advance(1.5)
    minted = await w.spoolman.extra(b, "instance_uuid")
    assert minted is not None
    assert w.material() == (PETG[0], PETG[1], minted)


async def test_s5_correction_after_printing_on_the_wrong_spool(
    world: World, caplog: pytest.LogCaptureFixture
):
    """Print charged provisionally to the old spool: moving in the tagged one moves it (#107)."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    uuid_b = "5d0c8a2e-7b1f-4e3a-9c6d-8f2b1a0e4c7d"
    await baseline(w)
    unloaded = await unconfirmed_swap(w)
    at_unload = w.tool.extruded_at_unload

    # B goes in from a tag no spool has yet, so the bridge can't assign it (S19). Then
    # the tag is attached to B, Spoolman is forgotten, and a print starts.
    await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1], uuid=uuid_b)
    await w.poll()
    await set_extra_text(w.spoolman.client, b, UUID_FIELD, uuid_b)
    await w.run_until(lambda: w.printer.job is None)
    records = await w.start_print(print_spec())
    assert len(events(records, "swap_assumed")) == 1
    flag = await w.flag("A")
    assert flag is not None and "charged to it provisionally" in flag
    assert f"the loaded tag is spool {b}'s" in flag  # Drift until Spoolman agrees (W9).
    assert charged(w.since(unloaded), b) == 0

    # The user moves B into the location and ticks nothing. The printer reports B's
    # UUID, so that's a correction, and it settles which spool went in at the unload.
    moved = w.counter - at_unload
    await w.move("B", w.tool_location)
    w.advance(0.3)
    records = await w.poll()
    assert w.counter > at_unload + moved
    msg = Correction(spool=b, from_spool=a, moved=((a, moved),), since="unload").message
    assert event_fields(records, "correction") == [
        {"spool": b, "from_spool": a, "moved": [[a, moved]], "since": "unload"}
    ]
    assert logged(caplog, logging.INFO, f"[{w.tool_location}] {msg}")
    assert events(records, "provisional_kept") == []
    assert events(records, "claimed") == []
    since_unload = w.since(unloaded)
    assert charged(since_unload, a) == 0
    assert charged(since_unload, b) == w.counter - at_unload  # Counted once.
    assert await w.spoolman.location(a) is None  # Evicted, as for a claim.
    assert await w.flag("A") is None
    assert await w.flag("B") is None

    # The rest of the print is B's, and the tag isn't written over (Q11).
    at_correction = w.counter
    records = await w.finish_print()
    assert w.charged(records, "A") == 0
    assert w.charged(records, "B") == w.counter - at_correction
    w.advance(1.5)
    await w.poll()
    assert w.requests("PUT") == []
    assert w.material() == (PETG[0], PETG[1], uuid_b)


async def test_s13_staged_spool_claimed(world: World, caplog: pytest.LogCaptureFixture):
    """Staged spool, no unload: a claim moves the usage since the reboot and makes it active."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    await stage_b(w, caplog)

    w.printer.extrude(0, 30)  # 30 * 0.95 = 28.5
    records = await w.poll()
    assert w.charged(records, "A") == 28

    await w.claim("B")
    records = await w.poll()
    assert event_fields(records, "claimed") == [
        {
            "spool": b,
            "replaced": a,
            "deleted_spool": None,
            "moved": [[a, 28]],
            "since": "reboot",
        }
    ]
    assert w.charged(records, "B") == 28
    assert w.charged(records, "A") == -28

    # B is active: the bridge writes it to the printer, and B is charged from here on.
    await w.run_until(lambda: w.printer.job is None)
    minted = await w.spoolman.extra(b, "instance_uuid")
    assert w.material() == (PETG[0], PETG[1], minted)
    # The write's sync job ended with the auto-retract: its ram, 21.85 on top of 1028.5, to
    # 1050.35, leaves 55 mm retracted. The 20 mm feed that back first, 15 past the gap:
    # (15 + 20) * 0.95 = 33.25, to 1083.6.
    w.printer.extrude(0, 20)
    records = await w.poll()
    assert w.charged(records, "B") == 1083 - 1028
    assert w.charged(records, "A") == 0


async def test_s9_staged_spool_never_unloaded(world: World, caplog: pytest.LogCaptureFixture):
    """Staged and never unloaded: print starts and reboots flag it, and a claim makes it active."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    await stage_b(w, caplog)

    start = w.counter
    mark = w.mark()
    records = await w.start_print(print_spec())
    msg = StagedAtPrint(staged=b, active=a).message
    assert event_fields(records, "staged_at_print") == [{"staged": b, "active": a}]
    assert logged(caplog, logging.WARNING, f"[{w.tool_location}] {msg}")
    flag_a, flag_b = await w.flag("A"), await w.flag("B")
    assert flag_a is not None and msg in flag_a
    assert flag_b is not None and msg in flag_b
    assert flag_b.endswith(" If this spool is the one loaded, tick 'Claim held usage' on it.")

    await w.run_until(
        lambda: w.printer.state is State.FINISHED and w.printer.job is None, poll_every=1.0
    )
    records = w.since(mark) + await w.poll()
    assert w.charged(records, "A") == w.counter - start
    assert w.charged(records, "B") == 0
    w.printer.dismiss()

    w.printer.reboot()
    records = await w.poll()
    assert len(events(records, "reboot")) == 1
    msg = StagedAtReboot(staged=b, active=a).message
    assert event_fields(records, "staged_at_reboot") == [{"staged": b, "active": a}]
    assert logged(caplog, logging.WARNING, f"[{w.tool_location}] {msg}")
    flag_b = await w.flag("B")
    assert flag_b is not None and msg in flag_b

    await w.claim("B")
    records = await w.poll()
    # The reboot restarted the counters, so there's no usage to move.
    assert event_fields(records, "claimed") == [
        {"spool": b, "replaced": a, "deleted_spool": None, "moved": [], "since": "reboot"}
    ]
    await w.run_until(lambda: w.printer.job is None)
    # The print's end left 55 mm retracted, which the boot keeps, so the sync job's end
    # skips the auto-retract. The 20 mm feed the 55 back first, 15 past the gap:
    # (15 + 20) * 0.95 = 33.25.
    w.printer.extrude(0, 20)
    records = await w.poll()
    assert w.charged(records, "B") == 33
    assert w.charged(records, "A") == 0


async def unconfirmed_swap(w: World) -> int:
    """Charge A 50 mm and unload with no Spoolman change; return the ledger mark after."""
    # 30 * 0.95 = 28.5, then the unload rams 23, 21.85 more: the counter reads 1050.
    w.printer.extrude(0, 30)
    await w.unload()
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1
    assert w.charged(records, "A") == 50
    return w.mark()


async def test_s3_spoolman_changed_during_the_load(world: World):
    """Filament first, old spool out mid-load, new one in mid-print: the new spool takes it all."""
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    unloaded = await unconfirmed_swap(w)
    at_unload = w.tool.extruded_at_unload

    # B goes in at the printer. The counted feed is A's until Spoolman says otherwise.
    w.printer.load(0, source="tag", name=PETG[0], color=PETG[1])
    records = await w.run_until(
        lambda: w.tool.process is not None and w.tool.process.phase == "PURGE", poll_every=0.3
    )
    records += await w.poll()
    on_a = w.charged(records, "A")
    assert on_a > 0

    # Mid-load, A is moved out: usage is held from here and the swap stays open.
    await w.move("A", w.shelf)
    records = await w.poll()
    assert event_fields(records, "swap_unassigned") == [{"spool": a, "mm": on_a}]
    records += await w.run_until(lambda: w.tool.process is None, poll_every=0.3)
    records += await w.poll()
    assert charges(records) == []
    flag = await w.flag("A")
    assert flag is not None and "this spool was moved out" in flag

    # Even a print start leaves the swap open, and its usage is held too.
    await w.run_until(lambda: w.printer.job is None)
    records = await w.start_print(print_spec())
    records += await w.poll()
    assert charges(records) == []
    assert events(records, "swap_assumed") == []

    # B moved in mid-print confirms the swap and takes everything since the unload.
    await w.move("B", w.tool_location)
    records = await w.poll()
    assert event_fields(records, "swap_confirmed") == [{"mm": on_a, "from_spool": a, "to_spool": b}]
    records += await w.finish_print()
    since_unload = w.since(unloaded)
    assert charged(since_unload, a) == 0
    assert charged(since_unload, b) == w.counter - at_unload
    assert await w.flag("A") is None
    assert await w.spoolman.location(a) == w.shelf


async def test_s3_old_spool_moved_back(world: World):
    """Old spool moved out and back: the swap stays open, or closes as of a print start."""
    w = world
    a = w.spools["A"]
    await baseline(w)
    unloaded = await unconfirmed_swap(w)
    at_unload = w.tool.extruded_at_unload
    # Reloaded from the menu: a reload from A's tag would confirm the swap (D15).
    records = await w.swap_cycle(poll_every=0.3, source="preset", name=PLA[0])
    records += await w.poll()
    await w.run_until(lambda: w.printer.job is None)  # The bridge writes A (W11).
    # LOADS["8.1.0"], 116.85, on top of 1050.35: 1167.2.
    assert w.charged(records, "A") == 1167 - 1050

    # Out and back between prints: as if A never left, the swap is still open.
    # The 10 mm feed the load's 55 mm retraction back first, 15 past the gap:
    # (15 + 10) * 0.95 = 23.75, to 1190.95.
    await w.move("A", w.shelf)
    await w.poll()
    w.printer.extrude(0, 10)
    records = await w.poll()
    assert charges(records) == []
    await w.move("A", w.tool_location)
    records = await w.poll()
    assert event_fields(records, "active_reassigned") == [{"spool": a}]
    assert w.charged(records, "A") == 1190 - 1167
    flag = await w.flag("A")
    assert flag is not None and "unloaded with no Spoolman change" in flag

    # Out again, and a print starts while the location is empty: held, swap still open.
    await w.move("A", w.shelf)
    await w.poll()
    await w.run_until(lambda: w.printer.job is None)
    records = await w.start_print(print_spec())
    assert charges(records) == [] and events(records, "swap_assumed") == []
    job = w.printer.job.id

    # A back mid-print: the swap closes as of that print start, charged provisionally.
    await w.move("A", w.tool_location)
    records = await w.poll()
    assert event_fields(records, "swap_assumed") == [{"spool": a, "job": job, "returned": True}]
    await w.finish_print()
    assert charged(w.since(unloaded), a) == w.counter - at_unload
    flag = await w.flag("A")
    assert flag is not None
    assert f"{w.counter - at_unload} mm (≈" in flag and "charged to it provisionally" in flag


async def test_s3_unload_while_the_location_is_empty(
    world: World, caplog: pytest.LogCaptureFixture
):
    """Unload while the swap's location is empty: closed on the old spool, held usage lost."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a = w.spools["A"]
    await baseline(w)
    unloaded = await unconfirmed_swap(w)
    await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1])
    records = w.since(unloaded) + await w.poll()
    on_a = w.charged(records, "A")
    assert on_a == 1167 - 1050  # LOADS["8.1.0"], 116.85, on top of 1050.35: 1167.2.
    # B was loaded from its tag, so A isn't written back over it (Q11).
    await w.run_until(lambda: w.printer.job is None)
    assert w.requests("PUT") == []
    assert w.material() == (PETG[0], PETG[1], None)

    await w.move("A", w.shelf)
    await w.poll()
    # The 25 mm feed the load's 55 mm retraction back first, 15 past the gap:
    # (15 + 25) * 0.95 = 38, to 1205.2. The unload rams 23, 21.85 more: 1227.05.
    w.printer.extrude(0, 25)
    await w.unload()
    records = await w.poll()
    msg = LostUnassigned(mm=1227 - 1167).message
    assert event_fields(records, "lost_unassigned") == [{"mm": 1227 - 1167}]
    assert logged_once(caplog, logging.WARNING, f"[{w.tool_location}] {msg}")
    assert events(records, "swap_confirmed") == [] and charges(records) == []
    assert charged(w.since(unloaded), a) == 1167 - 1050  # The swap's usage stays on A.
    assert await w.flag("A") is None

    # The next spool moved in takes only what came after the second unload.
    after = w.tool.extruded_at_unload
    await w.swap_cycle(poll_every=0.3, source="tag", name=ASA[0], color=ASA[1])
    await w.move("C", w.tool_location)
    records = await w.poll()
    # LOADS["8.1.0"], 116.85, on top of 1227.05: 1343.9.
    assert w.charged(records, "C") == w.counter - after == 1343 - 1227
    assert w.charged(records, "A") == 0


async def test_s3_moved_after_the_write_back(world: World):
    """Spoolman updated after the old spool was written back: confirmed, then B is written.

    B is loaded from the menu: a tag isn't written back over (Q11).
    """
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    unloaded = await unconfirmed_swap(w)
    await w.swap_cycle(poll_every=0.3, source="preset", name=PETG[0])
    await w.poll()
    await w.run_until(lambda: w.printer.job is None)
    assert len(w.requests("PUT")) == 1
    assert w.material() == (PLA[0], PLA[1], w.uuids["A"])
    # A poll sees the write-back took, so the rewrite below comes from the move, not the unload.
    await w.poll()
    assert not w.bridge.printers[0].writes[0].due

    # The move after the write-back still confirms the swap, and B is written over A.
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    records = await w.poll()
    # LOADS["8.1.0"], 116.85, on top of 1050.35: 1167.2. The load left the filament auto-retracted,
    # so the write's sync job skips the auto-retract and counts nothing.
    assert event_fields(records, "swap_confirmed") == [
        {"mm": 1167 - 1050, "from_spool": a, "to_spool": b}
    ]
    assert len(w.requests("PUT")) == 2  # Written in the poll that confirms the swap.
    await w.run_until(lambda: w.printer.job is None)
    name, color, uuid = w.material()
    assert (name, color) == PETG and uuid not in (None, w.uuids["A"])
    assert charged(w.since(unloaded), b) == 1167 - 1050
    assert charged(w.since(unloaded), a) == 0


async def test_s4_same_spool_reloaded_then_print(world: World):
    """Same spool unloaded and reloaded, then a print: provisional charge, kept at the unload."""
    w = world
    a = w.spools["A"]
    await baseline(w)
    unloaded = await unconfirmed_swap(w)
    at_unload = w.tool.extruded_at_unload
    flag = await w.flag("A")
    assert flag is not None and "unloaded with no Spoolman change" in flag

    # Reloaded from the menu: a reload from A's tag would confirm the swap (S4, D15).
    await w.swap_cycle(poll_every=0.3, source="preset", name=PLA[0])
    await w.poll()
    await w.run_until(lambda: w.printer.job is None)
    records = await w.start_print(print_spec())
    assert event_fields(records, "swap_assumed") == [
        {"spool": a, "job": w.printer.job.id, "returned": False}
    ]
    flag = await w.flag("A")
    assert flag is not None and "charged to it provisionally" in flag

    # Between prints the flag shows the whole amount since the unload.
    await w.finish_print()
    provisional = w.counter - at_unload
    flag = await w.flag("A")
    assert flag is not None and f" {provisional} mm (≈ " in flag

    w.printer.dismiss()
    await w.unload()
    records = await w.poll()
    assert event_fields(records, "provisional_kept") == [{"mm": provisional, "spool": a}]
    since_unload = w.since(unloaded)
    assert all(c["spool_id"] == a and c["use_length"] > 0 for c in charges(since_unload))
    assert charged(since_unload, a) == provisional
    flag = await w.flag("A")
    assert flag is not None and "provisionally" not in flag  # Now the new unload's flag.
    assert len(events(records, "swap_unconfirmed")) == 1


async def test_s6_unload_with_nothing_assigned(world: World, caplog: pytest.LogCaptureFixture):
    """Unload with nothing assigned: the usage before it is lost, the usage after it held."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    await baseline(w)

    # A leaves Spoolman and the tool (S10), then B is loaded and unloaded unassigned.
    await w.move("A", w.shelf)
    await w.unload()
    records = await w.poll()
    assert len(events(records, "unloaded_unassigned")) == 1
    # The first unload rams 23, 21.85: 1021.85; LOADS["8.1.0"], 116.85, on top: 1138.7. The load
    # left the filament auto-retracted, so the second unload is cold and counts nothing.
    await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1])
    await w.poll()
    await w.unload()
    records = await w.poll()
    msg = LostUnassigned(mm=1138 - 1021).message
    assert event_fields(records, "lost_unassigned") == [{"mm": 1138 - 1021}]
    assert logged_once(caplog, logging.WARNING, f"[{w.tool_location}] {msg}")
    assert charges(records) == []

    # C's load is held until C is assigned, then charged to it.
    records = await w.swap_cycle(poll_every=0.3, source="tag", name=ASA[0], color=ASA[1])
    records += await w.poll()
    assert charges(records) == []
    await w.move("C", w.tool_location)
    records = await w.poll()
    c = w.spools["C"]
    assert event_fields(records, "assignment_changed") == [{"spool": c}]
    assert {r["spool_id"] for r in charges(records)} == {c}
    assert w.charged(records, "C") == 1255 - 1138  # 116.85 on top of 1138.7: 1255.55.
    assert await w.used("B") == 0


async def test_s7_old_spool_out_new_in_then_unload(world: World):
    """Old spool out, new one in, then unload: the old one charged until the unload, new staged."""
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)

    await w.move("A", w.shelf)
    w.printer.extrude(0, 10)  # 10 * 0.95 = 9.5: the counter reads 1009
    records = await w.poll()
    assert event_fields(records, "active_unassigned") == [{"spool": a, "staged_left": False}]
    assert w.charged(records, "A") == 9

    await w.move("B", w.tool_location)
    w.printer.extrude(0, 20)  # 19 more: 1028.5
    records = await w.poll()
    assert event_fields(records, "swap_staged") == [{"staged": b, "active": a}]
    assert w.charged(records, "A") == 19

    # 28.5 more: 1057. The unload rams 23, 21.85 more: 1078.85.
    w.printer.extrude(0, 30)
    await w.unload()
    records = await w.poll()
    assert event_fields(records, "swap_committed") == [{"from_spool": a, "to_spool": b}]
    assert w.charged(records, "A") == 1078 - 1028
    assert await w.spoolman.location(a) == w.shelf  # Already out: nothing to evict.

    records = await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1])
    records += await w.poll()
    # LOADS["8.1.0"], 116.85, on top of 1078.85: 1195.7.
    assert w.charged(records, "B") == 1195 - 1078
    assert w.charged(records, "A") == 0


async def test_s8_staged_spool_moved_back_out(world: World, caplog: pytest.LogCaptureFixture):
    """Staged spool moved back out before an unload: staging cancelled, old spool charged."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)

    await w.move("B", w.tool_location)
    records = await w.poll()
    assert len(events(records, "swap_staged")) == 1

    await w.move("B", w.shelf)
    w.printer.extrude(0, 20)  # 20 * 0.95 = 19
    records = await w.poll()
    msg = StagingCancelled(staged=b, active=a).message
    assert event_fields(records, "staging_cancelled") == [{"staged": b, "active": a}]
    assert logged(caplog, logging.INFO, f"[{w.tool_location}] {msg}")
    assert w.charged(records, "A") == 19

    # B is forgotten: the next unload is an unconfirmed swap on A, not a swap to B.
    await w.unload()
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1
    assert events(records, "swap_committed") == []
    assert await w.used("B") == 0
    assert await w.spoolman.location(a) == w.tool_location


async def test_s10_spool_moved_out_with_no_replacement(
    world: World, caplog: pytest.LogCaptureFixture
):
    """Spool moved out with no replacement: charged until the unload, then usage is held."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)

    await w.move("A", w.shelf)
    w.printer.extrude(0, 20)  # 20 * 0.95 = 19
    records = await w.poll()
    assert len(events(records, "active_unassigned")) == 1
    assert w.charged(records, "A") == 19

    # 28.5 more: 1047.5. The unload rams 23, 21.85 more: 1069.35.
    w.printer.extrude(0, 30)
    await w.unload()
    records = await w.poll()
    assert w.charged(records, "A") == 1069 - 1019
    assert event_fields(records, "unloaded_unassigned") == [{"spool": a}]
    assert events(records, "swap_unconfirmed") == []
    assert await w.flag("A") is None

    # The load is held, with one warning however many polls see it.
    records = await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1])
    records += await w.poll()
    assert charges(records) == []
    holding = f"[{w.tool_location}] holding usage: no spool assigned"
    assert logged_once(caplog, logging.WARNING, holding)

    await w.move("B", w.tool_location)
    records = await w.poll()
    assert event_fields(records, "assignment_changed") == [{"spool": b}]
    assert w.charged(records, "B") == 1186 - 1069  # 116.85 on top of 1069.35: 1186.2.
    assert w.charged(records, "A") == 0


async def test_s11_two_spools_neither_active(world: World, caplog: pytest.LogCaptureFixture):
    """Two spools in the location, neither active: skipped and warned once until one leaves."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b, c = w.spools["A"], w.spools["B"], w.spools["C"]
    await baseline(w)

    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    await w.move("C", w.tool_location)
    records = []
    for _ in range(3):
        w.printer.extrude(0, 10)
        records += await w.poll()
    assert charges(records) == []
    ids = ", ".join(str(i) for i in sorted((b, c)))
    msg = f"[{w.tool_location}] location holds spools {ids}; skipping until it's clear"
    assert logged_once(caplog, logging.WARNING, msg)
    assert await w.spoolman.location(b) == await w.spoolman.location(c) == w.tool_location

    # C is removed: A, still loaded, takes the usage skipped meanwhile, and B is staged.
    await w.move("C", w.shelf)
    records = await w.poll()
    assert event_fields(records, "swap_staged") == [{"staged": b, "active": a}]
    assert w.charged(records, "A") == 28  # 3 * 10 * 0.95 = 28.5
    assert w.charged(records, "B") == w.charged(records, "C") == 0


async def test_s12_spoolman_corrected_to_the_loaded_uuid(world: World):
    """Spoolman changed to the spool whose UUID the printer reports: switched at once."""
    w = world
    a, b = w.spools["A"], w.spools["B"]
    uuid_b = "0b7d4c6e-5f2a-4b8e-9c3d-2e1f0a9b8c7d"

    # B went in before the bridge started, so its baseline wrongly takes A. The unload rams
    # 23, 21.85: 1021.85; LOADS["8.1.0"], 116.85, on top: 1138.7.
    await w.unload()
    await w.swap_cycle(source="tag", name=PETG[0], color=PETG[1], uuid=uuid_b)
    await baseline(w)
    flag = await w.flag("A")
    assert flag is not None and "printer filament differs" in flag

    # The user gives B its UUID and moves it into the location, with no unload.
    await set_extra_text(w.spoolman.client, b, UUID_FIELD, uuid_b)
    await w.move("B", w.tool_location)
    # The 20 mm feed the load's 55 mm retraction back first, 15 past the gap:
    # (15 + 20) * 0.95 = 33.25, to 1171.95.
    w.printer.extrude(0, 20)
    records = await w.poll()
    assert event_fields(records, "correction") == [
        {"spool": b, "from_spool": a, "moved": None, "since": None}
    ]
    assert events(records, "swap_staged") == []
    assert w.charged(records, "B") == 1171 - 1138
    assert w.charged(records, "A") == 0
    assert await w.spoolman.location(a) is None  # Evicted, as for a swap.
    assert await w.flag("A") is None

    w.printer.extrude(0, 15)  # 14.25 more: 1186.2
    records = await w.poll()
    assert w.charged(records, "B") == 1186 - 1171
    assert w.requests("PUT") == []  # The printer already shows B.


async def test_s4_claiming_the_reloaded_spool_confirms_it(
    world: World, caplog: pytest.LogCaptureFixture
):
    """S4's provisional charge, then the reloaded spool claimed: confirmed, nothing moves."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a = w.spools["A"]
    await baseline(w)
    unloaded = await unconfirmed_swap(w)
    at_unload = w.tool.extruded_at_unload

    # Reloaded from the menu: a reload from A's tag would confirm the swap (D15).
    await w.swap_cycle(poll_every=0.3, source="preset", name=PLA[0])
    await w.poll()
    await w.run_until(lambda: w.printer.job is None)
    records = await w.start_print(print_spec())
    assert len(events(records, "swap_assumed")) == 1
    await w.finish_print()
    provisional = w.counter - at_unload
    flag = await w.flag("A")
    assert flag is not None and f" {provisional} mm (≈ " in flag

    # The user ticks the box on A, the spool already active: it's confirmed as loaded.
    await w.claim("A")
    records = await w.poll()
    assert event_fields(records, "claim_confirmed") == [
        {"spool": a, "provisional_mm": provisional, "first_poll": False}
    ]
    assert events(records, "claimed") == []
    assert charges(records) == []
    assert w.bridge.printers[0].tools[0].provisional is None
    assert await w.flag("A") is None
    assert await w.spoolman.extra(a, CLAIM_FIELD) is None
    assert logged_once(caplog, logging.INFO, f"cleared the claim on spool {a}")
    assert await w.spoolman.location(a) == w.tool_location

    # Nothing moved: everything since the unload stays on A.
    assert charged(w.since(unloaded), a) == provisional
    assert {r["spool_id"] for r in charges(w.since(unloaded))} == {a}


async def test_k1_claim_handled_once_when_clearing_fails(
    world: World, caplog: pytest.LogCaptureFixture
):
    """Clearing a claim's box fails: the claim is handled once, and the failure logged once."""
    caplog.set_level(logging.DEBUG, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    await stage_b(w, caplog)
    w.printer.extrude(0, 30)  # 30 * 0.95 = 28.5
    records = await w.poll()
    assert w.charged(records, "A") == 28

    # Spoolman refuses to clear B's box, poll after poll.
    faults = w.spoolman_faults
    clear = f"/api/v1/spool/{b}"
    faults.answer("PATCH", clear, 500, times=None, containing=CLAIM_FIELD.encode())
    await w.claim("B")
    mark = w.mark()
    for _ in range(2):
        await w.poll()
    records = w.since(mark)
    assert event_fields(records, "claimed") == [
        {
            "spool": b,
            "replaced": a,
            "deleted_spool": None,
            "moved": [[a, 28]],
            "since": "reboot",
        }
    ]
    assert [r["use_length"] for r in charges(records, b)] == [28.0]
    assert w.charged(records, "A") == -28
    assert await w.spoolman.extra(b, CLAIM_FIELD) is True
    assert w.bridge.state.claimed == [b]
    cant = f"can't clear the claim on spool {b}"
    assert logged_once(caplog, logging.WARNING, cant)
    assert count(caplog, logging.DEBUG, f"still {cant}") == 1
    assert faults.requests.count(f"PATCH {clear} 500") == 2

    # The user unticks the box by hand: the bridge lets the claim go, and says so once.
    faults.restore()
    resp = await w.spoolman.client.patch(clear, json={"extra": {CLAIM_FIELD: "false"}})
    resp.raise_for_status()
    # The write of B queued at the claim. Its sync job ends with the auto-retract: the ram,
    # 21.85 on top of 1028.5, to 1050.35, leaves 55 mm retracted. The 10 mm feed that back
    # first, 15 past the gap: (15 + 10) * 0.95 = 23.75, to 1074.1.
    await w.run_until(lambda: w.printer.job is None)
    w.printer.extrude(0, 10)
    records = await w.poll()
    records += await w.poll()
    assert events(records, "claimed") == []
    assert w.charged(records, "B") == 1074 - 1028
    assert w.charged(records, "A") == 0
    assert w.bridge.state.claimed == []
    assert logged_once(caplog, logging.INFO, f"spool {b} no longer needs its claim cleared")
    assert logged_once(caplog, logging.WARNING, cant)


@pytest.mark.parametrize("newer", ["staged", "active"])
async def test_k2_two_claims_in_one_tool(
    world: World, caplog: pytest.LogCaptureFixture, newer: str
):
    """Two claims in one tool in one poll: the most recently used spool wins, once.

    The staged spool B has the lower ID and the active spool C the higher, and either is
    the one used last, so only `last_used` can make the choice.
    """
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    b, c = w.spools["B"], w.spools["C"]
    await baseline(w)

    # S1 to C: C is active, charged its load and some printing.
    await w.move("C", w.tool_location)
    await w.poll()
    # The unload rams 23, 21.85: 1021.85; LOADS["8.1.0"], 116.85, on top: 1138.7.
    await w.unload()
    records = await w.poll()
    assert len(events(records, "swap_committed")) == 1
    await w.swap_cycle(poll_every=0.3, source="tag", name=ASA[0], color=ASA[1])
    await w.poll()
    # The 30 mm feed the load's 55 mm retraction back first, 15 past the gap:
    # (15 + 30) * 0.95 = 42.75, to 1181.45.
    w.printer.extrude(0, 30)
    records = await w.poll()
    assert w.charged(records, "C") == 1181 - 1138
    loaded = 1181 - 1021  # Since the unload.

    # B goes into the location too, so it's staged. One of the two is used in Spoolman
    # after C's last charge, then both boxes are ticked before the next poll.
    await w.move("B", w.tool_location)
    records = await w.poll()
    assert len(events(records, "swap_staged")) == 1
    winner, loser = (b, c) if newer == "staged" else (c, b)
    last_used = datetime.fromisoformat((await w.spoolman.get(c))["last_used"])
    later = (last_used + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    resp = await w.spoolman.client.patch(f"/api/v1/spool/{winner}", json={"last_used": later})
    resp.raise_for_status()
    await w.claim("B")
    await w.claim("C")
    mark = w.mark()
    records = await w.poll()
    if newer == "staged":
        assert event_fields(records, "claimed") == [
            {
                "spool": b,
                "replaced": c,
                "deleted_spool": None,
                "moved": [[c, loaded]],
                "since": "unload",
            }
        ]
        assert events(records, "claim_confirmed") == []
        assert w.charged(records, "B") == loaded
        assert w.charged(records, "C") == -loaded
        assert await w.spoolman.location(c) != w.tool_location
    else:
        assert event_fields(records, "claim_confirmed") == [
            {"spool": c, "provisional_mm": None, "first_poll": False}
        ]
        assert events(records, "claimed") == []
        assert charges(records) == []
        assert await w.spoolman.location(b) == w.tool_location  # Still staged.
    chose = (
        f"[{w.tool_location}] several spools claimed at once: chose spool {winner}, the most "
        f"recently used, and clearing the claims on spools {loser}"
    )
    assert logged_once(caplog, logging.WARNING, chose)
    assert await w.spoolman.extra(b, CLAIM_FIELD) is None
    assert await w.spoolman.extra(c, CLAIM_FIELD) is None
    assert w.bridge.printers[0].tools[0].active == winner

    # Later polls see both boxes clear: nothing else moves, and nothing is logged again.
    await w.run_until(lambda: w.printer.job is None)
    # The tag isn't written over (Q11), so no sync job rams. The 30 mm fed the
    # retraction back already: 9.5 more: 1190.95.
    w.printer.extrude(0, 10)
    await w.poll()
    await w.poll()
    records = w.since(mark)
    assert len(events(records, "claimed" if newer == "staged" else "claim_confirmed")) == 1
    assert w.bridge.printers[0].tools[0].active == winner
    if newer == "staged":
        assert w.charged(records, "B") == loaded + 1190 - 1181
        assert w.charged(records, "C") == -loaded
    else:
        assert w.charged(records, "C") == 1190 - 1181
        assert w.charged(records, "B") == 0
    assert w.bridge.state.claimed == []
    assert logged_once(caplog, logging.WARNING, "several spools claimed at once")


async def test_s8_staged_spool_leaves_after_the_active_one(
    world: World, caplog: pytest.LogCaptureFixture
):
    """Active spool moved out, B staged, then B moved out too: A still charged until unload."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    await stage_b(w, caplog)

    # B leaves too: staging is cancelled, and A, still loaded, is still charged.
    await w.move("B", w.shelf)
    w.printer.extrude(0, 20)  # 20 * 0.95 = 19
    records = await w.poll()
    cancelled = StagingCancelled(staged=b, active=a).message
    either = ActiveUnassigned(spool=a, staged_left=True).message
    assert event_fields(records, "staging_cancelled") == [{"staged": b, "active": a}]
    assert event_fields(records, "active_unassigned") == [{"spool": a, "staged_left": True}]
    assert w.charged(records, "A") == 19
    tool = w.bridge.printers[0].tools[0]
    assert tool.active == a and tool.assigned is None

    # Nothing more is said while it lasts, and A is charged as before.
    w.printer.extrude(0, 10)  # 9.5 more: 1028.5
    records = await w.poll()
    assert events(records) == []
    assert w.charged(records, "A") == 9
    assert logged_once(caplog, logging.INFO, cancelled)
    assert logged_once(caplog, logging.INFO, either)

    # The unload ends A's time in the tool: S10, usage held until a spool is assigned.
    await w.unload()
    records = await w.poll()
    assert len(events(records, "unloaded_unassigned")) == 1
    assert w.bridge.printers[0].tools[0].active is None
    assert await w.flag("B") is None


async def test_s9_staged_flags_survive_a_restart(world: World, caplog: pytest.LogCaptureFixture):
    """The print-start flags on the active and staged spools outlive a bridge restart."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    await baseline(w)
    await stage_b(w, caplog)
    records = await w.start_print(print_spec())
    msg = StagedAtPrint(staged=b, active=a).message
    assert event_fields(records, "staged_at_print") == [{"staged": b, "active": a}]
    flag_a, flag_b = await w.flag("A"), await w.flag("B")
    assert flag_a is not None and msg in flag_a
    assert flag_b is not None and msg in flag_b

    # The bridge restarts mid-print. The notices come back from the database, so the
    # flags stand: nothing is logged again and neither flag is rewritten.
    await w.restart()
    caplog.clear()
    w.advance(0.5)
    records = await w.poll()
    w.advance(0.5)
    records += await w.poll()
    assert events(records, "staged_at_print") == []
    assert w.charged(records, "A") > 0
    assert await w.flag("A") == flag_a
    assert await w.flag("B") == flag_b
    assert not logged(caplog, logging.WARNING, msg)
    assert not any("flag on spool" in r.getMessage() for r in caplog.records)
    tool = w.bridge.printers[0].tools[0]
    assert tool.notice == tool.staged_notice == StagedAtPrint(staged=b, active=a)


async def test_s11_ambiguous_location_at_first_start(
    world: World, caplog: pytest.LogCaptureFixture
):
    """Ambiguous at the first poll: no state is kept, and the baseline waits until it's clear."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b, c = w.spools["A"], w.spools["B"], w.spools["C"]
    await w.move("B", w.tool_location)
    await w.move("C", w.tool_location)

    records = []
    for _ in range(3):
        records += await w.poll()
        w.printer.extrude(0, 10)
    assert events(records) == [] and charges(records) == []
    assert w.bridge.printers[0].tools == {}
    ids = ", ".join(str(i) for i in sorted((a, b, c)))
    msg = f"[{w.tool_location}] location holds spools {ids}; skipping until it's clear"
    assert logged_once(caplog, logging.WARNING, msg)

    # B and C leave: the baseline is taken now, so the use while ambiguous isn't charged.
    await w.move("B", w.shelf)
    await w.move("C", w.shelf)
    records = await w.poll()
    # Three times 10 * 0.95: 1028.5.
    assert event_fields(records) == [{"event": "baseline", "extruded": 1028, "spool": a}]
    assert charges(records) == []
    gone = f"[{w.tool_location}] no longer: location holds spools {ids}"
    assert logged_once(caplog, logging.WARNING, gone)

    w.printer.extrude(0, 20)  # 19 more: 1047.5
    records = await w.poll()
    assert w.charged(records, "A") == 19
    assert logged_once(caplog, logging.WARNING, msg)
    assert logged_once(caplog, logging.WARNING, gone)


async def test_s11_reboots_while_the_tool_is_skipped(
    world: World, caplog: pytest.LogCaptureFixture
):
    """Reboots while skipped as ambiguous: the usage is held once, charged once it's clear."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b, c = w.spools["A"], w.spools["B"], w.spools["C"]
    await baseline(w)

    # A leaves and B and C go in, as in test_s11_two_spools_neither_active.
    await w.move("A", w.shelf)
    await w.move("B", w.tool_location)
    await w.move("C", w.tool_location)
    w.printer.extrude(0, 20)  # 20 * 0.95 = 19
    records = await w.poll()
    assert charges(records) == []
    ids = ", ".join(str(i) for i in sorted((b, c)))
    msg = f"[{w.tool_location}] location holds spools {ids}; skipping until it's clear"
    assert logged_once(caplog, logging.WARNING, msg)

    # Two reboots while the tool is skipped: each keeps what was held before it, once.
    w.printer.reboot()
    records = await w.poll()
    reboots = events(records, "reboot")
    assert len(reboots) == 1
    assert reboots[0]["kept_mm"] == 19
    assert charges(records) == []
    w.printer.extrude(0, 10)  # 10 * 0.95 = 9.5 from 0
    await w.poll()
    w.printer.reboot()
    records = await w.poll()
    reboots = events(records, "reboot")
    assert len(reboots) == 1
    assert reboots[0]["kept_mm"] == 9
    assert charges(records) == []
    tool = w.bridge.printers[0].tools[0]
    assert tool.active == a and tool.held_mm == 28 and tool.reboot_pending
    assert logged_once(caplog, logging.WARNING, msg)

    # C is removed: A, never unloaded, takes the 28 mm held and the 4 mm since (5 * 0.95 =
    # 4.75), and B is staged with the reboot's warning.
    w.printer.extrude(0, 5)
    await w.move("C", w.shelf)
    records = await w.poll()
    assert event_fields(records, "held_charged") == [{"spool": a, "mm": 28, "deleted_spool": None}]
    assert [(r["spool_id"], r["use_length"], r["reason"]) for r in charges(records)] == [
        (a, 28.0, "held before the printer restarted"),
        (a, 4.0, "extruded"),
    ]
    assert len(events(records, "swap_staged")) == 1
    assert len(events(records, "staged_at_reboot")) == 1
    flag = await w.flag("B")
    assert flag is not None and "printer restarted while spool" in flag
    gone = f"[{w.tool_location}] no longer: location holds spools {ids}"
    assert logged_once(caplog, logging.WARNING, gone)
    tool = w.bridge.printers[0].tools[0]
    assert tool.held_mm == 0 and not tool.reboot_pending

    # Nothing is charged again, and the unload commits the swap to B with nothing held.
    # 6.65 more: 11.4. The unload rams 23, 21.85 more: 33.25, so 33 - 4 = 29.
    w.printer.extrude(0, 7)
    await w.unload()
    records = await w.poll()
    assert [(r["spool_id"], r["use_length"]) for r in charges(records)] == [(a, 29.0)]
    assert len(events(records, "swap_committed")) == 1
    assert events(records, "held_charged") == []
    assert w.charged(w.since(0), "A") == 28 + 4 + 29
    assert w.charged(w.since(0), "B") == w.charged(w.since(0), "C") == 0
    assert logged_once(caplog, logging.WARNING, msg)
    assert logged_once(caplog, logging.WARNING, gone)


async def test_s11_drift_note_stands_while_the_tool_is_skipped(
    world: World, caplog: pytest.LogCaptureFixture
):
    """A drift note isn't ended or repeated by polls that skip the tool as ambiguous."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a = w.spools["A"]
    await baseline(w)

    # W9: the color changed on the printer with no unload.
    w.tool.material = Material(PLA[0], ASA[1], w.uuids["A"], **WRITTEN)
    await w.poll()
    drift = f"[{w.tool_location}] printer differs from spool {a}: color"
    assert logged_once(caplog, logging.WARNING, drift)

    # B and C join A in the location: the tool is skipped, and the printer isn't
    # compared, so the drift note stands without a word.
    await w.move("B", w.tool_location)
    await w.move("C", w.tool_location)
    for _ in range(2):
        await w.poll()
    assert logged_once(caplog, logging.WARNING, "location holds spools")
    assert not logged(caplog, logging.WARNING, "no longer: printer differs")

    # Resolved: compared again, still drifting, and still not logged again.
    await w.move("B", w.shelf)
    await w.move("C", w.shelf)
    await w.poll()
    assert logged_once(caplog, logging.WARNING, "no longer: location holds spools")
    assert logged_once(caplog, logging.WARNING, drift)
    assert not logged(caplog, logging.WARNING, "no longer: printer differs")

    # The printer put back: the note ends, once.
    w.tool.material = Material(PLA[0], PLA[1], w.uuids["A"], **WRITTEN)
    await w.poll()
    await w.poll()
    assert logged_once(caplog, logging.WARNING, f"no longer: printer differs from spool {a}")
    assert logged_once(caplog, logging.WARNING, drift)
    assert await w.flag("A") is None


async def test_s11_drift_flag_stands_while_the_tool_is_skipped(
    world: World, caplog: pytest.LogCaptureFixture
):
    """A drift flag stays in Spoolman, like its note, while the tool is skipped as ambiguous."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a = w.spools["A"]
    await baseline(w)
    w.tool.material = Material(PLA[0], ASA[1], w.uuids["A"], **WRITTEN)
    await w.poll()
    flag = await w.flag("A")
    assert flag is not None and "printer filament differs: color" in flag

    await w.move("B", w.tool_location)
    await w.move("C", w.tool_location)
    await w.poll()
    assert await w.flag("A") == flag
    await w.move("B", w.shelf)
    await w.move("C", w.shelf)
    await w.poll()
    assert await w.flag("A") == flag
    assert logged_once(caplog, logging.INFO, f"set flag on spool {a}")
    assert not logged(caplog, logging.INFO, f"cleared flag on spool {a}")


async def test_k1_claim_ticked_before_the_first_start(
    world: World, caplog: pytest.LogCaptureFixture
):
    """A claim already ticked at the first start: the spool is the baseline's, the box cleared."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a = w.spools["A"]
    await w.claim("A")

    records = await w.poll()
    assert event_fields(records) == [
        {"event": "claim_confirmed", "spool": a, "provisional_mm": None, "first_poll": True},
        {"event": "baseline", "extruded": 1000, "spool": a},
    ]
    assert charges(records) == []
    assert await w.spoolman.extra(a, CLAIM_FIELD) is None
    assert w.bridge.state.claimed == []
    assert logged_once(caplog, logging.INFO, f"cleared the claim on spool {a}")

    # The printer already shows A, so the write the claim queues has nothing to do.
    w.printer.extrude(0, 20)  # 20 * 0.95 = 19
    records = await w.poll()
    assert events(records) == []
    assert w.charged(records, "A") == 19
    assert w.requests("PUT") == []
    assert logged_once(caplog, logging.INFO, "cleared the claim")
