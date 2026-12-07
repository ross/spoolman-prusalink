"""The OpenPrintTag codec, against the specification's, the firmware's and a factory tag's
images in tests/fixtures/openprinttag/ (see tests/fixtures/README.md)."""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import yaml

from spoolman_prusalink import openprinttag as opt
from spoolman_prusalink import tagstation
from spoolman_prusalink.openprinttag import TagError

FIXTURES = Path(__file__).parent / "fixtures"
OPT = FIXTURES / "openprinttag"

# The UID in the specification's worked example: `tag_uid` in 01_input.yaml, whose UUIDs
# are in 01_info.yaml. The firmware's stub reports the same chip LSB first.
EXAMPLE_UID = "E0-04-01-08-66-2F-6F-BC"
STUB_UID_LSB_FIRST = bytes([0xBC, 0x6F, 0x2F, 0x66, 0x08, 0x01, 0x04, 0xE0])


def fixture(name: str) -> bytes:
    return (OPT / name).read_bytes()


@dataclass
class Expected:
    main: dict[str, Any]
    aux: dict[str, Any]
    uri: str | None
    aux_offset: int
    unknown_main: dict[Any, Any] = field(default_factory=dict)


# From each fixture's _info.yaml, the reference utilities' own reading of it.
REFERENCE = {
    "01": Expected(
        main={
            "gtin": 8594173675001,
            "brand_specific_instance_id": "334c54f088",
            "material_class": "FFF",
            "material_type": "PLA",
            "material_name": "PLA Prusa Galaxy Black",
            "brand_name": "Prusament",
            "manufactured_date": 1758709719,
            "nominal_netto_full_weight": 1000,
            "actual_netto_full_weight": 1012,
            "empty_container_weight": 280,
            "primary_color": bytes.fromhex("3d3e3dff"),
            "tags": ["glitter"],
            "density": 1.24,
            "min_print_temperature": 205,
            "max_print_temperature": 225,
            "preheat_temperature": 170,
            "min_bed_temperature": 40,
            "max_bed_temperature": 60,
            "min_chamber_temperature": 18,
            "max_chamber_temperature": 40,
            "chamber_temperature": 20,
            "container_width": 64,
            "container_outer_diameter": 200,
            "container_inner_diameter": 100,
            "container_hole_diameter": 52,
            "certifications": ["ul_2818", "ul_94_v0"],
            "primary_color_lab": [50, 11.3, 129.3],
            "primary_color_ral": "270 30 20",
        },
        aux={},
        uri="https://3dtag.org/s/334c54f088",
        aux_offset=276,
    ),
    "02": Expected(
        main={
            "gtin": 8594173675100,
            "brand_specific_instance_id": "7ab2acb509",
            "material_class": "FFF",
            "material_type": "PETG",
            "material_name": "PETG Jet Black",
            "brand_name": "Prusament",
            "manufactured_date": 1757420263,
            "nominal_netto_full_weight": 1000,
            "actual_netto_full_weight": 1050,
            "empty_container_weight": 280,
            "primary_color": bytes.fromhex("24292a"),
            "tags": [],
            "density": 1.27,
            "min_print_temperature": 240,
            "max_print_temperature": 260,
            "preheat_temperature": 170,
            "min_bed_temperature": 70,
            "max_bed_temperature": 90,
            "min_chamber_temperature": 18,
            "max_chamber_temperature": 60,
            "chamber_temperature": 35,
            "container_width": 64,
            "container_outer_diameter": 200,
            "container_inner_diameter": 100,
            "container_hole_diameter": 52,
        },
        aux={},
        uri="https://3dtag.org/s/7ab2acb509",
        aux_offset=276,
    ),
    "03": Expected(
        main={
            "gtin": 8594173675100,
            "brand_specific_instance_id": "7ab2acb509",
            "material_class": "FFF",
            "material_type": "PETG",
            "material_name": "PETG Jet Black",
            "manufactured_date": 1757420263,
            "nominal_netto_full_weight": 1000,
            "actual_netto_full_weight": 1050,
            "empty_container_weight": 280,
            "primary_color": bytes.fromhex("24292a"),
            "tags": [],
            "density": 1.27,
            "min_print_temperature": 240,
            "max_print_temperature": 210,
            "preheat_temperature": 300,
            "min_bed_temperature": 70,
            "max_bed_temperature": 90,
            "min_chamber_temperature": 90,
            "max_chamber_temperature": 60,
            "chamber_temperature": 35,
            "container_width": 64,
            "container_outer_diameter": 200,
            "container_inner_diameter": 100,
            "container_hole_diameter": 210,
        },
        aux={"consumed_weight": 444, "workgroup": "myhome"},
        uri=None,
        aux_offset=276,
    ),
    "04": Expected(
        main={
            "material_class": "FFF",
            "material_type": "PEKK",
            "material_name": "CarbonX PEKK-A+CF15 Black",
            "brand_name": "3DXTech",
            "manufactured_date": 1762418075,
            "nominal_netto_full_weight": 750,
            "actual_netto_full_weight": 756,
            "empty_container_weight": 310,
            "primary_color": bytes.fromhex("303030"),
            "tags": ["abrasive", "contains_carbon_fiber", "contains_carbon"],
            "density": 1.39,
            "min_nozzle_diameter": 0.4,
            "min_print_temperature": 360,
            "max_print_temperature": 390,
            "min_bed_temperature": 120,
            "max_bed_temperature": 140,
            "min_chamber_temperature": 60,
            "max_chamber_temperature": 140,
            "chamber_temperature": 90,
            "container_width": 61,
            "container_outer_diameter": 198,
            "container_inner_diameter": 100,
            "container_hole_diameter": 53,
            "material_abbreviation": "PEKK-CF",
            "actual_full_length": 226000,
        },
        aux={},
        uri="https://www.3dxtech.com/",
        aux_offset=276,
    ),
    "05": Expected(
        main={
            "material_class": "FFF",
            "transmission_distance": 5.1,
            "tags": ["glitter", 9429],
        },
        aux={},
        uri=None,
        aux_offset=276,
        unknown_main={65535: "test"},
    ),
}

