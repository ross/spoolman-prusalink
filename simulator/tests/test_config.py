import tomllib
from pathlib import Path

import pytest

from simulator.config import ConfigError, bridge_config, build, load, locations

EXAMPLE = Path(__file__).parent.parent / "sim.example.toml"


def write(tmp_path, text: str) -> Path:
    path = tmp_path / "sim.toml"
    path.write_text(text)
    return path


def printer(extra: str = "", model: str = "8.1.0", name: str = "p") -> str:
    return f'[[printers]]\nname = "{name}"\nmodel = "{model}"\n{extra}\n'


def test_example_loads():
    cfg = load(EXAMPLE)
    assert [p.name for p in cfg.printers] == ["core-one-l", "mk4s", "indx"]
    assert [p.port for p in cfg.printers] == [8001, 8002, 8003]
    core, mk4s, indx = cfg.printers
    assert core.tools[0].material == {
        "name": "PLA",
        "color": "#73737b",
        "instance_uuid": "44c406a5-c6f5-4440-bfba-e8060564b717",
    }
    assert core.tools[0].extruded == 4310
    assert mk4s.tools[0].material is None
    assert [t.index for t in indx.tools] == [0, 1, 2, 3, 4]
    assert [t.enabled for t in indx.tools] == [True, True, True, False, True]


def test_the_examples_commented_mmu_printer_loads(tmp_path):
    text = EXAMPLE.read_text()
    block = text[text.index("# [[printers]]", text.index("# An MK4S with an MMU3")) :]
    uncommented = "\n".join(line.removeprefix("#").removeprefix(" ") for line in block.splitlines())
    sim = build(load(write(tmp_path, text + uncommented)))
    p = sim.printers["mk4s-mmu"]
    assert p.mmu.active and p.mmu.fed == 2 and p.selected_tool == 2
    assert [p.tools[i].material.name for i in (0, 1, 2)] == ["PLA", "PETG", "PLA"]


def test_defaults(tmp_path):
    cfg = load(write(tmp_path, printer()))
    assert (cfg.host, cfg.control_port, cfg.settings) == ("127.0.0.1", 8000, {})
    p = cfg.printers[0]
    assert (p.port, p.api_key, p.firmware, p.checks) == (8001, "sim-p", None, "warn")
    # No high_flow: the model's default, which `build` resolves.
    assert p.high_flow is None and p.auto_retract and p.sensors
    assert [t.index for t in p.tools] == [0]
    assert p.tools[0].material is None


def test_settings_overrides(tmp_path):
    cfg = load(write(tmp_path, "time_scale = 10\nstart_blip = false\n" + printer()))
    assert cfg.settings == {"time_scale": 10.0, "start_blip": False}
    # The load lengths and the feed ratio take a number; an absent key is the model's.
    text = "slow_load_mm = 10\nfast_load_mm = 0\npurge_mm = 5\nfeed_ratio = 1\n" + printer()
    cfg = load(write(tmp_path, text))
    assert cfg.settings == {
        "slow_load_mm": 10.0,
        "fast_load_mm": 0.0,
        "purge_mm": 5.0,
        "feed_ratio": 1.0,
    }


def test_high_flow(tmp_path):
    assert load(write(tmp_path, printer("high_flow = true"))).printers[0].high_flow is True
    assert load(write(tmp_path, printer("high_flow = false"))).printers[0].high_flow is False


def test_sensors_off(tmp_path):
    cfg = load(write(tmp_path, printer("sensors = false")))
    assert not cfg.printers[0].sensors and not build(cfg).printer("p").sensors


def test_auto_retract_off_where_the_model_has_the_switch(tmp_path):
    cfg = load(write(tmp_path, printer("auto_retract = false")))
    assert not cfg.printers[0].auto_retract
    assert not build(cfg).printer("p").auto_retract


def test_normalizes_color_and_uuid(tmp_path):
    uuid = "44C406A5-C6F5-4440-BFBA-E8060564B717"
    material = f'{{ name = "PLA", color = "#73737B", instance_uuid = "{uuid}" }}'
    tool = f"[[printers.tools]]\nindex = 0\nmaterial = {material}\n"
    loaded = load(write(tmp_path, printer(tool))).printers[0].tools[0].material
    assert loaded["color"] == "#73737b"
    assert loaded["instance_uuid"] == uuid.lower()


def tool(body: str) -> str:
    return "[[printers.tools]]\n" + body + "\n"


