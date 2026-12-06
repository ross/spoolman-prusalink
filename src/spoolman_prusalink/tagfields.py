"""A spool's tag fields: what the tag station writes to a tag for a spool in Spoolman.

`tag_fields` maps a spool to the main and aux fields that `openprinttag.encode` takes. It
refuses a spool that lacks a field the printer needs, and names every such field at once,
so they can be fixed in Spoolman in one pass. It never makes up a value Spoolman lacks,
except the temperatures, which come from `printer_sync.temperatures()`: the material's
preset when Spoolman has none, and a preheat the preset or the bridge's default gives.
See "What a tag must carry" in docs/nfc-tags.md.

The poll loop mustn't import this module: `openprinttag` needs `cbor2`, which the
`station` extra installs and the image doesn't.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from . import openprinttag as opt
from .models import SpoolDetail
from .printer_sync import (
    HT_IDLER_DOOR,
    NAME_LIMIT,
    PRESET_ALIASES,
    PRESETS,
    CannotSync,
    temperatures,
)

# The fields' limits in the specification, in UTF-8 bytes.
BRAND_LIMIT = 31
MATERIAL_NAME_LIMIT = 63
# What the printer takes as a filament's name.
_PRINTER_NAME = re.compile(rf"[A-Za-z0-9_-]{{1,{NAME_LIMIT}}}")
_NAME_RULE = f"1 to {NAME_LIMIT} letters, digits, _ or -"
# Every name the firmware loads with a preset's parameters.
_FIRMWARE_NAMES = frozenset(PRESETS) | frozenset(PRESET_ALIASES) | HT_IDLER_DOOR
# Every color after the primary goes in one of these.
_SECONDARY_COLORS = 5


class CannotTag(ValueError):
    """A spool lacks what its tag needs. `problems` says what each is and how to fix it."""

    def __init__(self, spool_id: int, problems: list[str]) -> None:
        self.spool_id = spool_id
        self.problems = tuple(problems)
        super().__init__(f"spool {spool_id} can't be written to a tag: " + "; ".join(problems))


def tag_fields(
    detail: SpoolDetail, instance_uuid: uuid.UUID
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the main and aux fields of the tag for `detail`'s spool.

    The temperatures are those the bridge writes to a printer for a menu load, and a
    material that's a printer preset is written in the preset's spelling, so a tag load and
    a menu load give the printer the same filament. Raises `CannotTag` naming every field
    that's missing or can't be written. `openprinttag.encode` can still refuse a value out
    of the codec's range, such as an absurd weight, with a `TagError`.
    """
    spool = detail.spool
    problems: list[str] = []
    main: dict[str, Any] = {"material_class": "FFF", "instance_uuid": instance_uuid}

    # The firmware derives the brand, material and package UUIDs from the names and the
    # GTIN, so a name is never shortened to fit.
    if not detail.vendor:
        problems.append("it has no vendor; set the filament's vendor in Spoolman")
    elif _too_long(detail.vendor, BRAND_LIMIT):
        problems.append(
            f"its vendor's name, {detail.vendor!r}, is over the tag's {BRAND_LIMIT} bytes; "
            "shorten it in Spoolman"
        )
    else:
        main["brand_name"] = detail.vendor

    gtin = _gtin(detail.article_number)
    if gtin is not None:
        main["gtin"] = gtin
    if detail.filament_name and _too_long(detail.filament_name, MATERIAL_NAME_LIMIT):
        problems.append(
            f"its filament's name, {detail.filament_name!r}, is over the tag's "
            f"{MATERIAL_NAME_LIMIT} bytes; shorten it in Spoolman"
        )
    elif detail.filament_name:
        main["material_name"] = detail.filament_name
    elif gtin is None:
        problems.append(
            "its filament has no name and no article number that's a GTIN; set the "
            "filament's name in Spoolman"
        )

    material = spool.material
    if not material:
        problems.append(
            f"its filament has no material; set one in Spoolman, {_NAME_RULE}, which the "
            "printer takes as the filament's name"
        )
    elif not _PRINTER_NAME.fullmatch(material):
        problems.append(
            f"its filament's material, {material!r}, isn't {_NAME_RULE}, which the printer "
            "needs for the filament's name; change it in Spoolman"
        )
    else:
        # The firmware matches preset names, and the TPU alias, exactly and in upper case. A
        # material in another case would load from the tag without its preset. That
        # includes PPS and PPA, which the bridge's own presets leave out: only their
        # presets ask for the HT idler door, and no tag field does.
        if material.upper() in _FIRMWARE_NAMES:
            material = material.upper()
        main["material_abbreviation"] = material
        if material.upper() in opt.MATERIAL_TYPES:
            main["material_type"] = material.upper()

    try:
        temps = temperatures(spool)
    except CannotSync:
        problems.append(
            "its material isn't a printer preset and its filament lacks a temperature; set "
            "the filament's extruder and bed temperatures in Spoolman"
        )
    else:
        main["min_print_temperature"] = main["max_print_temperature"] = temps.nozzle
        main["min_bed_temperature"] = main["max_bed_temperature"] = temps.bed
        main["preheat_temperature"] = temps.preheat

    colors = _colors(spool.color_hex, detail.multi_color_hexes)
    if colors:
        main["primary_color"] = colors[0]
        for index, color in enumerate(colors[1 : 1 + _SECONDARY_COLORS]):
            main[f"secondary_color_{index}"] = color
    else:
        problems.append("its filament has no color; set the filament's color in Spoolman")

    if _positive(detail.filament_weight):
        main["nominal_netto_full_weight"] = detail.filament_weight
    if _positive(detail.initial_weight):
        main["actual_netto_full_weight"] = detail.initial_weight
    if not (_positive(detail.filament_weight) or _positive(detail.initial_weight)):
        problems.append(
            "it has no weight of filament; set the filament's weight or the spool's initial "
            "weight in Spoolman"
        )
    if detail.tare is not None:
        main["empty_container_weight"] = detail.tare
    main["density"] = spool.density
    main["filament_diameter"] = spool.diameter

    if problems:
        raise CannotTag(spool.id, problems)
    # The tag's consumed weight starts as Spoolman's used weight (D6).
    aux = {} if spool.used_weight is None else {"consumed_weight": spool.used_weight}
    return main, aux


def _too_long(text: str, limit: int) -> bool:
    return len(text.encode("utf-8")) > limit


def _gtin(article_number: str | None) -> int | None:
    """The article number as a GTIN, if it's all digits and fits the tag's field."""
    if not article_number or not re.fullmatch(r"[0-9]+", article_number):
        return None
    value = int(article_number)
    low, high = opt.UINT63_RANGE
    return value if low <= value <= high else None


def _positive(weight: float | None) -> bool:
    return weight is not None and weight > 0


def _colors(color_hex: str | None, multi: tuple[str, ...]) -> list[bytes]:
    """The filament's colors as RGB bytes, its color first, each once. A value that isn't
    six hex digits, after an optional `#` and before any alpha, is left out."""
    colors: list[bytes] = []
    for text in (color_hex, *multi):
        value = (text or "").strip().lstrip("#")[:6]
        if re.fullmatch(r"[0-9A-Fa-f]{6}", value):
            rgb = bytes.fromhex(value)
            if rgb not in colors:
                colors.append(rgb)
    return colors