# sample_tag_input.yaml, which made sample_tag.bin.
SAMPLE = {
    "material_class": "FFF",
    "brand_name": "Prusament",
    "material_type": "PLA",
    "material_name": "PLA Galaxy Black",
    "brand_specific_material_id": "1",
    "tags": ["glitter"],
    "primary_color": bytes.fromhex("3d3e3d"),
    "manufactured_date": 1739371290,
    "nominal_netto_full_weight": 1000,
    "actual_netto_full_weight": 1012,
    "empty_container_weight": 100,
    "transmission_distance": 0.2,
    "min_print_temperature": 205,
    "max_print_temperature": 220,
    "preheat_temperature": 170,
    "min_bed_temperature": 40,
    "max_bed_temperature": 60,
    "max_chamber_temperature": 40,
    "chamber_temperature": 20,
    "container_width": 75,
    "instance_uuid": UUID("473bb8cd-e129-45b8-9fcf-da1c3add9c47"),
}

# The comment above the stub's bytes in the firmware's opt_stub.cpp.
STUB = {
    "material_class": "FFF",
    "material_type": "ASA",
    "brand_name": "Prusament",
    "material_name": "PLA Prusa Galaxy Black",
    "nominal_netto_full_weight": 8589934591,
    "transmission_distance": 0.3,
    "tags": ["glitter", "abrasive"],
    "brand_specific_instance_id": "1",
    "material_uuid": UUID("43dab9d7-326c-4c53-9520-eb36a8fa8315"),
}

# A tag as the station writes it (D3, D6): the spool's instance UUID, and the used weight.
STATION_MAIN = {
    "instance_uuid": UUID("0c6b9a4e-58b4-4d39-9d0e-3c6f0e0b2a17"),
    "material_class": "FFF",
    "material_type": "PETG",
    "material_name": "PETG Galaxy Black",
    "brand_name": "Prusament",
    "gtin": 8594173675100,
    "primary_color": bytes.fromhex("3d3e3d"),
    "nominal_netto_full_weight": 1000,
    "actual_netto_full_weight": 1012,
    "empty_container_weight": 280,
    "density": 1.27,
    "filament_diameter": 1.75,
    "min_print_temperature": 240,
    "max_print_temperature": 260,
    "preheat_temperature": 170,
    "min_bed_temperature": 70,
    "max_bed_temperature": 90,
    "tags": ["glitter"],
}
STATION_AUX = {"consumed_weight": 123.4}