BAD = {
    "unknown top key": ("bogus = 1\n" + printer(), "bogus isn't a known key"),
    "unknown printer key": (printer("bogus = 1"), "printers[0].bogus isn't a known key"),
    "removed setting": ("load_feed_mm = 36\n" + printer(), "load_feed_mm isn't a known key"),
    "bad high flow": (printer("high_flow = 1"), "printers[0].high_flow must be true or false"),
    "bad sensors": (printer("sensors = 1"), "printers[0].sensors must be true or false"),
    "picked tool not configured": (
        printer("picked_tool = 2\n" + tool("index = 0") + tool("index = 1"), model="3.1.0"),
        "printers[0].picked_tool must name an enabled tool, got 2",
    ),
    "picked tool disabled": (
        printer(
            "picked_tool = 1\n" + tool("index = 0") + tool("index = 1\nenabled = false"),
            model="3.1.0",
        ),
        "printers[0].picked_tool must name an enabled tool, got 1",
    ),
    "bad picked tool": (
        printer('picked_tool = "T0"'),
        "printers[0].picked_tool must be an integer",
    ),
    "bad auto-retract": (printer("auto_retract = 0"), "printers[0].auto_retract must be true"),
    "auto-retract off on INDX": (
        printer("auto_retract = false", model="8.10.0"),
        "printers[0].auto_retract can't be false: model 8.10.0 has no auto-retract switch",
    ),
    "auto-retract off on a MINI": (
        printer("auto_retract = false", model="2.1.0"),
        "printers[0].auto_retract can't be false: model 2.1.0",
    ),
    "negative load length": ("slow_load_mm = -1\n" + printer(), "slow_load_mm must be a number"),
    "unknown tool key": (printer(tool("index = 0\nbogus = 1")), "printers[0].tools[0].bogus"),
    "unknown material key": (
        printer(tool('index = 0\nmaterial = { name = "PLA", bogus = 1 }')),
        "printers[0].tools[0].material.bogus",
    ),
    "bad name": (printer(name="a b"), "printers[0].name must match"),
    "missing name": ("[[printers]]\nmodel = '8.1.0'\n", "printers[0] needs a name"),
    "unknown model": (printer(model="9.9.9"), "printers[0].model must be one of"),
    "model type": ("[[printers]]\nname = 'p'\nmodel = 8\n", "printers[0].model must be a string"),
    "bad firmware": (printer('firmware = "nope"'), "printers[0].firmware must be one of"),
    "bad checks": (
        printer('checks = "maybe"'),
        "printers[0].checks must be one of ignore, warn, abort, got 'maybe'",
    ),
    "checks type": (printer("checks = true"), "printers[0].checks must be a string"),
    "removed auto accept": (
        printer("auto_accept_model_check = true"),
        "printers[0].auto_accept_model_check isn't a known key",
    ),
    "setting type bool": ('start_blip = "no"\n' + printer(), "start_blip must be true or false"),
    "setting type float": ('time_scale = "fast"\n' + printer(), "time_scale must be a number"),
    "setting bool as number": ("feed_ratio = true\n" + printer(), "feed_ratio must be a number"),
    "load rate zero": ("load_rate_mm_s = 0\n" + printer(), "load_rate_mm_s must be greater than 0"),
    "print rate zero": (
        "print_rate_mm_s = 0\n" + printer(),
        "print_rate_mm_s must be greater than 0",
    ),
    "negative number": ("purge_mm = -1\n" + printer(), "purge_mm must be a number of at least 0"),
    "time scale zero": ("time_scale = 0\n" + printer(), "time_scale must be greater than 0"),
    "resume before the firmware's first try": (
        "panic_idle_seconds = 1\n" + printer(),
        "panic_idle_seconds must be at least 1.5",
    ),
    "port as string": (printer('port = "80"'), "printers[0].port must be an integer"),
    "port is control port": (printer("port = 8000"), "printers[0].port 8000 is already used"),
    "duplicate port": (
        printer("port = 9000") + printer("port = 9000", name="q"),
        "printers[1].port 9000 is already used by printers[0]",
    ),
    "default port clash": (
        printer("port = 8002") + printer(name="q"),
        "printers[1].port 8002 is already used by printers[0]",
    ),
    "duplicate name": (printer() + printer(), "printers[1].name 'p' is configured twice"),
    "index type": (printer(tool('index = "0"')), "printers[0].tools[0].index must be an integer"),
    "index missing": (printer(tool("enabled = true")), "printers[0].tools[0] needs an index"),
    "negative index": (
        printer(tool("index = -1")),
        "printers[0].tools[0].index must be at least 0",
    ),
    "index above model": (
        printer(tool("index = 1"), model="1.4.1"),
        "printers[0].tools[0].index must be below 1",
    ),
    "duplicate index": (
        printer(tool("index = 0") + tool("index = 0"), model="3.1.0"),
        "printers[0].tools[1].index 0 is configured twice",
    ),
    "too many tools": (
        printer(tool("index = 0") + tool("index = 1"), model="1.4.1"),
        "printers[0].tools has 2 entries",
    ),
    "material not a table": (
        printer(tool('index = 0\nmaterial = "PLA"')),
        "printers[0].tools[0].material must be a table",
    ),
    "material without name": (
        printer(tool('index = 0\nmaterial = { color = "#000000" }')),
        "printers[0].tools[0].material needs a name",
    ),
    "material name pattern": (
        printer(tool('index = 0\nmaterial = { name = "TOOLONGNAME" }')),
        "material.name: filament name 'TOOLONGNAME' must be 1 to 7",
    ),
    "bad color": (
        printer(tool('index = 0\nmaterial = { name = "PLA", color = "red" }')),
        "material.color: color 'red' must look like #rrggbb",
    ),
    "name ending in a newline": (
        printer(tool('index = 0\nmaterial = { name = "PLA\\n" }')),
        "material.name: filament name 'PLA\\n' must be 1 to 7",
    ),
    "color ending in a newline": (
        printer(tool('index = 0\nmaterial = { name = "PLA", color = "#abcdef\\n" }')),
        "material.color: color '#abcdef\\n' must look like #rrggbb",
    ),
    "bad uuid": (
        printer(tool('index = 0\nmaterial = { name = "PLA", instance_uuid = "x" }')),
        "material.instance_uuid: 'x' isn't a UUID",
    ),
    "uuid on a model without uuids": (
        printer(
            tool(
                'index = 0\nmaterial = { name = "PLA", '
                'instance_uuid = "44c406a5-c6f5-4440-bfba-e8060564b717" }'
            ),
            model="1.4.1",
        ),
        "needs a model that holds UUIDs",
    ),
    "negative extruded": (printer(tool("index = 0\nextruded = -1")), "extruded must be at least 0"),
    "negative unload count": (
        printer(tool("index = 0\nunload_count = -1")),
        "unload_count must be at least 0",
    ),
    "float unload count": (
        printer(tool("index = 0\nunload_count = 1.5")),
        "unload_count must be an integer",
    ),
    "at unload above extruded": (
        printer(tool("index = 0\nextruded = 10\nextruded_at_unload = 11")),
        "extruded_at_unload can't exceed extruded",
    ),
    "nan setting": ("feed_ratio = nan\n" + printer(), "must be a finite number"),
    "huge setting": ("feed_ratio = 1" + "0" * 400 + "\n" + printer(), "must be a finite number"),
    "port out of range": (printer("port = 70000"), "printers[0].port must be between 1 and 65535"),
    "tool not a table": (
        "[[printers]]\nname = 'p'\nmodel = '8.1.0'\ntools = [1]\n",
        "printers[0].tools[0] must be a table",
    ),
    "tools not a list": (printer("tools = 3"), "printers[0].tools must be a list"),
    "tools empty": (printer("tools = []"), "printers[0].tools must be a list"),
    "printer not a table": ("printers = [1]\n", "printers[0] must be a table"),
    "printers not a list": ("printers = 1\n", "printers must be a list"),
    "missing model": ("[[printers]]\nname = 'p'\n", "printers[0] needs a model"),
    "empty api key": (printer('api_key = ""'), "printers[0].api_key can't be empty"),
    "bad mmu": (printer("mmu = 1", model="1.4.1"), "printers[0].mmu must be true or false"),
    "mmu on a model without one": (
        printer("mmu = true", model="1.3.5"),
        "printers[0].mmu needs a model that takes an MMU3 (MK3.9, MK3.9S, MK4, MK4S, COREONE,"
        " COREONEL), not 1.3.5",
    ),
    "mmu with the sensors off": (
        printer("mmu = true\nsensors = false", model="1.4.1"),
        "printers[0].mmu needs the filament sensors on",
    ),
    "mmu slot out of range": (
        printer("mmu = true\n" + tool("index = 5"), model="1.4.1"),
        "printers[0].tools[0].index must be below 5, the most tools model 1.4.1 has, got 5",
    ),
    "mmu slot disabled": (
        printer("mmu = true\n" + tool("index = 1\nenabled = false"), model="1.4.1"),
        "printers[0].tools[0].enabled can't be false: an MMU slot can't be disabled",
    ),
    "too many mmu slots": (
        printer("mmu = true\n" + "".join(tool(f"index = {i}") for i in range(6)), model="1.4.1"),
        "printers[0].tools has 6 entries, more than the 5 that model 1.4.1 has",
    ),
}


