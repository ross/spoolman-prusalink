"""The printer model: tools, loads, prints, power, and snapshots."""

from __future__ import annotations

import json
import math
from dataclasses import replace

import pytest

from simulator import gcode, model, prusalink, sync
from simulator.model import (
    MODELS,
    Busy,
    Invalid,
    JobPhase,
    Material,
    PrintSpec,
    Reason,
    Segment,
    SimPrinter,
    SimTool,
    Simulation,
    State,
)
from simulator.preview import Severity
from simulator.tests.util import PLA, loaded, make, run, sliced
from simulator.tool import TagAmounts
from spoolman_prusalink import openprinttag
from spoolman_prusalink.printer_sync import PRINTER_MODELS, build_job, default_preamble

PETG = Material("PETG", "#186bb5")


def tool0(printer):
    return printer.tools[0]


TEMPERATURE_KEYS = ("nozzle_temperature", "preheat_temperature", "bed_temperature")


def shown(printer, index=0):
    """The material the API shows for a tool, without its temperatures, or None."""
    for t in prusalink.filament(printer)["tools"]:
        if t["index"] == index:
            m = t.get("material")
            return None if m is None else {k: v for k, v in m.items() if k not in TEMPERATURE_KEYS}
    raise AssertionError(f"tool {index} not in the filament endpoint")


def reload_ends(sim: Simulation, p, tool: int = 0) -> None:
    """Tick on, 0.1 s at a time, until the reload on `tool` ends. A filament change ends with
    its reload, and the print goes on from the tick that ends it."""
    for _ in range(10_000):
        if p.tools[tool].process is None:
            return
        sim.tick(0.1)
    raise AssertionError("the reload didn't end")


def one_segment(mm=100.0, **kw):
    return PrintSpec([Segment(0, mm)], **kw)


# Unload and load.


def test_unload_bookkeeping():
    sim, p = make()
    tool0(p).extruded = 100.7
    p.unload(0)
    assert p.state is State.BUSY
    run(sim, 2.9)
    assert tool0(p).unload_count == 0
    run(sim, 0.2)
    t = tool0(p)
    # From gap 0 the unload's ramming counts its 8 mm feed and 15 of its 55 mm feed before
    # the unload is recorded: 100.7 + 23 * 0.95 = 122.55.
    assert (t.unload_count, t.extruded_at_unload, t.path.loaded) == (1, 122, False)
    assert t.material is None and t.previous == PLA
    assert t.path.gap == 40
    assert p.state is State.IDLE
    assert shown(p) is None


def test_menu_use_dismisses_the_finished_screen():
    sim, p = make()
    p.screen = State.FINISHED
    p.unload(0)
    run(sim, 3.1)
    assert p.state is State.IDLE
    p.screen = State.STOPPED
    p.load(0, source="preset", name="PETG")
    sim.tick(41)  # 148 mm of load and 253 mm of auto-retract at 10 mm/s
    assert p.state is State.IDLE


def test_load_runs_its_steps():
    # A Core One L loads 40 mm slow, 20 mm fast, writes the type, purges 80 mm (its
    # high-flow nozzle doubles the 40) and retracts 8, at 10 mm/s. Each move counts whole
    # when it's planned, as it starts, and then takes its time (F3).
    sim, p = make()
    p.unload(0)
    run(sim, 3.1)
    base = tool0(p).extruded
    p.load(0, source="preset", name="PETG")
    assert p.state is State.BUSY and tool0(p).process.phase == "SLOW"
    sim.tick(2.0)  # the slow load, planned whole, fills the 40 mm gap: nothing counted
    assert tool0(p).extruded == base and tool0(p).path.gap == 0
    assert tool0(p).process.phase == "SLOW"
    sim.tick(2.0)  # the slow load ends, and the fast load counts when it's planned
    assert tool0(p).process.phase == "FAST"
    assert tool0(p).extruded == pytest.approx(base + 19)
    sim.tick(1.5)  # 15 of the 20 mm fast load run: nothing more counts
    assert tool0(p).extruded == pytest.approx(base + 19)
    assert shown(p) is None
    sim.tick(0.5)  # the fast load ends, the type is written and the purge planned
    assert shown(p) == {"name": "PETG"}
    assert tool0(p).process.phase == "PURGE"
    assert not tool0(p).path.loaded
    assert tool0(p).extruded == pytest.approx(base + 95)  # (20 + 80) * 0.95, with the type
    sim.tick(4.0)  # halfway through the purge: it has all counted
    assert tool0(p).extruded == pytest.approx(base + 95)
    assert tool0(p).process.phase == "PURGE"
    sim.tick(4.0)
    assert tool0(p).process.phase == "RETRACT"
    sim.tick(0.8)  # the retract only grows the gap, to 8
    t = tool0(p)
    # The auto-retract feeds the tracker's 8 mm back at once (gap 0), then plans its steps
    # at once: the 8 mm feed and 15 of the 55 mm feed count.
    assert t.process.phase == "RAM" and not t.path.loaded
    assert t.extruded == pytest.approx(base + 95 + 23 * 0.95)
    sim.tick(25.3)  # 253 mm of steps run: nothing more counts
    assert t.path.loaded and t.process is None
    assert t.extruded == pytest.approx(base + 95 + 23 * 0.95)
    assert (t.path.gap, t.path.gap_valid, t.path.auto_retracted) == (40, False, 55)
    assert p.state is State.IDLE


def test_fresh_load_on_loaded_tool_feeds_under_old_material():
    sim, p = make(slow_load_mm=5, fast_load_mm=5)
    p.load(0, source="preset", name="PETG", purge_mm=10)
    sim.tick(0.25)  # the gap is 0, so the slow load counts whole when planned: 5 * 0.95
    assert shown(p)["name"] == "PLA"
    assert tool0(p).extruded == pytest.approx(4.75)
    sim.tick(1.25)
    assert shown(p) == {"name": "PETG"}


def test_one_tick_runs_a_whole_load():
    sim, p = make()
    p.unload(0)
    sim.tick(3.0)
    base = tool0(p).extruded
    p.load(0, source="preset", name="ASA", color="#DE3129")
    sim.tick(100.0)
    t = tool0(p)
    assert t.path.loaded and t.process is None and p.state is State.IDLE
    # (20 + 80) past the 40 mm gap, the high-flow purge doubled, then the auto-retract's
    # 8 + 15: 123 * 0.95.
    assert t.extruded - base == pytest.approx(116.85)
    assert t.material == Material("ASA", "#de3129", **p.model.preset_temperatures("ASA"))


def test_menu_load_clears_color_and_uuid():
    sim, p = make()
    p.unload(0)
    sim.tick(3)
    p.load(0, source="preset", name="PETG")
    sim.tick(41)
    assert tool0(p).material == Material("PETG", adhoc=False, **p.model.preset_temperatures("PETG"))
    assert tool0(p).previous == PLA  # a preset leaves the ad-hoc slot alone
    p.unload(0)
    sim.tick(3)
    p.load(0, source="preset", name="PLA", color="#ff0000")
    sim.tick(41)
    picked = Material("PLA", "#ff0000", **p.model.preset_temperatures("PLA"))
    assert tool0(p).material == picked and tool0(p).previous == picked


def test_runout_reload_restores_a_preset_not_the_adhoc_slot():
    sim, p = make()
    p.unload(0)
    sim.tick(3)
    p.load(0, source="preset", name="PETG")
    sim.tick(41)
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 1)
    p.runout(0)
    p.load(0)
    sim.tick(20)
    assert tool0(p).material == Material("PETG", adhoc=False, **p.model.preset_temperatures("PETG"))
    assert tool0(p).previous == PLA


def test_tag_load_sets_uuid_on_uuids_model_only():
    uuid = "8b6a3e3e-3f6c-4d7b-9a43-6c1f0e7d2a11"
    sim, p = make()
    p.unload(0)
    sim.tick(3)
    p.load(0, source="tag", name="PETG", color="#186BB5", uuid=uuid.upper())
    sim.tick(40)
    tag = shown(p)
    assert tag.pop("material_uuid")
    assert tag == {"name": "PETG", "color": "#186bb5", "instance_uuid": uuid}

    # The bridge's write starts the type afresh: only its own instance UUID is left.
    sync.apply(p, gcode.parse(f'M865 X R N"PETG" O"#186bb5" L0\nM865.1 I0 C"{uuid}"'))
    assert shown(p) == {"name": "PETG", "color": "#186bb5", "instance_uuid": uuid}

    sim, mk4 = make("1.4.1", [SimTool(0)])
    with pytest.raises(Invalid):
        mk4.load(0, source="tag", name="PETG", uuid=uuid)