def opt_image(payload: bytes, *, before: bytes = b"", tlvs: bytes = b"", size: int = 312) -> bytes:
    """An image whose OpenPrintTag record, in the long form, carries `payload`."""
    flags = 0x42 if before else 0xC2
    record = bytes([flags, len(opt.MIME_TYPE)]) + len(payload).to_bytes(4, "big")
    message = before + record + opt.MIME_TYPE + payload
    tlv = b"\x03\xff" + len(message).to_bytes(2, "big") + message
    return b"\xe1\x40" + bytes([size // 8, 0x01]) + tlvs + tlv + b"\xfe"


def with_main(main: bytes, aux: bytes | None = None) -> bytes:
    """An image whose main region holds `main`, and the aux region `aux` if given."""
    if aux is None:
        return opt_image(b"\xa0" + main)
    meta = b"\xa1\x02\x18\x40"
    return opt_image((meta + main).ljust(0x40, b"\0") + aux)


# Decoding


@pytest.mark.parametrize("name", sorted(REFERENCE))
def test_decodes_the_reference_fixtures(name):
    want = REFERENCE[name]
    tag = opt.decode(fixture(f"{name}_data.bin"))
    assert tag.main == want.main
    assert tag.aux == want.aux
    assert tag.unknown_main == want.unknown_main
    assert tag.unknown_aux == {}
    assert tag.uri == want.uri
    assert (tag.size, tag.aux_offset, tag.aux_size) == (312, want.aux_offset, 35)


def test_decodes_the_sample_tag():
    tag = opt.decode(fixture("sample_tag.bin"))
    assert tag.main == SAMPLE
    assert (tag.aux, tag.uri, tag.size, tag.aux_offset, tag.aux_size) == ({}, None, 304, 268, 35)


def test_decodes_the_firmware_stub():
    """Unsorted keys, a uint64 weight, a half float, and an indefinite aux map."""
    tag = opt.decode(fixture("firmware_stub.bin"))
    assert tag.main == STUB
    assert tag.aux == {"consumed_weight": 100}
    assert (tag.uri, tag.size, tag.aux_offset, tag.aux_size) == (None, 304, 268, 35)


def test_decodes_the_firmware_regression_tag():
    """A definite, unsorted main map, a stored instance UUID, and an aux region off a block
    boundary, in a 320-byte read."""
    tag = opt.decode(fixture("firmware_regression_1.bin"))
    assert tag.main["instance_uuid"] == UUID("4574cbdc-d0d3-5325-a32f-9a3388f6ae6c")
    assert tag.main["gtin"] == 8594173675865
    assert tag.main["material_name"] == "PETG Carbon Fiber Black"
    assert tag.main["tags"] == ["contains_carbon_fiber", "abrasive", "contains_carbon"]
    assert tag.main["filament_diameter"] == 1.75
    assert tag.main["nominal_full_length"] == 326797
    assert len(tag.main) == 29
    assert tag.uri == "https://3dtag.org/s/63436606fa"
    assert (tag.aux, tag.size, tag.aux_offset, tag.aux_size) == ({}, 312, 279, 32)


def test_decodes_the_factory_tag():
    tag = opt.decode((FIXTURES / "prusament-factory-tag.bin").read_bytes())
    main = tag.main
    assert main["gtin"] == 8594173675001
    assert main["material_class"] == "FFF"
    assert main["material_type"] == "PLA"
    assert main["material_name"] == "PLA Prusa Galaxy Black"
    assert main["brand_name"] == "Prusament"
    assert main["nominal_netto_full_weight"] == 1000
    assert main["actual_netto_full_weight"] == 1074
    assert main["empty_container_weight"] == 277
    assert main["primary_color"] == bytes.fromhex("3d3e3d")
    assert main["tags"] == ["glitter", "industrially_compostable"]
    assert main["density"] == 1.24
    temperatures = ("min_print", "max_print", "preheat", "min_bed", "max_bed")
    assert [main[f"{t}_temperature"] for t in temperatures] == [205, 225, 170, 40, 60]
    assert "instance_uuid" not in main
    assert tag.uri == "https://3dtag.org/s/3541406f3a"
    assert (tag.aux, tag.unknown_main, tag.size, tag.aux_offset) == ({}, {}, 312, 276)


def test_decodes_without_an_aux_region():
    tag = opt.decode(opt_image(b"\xa0\xbf\x08\x00\xff"))
    assert tag.main == {"material_class": "FFF"}
    assert (tag.aux, tag.aux_offset, tag.aux_size) == ({}, None, None)


def test_decodes_regions_the_meta_places_and_sizes():
    meta = b"\xa4\x00\x10\x01\x08\x02\x18\x20\x03\x04"  # main at 16, 8 bytes; aux at 32, 4
    payload = (meta.ljust(16, b"\0") + b"\xa1\x08\x01").ljust(32, b"\0") + b"\xa0\0\0\0" + b"junk"
    tag = opt.decode(opt_image(payload))
    assert tag.main == {"material_class": "SLA"}
    assert tag.aux_size == 4


def test_decodes_the_short_tlv_and_skips_other_tlvs():
    payload = b"\xa0\xa1\x08\x00"
    record = bytes([0xD2, len(opt.MIME_TYPE), len(payload)]) + opt.MIME_TYPE + payload
    image = b"\xe1\x40\x08\x01" + b"\x00\xfd\x02ab" + bytes([0x03, len(record)]) + record + b"\xfe"
    assert opt.decode(image).main == {"material_class": "FFF"}


def test_decodes_after_records_of_other_kinds():
    uri = b"\x11\x01\x05U\x00a:bc"  # prefix code 0: none
    unknown_prefix = b"\x11\x01\x02U\xf0x"  # a code past the table reads as no prefix
    empty_uri = b"\x11\x01\x00U"
    with_id = b"\x1a\x01\x01\x02Tidx"  # TNF 2, an ID of 2 bytes
    image = opt_image(b"\xa0\xa1\x08\x00", before=uri + unknown_prefix + empty_uri + with_id)
    tag = opt.decode(image)
    assert tag.uri == "x"
    assert tag.main == {"material_class": "FFF"}


def test_decodes_any_cbor_form_and_keeps_unknown_keys():
    main = (
        b"\xbf"
        b"\x08\x00"  # material_class FFF
        b"\x0c\x01"  # retired key 12
        b"\x09\x18\x63"  # a material type the table lacks
        b"\x18\x1c\x9f\x12\xff"  # tags: retired 18
        b"\x61k\x7f\x62ab\x61c\xff"  # "k": an indefinite text string
        b"\x18\x3b\x83\xf9\x3c\x00\x01\x20"  # LAB [1.0, 1, -1]
        b"\xff"
    )
    tag = opt.decode(with_main(main, b"\xa2\x00\xfa\x41\x34\xcc\xcd\x18\x63\x40"))
    assert tag.main == {
        "material_class": "FFF",
        "material_type": 99,
        "tags": [18],
        "primary_color_lab": [1, 1, -1],
    }
    assert tag.unknown_main == {12: 1, "k": "abc"}
    assert tag.aux == {"consumed_weight": 11.3}
    assert tag.unknown_aux == {99: b""}


@pytest.mark.parametrize(
    ("image", "message"),
    [
        (b"", "capability container"),
        (b"\xe2\x40\x27\x01\xfe", "capability container"),
        (b"\xe1\x40\x27\x01\xfe", "no NDEF message TLV"),
        (b"\xe1\x40\x27\x01\x00", "no NDEF message TLV"),
        (b"\xe1\x40\x27\x01\x03\x04\x11\x01\x00U\xfe", "no application/vnd.openprinttag"),
        (b"\xe1\x40\x27\x01\x03", "no NDEF message TLV"),
        (b"\xe1\x40\x27\x01\x03\xff\x01", "no NDEF message TLV"),
        (b"\xe1\x40\x27\x01\x03\x10\x00", "runs past the image"),
        (b"\xe1\x40\x27\x01\x03\x00\xfe", "no application/vnd.openprinttag record"),
        (b"\xe1\x40\x27\x01\x03\x04\x51\x01\x00U\xfe", "no application/vnd.openprinttag"),
        (b"\xe1\x40\x27\x01\x03\x03\x02\x01\x00\xfe", "is cut off"),
        (b"\xe1\x40\x27\x01\x03\x05\x52\x01\x09Ux\xfe", "runs past the message"),
    ],
)
def test_refuses_damaged_framing(image, message):
    with pytest.raises(TagError, match=message):
        opt.decode(image)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b"\x00\xa1\x08\x00", "meta region isn't a CBOR map"),
        (b"\xa1\x02\x61x\xa1\x08\x00", "meta key 2 is 'x'"),
        (b"\xa1\x02\xf5\xa1\x08\x00", "meta key 2 is True"),
        (b"\xa1\x00\xf6\xa1\x08\x00", "meta key 0 is None"),
        (b"\xa1\x01\x02\xa1\x08\x00", "the main region ends inside a CBOR item"),
        (b"\xa1\x02\x19\x01\x00\xa1\x08\x00", r"aux region \(offset 256, size 0\) is outside"),
        (b"\xa1\x00\x18\x20\xa1\x08\x00", r"main region \(offset 32, size 0\) .* 7-byte"),
        (b"\xa2\x00\x05\x01\x10\xa1\x08\x00", r"main region \(offset 5, size 16\)"),
        (b"\xa1\x00\x20\xa1\x08\x00", r"main region \(offset -1, size 7\)"),
        (b"\xa0\x00", "main region isn't a CBOR map"),
        (b"\xa1\x02\x06\xa1\x08\x00\x00", "aux region isn't a CBOR map"),
    ],
)
def test_refuses_bad_regions(payload, message):
    with pytest.raises(TagError, match=message):
        opt.decode(opt_image(payload))


@pytest.mark.parametrize(
    ("main", "message"),
    [
        (b"\xbf\x08\x00", "ends inside a CBOR item"),
        (b"\xa1\x08", "ends inside a CBOR item"),
        (b"\xa1\x08\x19\x01", "ends inside a CBOR item"),
        (b"\xa1\x0a\x65ab", "ends inside a CBOR item"),
        (b"\xa1\x08\xc1\x00", "semantic tag at payload byte 3"),
        (b"\xa1\x08\x1c", "malformed CBOR item"),
        (b"\xa1\x08\x1f", "malformed CBOR item"),
        (b"\xa1\x08\xff", "malformed CBOR item"),
        (b"\xa1\x0a\x7f\x41a\xff", "malformed CBOR string chunk"),
        (b"\xa1\x0a\x7f\x7f\xff\xff", "malformed CBOR string chunk"),
        (b"\xa1\x00" + b"\x81" * 17 + b"\x00", "deeper than 16"),
        (b"\xa1\x0a\x62\xff\xfe", "doesn't decode"),
    ],
)
def test_refuses_cbor_that_does_not_parse(main, message):
    with pytest.raises(TagError, match=message):
        opt.decode(with_main(main))