def test_an_mmu_printer_holds_slot_types_and_the_slot_in_the_extruder(tmp_path):
    slots = tool('index = 0\nmaterial = { name = "PLA" }') + tool(
        'index = 3\nmaterial = { name = "PETG" }'
    )
    text = printer("mmu = true\npicked_tool = 3\n" + slots, model="1.4.1") + printer(
        "mmu = true\n" + slots, model="7.1.0", name="q"
    )
    sim = build(load(write(tmp_path, text)))
    p, q = sim.printers["p"], sim.printers["q"]
    assert p.mmu.active and p.selected_tool == 3 and p.mmu.fed == 3 and p.mmu.path.loaded
    assert sorted(p.tools) == [0, 1, 2, 3, 4]
    assert p.tools[0].material.name == "PLA" and p.tools[3].material.name == "PETG"
    # A slot's configured material is its stored type only: nothing is in the extruder.
    assert q.selected_tool is None and q.mmu.fed is None and not q.mmu.path.loaded
    assert all(t.path is q.mmu.path for t in q.tools.values())


@pytest.mark.parametrize("case", list(BAD))
def test_errors(tmp_path, case):
    text, message = BAD[case]
    with pytest.raises(ConfigError) as e:
        load(write(tmp_path, text))
    assert message in str(e.value)