def test_a_tag_load_derives_its_uuids_as_the_firmware_does():
    """From the brand and material names, as `UUIDInfo` does; a package UUID only with a
    GTIN. The values are the specification's worked example and the printer's own answer
    for spool 10's tag (F4)."""
    sim, p = make()
    p.unload(0)
    sim.tick(3)
    p.load(
        0,
        source="tag",
        name="PLA",
        brand="Prusament",
        material_name="PLA Prusa Galaxy Black",
        gtin=8594173675001,
    )
    sim.tick(60)
    m = tool0(p).material
    assert m.material_uuid == "1aaca54a-431f-5601-adf5-85dd018f487f"
    assert m.package_uuid == "6e0aece2-1daf-5f2a-ba20-697968ec7d14"

    p.unload(0)
    sim.tick(3)
    p.load(0, source="tag", name="PETG", brand="Printed Solid", material_name="Black")
    sim.tick(60)
    assert tool0(p).material.material_uuid == "99abc1b3-c9b6-51d5-a44f-833589b5fa55"
    assert tool0(p).material.package_uuid is None


def test_a_tag_s_material_name_defaults_to_the_loads_name():
    sim, p = make()
    p.unload(0)
    sim.tick(3)
    p.load(0, source="tag", name="PETG")
    sim.tick(60)
    default = tool0(p).material.material_uuid
    p.unload(0)
    sim.tick(3)
    p.load(0, source="tag", name="PETG", brand="Generic", material_name="PETG")
    sim.tick(60)
    assert tool0(p).material.material_uuid == default


@pytest.mark.parametrize(
    ("fields", "match"),
    [
        (dict(brand=""), "brand must be a name"),
        (dict(material_name=""), "material_name must be a name"),
        (dict(gtin=-1), "gtin must be"),
        (dict(gtin=True), "gtin must be"),
        (dict(full_weight=1000.0), "need both"),
        (dict(remaining_weight=10.0), "need both"),
        (dict(density=1.27), "go with its weights"),
        (dict(full_weight_is_nominal=True), "go with its weights"),
        (dict(full_weight=0, remaining_weight=10.0), "full_weight must be"),
        (dict(full_weight=1000.0, remaining_weight=-1), "remaining_weight must be"),
        (dict(full_weight=1000.0, remaining_weight=True), "remaining_weight must be"),
        (dict(full_weight=1000.0, remaining_weight=1, density=0), "density must be"),
        (dict(full_weight=1000.0, remaining_weight=1, full_weight_is_nominal=1), "true or false"),
    ],
)
def test_a_tag_load_checks_the_tags_fields(fields, match):
    sim, p = make("8.1.0", [SimTool(0)])
    with pytest.raises(Invalid, match=match):
        p.load(0, source="tag", name="PETG", **fields)
    assert tool0(p).process is None


def test_a_tag_with_weights_reports_them_from_after_the_purge():
    """The usage tracker reads the tag's amounts once the type is written and the purge is
    planned; the remaining weight then drops by what the tool counts, at the density's
    grams per millimeter."""
    sim, p = make("8.1.0", [SimTool(0)])
    p.load(
        0,
        source="tag",
        name="PETG",
        full_weight=1000.0,
        remaining_weight=408.8,
        density=1.27,
        full_weight_is_nominal=True,
    )

    def tag():
        return prusalink.filament(p)["tools"][0].get("tag")

    while tool0(p).material is None:
        sim.tick(0.1)
    assert tag() is None  # the type is written before the purge
    while tool0(p).process.phase == "PURGE":
        sim.tick(0.1)
    read = tool0(p).extruded
    expected = {"full_weight": 1000.0, "full_weight_is_nominal": True, "remaining_weight": 408.8}
    assert tag() == expected
    grams_per_mm = 1.27 * 1.75**2 * math.pi / 4 / 1000
    assert tool0(p).material.tag.grams_per_mm == pytest.approx(grams_per_mm)
    sim.tick(60)
    p.extrude(0, 1000)
    used = int(tool0(p).extruded) - int(read)
    # The auto-retract's 23 and the deretract's 15 at the feed ratio, then the 1000 dialed.
    assert used == 1036
    # 1.27 g/cm3 reads 405.6 here, where the default 1.24 would read 405.7.
    assert tag()["remaining_weight"] == round(408.8 - used * grams_per_mm, 1) == 405.6

    # The bridge's write starts the type afresh, which drops the tag's link.
    sync.apply(p, gcode.parse('M865 X R N"PETG" L0'))
    assert tag() is None


def test_a_tag_s_amounts_report_none_below_zero_and_none_without_a_reader():
    sim, p = make("8.1.0", [SimTool(0)])
    p.load(0, source="tag", name="PETG", full_weight=1000.0, remaining_weight=0.01)
    sim.tick(60)
    assert tool0(p).material.tag.remaining(tool0(p).extruded) == 0.0  # the auto-retract's 22 mm
    assert prusalink.filament(p)["tools"][0]["tag"]["remaining_weight"] == 0.0
    sim, xl = make("3.1.0", [SimTool(0), loaded(1)])
    xl.tools[1].store(replace(tool0(p).material))  # a tag's type on a tool with no reader
    assert "tag" not in prusalink.filament(xl)["tools"][1]


def test_a_tag_load_while_off_reports_its_amounts_and_a_snapshot_keeps_them():
    sim, p = make("8.1.0", [SimTool(0)])
    p.set_power("off")
    p.load(0, source="tag", name="PETG", full_weight=1000.0, remaining_weight=500.0)
    p.set_power("on")
    sim.tick(5)
    assert prusalink.filament(p)["tools"][0]["tag"]["remaining_weight"] == 500.0
    data = json.loads(json.dumps(sim.snapshot()))
    other = Simulation()
    other.restore(data)
    assert other.printers["p"].tools[0].material == tool0(p).material


def test_a_tags_count_starts_at_the_trackers_base():
    """A counter below the base counts nothing (`uncommited_consumption_mm_nolock`)."""
    amounts = TagAmounts(1000.0, 500.0, since=95.0)
    assert amounts.remaining(0.0) == amounts.remaining(95.9) == 500.0
    assert amounts.remaining(96.0) == pytest.approx(500.0 - amounts.grams_per_mm)


def tag_of(p, tool: int = 0):
    return prusalink.filament(p)["tools"][tool].get("tag")


def test_a_boot_reads_a_tag_again_from_the_restarted_counter():
    """The tracker's count is in RAM: a boot loses what it counted and hadn't written, and
    the tracker takes the restarted counter as its base. The tag never reports more than
    it holds."""
    sim, p = make("8.1.0", [SimTool(0)])
    p.load(0, source="tag", name="PETG", full_weight=1000.0, remaining_weight=500.0)
    sim.advance(100)
    assert tool0(p).material.tag.since > 0
    assert tag_of(p)["remaining_weight"] == 499.9  # the auto-retract, unwritten
    p.set_power("off")
    p.set_power("on")
    sim.tick(1)
    assert tool0(p).extruded == 0 and tool0(p).material.tag.since == 0
    assert tag_of(p)["remaining_weight"] == 500.0
    p.retract(0, 10)
    p.extrude(0, 10)  # the retract counts nothing, and refilling it counts nothing
    assert tag_of(p)["remaining_weight"] == 500.0


def test_a_hand_load_while_off_reads_the_tag_from_the_counter_at_boot():
    sim, p = make("8.1.0", [loaded(0)])
    p.extrude(0, 300)
    assert tool0(p).extruded > 0
    p.unload(0)
    sim.advance(60)
    p.pull(0)
    p.set_power("off")
    p.load(0, source="tag", name="PETG", full_weight=1000.0, remaining_weight=500.0)
    assert tool0(p).material.tag.since is None
    p.set_power("on")
    sim.tick(1)
    assert tool0(p).material.tag.since == 0
    assert tag_of(p)["remaining_weight"] == 500.0


