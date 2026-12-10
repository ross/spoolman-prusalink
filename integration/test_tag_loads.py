"""A fresh tag load confirms a swap or assigns its spool: docs/scenarios.md rows S4, S15 to
S19 and P4 (D10, D15). The two-printer rows, X17 and X18, are in `test_printers.py`."""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace

import pytest

from integration.conftest import (
    ASA,
    PETG,
    PLA,
    UUID_FIELD,
    World,
    baseline,
    charged,
    event_fields,
    events,
    logged,
    logged_once,
    print_spec,
)
from integration.faults import set_extra_text
from simulator.model import State


async def unconfirmed_swap(w: World) -> int:
    """Baseline, then A unloaded with no Spoolman change; return the ledger mark after."""
    await baseline(w)
    w.printer.extrude(0, 30)
    await w.unload()
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1
    return w.mark()


async def test_s4_reload_from_the_spools_own_tag_confirms_the_swap(world: World):
    """Same spool reloaded from its tag: the swap is confirmed, and no print is provisional."""
    w = world
    a = w.spools["A"]
    unloaded = await unconfirmed_swap(w)
    at_unload = w.tool.extruded_at_unload

    records = await w.swap_cycle(
        poll_every=0.3, source="tag", name=PLA[0], color=PLA[1], uuid=w.uuids["A"]
    )
    records += await w.poll()
    assert [e["spool"] for e in events(records, "tag_confirmed")] == [a]
    assert await w.flag("A") is None
    await w.run_until(lambda: w.printer.job is None)
    records = await w.start_print(print_spec())
    assert events(records, "swap_assumed") == []
    await w.finish_print()
    assert await w.flag("A") is None
    assert w.bridge.printers[0].tools[0].provisional is None
    assert charged(w.since(unloaded), a) == w.counter - at_unload


async def test_s4_tag_after_a_restart_confirms_nothing(world: World):
    """A restart between the unload and the tag load is a blind spell: no confirmation."""
    w = world
    await unconfirmed_swap(w)
    await w.restart()
    records = await w.swap_cycle(
        poll_every=0.3, source="tag", name=PLA[0], color=PLA[1], uuid=w.uuids["A"]
    )
    records += await w.poll()
    assert events(records, "tag_confirmed") == []
    flag = await w.flag("A")
    assert flag is not None and "unloaded with no Spoolman change" in flag
    await w.run_until(lambda: w.printer.job is None)
    records = await w.start_print(print_spec())
    assert len(events(records, "swap_assumed")) == 1


