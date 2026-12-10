"""A spool's tag fields: each mapping rule, each refusal, and that the result encodes."""

from __future__ import annotations

import subprocess
import sys
import uuid

import pytest

from spoolman_prusalink import openprinttag as opt
from spoolman_prusalink.models import Spool, SpoolDetail
from spoolman_prusalink.tagfields import CannotTag, tag_fields

# The bridge's modules that need the `station` extra.
STATION_MODULES = ("openprinttag", "tagfields", "tagstation", "tagsteps")
INSTANCE = uuid.UUID("0c6b9a4e-58b4-4d39-9d0e-3c6f0e0b2a17")


def detail(spool: dict | None = None, **fields) -> SpoolDetail:
    """A typical spool: Prusament PETG with every field a tag needs."""
    values = dict(
        id=7,
        location=None,
        name="Prusament Galaxy Black",
        material="PETG",
        color_hex="3D3E3D",
        diameter=1.75,
        density=1.27,
        used_weight=123.4,
    )
    values.update(spool or {})
    defaults = dict(
        vendor="Prusament",
        filament_name="PETG Galaxy Black",
        article_number="8594173675100",
        filament_weight=1000.0,
        initial_weight=1012.5,
        tare=201.0,
    )
    return SpoolDetail(spool=Spool(**values), **{**defaults, **fields})


def refusal(d: SpoolDetail) -> CannotTag:
    with pytest.raises(CannotTag) as raised:
        tag_fields(d, INSTANCE)
    return raised.value


def test_typical_spool():
    main, aux = tag_fields(detail(), INSTANCE)
    assert main == {
        "material_class": "FFF",
        "instance_uuid": INSTANCE,
        "brand_name": "Prusament",
        "gtin": 8594173675100,
        "material_name": "PETG Galaxy Black",
        "material_abbreviation": "PETG",
        "material_type": "PETG",
        # The PETG preset's, as a menu load writes them.
        "min_print_temperature": 230,
        "max_print_temperature": 230,
        "min_bed_temperature": 85,
        "max_bed_temperature": 85,
        "preheat_temperature": 170,
        "primary_color": bytes.fromhex("3d3e3d"),
        "nominal_netto_full_weight": 1000.0,
        "actual_netto_full_weight": 1012.5,
        "empty_container_weight": 201.0,
        "density": 1.27,
        "filament_diameter": 1.75,
    }
    assert aux == {"consumed_weight": 123.4}
    tag = opt.decode(opt.encode(main, aux))
    assert tag.main["brand_name"] == "Prusament"
    assert tag.aux["consumed_weight"] == pytest.approx(123.4, abs=1e-3)


def test_spoolman_temperatures_take_priority_over_the_preset():
    main, _ = tag_fields(detail({"extruder_temp": 250.0, "bed_temp": 90.0}), INSTANCE)
    assert (main["min_print_temperature"], main["max_print_temperature"]) == (250, 250)
    assert (main["min_bed_temperature"], main["max_bed_temperature"]) == (90, 90)
    assert main["preheat_temperature"] == 170


def test_material_that_isnt_a_preset_takes_spoolmans_temperatures():
    d = detail({"material": "PCTG", "extruder_temp": 255.0, "bed_temp": 80.0})
    main, _ = tag_fields(d, INSTANCE)
    assert main["material_abbreviation"] == main["material_type"] == "PCTG"
    assert (main["max_print_temperature"], main["max_bed_temperature"]) == (255, 80)
    assert main["preheat_temperature"] == 170


@pytest.mark.parametrize(
    ("material", "abbreviation", "material_type"),
    [
        # A preset is written in the preset's spelling: the firmware matches it exactly.
        ("pla", "PLA", "PLA"),
        ("Petg", "PETG", "PETG"),
        # TPU is an OpenPrintTag type. The firmware loads a tag named TPU as an ad hoc
        # filament that starts from FLEX's parameters, so TPU isn't rewritten to FLEX.
        ("TPU", "TPU", "TPU"),
        ("tpu", "TPU", "TPU"),
        # FLEX is the firmware's preset and no OpenPrintTag type, so only the name is written.
        ("FLEX", "FLEX", None),
        ("flex", "FLEX", None),
        # PPS and PPA are firmware presets the bridge can't write from the menu.
        ("pps", "PPS", "PPS"),
        ("Ppa", "PPA", "PPA"),
        ("PLA-CF", "PLA-CF", None),
        # A material that isn't a preset keeps its case.
        ("Pctg", "Pctg", "PCTG"),
        ("Pa-Cf", "Pa-Cf", None),
    ],
)
def test_material_is_the_abbreviation_and_a_known_type(material, abbreviation, material_type):
    d = detail({"material": material, "extruder_temp": 220.0, "bed_temp": 60.0})
    main, _ = tag_fields(d, INSTANCE)
    assert main["material_abbreviation"] == abbreviation
    assert main.get("material_type") == material_type