def test_a_tags_runout_reload_reads_the_tag_again_after_the_purge():
    """The runout's unload writes what the tracker counted back to the tag and clears the
    type, so the tracker lets the tag go and `tag` leaves the tool. The reload restores the
    type with the tag, and the tracker reads it again after the purge: the reload's feeds
    and purge don't count against it."""
    sim, p = make("8.1.0", [SimTool(0)])
    t = tool0(p)
    p.load(0, source="tag", name="PETG", full_weight=1000.0, remaining_weight=500.0)
    sim.advance(100)
    read = t.material.tag.since
    p.start_print(PrintSpec([Segment(0, 1000)], preheat_s=0))
    sim.advance(30)
    p.runout(0)
    while t.material is not None:
        assert tag_of(p) is not None
        sim.tick(0.1)
    assert tag_of(p) is None
    written = 500.0 - (t.extruded_at_unload - int(read)) * t.kept_type.tag.grams_per_mm
    assert t.kept_type.tag.since is None
    assert t.kept_type.tag.remaining_weight == pytest.approx(written)
    assert written < 499.5
    p.load(0)
    phases = []
    while tag_of(p) is None:
        phases.append(t.process.phase)
        sim.tick(0.1)
    assert "PURGE" in phases and t.material.tag.since == t.extruded
    assert t.extruded - t.extruded_at_unload > 50  # the reload's feeds and purge
    assert tag_of(p)["remaining_weight"] == round(written, 1)


def test_a_preset_load_and_an_unload_report_no_tag():
    sim, p = make("8.1.0")
    assert "tag" not in prusalink.filament(p)["tools"][0]
    p.unload(0)
    sim.advance(60)
    assert "tag" not in prusalink.filament(p)["tools"][0]
    p.pull(0)
    p.load(0, source="preset", name="PETG")
    sim.advance(100)
    assert tool0(p).material.name == "PETG"
    assert "tag" not in prusalink.filament(p)["tools"][0]


@pytest.mark.parametrize(
    ("brand", "material_name", "gtin"),
    [
        ("Tag Test", "Custom PETG", None),
        ("Generic", "PETG", 8594185640012),
        ("Printed Solid", "Black", 0),
        ("Fïlament Ünïcode", "Matte Black", 123),
    ],
)
def test_a_tags_uuids_match_the_bridges(brand, material_name, gtin):
    brand_uuid = openprinttag.derive_brand_uuid(brand)
    material, package = model._tag_uuids(brand, material_name, gtin)
    assert material == str(openprinttag.derive_material_uuid(brand_uuid, material_name))
    if gtin is None:
        assert package is None
    else:
        assert package == str(openprinttag.derive_package_uuid(brand_uuid, gtin))
    if (brand, material_name) == ("Tag Test", "Custom PETG"):
        assert material == "3302cfea-4f9b-5d8e-97ee-162561efaaa8"


def test_load_checks_parameters():
    sim, p = make()
    with pytest.raises(Invalid):
        p.load(0, source="preset", name="TOOLONGNAME")
    with pytest.raises(Invalid):
        p.load(0, source="preset", name="PLA", color="red")
    with pytest.raises(Invalid):
        p.load(0, source=None)  # keep previous is only for a runout reload
    with pytest.raises(Invalid):
        p.load(3, source="preset", name="PLA")


def test_load_and_unload_while_off_count_nothing_until_boot():
    sim, p = make()
    p.set_power("off")
    p.unload(0)
    assert tool0(p).unload_count == 0 and tool0(p).material == PLA
    p.set_power("on")
    t = tool0(p)
    assert t.unload_count == 1 and t.material is None and t.previous == PLA
    p.set_power("off")
    p.load(0, source="preset", name="PETG")
    assert tool0(p).path.loaded and tool0(p).material == Material(
        "PETG", adhoc=False, **p.model.preset_temperatures("PETG")
    )
    assert tool0(p).extruded == 0


def test_extrude_fills_gap_then_counts_and_retract_clamps():
    sim, p = make()
    p.retract(0, 100)
    assert tool0(p).path.gap == 40
    p.extrude(0, 50)  # 50 / 0.95 commanded: 40 refill the gap, (50 / 0.95 - 40) * 0.95 counts
    assert tool0(p).path.gap == 0 and tool0(p).extruded == pytest.approx(12)
    p.start_print(PrintSpec([Segment(0, 10)]))
    with pytest.raises(Busy):
        p.extrude(0, 5)


# Move E scales by 1 / the feed ratio (`ScreenMenuMove::plan_moves`), so past the gap it
# counts the mm dialed.


@pytest.mark.parametrize("model", ["8.1.0", "8.10.0", "2.1.0"])  # Core One L, INDX, MINI
def test_move_e_counts_the_mm_dialed(model):
    sim, p = make(model)
    p.extrude(0, 20)
    assert tool0(p).extruded == pytest.approx(20)
    assert "extrude T0 20 mm: extruded 20" in [e.text for e in sim.events]


def test_move_e_on_indx_moves_and_counts_only_the_picked_tool():
    sim, p = make("8.10.0", [loaded(0), loaded(1)])
    p.select_tool(1)
    p.extrude(1, 20)
    assert (p.tools[0].extruded, p.tools[1].extruded) == (0, pytest.approx(20))


def test_move_e_retract_then_feed_counts_as_traced():
    # F11 on the Core One L: +20 counted 20, -10 counted 0, and +20 counted 10. The -10
    # commands 10 / 0.95, which the +20's 20 / 0.95 refill before the rest counts.
    sim, p = make("8.1.0")
    p.extrude(0, 20)
    p.retract(0, 10)
    assert tool0(p).path.gap == pytest.approx(10 / 0.95)
    assert tool0(p).extruded == pytest.approx(20)
    assert "retract T0 10 mm: gap 10.5263" in [e.text for e in sim.events]
    p.extrude(0, 20)
    assert tool0(p).extruded == pytest.approx(30)


@pytest.mark.parametrize("ratio", [0.9, 1.0])
def test_move_e_follows_the_feed_ratio_setting(ratio):
    # The setting stands for stored steps per mm, which the menu reads too.
    sim, p = make("8.1.0", feed_ratio=ratio)
    p.retract(0, 10)
    assert tool0(p).path.gap == pytest.approx(10 / ratio)
    p.extrude(0, 30)
    assert tool0(p).extruded == pytest.approx(20)


def test_move_e_with_a_feed_ratio_of_0_moves_unscaled_and_counts_nothing():
    sim, p = make("8.1.0", feed_ratio=0)
    p.retract(0, 10)
    assert tool0(p).path.gap == 10
    p.extrude(0, 30)
    assert tool0(p).path.gap == 0 and tool0(p).extruded == 0


# Prints.


def test_print_phases_and_start_blip():
    sim, p = make()
    p.start_print(one_segment(10))
    assert p.job_counter == 1 and p.state is State.PRINTING
    assert prusalink.status(p)["job"]["id"] == 1
    sim.tick(0.5)  # scanning done: the blip hides the job
    assert p.job.phase is JobPhase.BLIP and p.state is State.IDLE
    assert "job" not in prusalink.status(p) and prusalink.job(p) is None
    assert not p.can_print()
    sim.tick(0.3)
    assert p.job.phase is JobPhase.PREHEAT and p.state is State.PRINTING
    assert prusalink.job(p)["state"] == "PRINTING"
    sim.tick(5.0)
    assert p.job.phase is JobPhase.PRINTING
    assert tool0(p).extruded == 0
    sim.tick(1.0)
    assert tool0(p).extruded == pytest.approx(5 * 0.95)
    sim.tick(1.0)
    assert p.job.phase is JobPhase.PARKING and p.state is State.PRINTING
    sim.tick(1.0)
    assert p.job is None and p.state is State.FINISHED
    assert prusalink.job(p) is None
    # The end retracts 8 mm (gap 8), and the auto-retract feeds them back (gap 0), then
    # counts its 8 mm feed and 15 of its 55 mm feed: (10 + 23) * 0.95.
    assert tool0(p).extruded == pytest.approx(31.35)


def test_start_blip_can_be_turned_off():
    sim, p = make(start_blip=False)
    p.start_print(one_segment(10))
    sim.tick(0.5)
    assert p.job.phase is JobPhase.PREHEAT


def test_large_tick_carries_leftover_through_phases():
    sim, p = make()
    p.start_print(one_segment(100))
    sim.tick(0.5 + 0.3 + 5 + 2)  # scan, blip, preheat, then 2 s of printing
    assert p.job.phase is JobPhase.PRINTING
    assert p.job.fed_mm == pytest.approx(10)
    assert tool0(p).extruded == pytest.approx(9.5)


def test_one_tick_runs_a_whole_print():
    sim, p = make()
    p.start_print(one_segment(100, duration_s=10))
    sim.tick(1000)
    assert p.job is None and p.state is State.FINISHED
    assert tool0(p).extruded == pytest.approx(95 + 23 * 0.95)  # the print, then the auto-retract


def test_duration_sets_the_rate():
    sim, p = make()
    p.start_print(one_segment(100, duration_s=10, preheat_s=0))
    sim.tick(0.8 + 5)
    assert p.job.fed_mm == pytest.approx(50)


