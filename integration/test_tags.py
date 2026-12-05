"""Tag images that Spoolman's OpenPrintTag decoder reads: docs/scenarios.md row M8.

Each test posts an image to `POST /api/v1/tag/scan` without `create`, so Spoolman decodes
it and stores nothing, and compares the fields Spoolman returns with the codec's.
"""

from __future__ import annotations

import base64
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from spoolman_prusalink import openprinttag as opt

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
FACTORY_TAG = FIXTURES / "prusament-factory-tag.bin"

# The UID in the OpenPrintTag specification's worked example, the 0xE0 byte first.
UID = "E0-04-01-08-66-2F-6F-BC"

STATION_MAIN = {
    "instance_uuid": uuid.UUID("0c6b9a4e-58b4-4d39-9d0e-3c6f0e0b2a17"),
    "material_class": "FFF",
    "material_type": "PETG",
    "material_name": "PETG Galaxy Black",
    "brand_name": "Prusament",
    "gtin": 8594173675100,
    "primary_color": bytes.fromhex("3d3e3d"),
    "nominal_netto_full_weight": 1000,
    "actual_netto_full_weight": 1012.5,
    "empty_container_weight": 280,
    "density": 1.27,
    "filament_diameter": 2.85,
    "min_print_temperature": 240,
    "max_print_temperature": 260,
    "preheat_temperature": 170,
    "min_bed_temperature": 70,
    "max_bed_temperature": 90,
    "tags": ["glitter"],
}
STATION_AUX = {"consumed_weight": 123.4}


def scan(spoolman_url: str, image: bytes, uid: str) -> dict[str, Any]:
    body = {
        "uid": uid,
        "format": "openprinttag",
        "payload_b64": base64.b64encode(image).decode("ascii"),
    }
    response = httpx.post(f"{spoolman_url}/api/v1/tag/scan", json=body, timeout=30.0)
    response.raise_for_status()
    decoded = response.json()["decoded"]
    assert decoded is not None, "Spoolman didn't decode the image"
    return decoded


def number(value: float | None) -> Any:
    """A number as Spoolman reports it: the float the tag holds, which a half or a single
    float doesn't hold exactly."""
    return None if value is None else pytest.approx(value, abs=1e-3)


def spoolman_view(main: dict[str, Any], aux: dict[str, Any], instance: uuid.UUID) -> dict:
    """The fields Spoolman's decoder reports for a tag with these fields. It leaves out a
    field the tag doesn't have."""
    color = main.get("primary_color")
    view = {
        "material_class": main["material_class"],
        "material": main.get("material_type"),
        "name": main.get("material_name"),
        "vendor_name": main.get("brand_name"),
        "article_number": str(main["gtin"]) if "gtin" in main else None,
        "color_hex": color[:3].hex() if color else None,
        "diameter": number(main.get("filament_diameter", 1.75)),
        "density": number(main.get("density")),
        "weight": number(main.get("nominal_netto_full_weight")),
        "initial_weight": number(main.get("actual_netto_full_weight")),
        "spool_weight": number(main.get("empty_container_weight")),
        "used_weight": number(aux.get("consumed_weight")),
        "extruder_temp": main.get("max_print_temperature"),
        "bed_temp": main.get("max_bed_temperature"),
        "instance_uuid": str(instance),
    }
    return {k: v for k, v in view.items() if v is not None}


def test_m8_spoolman_reads_an_encoded_tag(spoolman_url):
    """A tag as the station writes it: each field Spoolman reports is what the codec was given."""
    image = opt.encode(STATION_MAIN, STATION_AUX)
    decoded = scan(spoolman_url, image, UID)
    assert decoded == spoolman_view(STATION_MAIN, STATION_AUX, STATION_MAIN["instance_uuid"])


def test_m8_spoolman_reads_the_factory_tag_as_the_codec_does(spoolman_url):
    """The factory tag: Spoolman reads it as the codec does, with the same UUID from a given UID."""
    image = FACTORY_TAG.read_bytes()
    tag = opt.decode(image)
    decoded = scan(spoolman_url, image, UID)
    assert decoded == spoolman_view(tag.main, tag.aux, opt.instance_uuid(tag, UID))
    assert decoded["instance_uuid"] == str(opt.derive_instance_uuid(UID))