def test_gtin_alone_is_enough_without_a_name():
    main, _ = tag_fields(detail(filament_name=None), INSTANCE)
    assert "material_name" not in main
    assert main["gtin"] == 8594173675100


@pytest.mark.parametrize("article", [None, "", "PRM-123", "12 34", "٣٤", str(2**63)])
def test_article_number_that_isnt_a_gtin_is_left_out(article):
    main, _ = tag_fields(detail(article_number=article), INSTANCE)
    assert "gtin" not in main
    assert main["material_name"] == "PETG Galaxy Black"


def test_colors_from_the_multi_color_hexes():
    d = detail(
        {"color_hex": None},
        multi_color_hexes=("#112233", "445566ff", "bad", "112233", "778899", "aabbcc", "ddeeff"),
    )
    main, _ = tag_fields(d, INSTANCE)
    assert main["primary_color"] == bytes.fromhex("112233")
    secondary = [main.get(f"secondary_color_{i}") for i in range(5)]
    assert secondary == [bytes.fromhex(h) for h in ("445566", "778899", "aabbcc", "ddeeff")] + [
        None
    ]


def test_color_hex_with_alpha_is_the_primary_color():
    main, _ = tag_fields(detail({"color_hex": "FF000080"}), INSTANCE)
    assert main["primary_color"] == bytes.fromhex("ff0000")
    assert "secondary_color_0" not in main


def test_one_weight_is_enough_and_no_tare_is_left_out():
    main, _ = tag_fields(detail(initial_weight=None, tare=None), INSTANCE)
    assert main["nominal_netto_full_weight"] == 1000.0
    assert "actual_netto_full_weight" not in main
    assert "empty_container_weight" not in main
    main, _ = tag_fields(detail(filament_weight=0.0), INSTANCE)
    assert "nominal_netto_full_weight" not in main
    assert main["actual_netto_full_weight"] == 1012.5


def test_no_used_weight_leaves_the_aux_region_empty():
    _, aux = tag_fields(detail({"used_weight": None}), INSTANCE)
    assert aux == {}


# Refusals


def test_no_vendor_is_refused():
    error = refusal(detail(vendor=None))
    assert error.problems == ("it has no vendor; set the filament's vendor in Spoolman",)
    assert str(error) == (
        "spool 7 can't be written to a tag: it has no vendor; set the filament's vendor in Spoolman"
    )


def test_vendor_name_over_31_bytes_is_refused_not_shortened():
    name = "Ä" * 16  # 32 bytes in UTF-8.
    error = refusal(detail(vendor=name))
    assert error.problems == (
        f"its vendor's name, {name!r}, is over the tag's 31 bytes; shorten it in Spoolman",
    )


def test_filament_name_over_63_bytes_is_refused_even_with_a_gtin():
    name = "x" * 64
    error = refusal(detail(filament_name=name))
    assert error.problems == (
        f"its filament's name, {name!r}, is over the tag's 63 bytes; shorten it in Spoolman",
    )


def test_no_name_and_no_gtin_is_refused():
    error = refusal(detail(filament_name=None, article_number="PRM-123"))
    assert error.problems == (
        "its filament has no name and no article number that's a GTIN; set the filament's "
        "name in Spoolman",
    )


@pytest.mark.parametrize("material", ["PLA+", "PLA CF", "Polycarb", " PLA", "PLA\n"])
def test_material_the_printer_cant_take_as_a_name_is_refused(material):
    error = refusal(detail({"material": material, "extruder_temp": 220.0, "bed_temp": 60.0}))
    assert error.problems == (
        f"its filament's material, {material!r}, isn't 1 to 7 letters, digits, _ or -, which "
        "the printer needs for the filament's name; change it in Spoolman",
    )


def test_no_material_is_refused():
    error = refusal(detail({"material": None, "extruder_temp": 220.0, "bed_temp": 60.0}))
    assert error.problems == (
        "its filament has no material; set one in Spoolman, 1 to 7 letters, digits, _ or -, "
        "which the printer takes as the filament's name",
    )


@pytest.mark.parametrize("temps", [(None, None), (240.0, None), (None, 80.0)])
def test_material_that_isnt_a_preset_without_temperatures_is_refused(temps):
    error = refusal(detail({"material": "PCTG", "extruder_temp": temps[0], "bed_temp": temps[1]}))
    assert error.problems == (
        "its material isn't a printer preset and its filament lacks a temperature; set the "
        "filament's extruder and bed temperatures in Spoolman",
    )