def test_print_without_filament_waits_for_a_load():
    # The preview finds the empty tool: its first screen, then its wait for a load.
    sim, p = make(tools=[SimTool(0)])
    p.start_print(one_segment(10, preheat_s=0))
    sim.tick(1)
    assert p.state is State.ATTENTION and p.job.waits_for(Reason.PREVIEW)
    p.tap_through()
    assert p.state is State.ATTENTION and p.job.phase is JobPhase.WAIT_LOAD
    assert tool0(p).unload_count == 0
    p.load(0, source="preset", name="PLA")
    sim.tick(40)  # the load, the blip and 10 mm of printing
    assert p.state is State.FINISHED


def test_pause_resume_cancel_dismiss():
    sim, p = make()
    with pytest.raises(Busy):
        p.pause()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 1)
    before = tool0(p).extruded
    p.pause()
    assert p.state is State.PAUSED and prusalink.job(p)["state"] == "PAUSED"
    sim.tick(10)
    assert tool0(p).extruded == before
    p.resume()
    assert p.state is State.PRINTING
    sim.tick(1)
    assert tool0(p).extruded > before
    with pytest.raises(Busy):
        p.dismiss()
    p.cancel()
    assert p.state is State.PRINTING and p.job.phase is JobPhase.PARKING
    with pytest.raises(Busy):
        p.cancel()
    sim.tick(1)
    assert p.state is State.STOPPED and p.job is None
    p.dismiss()
    assert p.state is State.IDLE


def test_pause_during_preheat_resumes_preheat():
    sim, p = make()
    p.start_print(one_segment(100))
    sim.tick(0.8 + 2)
    p.pause()
    p.resume()
    assert p.job.phase is JobPhase.PREHEAT
    sim.tick(3)
    assert p.job.phase is JobPhase.PRINTING


def test_runout_keeps_previous_and_reload_restores_it():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 2)
    assert tool0(p).extruded == pytest.approx(9.5)
    p.runout(0)
    t = tool0(p)
    assert p.state is State.ATTENTION and str(p.job.attention) == "runout tool 0"
    # The park retracts 8 mm, the runout ramming feeds them back and counts its 7 mm feed
    # before the unload is recorded: (10 + 7) * 0.95 = 16.15.
    assert (t.unload_count, t.extruded_at_unload, t.material) == (1, 16, None)
    assert t.previous == PLA
    assert prusalink.job(p)["state"] == "PAUSED"
    with pytest.raises(Busy):
        p.resume()
    p.load(0)  # keep previous
    sim.tick(4 + 3.6 + 0.1)
    assert shown(p)["instance_uuid"] == PLA.instance_uuid
    assert p.state is State.ATTENTION
    reload_ends(sim, p)
    # The change ends by itself: the print goes on and there is nothing to resume.
    assert p.state is State.PRINTING and tool0(p).path.loaded
    with pytest.raises(Busy, match="nothing to resume"):
        p.resume()
    sim.tick(100)
    assert p.state is State.FINISHED


def test_jam_adds_an_extra_purge_on_reload():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 1)
    p.jam(0)
    assert str(p.job.attention) == "jam tool 0"
    before, fed = tool0(p).extruded, p.job.fed_mm
    p.load(0)
    reload_ends(sim, p)
    # Past the 40 mm gap: the 20 mm fast load, the 80 mm high-flow purge and the 60 mm jam
    # purge, times 0.95. The retract, prime and retract that follow only move within the gap. The
    # change ends with its reload, and the tick that ends it prints a little.
    assert p.state is State.PRINTING
    ran = p.job.fed_mm - fed
    assert tool0(p).extruded == pytest.approx(before + (20 + 80 + 60 + ran) * 0.95)


def test_jam_cleared_without_unloading_counts_nothing():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 1)
    p.jam(0, unload=False)
    assert p.state is State.ATTENTION
    with pytest.raises(Invalid):
        p.load(0)
    p.clear_jam()
    assert p.state is State.PAUSED and tool0(p).unload_count == 0
    p.resume()
    assert p.state is State.PRINTING


def test_color_change_in_one_large_tick():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0, color_changes_mm=[40, 400]))
    sim.tick(1000)
    assert p.state is State.ATTENTION and str(p.job.attention) == "color change tool 0"
    assert p.job.fed_mm == 40
    # 40 mm printed, then the runout ramming's 7 mm feed: 47 * 0.95 = 44.65.
    assert tool0(p).unload_count == 1 and tool0(p).extruded_at_unload == 44
    p.load(0)
    reload_ends(sim, p)
    assert p.state is State.PRINTING and 40 not in p.job.pending_color_changes
    sim.tick(1000)
    assert p.state is State.FINISHED


def test_multi_tool_print_attributes_extrusion_and_purges():
    tools = [loaded(0, PETG), loaded(1, PETG), SimTool(2), loaded(3, PETG, enabled=False)]
    sim, p = make("8.10.0", tools)
    with pytest.raises(Invalid, match="has no tool 5"):
        p.start_print(PrintSpec([Segment(5, 10)]))
    p.start_print(PrintSpec([Segment(3, 10)]))  # disabled: the preview refuses it
    sim.tick(0.5)
    assert p.job.attention.fatal and p.job.waits_for(Reason.TOOLS_MAPPING)
    p.cancel()
    spec = PrintSpec([Segment(0, 100), Segment(1, 200), Segment(0, 100)], preheat_s=0)
    p.start_print(spec)
    sim.tick(0.5)
    assert str(p.job.attention) == "tools mapping: nothing wrong"
    p.tap_through()  # Print
    sim.tick(0.3 + 20 + 1)  # 105 mm in: the change to T1 and its purge happened
    assert p.selected_tool == 1
    # INDX feeds 550/576 of each mm commanded, the profile's moves included
    # (`simulator.slicer`). The start purges both used tools, 25 mm and the auto-retract's
    # 8 (gap 8, 8 stored). T1's first pick deretracts the 8, then counts 1.6 and the
    # 4.1596 mm purge; its retract and restore cancel. Then 5 printed.
    start, first = 25 + 8, 1.6 + 4.1596
    assert p.tools[1].extruded == pytest.approx((start + first + 5) * 550 / 576)
    sim.tick(1000)
    assert p.state is State.FINISHED
    # T0 primes 1.6 + 5.4907 after its deretract. Its park at the change to T1 retracts
    # 0.8 + 8 (gap 8.8); its later pick feeds 1.6 + 8 + 0.8 back, 1.6 past the gap, then
    # purges 4.1596.
    prime = 1.6 + 5.4907
    assert p.tools[0].extruded == pytest.approx((start + prime + 200 + first) * 550 / 576)
    assert p.tools[1].extruded == pytest.approx((start + first + 200) * 550 / 576)
    assert p.tools[2].extruded == 0
    assert all(t.unload_count == 0 for t in p.tools.values())


# T1's count: the profile's moves (`simulator.slicer`) and 10 printed. On the XL its 39 mm
# prime, its first pick's 9.238 mm purge after the 20 mm fed back, and the end's 4.1575 mm
# ramming. On INDX the start's 25 mm purge and the auto-retract's 8, then its first pick's
# 1.6 and 4.1596 mm purge. The end G-code parks T1, so the firmware's end retracts and
# auto-retracts nothing.
@pytest.mark.parametrize(
    ("model", "counted"),
    [
        ("3.1.0", (39 + 9.238 + 10 + 4.1575) * 0.95),
        ("8.10.0", (25 + 8 + 1.6 + 4.1596 + 10) * 550 / 576),
    ],
)
def test_a_print_goes_on_through_an_empty_tool_with_the_sensors_off(model, counted):
    sim, p = make(model, [loaded(0, PETG), SimTool(1)])
    p.start_print(PrintSpec([Segment(0, 10), Segment(1, 10)], preheat_s=0))
    sim.tick(0.5)
    assert str(p.job.attention) == "tools mapping: T1 has no filament"
    p.tap_through()  # Print, which asks to turn the sensors off first
    assert str(p.job.attention) == "filament sensors off: T1 has no filament"
    assert p.state is State.ATTENTION and p.sensors
    p.tap_through()  # turn them off
    assert not p.sensors and p.job.phase is JobPhase.BLIP
    sim.tick(0.3 + 3)
    # Nothing checks a picked tool for filament, so T1 prints with none: its counter counts
    # the profile's moves and what it feeds, and no type appears.
    assert "tool change T0 -> T1" in [e.text for e in sim.events if e.kind == "job"]
    assert p.state is State.PRINTING and p.tools[1].extruded > 0
    assert "material" not in prusalink.filament(p)["tools"][1]
    sim.tick(100)
    assert p.state is State.FINISHED and not p.sensors
    assert p.tools[1].extruded == pytest.approx(counted)
    assert p.tools[1].unload_count == 0 and p.tools[1].material is None