async def test_s15_tagged_spool_from_the_shelf_moves_in(
    world: World, caplog: pytest.LogCaptureFixture
):
    """A tag load of a spool on the shelf: the bridge moves it in and takes it as loaded."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    a, b = w.spools["A"], w.spools["B"]
    uuid_b = str(uuid.uuid4())
    await set_extra_text(w.spoolman.client, b, UUID_FIELD, uuid_b)
    unloaded = await unconfirmed_swap(w)
    at_unload = w.tool.extruded_at_unload

    await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1], uuid=uuid_b)
    await w.poll()
    await w.poll()
    since_unload = w.since(unloaded)
    assert [e["spool"] for e in events(since_unload, "tag_assigned")] == [b]
    claimed = event_fields(since_unload, "tag_claimed")
    assert [(e["spool"], e["replaced"], e["since"]) for e in claimed] == [(b, a, "unload")]
    assert await w.spoolman.location(b) == w.tool_location
    assert await w.spoolman.location(a) is None  # Evicted.
    assert logged_once(caplog, logging.INFO, f"moved spool {b} here from {w.shelf!r}")
    assert await w.flag("A") is None and await w.flag("B") is None
    assert charged(since_unload, a) == 0
    assert charged(since_unload, b) == w.counter - at_unload
    assert w.requests("PUT") == []  # A tagged tool isn't written (Q11).


async def test_s16_tag_takes_the_staged_spools_place(world: World):
    """B staged and committed at the unload, then C loaded from its tag: C wins, B leaves."""
    w = world
    b, c = w.spools["B"], w.spools["C"]
    uuid_c = str(uuid.uuid4())
    await set_extra_text(w.spoolman.client, c, UUID_FIELD, uuid_c)
    await baseline(w)
    await w.move("B", w.tool_location)
    await w.poll()
    await w.unload()
    records = await w.poll()
    assert len(events(records, "swap_committed")) == 1
    unloaded = w.mark()
    at_unload = w.tool.extruded_at_unload

    await w.swap_cycle(poll_every=0.3, source="tag", name=ASA[0], color=ASA[1], uuid=uuid_c)
    await w.poll()
    await w.poll()
    since_unload = w.since(unloaded)
    assert [(e["spool"], e["replaced"]) for e in events(since_unload, "tag_claimed")] == [(c, b)]
    assert w.bridge.printers[0].tools[0].active == c
    assert await w.spoolman.location(c) == w.tool_location
    assert await w.spoolman.location(b) is None  # Evicted.
    assert charged(since_unload, b) == 0
    assert charged(since_unload, c) == w.counter - at_unload
    assert await w.spoolman.extra(b, UUID_FIELD) is None


async def test_s18_tag_two_spools_share_is_refused(world: World):
    """B and C both have the tag's UUID: both are flagged, neither moves, until an unload."""
    w = world
    b, c = w.spools["B"], w.spools["C"]
    shared = str(uuid.uuid4())
    await set_extra_text(w.spoolman.client, b, UUID_FIELD, shared)
    await set_extra_text(w.spoolman.client, c, UUID_FIELD, shared)
    await unconfirmed_swap(w)

    await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1], uuid=shared)
    for _ in range(3):
        await w.poll()
    assert f"and so does spool {c}" in (await w.flag("B") or "")
    assert f"and so does spool {b}" in (await w.flag("C") or "")
    assert await w.spoolman.location(b) == w.shelf
    assert await w.spoolman.location(c) == w.shelf
    assert w.bridge.printers[0].tools[0].active == w.spools["A"]

    await w.unload()
    await w.poll()
    assert await w.flag("B") is None and await w.flag("C") is None


async def test_s19_unknown_tag_points_to_the_tag_station(
    world: World, caplog: pytest.LogCaptureFixture
):
    """A tag no spool has: charged as S2, and the log says to import or attach it."""
    caplog.set_level(logging.INFO, logger="spoolman_prusalink")
    w = world
    await unconfirmed_swap(w)
    tag = str(uuid.uuid4())
    await w.swap_cycle(poll_every=0.3, source="tag", name=PETG[0], color=PETG[1], uuid=tag)
    await w.poll()
    assert logged_once(caplog, logging.INFO, f"instance UUID {tag}, which no spool in Spoolman")
    assert logged(caplog, logging.INFO, "import its spool, or attach the tag to its spool")
    flag = await w.flag("A")
    assert flag is not None and "unloaded with no Spoolman change" in flag


async def test_p4_runout_reload_from_a_tag_confirms_nothing(world: World):
    """A runout reload keeps A's tag, with A's own UUID: it never confirms the swap."""
    w = world
    w.tool.material = replace(
        w.tool.material, material_uuid=str(uuid.uuid4()), package_uuid=str(uuid.uuid4())
    )
    await baseline(w)
    await w.start_print(print_spec())
    w.printer.runout(0)
    records = await w.poll()
    assert len(events(records, "swap_unconfirmed")) == 1
    w.printer.load(0)
    records = await w.run_until(lambda: w.tool.process is None, poll_every=1.0)
    assert w.material()[2] == w.uuids["A"]
    records += await w.run_until(
        lambda: w.printer.state is State.FINISHED and w.printer.job is None, poll_every=1.0
    )
    records += await w.poll()
    assert events(records, "tag_confirmed") == []
    assert w.bridge.printers[0].tools[0].swap is not None