@pytest.mark.parametrize(
    ("entry", "field", "raw"),
    [
        (b"\x00\x41x", "instance_uuid", b"x"),
        (b"\x04\xf9\x3c\x00", "gtin", 1.0),
        (b"\x0e\x61x", "manufactured_date", "x"),
        (b"\x10\x61x", "nominal_netto_full_weight", "x"),
        (b"\x10\xf5", "nominal_netto_full_weight", True),
        (b"\x0a\x41x", "material_name", b"x"),
        (b"\x13\x63abc", "primary_color", "abc"),
        (b"\x08\x61x", "material_class", "x"),
        (b"\x18\x1c\x00", "tags", 0),
        (b"\x18\x1c\x81\x61x", "tags", ["x"]),
        (b"\x18\x3b\x81\x61x", "primary_color_lab", ["x"]),
        (b"\x18\x3b\x00", "primary_color_lab", 0),
    ],
)
def test_keeps_a_known_field_of_the_wrong_type_apart(entry, field, raw):
    """The printer drops only the mistyped field, and so does the decoder."""
    others = b"\x0b\x63abc\x18\x22\x18\xcd"  # brand_name "abc", min_print_temperature 205
    tag = opt.decode(with_main(b"\xa3" + others + entry))
    assert tag.main == {"brand_name": "abc", "min_print_temperature": 205}
    assert tag.invalid_main == {field: raw}
    assert (tag.unknown_main, tag.invalid_aux) == ({}, {})


def test_keeps_an_aux_field_of_the_wrong_type_apart():
    tag = opt.decode(with_main(b"\xa1\x08\x00", b"\xa2\x00\x61x\x01\x62ab"))
    assert tag.main == {"material_class": "FFF"}
    assert tag.aux == {"workgroup": "ab"}
    assert tag.invalid_aux == {"consumed_weight": "x"}
    assert tag.invalid_main == {}


def test_an_invalid_stored_instance_uuid_is_derived_instead():
    tag = opt.decode(with_main(b"\xa2\x00\x41x\x08\x00"))
    assert tag.invalid_main == {"instance_uuid": b"x"}
    assert opt.instance_uuid(tag, EXAMPLE_UID) == UUID("bf63e92d-9ca5-53d7-9fab-ffdd0240c585")


def test_a_meta_value_of_zero_is_unset_as_the_firmware_reads_it():
    """opt_reader.cpp at 7d9a6f1: a main offset of 0 puts the main region after the meta,
    an aux offset of 0 means no aux region, and a size of 0 runs to the next region."""
    meta = b"\xa4\x00\x00\x01\x00\x02\x00\x03\x00"
    tag = opt.decode(opt_image(meta + b"\xa1\x08\x01"))
    assert tag.main == {"material_class": "SLA"}
    assert (tag.aux_offset, tag.aux_size) == (None, None)

    meta = b"\xa2\x02\x10\x03\x00"  # aux at 16, its size unset
    payload = (meta + b"\xa1\x08\x00").ljust(16, b"\0") + b"\xa1\x00\x05" + bytes(13)
    tag = opt.decode(opt_image(payload))
    assert (tag.main, tag.aux, tag.aux_size) == (
        {"material_class": "FFF"},
        {"consumed_weight": 5},
        16,
    )


def test_refuses_a_null_main_offset():
    """The review's image: meta {0: null}."""
    image = bytes.fromhex(
        "e1402701034ed21c2f6170706c69636174696f6e2f766e642e6f70656e7072696e74746167a100f6bf0800ff"
    )
    with pytest.raises(TagError, match="meta key 0 is None"):
        opt.decode(image + bytes(40) + b"\xfe")


@pytest.mark.parametrize("meta", [b"\xa1\xf4\x04", b"\xa1\xf4\xf6", b"\xa1\xf9\x00\x00\x04"])
def test_meta_keys_that_are_not_integers_are_ignored(meta):
    """false and 0.0 aren't key 0, though Python's dict would match them."""
    tag = opt.decode(opt_image(meta + b"\xa1\x08\x00"))
    assert tag.main == {"material_class": "FFF"}
    assert tag.aux_offset is None


def test_a_bool_key_is_not_a_field():
    tag = opt.decode(with_main(b"\xa2\xf5\x61x\x08\x00"))  # true is not key 1
    assert tag.main == {"material_class": "FFF"}
    assert (tag.unknown_main, tag.invalid_main) == ({True: "x"}, {})


def test_a_whole_float_decodes_as_an_int():
    tag = opt.decode(with_main(b"\xa2\x08\x00\x18\x1d\xf9\x3c\x00"))  # density 1.0
    assert tag.main["density"] == 1
    assert type(tag.main["density"]) is int
    assert opt.encode(tag.main, long_record=True)[46:53] == bytes.fromhex("bf0800181d01ff")


@pytest.mark.parametrize(
    ("entry", "field", "raw"),
    [
        (b"\x13\x42ab", "primary_color", b"ab"),
        (b"\x13\x45abcde", "primary_color", b"abcde"),
        (b"\x18\x3b\x82\x01\x02", "primary_color_lab", [1, 2]),
        (b"\x18\x3b\x84\x01\x02\x03\x04", "primary_color_lab", [1, 2, 3, 4]),
    ],
)
def test_keeps_a_color_of_the_wrong_size_apart(entry, field, raw):
    tag = opt.decode(with_main(b"\xa2\x08\x00" + entry))
    assert tag.main == {"material_class": "FFF"}
    assert tag.invalid_main == {field: raw}
    opt.encode(tag.main)


def test_skips_a_chunked_record_before_the_openprinttag_record():
    chunks = b"\xb5\x00\x01x" + b"\x16\x00\x01y"  # TNF 5 chunked, then its last chunk
    tag = opt.decode(opt_image(b"\xa0\xa1\x08\x00", before=chunks))
    assert tag.main == {"material_class": "FFF"}


def test_refuses_a_chunked_openprinttag_record():
    image = bytearray(opt_image(b"\xa0\xa1\x08\x00"))
    image[8] |= 0x20
    with pytest.raises(TagError, match="the OpenPrintTag record at byte 8 is chunked"):
        opt.decode(bytes(image))


def test_takes_the_openprinttag_type_only_with_tnf_2():
    other = bytes([0x14, len(opt.MIME_TYPE), 1]) + opt.MIME_TYPE + b"\x00"  # TNF 4
    tag = opt.decode(opt_image(b"\xa0\xa1\x08\x01", before=other))
    assert tag.main == {"material_class": "SLA"}