def test_cancel_on_the_sensors_question_goes_back_to_the_mapping_screen():
    sim, p = make("8.10.0", [loaded(0, PETG), SimTool(1)])
    p.start_print(PrintSpec([Segment(0, 10), Segment(1, 10)], preheat_s=0))
    sim.tick(0.5)
    p.tap_through()
    p.cancel()  # Cancel
    assert str(p.job.attention) == "tools mapping: T1 has no filament" and p.sensors
    p.cancel()  # Abort
    assert p.job is None and p.state is State.IDLE and p.job_counter == 1


def test_with_the_sensors_off_nothing_reads_them():
    sim, p = make("8.10.0", [loaded(0, PETG), SimTool(1)])
    p.set_sensors(False)
    # No filament question at the preview: the print goes straight on.
    p.start_print(PrintSpec([Segment(0, 10), Segment(1, 10)], preheat_s=0))
    sim.tick(0.5)
    assert str(p.job.attention) == "tools mapping: nothing wrong"
    p.tap_through()
    assert p.job.phase is JobPhase.BLIP
    sim.tick(0.3 + 1)
    assert p.actions_json()["cancel"] is None  # printing
    with pytest.raises(Busy, match="sensors are off"):
        p.runout(0)  # a runout is the sensor seeing the filament go
    p.jam(0, unload=False)  # a jam is found another way
    p.clear_jam()
    p.resume()
    sim.tick(100)
    # No idle sensor clear: a tool emptied by hand keeps its type, picked or at boot.
    tool0(p).path.loaded = False
    p.select_tool(0)
    sim.tick(1)
    p.reboot()
    assert tool0(p).material == PETG and tool0(p).unload_count == 0
    p.set_sensors(True)
    sim.tick(1)
    assert tool0(p).material is None and tool0(p).unload_count == 1


# Power and boot.


def test_reboot_resets_counters_and_keeps_the_rest():
    sim, p = make()
    tool0(p).extruded, tool0(p).unload_count = 500, 2
    p.job_counter, p.message, p.homed = 7, "hi", True
    boot = p.boot_id
    p.reboot()
    t = tool0(p)
    assert (t.extruded, t.unload_count, t.extruded_at_unload) == (0, 0, 0)
    assert t.material == PLA and p.job_counter == 7
    assert p.boot_id != boot and p.message is None and not p.homed


def test_power_loss_resume_keeps_the_job():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 2)
    p.reboot(keep_job=True)
    # IDLE with no job until the autostart resumes the print.
    assert p.job is None and p.state is State.IDLE and tool0(p).extruded == 0
    sim.tick(1.5)
    assert p.job.id == 1 and p.state is State.BUSY and tool0(p).extruded == 0
    sim.tick(1)
    assert p.state is State.BUSY and tool0(p).extruded == 0
    sim.tick(1)  # recovered: the cut's 8 mm retract is fed back, 8 * 0.95, and the head unparks
    assert p.state is State.PAUSED and tool0(p).extruded == pytest.approx(7.6)
    sim.tick(1)  # unparked: the print goes on
    assert p.state is State.PRINTING and tool0(p).extruded == pytest.approx(7.6)
    sim.tick(1)
    assert tool0(p).extruded > 7.6
    p.reboot()
    assert p.job is None and p.state is State.IDLE and p.job_counter == 1


def test_power_off_freezes_and_power_on_boots():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 2)
    p.set_power("off")
    before = (tool0(p).extruded, p.job.fed_mm)
    sim.tick(100)
    assert (tool0(p).extruded, p.job.fed_mm) == before
    with pytest.raises(Busy):
        p.reboot()
    boot = p.boot_id
    p.set_power("on")
    assert p.boot_id != boot and p.job is None and p.state is State.IDLE
    assert tool0(p).extruded == 0 and p.job_counter == 1


def test_hung_printer_keeps_running():
    sim, p = make()
    p.start_print(one_segment(10, preheat_s=0))
    p.set_power("hung")
    sim.tick(100)
    assert p.state is State.FINISHED
    p.set_power("on")
    assert p.state is State.FINISHED  # un-hanging isn't a reboot


def test_idle_sensor_clear_on_boot():
    sim, p = make()
    tool0(p).path.loaded = False  # pulled out while off
    p.reboot()
    assert tool0(p).unload_count == 1 and tool0(p).previous == PLA


def test_idle_sensor_clear_on_select_tool():
    tools = [loaded(0, PETG), SimTool(1, material=Material("PLA"))]
    sim, p = make("8.10.0", tools)
    p.select_tool(1)
    assert p.selected_tool == 1 and p.tools[1].unload_count == 1
    p.select_tool(0)
    assert p.tools[0].unload_count == 0
    p.set_sensor_fault(0, True)
    p.select_tool(1)
    p.select_tool(0)
    assert p.tools[0].unload_count == 1
    sim, single = make()
    with pytest.raises(Invalid):
        single.select_tool(0)


def test_counter_anomalies():
    sim, p = make()
    tool0(p).extruded = 100
    p.counter_step_back(0, 30)
    assert tool0(p).extruded == 70
    p.counter_step_back(0, 300)
    assert tool0(p).extruded == 0
    p.set_extruded_at_unload(0, 9999)
    assert prusalink.filament(p)["tools"][0]["extruded_at_unload"] == 9999


def test_disable_tool_rules():
    sim, p = make("8.10.0", [loaded(0, PETG), loaded(1, PETG)])
    with pytest.raises(Invalid):
        p.set_tool_enabled(0, False)  # selected
    p.set_tool_enabled(1, False)
    with pytest.raises(Invalid):
        p.unload(1)
    p.set_tool_enabled(1, True)
    p.unload(1)


# Sync jobs and G-code.

JOB = """M862.3 P "COREONEL" ; printer model check
M862.5 P2 ; g-code level check
M862.6 P"Input shaper" ; FW feature check
G28 O ; home only if not homed
M865 X R N"PETG" T230 B85 P170 C30 D15 E45 O"#186BB5" L0
M865.1 I0 C"8B6A3E3E-3F6C-4D7B-9A43-6C1F0E7D2A11"
M117 Spoolman: test
"""


def run_sync(sim, p, body=JOB, name="spoolman.gcode"):
    p.upload(name, body, print_after=True, overwrite=True)
    sim.tick(0.8)


def test_sync_job_applies_and_finishes():
    sim, p = make()
    p.upload("spoolman.gcode", JOB, print_after=True, overwrite=True)
    assert prusalink.job(p)["file"]["display_name"] == "spoolman.gcode"
    sim.tick(0.5)
    assert p.state is State.IDLE and prusalink.job(p) is None  # the blip
    sim.tick(0.3)
    assert p.state is State.PRINTING and prusalink.job(p) is not None
    m = tool0(p).material
    uuid = "8b6a3e3e-3f6c-4d7b-9a43-6c1f0e7d2a11"
    assert m == Material("PETG", "#186bb5", uuid, nozzle=230, preheat=170, bed=85)
    assert p.message == "Spoolman: test" and p.homed
    sim.tick(3 + 1)
    assert p.state is State.FINISHED and p.job is None and p.job_counter == 1


def test_upload_refusals():
    sim, p = make()
    p.upload("a.gcode", "M117 x\n", print_after=False, overwrite=False)
    with pytest.raises(Busy, match="File already exists"):
        p.upload("a.gcode", "M117 x\n", print_after=True, overwrite=False)
    p.start_print(one_segment(100))
    with pytest.raises(Busy, match="Can't print right now"):
        p.upload("b.gcode", "M117 y\n", print_after=True, overwrite=False)
    assert "b.gcode" in p.files
    sim, p = make()
    run_sync(sim, p, name="c.gcode")
    with pytest.raises(Busy, match="File is busy"):
        p.upload("c.gcode", JOB, print_after=True, overwrite=True)