@pytest.mark.parametrize("color", [None, "", "red", "12345"])
def test_no_usable_color_is_refused(color):
    error = refusal(detail({"color_hex": color}, multi_color_hexes=("nope",)))
    assert error.problems == ("its filament has no color; set the filament's color in Spoolman",)


def test_no_weight_is_refused():
    error = refusal(detail(filament_weight=None, initial_weight=0.0))
    assert error.problems == (
        "it has no weight of filament; set the filament's weight or the spool's initial weight "
        "in Spoolman",
    )


def test_every_problem_is_named_at_once():
    d = detail(
        {"material": None, "color_hex": None},
        vendor=None,
        filament_name=None,
        article_number=None,
        filament_weight=None,
        initial_weight=None,
    )
    error = refusal(d)
    assert [p.split(";")[0] for p in error.problems] == [
        "it has no vendor",
        "its filament has no name and no article number that's a GTIN",
        "its filament has no material",
        "its material isn't a printer preset and its filament lacks a temperature",
        "its filament has no color",
        "it has no weight of filament",
    ]
    assert error.spool_id == 7


# The image


def _longest_detail(**more):
    return detail(
        {
            "material": "PLA_CF1",
            "color_hex": "123456",
            "extruder_temp": 275.0,
            "bed_temp": 110.0,
            "used_weight": 1234.567,
            "density": 1.2345678,
            "diameter": 2.8512345,
        },
        vendor="Ä" * 15 + "b",
        filament_name="n" * 63,
        article_number=str(2**63 - 1),
        filament_weight=1003.37,
        initial_weight=1012.345,
        tare=250.123,
        **more,
    )


def test_the_longest_names_and_a_few_colors_fit_the_default_image():
    """The record payload stops at 255 bytes, which leaves the main region 217. The longest
    names, a GTIN, four secondary colors, and weights and temperatures that take the most
    bytes fit."""
    d = _longest_detail(multi_color_hexes=("111111", "222222", "333333", "444444"))
    main, aux = tag_fields(d, INSTANCE)
    assert "secondary_color_3" in main
    image = opt.encode(main, aux)
    assert len(image) == opt.DEFAULT_SIZE
    tag = opt.decode(image)
    assert tag.main["material_name"] == "n" * 63
    assert tag.main["brand_name"] == d.vendor


def test_the_longest_names_and_every_color_do_not_fit_the_default_image():
    """With five secondary colors, the main region needs 223 bytes and has 217."""
    colors = ("111111", "222222", "333333", "444444", "555555", "666666")
    main, aux = tag_fields(_longest_detail(multi_color_hexes=colors), INSTANCE)
    assert "secondary_color_4" in main
    with pytest.raises(opt.TagError, match="the main region needs 223 bytes and has 217"):
        opt.encode(main, aux)


def test_only_the_station_needs_the_codec():
    """The poll loop imports neither of the `station` extra's libraries, which the image
    doesn't install, nor the modules that need them."""
    station = ("cbor2", "aioesphomeapi", *(f"spoolman_prusalink.{m}" for m in STATION_MODULES))
    code = (
        "import sys, spoolman_prusalink.app, spoolman_prusalink.__main__; "
        f"print(sorted(m for m in {station!r} if m in sys.modules))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_color_hex_comes_before_the_multi_color_hexes():
    d = detail({"color_hex": "010203"}, multi_color_hexes=("040506", "070809"))
    main, _ = tag_fields(d, INSTANCE)
    assert main["primary_color"] == bytes.fromhex("010203")
    assert main["secondary_color_0"] == bytes.fromhex("040506")
    assert main["secondary_color_1"] == bytes.fromhex("070809")


def test_a_tare_of_zero_is_written():
    main, _ = tag_fields(detail(tare=0.0), INSTANCE)
    assert main["empty_container_weight"] == 0.0


@pytest.mark.parametrize("article", ["0", str(2**63 - 1)])
def test_gtin_at_the_ends_of_the_tags_range_is_written(article):
    main, _ = tag_fields(detail(article_number=article), INSTANCE)
    assert main["gtin"] == int(article)


def test_gtin_one_past_the_tags_range_is_left_out():
    main, _ = tag_fields(detail(article_number=str(2**63)), INSTANCE)
    assert "gtin" not in main


def test_problems_are_joined_with_semicolons():
    error = refusal(detail(vendor=None, filament_name="x" * 64))
    assert len(error.problems) == 2
    first, second = error.problems
    assert str(error) == f"spool 7 can't be written to a tag: {first}; {second}"