@pytest.mark.parametrize(
    ("name", "size"),
    [(f"{n:02}_data.bin", 312) for n in range(1, 6)]
    + [("sample_tag.bin", 304), ("firmware_stub.bin", 304), ("firmware_regression_1.bin", 312)],
)
def test_every_decoded_fixture_encodes(name, size):
    """Their differences from the encoder's output are layout and the 05 double, none a
    value the encoder refuses."""
    tag = opt.decode(fixture(name))
    assert (tag.invalid_main, tag.invalid_aux) == ({}, {})
    image = opt.encode(
        tag.main,
        tag.aux,
        size=size,
        uri=tag.uri,
        unknown_main=tag.unknown_main,
        unknown_aux=tag.unknown_aux,
    )
    assert opt.decode(image).main == tag.main


# Encoding


@pytest.mark.parametrize("name", ["01", "02", "03", "04"])
def test_reencodes_the_reference_fixtures_byte_for_byte(name):
    image = fixture(f"{name}_data.bin")
    tag = opt.decode(image)
    assert opt.encode(tag.main, tag.aux, uri=tag.uri, long_record=True) == image


def test_reencodes_the_station_written_tag_byte_for_byte():
    """The image the Prusa app read on one phone is what the encoder writes for its fields."""
    image = (FIXTURES / "station-written-tag.bin").read_bytes()
    tag = opt.decode(image)
    assert len(image) == 312
    assert opt.encode(tag.main, tag.aux) == image


def test_reencodes_the_sample_tag_byte_for_byte():
    image = fixture("sample_tag.bin")
    tag = opt.decode(image)
    assert opt.encode(tag.main, size=304, long_record=True) == image


def test_reencodes_the_factory_tag_byte_for_byte():
    image = (FIXTURES / "prusament-factory-tag.bin").read_bytes()
    tag = opt.decode(image)
    assert opt.encode(tag.main, tag.aux, uri=tag.uri) == image


def test_reencodes_a_double_as_a_single():
    """Fixture 05 has a double the printer can't read: re-encoded, it's a single, and the
    rest matches."""
    image = fixture("05_data.bin")
    tag = opt.decode(image)
    again = opt.encode(tag.main, unknown_main=tag.unknown_main, long_record=True)
    double = bytes.fromhex("fb4014666666666666")
    single = b"\xfa" + struct.pack(">f", 5.1)
    main = image[46:276].replace(double, single)
    assert again == image[:46] + main.ljust(230, b"\0") + image[276:]
    assert opt.decode(again) == tag


def test_station_tag_round_trip():
    """The D18 layout, with the spool's UUID and the used weight."""
    image = opt.encode(STATION_MAIN, STATION_AUX)
    assert len(image) == 312
    assert image[:4] == b"\xe1\x40\x27\x01"
    assert image[4:11] == bytes.fromhex("03ff011e d21cff".replace(" ", ""))  # short record
    assert image[39:43] == b"\xa1\x02\x18\xdd"
    assert image[294] == 0xFE
    assert image[295:] == bytes(17)
    tagstation._check_image(image, tagstation.SLIX2_BYTES)
    assert tagstation.claimed_size(image) == len(image)

    tag = opt.decode(image)
    assert tag.main == STATION_MAIN
    assert tag.aux == STATION_AUX
    assert tag.uri is None
    assert (tag.size, tag.aux_offset, tag.aux_size) == (312, 260, 34)
    assert tag.aux_offset % 4 == 0
    assert image[tag.aux_offset] == 0xBF
    assert opt.instance_uuid(tag, EXAMPLE_UID) == STATION_MAIN["instance_uuid"]


def test_the_record_is_short_and_the_rest_of_the_tag_is_zeros():
    """The payload stops at 255 bytes, which keeps the record short, and the rest is zeros."""
    image = opt.encode({"material_class": "FFF"})
    assert len(image) == 312
    assert image[:4] == b"\xe1\x40\x27\x01"
    assert image[4:8] == bytes.fromhex("03ff011e")  # 286 bytes of message
    assert image[8:11] == bytes.fromhex("d21cff")  # MB, ME, SR, TNF 2, 28, 255
    assert image[11:39] == opt.MIME_TYPE
    assert image[39:43] == b"\xa1\x02\x18\xdd"  # the aux region at payload byte 221
    tag = opt.decode(image)
    assert tag.aux_offset == 260
    assert tag.aux_offset % 4 == 0
    assert image[294] == 0xFE
    assert image[295:] == bytes(17)
    assert (tag.main, tag.size) == ({"material_class": "FFF"}, 312)


def test_a_uri_record_comes_first_in_the_short_layout():
    image = opt.encode({"material_class": "FFF"}, uri="x:aa")
    assert image[4:8] == bytes.fromhex("03ff0127")  # 295 bytes of message
    assert image[8:12] == bytes.fromhex("91010555")  # the URI record, MB
    assert image[17:20] == bytes.fromhex("521cff")  # ME, SR, TNF 2, 28, 255
    tag = opt.decode(image)
    assert tag.uri == "x:aa"
    assert tag.aux_offset % 4 == 0
    assert image[303] == 0xFE
    assert image[304:] == bytes(8)


@pytest.mark.parametrize("size", [80, 264])
def test_a_payload_under_the_cap_fills_the_tag(size):
    """Nothing changes below 255 bytes: the terminator is the last byte."""
    image = opt.encode({"material_class": "FFF"}, size=size, aux_size=16)
    assert image[-1] == 0xFE
    assert image == opt.encode({"material_class": "FFF"}, size=size, aux_size=16, long_record=True)
    assert opt.decode(image).size == size


def test_a_long_record_fills_the_tag_as_the_reference_does():
    image = opt.encode({"material_class": "FFF"}, long_record=True)
    assert image[4:8] == bytes.fromhex("03ff012f")
    assert image[8:14] == bytes([0xC2, len(opt.MIME_TYPE), 0, 0, 1, 13])
    assert image[-1] == 0xFE
    assert opt.decode(image).main == {"material_class": "FFF"}


def test_writes_an_empty_aux_map():
    image = opt.encode({"material_class": "FFF"})
    tag = opt.decode(image)
    assert image[tag.aux_offset :][:34] == b"\xa0" + b"\0" * 33
    assert image[tag.aux_offset + 34] == 0xFE


def test_writes_maps_in_canonical_order():
    image = opt.encode(
        {"tags": ["glitter"], "gtin": 1, "material_class": "FFF"},
        unknown_main={65535: 0, 63: 0, 12: 0},
        long_record=True,
    )
    # By length, then bytewise: 4, 8, 12, 28, 63, 65535.
    want = "bf 0401 0800 0c00 181c9f17ff 183f00 19ffff00 ff"
    assert image[46:66] == bytes.fromhex(want.replace(" ", ""))