def test_the_preview_counts_the_job_then_asks():
    sim, p = make()
    p.upload("s.gcode", JOB.replace("COREONEL", "MINI"), print_after=True, overwrite=True)
    # The job is counted at once and reads PRINTING while the file is scanned.
    assert p.job_counter == 1 and p.job.id == 1 and p.state is State.PRINTING
    assert prusalink.status(p)["job"]["id"] == 1
    sim.tick(0.5)
    assert p.state is State.ATTENTION
    assert str(p.job.attention) == "preview: for printer MINI"
    assert prusalink.status(p)["job"]["id"] == 1
    assert prusalink.job(p)["state"] == "PAUSED" and prusalink.job(p)["id"] == 1
    assert not p.can_print()
    sim.tick(100)  # nothing times out
    assert p.state is State.ATTENTION and tool0(p).material == PLA  # nothing applied yet
    p.tap_through()  # Print
    assert p.job.phase is JobPhase.BLIP and p.state is State.IDLE and not p.job_visible()
    sim.tick(0.3)
    assert p.state is State.PRINTING and tool0(p).material.name == "PETG"
    sim.tick(10)
    assert p.state is State.FINISHED and p.job_counter == 1


def test_abort_at_the_preview_ends_idle_with_the_id_used():
    sim, p = make()
    p.upload("s.gcode", JOB.replace("COREONEL", "MINI"), print_after=True, overwrite=True)
    sim.tick(0.5)
    extruded = tool0(p).extruded
    p.cancel()  # Abort
    assert p.job is None and p.state is State.IDLE and p.job_counter == 1
    assert "s.gcode" in p.files
    assert tool0(p).extruded == extruded and tool0(p).path.auto_retracted is None  # nothing moved
    run_sync(sim, p)
    assert p.job.id == 2


def test_a_cancel_before_the_print_begins_ends_idle_with_nothing_moved():
    """`print_abort` sends a stop in the scan or the start blip to `Aborting_Preview`, which
    cleans up to IDLE with no park and no end-of-print moves."""
    for start, seconds in (("upload", 0), ("print", 0), ("upload", 0.6), ("print", 0.6)):
        sim, p = make()
        tool0(p).path.auto_retracted = None  # so an end-of-print auto-retract would count
        if start == "upload":
            p.upload("s.gcode", JOB, print_after=True, overwrite=True)
        else:
            p.start_print(one_segment(10))
        sim.tick(seconds)
        assert p.job.phase is (JobPhase.SCANNING if seconds == 0 else JobPhase.BLIP)
        extruded, gap = tool0(p).extruded, tool0(p).path.gap
        p.cancel()
        assert p.job is None and p.state is State.IDLE and p.job_counter == 1
        assert (tool0(p).extruded, tool0(p).path.gap) == (extruded, gap)
        assert tool0(p).path.auto_retracted is None and tool0(p).material == PLA
        sim.tick(10)
        assert p.state is State.IDLE and tool0(p).extruded == extruded


def test_the_preview_takes_a_group_and_asks_in_compatibility_mode():
    # A Core One L takes a Core One file as its own, and an MMU3 name as its base model.
    for name in ("COREONE", "COREONELMMU3"):
        sim, p = make()
        run_sync(sim, p, JOB.replace("COREONEL", name))
        assert p.state is State.PRINTING
    # A Core One takes an MK4S file in compatibility mode, which asks.
    sim, p = make("7.1.0")
    run_sync(sim, p, JOB.replace("COREONEL", "MK4S"))
    assert str(p.job.attention) == "preview: compatibility mode for MK4S"


def test_a_fatal_question_offers_only_abort():
    sim, p = make()
    p.set_checks(Severity.ABORT)
    run_sync(sim, p, JOB.replace("COREONEL", "MK4S"))
    assert p.job.attention.fatal and p.state is State.ATTENTION
    with pytest.raises(Busy, match="offers only Abort"):
        p.tap_through()
    assert p.actions_json()["tap_through"] == "the preview offers only Abort; cancel answers it"
    p.cancel()
    assert p.job is None and p.state is State.IDLE


def test_checks_set_to_ignore_ask_nothing():
    sim, p = make()
    p.set_checks(Severity.IGNORE)
    run_sync(sim, p, JOB.replace("COREONEL", "MK4S"))
    assert p.state is State.PRINTING and tool0(p).material.name == "PETG"


def test_indx_asks_about_the_lock_under_any_setting():
    for severity in Severity:
        sim, p = make("8.10.0")
        p.set_checks(severity)
        run_sync(sim, p, JOB.replace("COREONEL", "COREONEL-INDX"))
        assert p.job.waits_for(Reason.PREVIEW) and not p.job.attention.fatal
        assert p.job.attention.detail == "not sliced for the INDX lock"
        p.tap_through()
        sim.tick(0.3)
        assert p.state is State.PRINTING


def test_an_upload_during_the_question_is_refused_and_kept():
    sim, p = make()
    run_sync(sim, p, JOB.replace("COREONEL", "MK4S"))
    with pytest.raises(Busy, match="Can't print right now"):
        p.upload("b.gcode", JOB, print_after=True, overwrite=False)
    assert p.files["b.gcode"] == JOB and p.job.name == "spoolman.gcode"


def test_the_bridge_default_job_asks_nothing_on_the_models_it_writes_to():
    """The bridge's own job, built by its `build_job`, runs as it is on every model it
    writes to."""
    writable = [c for c, m in PRINTER_MODELS.items() if m.unsupported is None]
    assert writable == ["1.3.9", "1.3.10", "1.4.0", "1.4.1", "7.1.0", "7.2.0", "8.1.0"]
    for code in writable:
        sim, p = make(code)
        run_sync(sim, p, build_job(default_preamble(PRINTER_MODELS[code]), []))
        assert p.state is State.PRINTING and p.job.phase is JobPhase.RUN, code


def finish_sync(sim, p, body):
    """Run a sync job of `body` after the model checks to its end, which is always
    `FINISHED`: no line the firmware can't run stops a print."""
    run_sync(sim, p, sliced(p, body + "M117 done\n"))
    sim.tick(4)
    assert p.state is State.FINISHED and p.job is None
    assert p.message == "done"  # the lines after it still ran


def test_a_name_too_long_is_skipped_and_the_rest_of_the_line_loads():
    # `R` cleared the name, and N doesn't fit the 7-byte buffer, so the type has none.
    sim, p = make()
    finish_sync(sim, p, 'M865 X R N"WAYTOOLONG" T230 B85 O"#186bb5" L0\n')
    assert tool0(p).material == Material("", "#186bb5", nozzle=230, preheat=170, bed=85)
    assert prusalink.filament(p)["tools"][0]["material"]["name"] == ""
    # Without `R`, the type keeps the name it had.
    sim, p = make()
    finish_sync(sim, p, 'M865 X N"WAYTOOLONG" T230 L0\n')
    assert tool0(p).material.name == "PLA" and tool0(p).material.nozzle == 230


@pytest.mark.parametrize(
    "line",
    [
        'M865 X R N"P L A" T230 L0',  # a character outside a-zA-Z0-9_-
        'M865 X R N"" T230 L0',  # an empty name
        "M865 X R N T230 L0",  # no value: an empty name
        'M865 X R N"---" T230 L0',
        'M865 S"PETG" N"MINE" L0',  # a preset takes no name
        'M865 I1 N"MINE" L0',  # nor does an empty slot's type
        'M865 S"NOSUCH" L0',  # a preset the build lacks
        'M865 N"PETG" T230 L0',  # no type picked
        "M865 I9 L0",  # I past the slots, and no other type picked
        'M865 X R N"PETG L0',  # unterminated quotes: the line doesn't parse
        'M865 X R N"PETG" T230 L0 L0',  # a parameter given twice
        'M865 X R n"PETG" L0',  # a lowercase parameter letter
        'm865 X R N"PETG" L0',  # a lowercase command: an unknown command
        "M999 X",  # unknown in a job: Marlin prints "Unknown command"
        "hello",
    ],
)
def test_a_line_the_firmware_does_not_run_stores_nothing(line):
    sim, p = make()
    before = tool0(p).material
    finish_sync(sim, p, line + "\n")
    assert tool0(p).material == before and tool0(p).unload_count == 0


@pytest.mark.parametrize(
    ("line", "temperatures"),
    [
        ("M865 X R T40000 P-5 B300 L0", (215, -5, 44)),  # B is stored in a byte
        ('M865 X R T"hot" B"" P180 L0', (215, 180, 60)),
        ("M865 X R T230.5 B85 L0", (230, 170, 85)),  # read up to the point
    ],
)
def test_a_temperature_out_of_its_range_is_skipped(line, temperatures):
    sim, p = make()
    finish_sync(sim, p, line + "\n")
    assert tool0(p).material.temperatures() == temperatures


def test_an_unknown_parameter_is_never_read():
    sim, p = make()
    finish_sync(sim, p, 'M865 X R N"PETG" Q5 K"x" T230 L0\n')
    assert tool0(p).material == Material("PETG", nozzle=230, preheat=170, bed=60)