def test_accepts_each_firmware(tmp_path):
    for firmware in ("full", "no_counters", "no_endpoint"):
        cfg = load(write(tmp_path, printer(f'firmware = "{firmware}"')))
        assert cfg.printers[0].firmware == firmware


def test_unparseable_file(tmp_path):
    with pytest.raises(ConfigError, match="can't parse"):
        load(write(tmp_path, "this is = = not toml"))
    # tomllib raises a bare ValueError for an int too long to convert.
    with pytest.raises(ConfigError, match="can't parse"):
        load(write(tmp_path, "time_scale = 1" + "0" * 5000 + "\n" + printer()))


def test_locations(tmp_path):
    cfg = load(EXAMPLE)
    locs = locations(cfg)
    assert [(loc.printer, loc.tool, loc.location, loc.uuids) for loc in locs] == [
        ("core-one-l", 0, "core-one-l", True),
        ("mk4s", 0, "mk4s", False),
        ("indx", 0, "indx T1", False),
        ("indx", 1, "indx T2", False),
        ("indx", 2, "indx T3", False),
        ("indx", 3, "indx T4", False),
        ("indx", 4, "indx T5", False),
    ]


def test_locations_carry_the_configured_material_and_uuid():
    locs = {loc.location: loc for loc in locations(load(EXAMPLE))}
    core = locs["core-one-l"]
    assert (core.material, core.instance_uuid) == ("PLA", "44c406a5-c6f5-4440-bfba-e8060564b717")
    assert (locs["indx T2"].material, locs["indx T2"].instance_uuid) == ("PETG", None)
    assert (locs["mk4s"].material, locs["mk4s"].instance_uuid) == (None, None)


def test_bridge_config_is_valid_toml_with_the_right_shape():
    cfg = load(EXAMPLE)
    raw = tomllib.loads(bridge_config(cfg))
    core, mk4s, indx = raw["printers"]
    assert core["url"] == "http://127.0.0.1:8001"
    assert core["api_key"] == "sim-core-one-l"
    assert core["tools"] == [{"index": 0, "location": "core-one-l"}]
    assert set(mk4s) == {"name", "url", "api_key", "sync_delay", "tools"}
    assert mk4s["sync_delay"] == 3
    assert indx["tools"][3] == {"index": 3, "location": "indx T4"}


def test_bridge_config_loads_in_the_bridge(tmp_path):
    from spoolman_prusalink.config import load as bridge_load

    cfg = load(EXAMPLE)
    path = tmp_path / "bridge.toml"
    path.write_text('[spoolman]\nurl = "http://127.0.0.1:7912"\n\n' + bridge_config(cfg))
    bridge = bridge_load(path, env={})
    assert [p.name for p in bridge.printers] == ["core-one-l", "mk4s", "indx"]
    assert bridge.printers[0].url == "http://127.0.0.1:8001"
    assert [p.sync_delay for p in bridge.printers] == [3, 3, 3]
    assert bridge.printers[2].tools == {
        0: "indx T1",
        1: "indx T2",
        2: "indx T3",
        3: "indx T4",
        4: "indx T5",
    }