def test_encodes_unknown_keys_of_any_kind():
    unknown = {
        12: [1, -2, None, True, b"\x01", 0.5, 2.0, {"x": [3]}],
        63: {"t": "u", 1: [b"v"]},
    }
    tag = opt.decode(opt.encode({"material_class": "FFF"}, unknown_main=unknown))
    unknown[12][6] = 2
    assert tag.unknown_main == unknown


def test_encodes_a_long_uri():
    uri = "https://example.com/" + "a" * 260
    tag = opt.decode(opt.encode({"material_class": "FFF"}, uri=uri, size=640))
    assert tag.uri == uri


@pytest.mark.parametrize(
    ("uri", "code"),
    [("https://www.x.com/", 0x02), ("http://x", 0x03), ("urn:epc:id:x", 0x1E), ("x:y", 0x00)],
)
def test_uri_uses_the_longest_prefix(uri, code):
    image = opt.encode({"material_class": "FFF"}, uri=uri)
    assert image[8:12] == bytes([0x91, 0x01, len(uri) - len(opt.URI_PREFIXES[code]) + 1]) + b"U"
    assert image[12] == code
    assert opt.decode(image).uri == uri


@pytest.mark.parametrize(
    ("value", "encoded"),
    [
        (1.24, "f93cf6"),  # within 0.001 of a half
        (11.3, "fa4134cccd"),  # isn't, so a single
        (0.2, "f93266"),
        (-27.3, "fac1da6666"),
        (70000.5, "fa4788b840"),  # past a half's range
        (1000.0, "1903e8"),  # whole, so an int
        (-0.0, "00"),
        (1000, "1903e8"),
        (-5, "24"),
        (2**53, "1b0020000000000000"),
        (-(2**53), "3b001fffffffffffff"),
        (float(2**53), "1b0020000000000000"),
    ],
)
def test_encodes_numbers_as_the_reference_does(value, encoded):
    image = opt.encode({"material_class": "FFF", "density": value}, long_record=True)
    want = bytes.fromhex("bf0800181d" + encoded + "ff")
    assert image[46 : 46 + len(want)] == want


@pytest.mark.parametrize(
    "value", [0.1, 1 / 3, math.pi, 1e-7, 123456.789, -12345678.9, 65519.9, 0.0005, 9e15]
)
def test_never_writes_a_double(value):
    main = {
        "material_class": "FFF",
        "density": value,
        "primary_color_lab": [value, value, value],
    }
    image = opt.encode(main, {"consumed_weight": value}, unknown_main={99: value})
    assert b"\xfb" not in image
    tag = opt.decode(image)
    assert math.isclose(tag.main["density"], value, rel_tol=1e-6, abs_tol=1e-3)


@pytest.mark.parametrize(
    ("main", "message"),
    [
        ({}, "needs material_class"),
        ({"material_class": "FFF", "colour": b"abc"}, "no main field named 'colour'"),
        ({"material_class": "FFF", "min_print_temperature": 205.0}, "takes an int, not float"),
        ({"material_class": "FFF", "gtin": True}, "takes an int, not bool"),
        ({"material_class": "FFF", "manufactured_date": "2026"}, "takes an int, not str"),
        ({"material_class": "FFF", "density": "1.24"}, "takes a number, not str"),
        ({"material_class": "FFF", "density": False}, "takes a number, not bool"),
        ({"material_class": "FFF", "density": math.nan}, "not a finite number"),
        ({"material_class": "FFF", "density": math.inf}, "not a finite number"),
        ({"material_class": "FFF", "density": 1e39}, r"beyond the ±2\*\*53"),
        ({"material_class": "FFF", "gtin": 2**64}, "outside 0 to"),
        ({"material_class": "FFF", "brand_name": b"Prusament"}, "takes a str, not bytes"),
        ({"material_class": "FFF", "brand_name": "P" * 32}, "32 bytes in UTF-8, over its 31"),
        ({"material_class": "FFF", "country_of_origin": "éé"}, "4 bytes in UTF-8, over its 2"),
        ({"material_class": "FFF", "primary_color": "3d3e3d"}, "takes 3 or 4 bytes"),
        ({"material_class": "FFF", "primary_color": b"\x01\x02"}, "takes 3 or 4 bytes"),
        ({"material_class": "FFF", "primary_color": b"12345"}, "takes 3 or 4 bytes"),
        ({"material_class": "FFF", "primary_color": [61, 62, 61]}, "takes 3 or 4 bytes"),
        ({"material_class": "FFF", "instance_uuid": str(UUID(int=1))}, "takes a uuid.UUID"),
        ({"material_class": "FFF", "instance_uuid": UUID(int=1).bytes}, "takes a uuid.UUID"),
        ({"material_class": "FDM"}, "material_class' has no item 'FDM'"),
        ({"material_class": "FFF", "material_type": "pla"}, "has no item 'pla'"),
        ({"material_class": -1}, "has no item -1"),
        ({"material_class": "FFF", "tags": "glitter"}, "takes a list, not str"),
        ({"material_class": "FFF", "tags": ["glitter", "sparkly"]}, "has no item 'sparkly'"),
        ({"material_class": "FFF", "tags": ["matte"] * 17}, "has 17 items, over its 16"),
        ({"material_class": "FFF", "certifications": [0] * 9}, "has 9 items, over its 8"),
        ({"material_class": "FFF", "primary_color_lab": [1, 2]}, "takes three numbers"),
        ({"material_class": "FFF", "primary_color_lab": "1 2 3"}, "takes three numbers"),
        ({"material_class": "FFF", "primary_color_lab": [1, 2, "3"]}, "takes a number"),
    ],
)
def test_refuses_bad_main_fields(main, message):
    with pytest.raises(TagError, match=message):
        opt.encode(main)