def test_a_preset_loads_with_its_parameters_ignored():
    sim, p = make()
    finish_sync(sim, p, 'M865 S"PETG" T300 O"#ffffff" L0\n')
    assert tool0(p).material == Material("PETG", adhoc=False, **p.model.preset_temperatures("PETG"))


def test_m865_for_a_tool_the_build_lacks_loads_nothing():
    # The iX build has no MMU, so one tool. An MMU build takes L0 to L4 (F22).
    sim, p = make("4.1.0", [loaded(0, PETG)])
    before = tool0(p).material
    finish_sync(sim, p, 'M865 X R N"PETG" L3\nM865 I0 L3\nM865 I3 L0\n')
    assert list(p.tools) == [0] and tool0(p).material == before


def test_m865_1_values_that_do_not_read_change_nothing():
    sim, p = make()
    before = tool0(p).material
    finish_sync(sim, p, 'M865.1 I0 C"not-a-uuid"\nM865.1 C"8b6a3e3e-3f6c-4d7b-9a43-6c1f0e7d2a11"\n')
    assert tool0(p).material == before
    finish_sync(sim, p, 'M865.1 I0 C""\n')  # an empty value clears the UUID
    assert tool0(p).material == replace(before, instance_uuid=None)


def test_m865_writes_disabled_and_unconfigured_tools():
    sim, p = make("8.10.0", [loaded(0, PETG), SimTool(1, enabled=False)])
    run_sync(sim, p, sliced(p, 'M865 X R N"PLA" L1\nM865 X R N"ASA" L5\n'))
    assert p.job.phase is JobPhase.RUN
    assert p.tools[1].material.name == "PLA" and not p.tools[1].enabled
    assert p.tools[5].material.name == "ASA" and not p.tools[5].enabled
    assert [t["index"] for t in prusalink.filament(p)["tools"]] == [0]
    sim, p = make("8.10.0", [loaded(0, PETG)])
    finish_sync(sim, p, 'M865 X R N"PLA" L8\n')
    assert list(p.tools) == [0]


def test_stuck_write_ignores_m865():
    sim, p = make()
    p.set_stuck_write(0, True)
    run_sync(sim, p)
    assert tool0(p).material == PLA
    assert p.message == "Spoolman: test"


# Snapshots.


def test_snapshot_round_trip_mid_print_and_mid_load():
    tools = [loaded(0, PETG), SimTool(1, material=None), loaded(2, PETG)]
    sim, p = make("8.10.0", tools)
    p.high_flow = True
    p.start_print(PrintSpec([Segment(0, 100), Segment(2, 50)], color_changes_mm=[80]))
    p.upload("x.gcode", "M117 x\n", print_after=False, overwrite=False)
    sim.tick(0.5)
    p.tap_through()  # Print on the tools-mapping screen
    sim.tick(0.3 + 5 + 3)
    p.runout(0)
    p.load(0)
    sim.tick(2)
    # Path state that nothing above leaves at its default.
    p.tools[1].path.sensor_fault = True
    p.tools[2].path.auto_retracted = 8.0

    data = json.loads(json.dumps(sim.snapshot()))
    other = Simulation()
    other.restore(data)
    copy = other.printers["p"]
    copy.boot_id = p.boot_id  # a restore boots afresh
    assert copy.to_json() == p.to_json()
    assert copy.job == p.job and copy.tools == p.tools and copy.high_flow
    assert copy.tools[0].process.steps == p.tools[0].process.steps  # the load in progress
    for s in (sim, other):
        reload_ends(s, s.printers["p"])
        assert s.printers["p"].state is State.PRINTING
        s.tick(1000)
    assert copy.to_json() == p.to_json()
    assert copy.state is State.ATTENTION  # the color change at 80 mm
    assert other.now == sim.now


def test_restore_boots_afresh_and_keeps_the_job_counter():
    sim, p = make()
    data = json.loads(json.dumps(sim.snapshot()))
    boot = p.boot_id
    run_sync(sim, p)
    sim.tick(10)
    assert p.job_counter == 1
    sim.restore(data)
    p = sim.printers["p"]
    assert p.boot_id != boot and p.job_counter == 1


def test_restore_refuses_other_printers():
    sim, p = make()
    data = sim.snapshot()
    data["printers"][0]["name"] = "other"
    with pytest.raises(Invalid):
        sim.restore(data)


def test_events_log_actions_and_state_changes():
    sim, p = make()
    p.unload(0)
    kinds = [e.kind for e in sim.events]
    assert kinds == ["action", "state"]
    assert sim.events[-1].text == "IDLE -> BUSY"


def test_idle_sensor_clear_after_a_sync_job_writes_an_empty_tool():
    sim, p = make(tools=[SimTool(0)])
    run_sync(sim, p, sliced(p, 'M865 X R N"PLA" L0\n'))
    assert shown(p) == {"name": "PLA"}
    sim.tick(1)
    assert shown(p) == {"name": "PLA"} and tool0(p).unload_count == 0
    sim.tick(10)
    assert p.state is State.FINISHED
    assert shown(p) is None and tool0(p).unload_count == 1


def test_idle_sensor_clear_on_a_sensor_fault():
    tools = [loaded(0, PETG), loaded(1, PETG)]
    sim, p = make("8.10.0", tools)
    p.set_sensor_fault(1, True)  # not the selected tool
    sim.tick(1)
    assert p.tools[1].unload_count == 0
    p.set_sensor_fault(0, True)
    sim.tick(1)
    sim.tick(1)
    assert tool0(p).unload_count == 1


def test_runout_needs_the_selected_tool():
    sim, p = make("8.10.0", [loaded(0, PETG), loaded(1, PETG)])
    p.start_print(PrintSpec([Segment(0, 100)], preheat_s=0))
    sim.tick(0.5)
    p.tap_through()  # Print: two tools are enabled, so the tools-mapping screen shows
    sim.tick(0.3 + 1)
    with pytest.raises(Invalid, match="isn't the selected tool"):
        p.runout(1)
    with pytest.raises(Invalid, match="isn't the selected tool"):
        p.jam(1)
    p.runout(0)


def test_cancel_stops_a_reload():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 1)
    p.runout(0)
    p.load(0)
    sim.tick(1)  # still filling the gap
    p.cancel()
    assert tool0(p).process is None and not tool0(p).path.loaded and tool0(p).material is None
    sim.tick(2)
    assert p.state is State.STOPPED and p.can_print()

    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 1)
    p.runout(0)
    p.load(0)
    sim.tick(4 + 3.6 + 1)  # into the purge: the type is set
    p.cancel()
    assert tool0(p).path.loaded and tool0(p).material == PLA


def test_no_print_while_a_tool_process_runs():
    sim, p = make()
    p.unload(0)
    assert p.state is State.BUSY and not p.can_print()


def test_sync_job_progress_moves_with_time():
    sim, p = make()
    run_sync(sim, p)
    assert p.job.phase is JobPhase.RUN and p.job.progress() == 0
    sim.tick(1.5)
    assert p.job.progress() == 50


def test_home_sets_the_flag_only_when_idle():
    sim, p = make()
    assert not p.homed
    p.home()
    assert p.homed
    p.reboot()
    assert not p.homed
    p.start_print(PrintSpec([Segment(0, 10)], duration_s=1))
    sim.tick(0.5)
    assert p.homed  # a print starts by homing, once past the preview
    with pytest.raises(Busy):
        p.home()


def test_a_print_declined_at_the_preview_leaves_the_printer_unhomed():
    sim, p = make(tools=[SimTool(0)])
    p.start_print(PrintSpec([Segment(0, 10)]))
    sim.tick(0.5)
    p.cancel()  # Abort at the warning that T0 has no filament
    assert p.job is None and not p.homed


def test_a_sync_job_homes_before_its_writes_when_not_homed():
    sim, p = make(home_seconds=5.0)
    run_sync(sim, p)
    assert p.job.phase is JobPhase.RUN and p.job.homing and tool0(p).material == PLA
    sim.tick(5.0)
    assert not p.job.homing and p.homed and tool0(p).material.name == "PETG"
    sim.tick(10)
    assert p.state is State.FINISHED


def test_a_homed_printer_s_sync_job_writes_at_once():
    sim, p = make(home_seconds=5.0)
    p.home()
    run_sync(sim, p)
    assert not p.job.homing and tool0(p).material.name == "PETG"