@pytest.mark.parametrize(
    ("aux", "message"),
    [
        ({"remaining_weight": 1}, "no aux field named 'remaining_weight'"),
        ({"consumed_weight": "1"}, "aux field 'consumed_weight' takes a number"),
        ({"workgroup": "123456789"}, "9 bytes in UTF-8, over its 8"),
    ],
)
def test_refuses_bad_aux_fields(aux, message):
    with pytest.raises(TagError, match=message):
        opt.encode({"material_class": "FFF"}, aux)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"unknown_main": {8: 0}}, "unknown main key 8 is a known field's"),
        ({"unknown_aux": {0: 1}}, "unknown aux key 0 is a known field's"),
        ({"unknown_main": {99: object()}}, "can't be a object"),
        ({"unknown_main": {"a": 0}}, "unknown main key 'a' isn't an unsigned CBOR integer"),
        ({"unknown_main": {-1: 0}}, "unknown main key -1 isn't an unsigned"),
        ({"unknown_main": {2**64: 0}}, "isn't an unsigned CBOR integer"),
        ({"unknown_main": {True: 0}}, "unknown main key True isn't"),
        ({"unknown_aux": {1.5: 0}}, "unknown aux key 1.5 isn't"),
        ({"unknown_aux": {(1,): 0}}, r"unknown aux key \(1,\) isn't"),
        ({"uri": b"https://x"}, "the URI takes a str, not bytes"),
        ({"uri": 5}, "the URI takes a str, not int"),
        ({"unknown_main": {99: math.nan}}, "not a finite number"),
        ({"size": 316}, "size of 316 bytes"),
        ({"size": 2048}, "size of 2048 bytes"),
        ({"size": 0}, "size of 0 bytes"),
        ({"size": 64}, "leaves a payload of 26 bytes"),
        ({"aux_size": 15}, "aux region of 15 bytes is under 16"),
        ({"aux_size": 300}, "no room for a main region beside an aux region of 300 bytes"),
        ({"size": 72}, "72-byte tag's 34-byte payload has no room for a main region"),
        ({"uri": "https://" + "a" * 300}, "leaves a payload of -"),
        ({"unknown_main": {99: 2**64}}, "too large for a CBOR integer"),
    ],
)
def test_refuses_images_it_cannot_lay_out(kwargs, message):
    with pytest.raises(TagError, match=message):
        opt.encode({"material_class": "FFF"}, **kwargs)


def test_refuses_a_main_region_that_does_not_fit():
    main = {"material_class": "FFF", "material_name": "x" * 63}
    with pytest.raises(TagError, match="main region needs 70 bytes and has 43"):
        opt.encode(main, size=104, aux_size=16)


def test_enum_arrays_take_their_most_items():
    main = {"material_class": "FFF", "tags": ["matte"] * 16, "certifications": ["ul_2818"] * 8}
    assert opt.decode(opt.encode(main)).main == main


def test_a_main_region_can_be_full():
    main = {"material_class": "FFF", "material_name": "x" * 36}
    assert opt.decode(opt.encode(main, size=104, aux_size=16)).main == main
    main["material_name"] += "x"
    with pytest.raises(TagError, match="main region needs 44 bytes and has 43"):
        opt.encode(main, size=104, aux_size=16)


def test_an_aux_region_can_be_full():
    aux = {"workgroup": "a" * 8, "storage_location": "b" * 4}
    assert opt.decode(opt.encode({"material_class": "FFF"}, aux, aux_size=16)).aux == aux
    aux["storage_location"] += "b"
    with pytest.raises(TagError, match="aux region needs 19 bytes and has 18"):
        opt.encode({"material_class": "FFF"}, aux, aux_size=16)


def test_a_payload_of_32_bytes_is_enough():
    image = opt.encode({"material_class": "FFF"}, size=80, aux_size=16, uri="x:aaa")
    payload_start = image.index(opt.MIME_TYPE) + len(opt.MIME_TYPE)
    assert image[payload_start - len(opt.MIME_TYPE) - 1] == 32  # the record's length
    assert len(image) - 1 - payload_start == 32
    assert opt.decode(image).main == {"material_class": "FFF"}
    with pytest.raises(TagError, match="leaves a payload of 31 bytes"):
        opt.encode({"material_class": "FFF"}, size=80, aux_size=16, uri="x:aaaa")


def test_a_payload_pushed_under_256_by_the_long_head_keeps_it():
    """At 296 bytes the payload is 256 with a short head, and 253 with the long one."""
    image = opt.encode(STATION_MAIN, STATION_AUX, size=296, long_record=True)
    assert image[8:14] == bytes([0xC2, len(opt.MIME_TYPE), 0, 0, 0, 253])
    tag = opt.decode(image)
    assert (tag.main, tag.aux, tag.size) == (STATION_MAIN, STATION_AUX, 296)


def test_refuses_an_aux_region_that_does_not_fit():
    aux = {"workgroup": "a" * 8, "storage_location": "b" * 8}
    with pytest.raises(TagError, match="aux region needs 22 bytes and has 18"):
        opt.encode({"material_class": "FFF"}, aux, aux_size=16)


@pytest.mark.parametrize("size", range(8, 40, 8))
def test_refuses_a_tag_too_small_for_a_payload(size):
    with pytest.raises(TagError, match=f"a {size}-byte tag leaves a payload of"):
        opt.encode({"material_class": "FFF"}, size=size)


# The ranges Spoolman 0.27.1 and the firmware read, with the last value accepted and the
# first refused on each side.
RANGES = [
    ("gtin", 0, 2**63 - 1),
    ("manufactured_date", 0, 2**63 - 1),
    ("min_print_temperature", -(2**31), 2**31 - 1),
    ("container_width", -(2**31), 2**31 - 1),
]


@pytest.mark.parametrize(("name", "low", "high"), RANGES)
def test_int_fields_take_their_range(name, low, high):
    for value in (low, high):
        assert opt.decode(opt.encode({"material_class": "FFF", name: value})).main[name] == value
    for value in (low - 1, high + 1):
        with pytest.raises(TagError, match=f"field '{name}' is {value}, outside {low} to {high}"):
            opt.encode({"material_class": "FFF", name: value})


@pytest.mark.parametrize("value", [2**53, -(2**53), float(2**53), float(-(2**53))])
def test_number_fields_take_whole_values_up_to_2_53(value):
    tag = opt.decode(opt.encode({"material_class": "FFF", "density": value}))
    assert tag.main["density"] == value


@pytest.mark.parametrize("value", [2**53 + 1, -(2**53) - 1, float(2**53 + 2), 1e300])
def test_number_fields_refuse_whole_values_beyond_2_53(value):
    with pytest.raises(TagError, match=r"'density' is .*, beyond the ±2\*\*53"):
        opt.encode({"material_class": "FFF", "density": value})


def test_enum_items_go_up_to_65535():
    main = {"material_class": "FFF", "material_type": 65535, "tags": [65535]}
    assert opt.decode(opt.encode(main)).main == main
    with pytest.raises(TagError, match="'material_type' has no item 65536"):
        opt.encode({"material_class": "FFF", "material_type": 65536})
    with pytest.raises(TagError, match="'tags' has no item 65536"):
        opt.encode({"material_class": "FFF", "tags": [65536]})