def test_power_loss_with_a_cold_bed_waits_for_the_user():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 2)
    p.set_power("off")
    sim.tick(600)
    p.set_power("on", resume=True, cold_bed=True)
    assert p.job is None and p.state is State.IDLE
    sim.tick(1.5)  # the resume waits for the user at once
    assert p.job.id == 1 and p.state is State.ATTENTION and prusalink.job(p)["state"] == "PAUSED"
    assert tool0(p).extruded == 0  # nothing fed back before the user answers
    sim.tick(60)
    assert p.state is State.ATTENTION  # nothing happens until the user resumes
    p.resume()
    assert p.state is State.BUSY
    sim.tick(2)
    assert p.state is State.PAUSED and tool0(p).extruded == pytest.approx(8 * 0.95)
    sim.tick(1)
    assert p.state is State.PRINTING


def test_cancel_during_the_power_panic_recovery_feeds_nothing_back():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 2)
    p.reboot(keep_job=True)
    sim.tick(1.5)
    assert p.state is State.BUSY and tool0(p).extruded == 0
    p.cancel()
    sim.tick(5)
    # The cut's retract isn't fed back, but the stop retracts and auto-retracts. The boot
    # left the tracker at gap 0 and invalid, so nothing is fed back first: the retract opens
    # 8 mm, the sequence's 8 mm feed refills them, and only 15 of its 55 mm feed count:
    # 15 * 0.95.
    assert p.job is None and p.state is State.STOPPED and tool0(p).extruded == 14.25


def test_power_loss_resume_runs_the_idle_sensor_clear_first():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 2)
    p.set_power("off")
    p.unload(0)  # pulled out by hand while off
    p.set_power("on", resume=True)
    # IDLE with no job before the resume, so the clear counts the unload.
    assert p.job is None and p.state is State.IDLE
    assert tool0(p).unload_count == 1 and tool0(p).material is None
    # Resumed, recovered and unparked. The sensor never saw the filament go, so nothing
    # stops the print: it counts on with no filament.
    sim.tick(1.5 + 2 + 1 + 1)
    assert p.state is State.PRINTING and tool0(p).extruded > 0
    assert tool0(p).unload_count == 1 and tool0(p).material is None


def test_power_loss_while_paused_comes_back_paused():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.8 + 2)
    p.pause()
    p.reboot(keep_job=True)
    sim.tick(1.5 + 2)  # the window, then BUSY while the head parks
    assert p.job.id == 1 and p.state is State.PAUSED and tool0(p).extruded == 0
    p.resume()
    assert p.state is State.PRINTING


def test_upload_during_the_start_blip_is_dropped():
    sim, p = make()
    p.start_print(one_segment(100, preheat_s=0))
    sim.tick(0.5)
    assert p.job.phase is JobPhase.BLIP
    p.upload("spoolman.gcode", JOB, print_after=True, overwrite=True)  # no Busy
    assert p.job.id == 1 and p.job.kind == "user" and "spoolman.gcode" in p.files
    sim.tick(0.3 + 1)
    assert p.state is State.PRINTING and p.job.kind == "user"


def temperatures(printer, index=0):
    m = next(t for t in prusalink.filament(printer)["tools"] if t["index"] == index)["material"]
    return tuple(m[k] for k in TEMPERATURE_KEYS)


def test_preset_load_reports_the_preset_temperatures():
    sim, p = make()
    p.unload(0)
    sim.tick(3.0)
    p.load(0, source="preset", name="PC")
    sim.tick(100.0)
    assert temperatures(p) == (275, 250, 100)


def test_temperatures_are_set_when_the_material_is_built():
    sim, p = make(tools=[SimTool(0)])
    # A TPU tag starts from FLEX; other names match a preset exactly.
    p.load(0, source="tag", name="TPU", uuid="8b6a3e3e-3f6c-4d7b-9a43-6c1f0e7d2a11")
    sim.tick(100.0)
    assert temperatures(p) == (240, 210, 50)
    p.unload(0)
    sim.tick(3.0)
    p.load(0, source="preset", name="PLA", color="#ff0000")
    sim.tick(100.0)
    sync.apply(p, gcode.parse('M865 X N"PC" L0'))  # without R, only renames
    assert temperatures(p) == (215, 170, 60)
    sim, p = make(tools=[SimTool(0)])
    p.load(0, source="tag", name="petg", uuid="8b6a3e3e-3f6c-4d7b-9a43-6c1f0e7d2a11")
    sim.tick(100.0)
    assert temperatures(p) == (215, 170, 60)


def test_a_written_color_reads_back_in_5_bits_a_channel():
    """F25: the firmware stores a color as Color555, so `#73767d` reads back `#73737b`."""
    sim, p = make()
    sync.apply(p, gcode.parse('M865 X R N"PLA" O"#73767d" L0\n'))
    assert prusalink.filament(p)["tools"][0]["material"]["color"] == "#73737b"
    assert tool0(p).previous.color == "#73737b"
    p.unload(0)
    run(sim, 3.1)
    p.load(0, source="preset", name="PLA", color="#73767d")
    run(sim, 20)
    assert tool0(p).material.color == "#73737b"


def test_a_snapshot_keeps_the_checks_and_the_question():
    sim, p = make()
    p.set_checks(Severity.ABORT)
    run_sync(sim, p, JOB.replace("COREONEL", "MINI"))
    data = json.loads(json.dumps(sim.snapshot()))
    other = Simulation()
    other.restore(data)
    copy = other.printers["p"]
    assert copy.checks is Severity.ABORT and copy.job == p.job
    assert copy.job.attention.fatal
    assert p.to_json()["checks"] == "abort"
    assert p.to_json()["job"]["attention"]["fatal"] is True
    assert sim.to_json()["options"]["checks"] == ["ignore", "warn", "abort"]


# A factory-fresh printer's nozzle, by model, with the firmware that decides it: the default
# in `config_store/defaults.hpp`, the first run in `CurrentStore::perform_config_check`
# (`store_definition.cpp`), and `change_extended_printer_type` to the model's own variant
# (`extended_printer_type.cpp`).
DEFAULTS = "defaults.hpp"
FIRST_RUN = "the MK4 build's first run"
NOZZLES = {
    "1.3.5": (False, DEFAULTS),
    "1.3.6": (False, DEFAULTS),
    "1.3.9": (True, FIRST_RUN),
    "1.3.10": (True, FIRST_RUN),
    "1.4.0": (True, FIRST_RUN),
    "1.4.1": (True, FIRST_RUN),
    "2.1.0": (False, DEFAULTS),
    "3.1.0": (False, "the XL variant clears the first run's XLS"),
    "3.1.1": (True, "the XLS variant, every tool"),
    "5.1.0": (True, "the XL build's first run picks the XLS"),
    "4.1.0": (True, DEFAULTS),
    "7.1.0": (True, DEFAULTS),
    "7.2.0": (True, DEFAULTS),
    "8.1.0": (True, DEFAULTS),
    "7.10.0": (True, DEFAULTS + ", every tool"),
    "8.10.0": (True, DEFAULTS + ", every tool"),
}


def test_every_model_s_nozzle_is_listed():
    assert NOZZLES.keys() == MODELS.keys()


@pytest.mark.parametrize("code", NOZZLES, ids=lambda c: f"{c}: {NOZZLES[c][1]}")
def test_a_printer_s_nozzle_defaults_to_its_model_s(code):
    flag = NOZZLES[code][0]
    printer = SimPrinter("p", 8001, "k", MODELS[code])
    assert printer.high_flow is flag is MODELS[code].high_flow
    assert printer.to_json()["high_flow"] is flag


@pytest.mark.parametrize(("code", "flag"), [("8.1.0", False), ("1.4.1", True)])
def test_an_explicit_nozzle_overrides_the_model_and_a_snapshot_keeps_it(code, flag):
    sim = Simulation()
    sim.add(SimPrinter("p", 8001, "k", MODELS[code], high_flow=flag))
    other = Simulation()
    other.restore(json.loads(json.dumps(sim.snapshot())))
    assert sim.printers["p"].high_flow is flag and other.printers["p"].high_flow is flag


def test_a_running_job_logs_its_checks_and_skips_other_lines():
    sim, p = make()
    run_sync(sim, p, sliced(p, "G1 X10\nhello\n"))
    logged = [e.text for e in sim.events if e.kind == "gcode"]
    assert logged[:3] == [
        "checked at the preview: ModelCheck(name='COREONEL')",
        "checked at the preview: LevelCheck(level=2)",
        "checked at the preview: FeatureCheck(name='Input Shaper')",
    ]
    assert logged[3:] == ["ignored: G1 X10", "ignored: hello"]