def test_a_main_region_goes_up_to_512_bytes():
    image = opt.encode(
        {"material_class": "FFF"}, size=592, aux_size=20, uri="x:aa", long_record=True
    )
    tag = opt.decode(image)
    payload_start = image.index(opt.MIME_TYPE) + len(opt.MIME_TYPE)
    meta = image[payload_start : payload_start + 5]
    assert meta == b"\xa1\x02\x19\x02\x05"  # aux at payload byte 517
    assert tag.aux_offset - payload_start - len(meta) == 512
    with pytest.raises(TagError, match="the main region would be 513 bytes, over 512"):
        opt.encode({"material_class": "FFF"}, size=584, aux_size=20, long_record=True)


def test_an_aux_region_goes_up_to_512_bytes():
    """The terminator is the image's last byte and the aux region starts on a block, so its
    size is 3 more than a multiple of 4: 511 is the largest, and 515 the next."""
    main = {"material_class": "FFF"}
    image = opt.encode(main, size=600, aux_size=508, long_record=True)
    assert opt.decode(image).aux_size == 511
    with pytest.raises(TagError, match="the aux region would be 515 bytes, over 512"):
        opt.encode(main, size=600, aux_size=512, long_record=True)


# UUIDs


def test_derives_the_specifications_worked_example():
    """01_info.yaml's uuids, from its brand, material, GTIN and tag UID."""
    brand = opt.derive_brand_uuid("Prusament")
    assert brand == UUID("ae5ff34e-298e-50c9-8f77-92a97fb30b09")
    assert opt.derive_material_uuid(brand, "PLA Prusa Galaxy Black") == UUID(
        "1aaca54a-431f-5601-adf5-85dd018f487f"
    )
    assert opt.derive_package_uuid(brand, 8594173675001) == UUID(
        "6e0aece2-1daf-5f2a-ba20-697968ec7d14"
    )
    assert opt.derive_instance_uuid(EXAMPLE_UID) == UUID("bf63e92d-9ca5-53d7-9fab-ffdd0240c585")


def test_derives_the_stubs_instance_uuid_from_its_uid_msb_first():
    uid = STUB_UID_LSB_FIRST[::-1]
    assert opt.derive_instance_uuid(uid) == UUID("bf63e92d-9ca5-53d7-9fab-ffdd0240c585")


@pytest.mark.parametrize(
    "uid",
    [
        "E0-04-01-08-66-2F-6F-BC",
        "e0040108662f6fbc",
        "E0:04:01:08:66:2F:6F:BC",
        "E0 04 01 08 66 2F 6F BC",
        bytes.fromhex("e0040108662f6fbc"),
    ],
)
def test_parses_uids(uid):
    assert opt.parse_uid(uid) == bytes.fromhex("e0040108662f6fbc")


@pytest.mark.parametrize(
    ("uid", "message"),
    [
        (STUB_UID_LSB_FIRST, "isn't an ISO 15693 UID"),
        ("E0-04-01-08-66-2F-6F", "isn't an ISO 15693 UID"),
        ("E0-04-01-08-66-2F-6F-BC-00", "isn't an ISO 15693 UID"),
        ("E0-04-01-08-66-2F-6F-BG", "isn't a UID in hex"),
    ],
)
def test_refuses_bad_uids(uid, message):
    with pytest.raises(TagError, match=message):
        opt.parse_uid(uid)


def test_a_stored_instance_uuid_wins():
    tag = opt.decode(fixture("firmware_regression_1.bin"))
    assert opt.instance_uuid(tag, EXAMPLE_UID) == UUID("4574cbdc-d0d3-5325-a32f-9a3388f6ae6c")
    sample = opt.decode(fixture("sample_tag.bin"))
    assert opt.instance_uuid(sample, EXAMPLE_UID) == SAMPLE["instance_uuid"]


def test_an_absent_instance_uuid_is_derived():
    tag = opt.decode(fixture("01_data.bin"))
    assert opt.instance_uuid(tag, EXAMPLE_UID) == UUID("bf63e92d-9ca5-53d7-9fab-ffdd0240c585")


# Tables


def test_tables_have_unique_keys_and_names():
    for fields in (opt.MAIN_FIELDS, opt.AUX_FIELDS):
        assert len({f.key for f in fields}) == len(fields)
        assert len({f.name for f in fields}) == len(fields)
    assert not {f.key for f in opt.MAIN_FIELDS} & opt.RETIRED_MAIN_KEYS
    for items in opt.ENUMS.values():
        assert len(set(items.values())) == len(items)
    assert [f.name for f in opt.MAIN_FIELDS if f.required] == ["material_class"]
    assert {f.name for f in opt.MAIN_FIELDS if f.type in ("enum", "enum_array")} == set(opt.ENUMS)
    assert opt.URI_PREFIXES[0x04] == "https://" and len(opt.URI_PREFIXES) == 0x24


SPEC = OPT / "spec"


def spec_yaml(name: str) -> list[dict]:
    return yaml.safe_load((SPEC / name).read_text(encoding="utf-8"))


def spec_fields(name: str) -> tuple[dict[int, opt.Field], set[int], dict[str, dict[str, int]]]:
    """A YAML field list as the codec's tables: the fields by key, the retired keys, and
    each enum field's items by name."""
    fields, retired, enums = {}, set(), {}
    for row in spec_yaml(name):
        if row.get("deprecated"):
            retired.add(row["key"])
            continue
        required = row.get("required", False)
        fields[row["key"]] = opt.Field(
            row["key"],
            row["name"],
            row["type"],
            max_length=row.get("max_length"),
            required=required is True,
            recommended=required == "recommended",
        )
        if "items_file" in row:
            name_field = row.get("name_field", "name")
            items = spec_yaml(row["items_file"])
            enums[row["name"]] = {
                str(item[name_field]): item["key"] for item in items if not item.get("deprecated")
            }
    return fields, retired, enums


def test_tables_match_the_specification():
    """Every entry of the copied tables, against the YAML they were copied from."""
    main, retired, enums = spec_fields("main_fields.yaml")
    assert {f.key: f for f in opt.MAIN_FIELDS} == main
    assert retired == opt.RETIRED_MAIN_KEYS
    assert enums == opt.ENUMS
    aux, aux_retired, aux_enums = spec_fields("aux_fields.yaml")
    assert {f.key: f for f in opt.AUX_FIELDS} == aux
    assert (aux_retired, aux_enums) == (set(), {})
