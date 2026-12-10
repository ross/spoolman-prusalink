"""OpenPrintTag codec: decodes a tag image to fields, and encodes fields to a tag image.

An image is what an ISO 15693 tag holds from block 0: a capability container, an NDEF
message whose `application/vnd.openprinttag` record carries the payload, and a terminator.
The payload holds three CBOR maps: meta, main, and aux. The layout and the fields follow
the OpenPrintTag specification at commit `SPEC_COMMIT`.

The decoder is lenient, because real tags vary. The encoder is strict, because a badly
formed tag can upset a printer: it writes the capped short record by default, and with
`long_record` the layout the reference utilities write, with only the value types the
printer's firmware and Spoolman's decoder read.

Everything here is pure: bytes in, values out. It imports nothing else from the bridge.
Whether the printer can set the tag's material name is the caller's check, not the codec's.
"""

from __future__ import annotations

import hashlib
import math
import re
import struct
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import cbor2

# The commit of github.com/prusa3d/OpenPrintTag that the tables below copy, from
# data/*.yaml.
SPEC_COMMIT = "9794821"

MIME_TYPE = b"application/vnd.openprinttag"

# The image the tag station writes (D18 in docs/nfc-tags.md): the factory tag's size, and
# the aux region the reference initializer allocates with --aux-region=32.
DEFAULT_SIZE = 312
DEFAULT_AUX_SIZE = 32

# The longest payload of an NDEF record in the short form.
SHORT_RECORD_PAYLOAD = 0xFF
# The firmware reads no payload shorter than this.
MIN_PAYLOAD = 32
# The printer writes `consumed_weight` to the aux region, which needs room to grow.
MIN_AUX_SIZE = 16
# The specification's largest region, and the size of the firmware's region buffer.
MAX_REGION = 512
# The ranges the encoder writes: what the firmware and Spoolman 0.27.1's decoder read.
INT_RANGE = (-(2**31), 2**31 - 1)  # an int field, read as an int32
UINT63_RANGE = (0, 2**63 - 1)  # the GTIN and the timestamps
MAX_WHOLE_NUMBER = 2**53  # the largest whole value a number field carries exactly
MAX_ENUM_ITEM = 0xFFFF


class TagError(ValueError):
    """An image that isn't a readable OpenPrintTag, or fields that mustn't be encoded."""


@dataclass(frozen=True)
class Field:
    """One field of a region, as the specification's YAML lists it."""

    key: int
    name: str
    # uuid, int, number, string, enum, enum_array, timestamp, color_rgba or color_lab.
    type: str
    # For a string, the most UTF-8 bytes; for an enum array, the most items.
    max_length: int | None = None
    required: bool = False
    recommended: bool = False


MAIN_FIELDS = (
    Field(0, "instance_uuid", "uuid"),
    Field(1, "package_uuid", "uuid"),
    Field(2, "material_uuid", "uuid"),
    Field(3, "brand_uuid", "uuid"),
    Field(4, "gtin", "int", recommended=True),
    Field(5, "brand_specific_instance_id", "string", max_length=16),
    Field(6, "brand_specific_package_id", "string", max_length=16),
    Field(7, "brand_specific_material_id", "string", max_length=16),
    Field(8, "material_class", "enum", required=True),
    Field(9, "material_type", "enum", recommended=True),
    Field(10, "material_name", "string", max_length=63, recommended=True),
    Field(52, "material_abbreviation", "string", max_length=7),
    Field(11, "brand_name", "string", max_length=31, recommended=True),
    Field(13, "write_protection", "enum"),
    Field(14, "manufactured_date", "timestamp", recommended=True),
    Field(55, "country_of_origin", "string", max_length=2),
    Field(15, "expiration_date", "timestamp"),
    Field(16, "nominal_netto_full_weight", "number", recommended=True),
    Field(17, "actual_netto_full_weight", "number", recommended=True),
    Field(53, "nominal_full_length", "number", recommended=True),
    Field(54, "actual_full_length", "number", recommended=True),
    Field(18, "empty_container_weight", "number", recommended=True),
    Field(19, "primary_color", "color_rgba", recommended=True),
    Field(59, "primary_color_lab", "color_lab"),
    Field(60, "primary_color_ral", "string", max_length=16),
    Field(20, "secondary_color_0", "color_rgba"),
    Field(21, "secondary_color_1", "color_rgba"),
    Field(22, "secondary_color_2", "color_rgba"),
    Field(23, "secondary_color_3", "color_rgba"),
    Field(24, "secondary_color_4", "color_rgba"),
    Field(27, "transmission_distance", "number"),
    Field(28, "tags", "enum_array", max_length=16, recommended=True),
    Field(56, "certifications", "enum_array", max_length=8),
    Field(29, "density", "number", recommended=True),
    Field(30, "filament_diameter", "number"),
    Field(31, "hardness_shore_a", "int"),
    Field(32, "hardness_shore_d", "int"),
    Field(33, "min_nozzle_diameter", "number"),
    Field(34, "min_print_temperature", "int", recommended=True),
    Field(35, "max_print_temperature", "int", recommended=True),
    Field(36, "preheat_temperature", "int", recommended=True),
    Field(37, "min_bed_temperature", "int", recommended=True),
    Field(38, "max_bed_temperature", "int", recommended=True),
    Field(39, "min_chamber_temperature", "int"),
    Field(40, "max_chamber_temperature", "int"),
    Field(41, "chamber_temperature", "int"),
    Field(42, "container_width", "int"),
    Field(43, "container_outer_diameter", "int"),
    Field(44, "container_inner_diameter", "int"),
    Field(45, "container_hole_diameter", "int"),
    Field(46, "viscosity_18c", "number"),
    Field(47, "viscosity_25c", "number"),
    Field(48, "viscosity_40c", "number"),
    Field(49, "viscosity_60c", "number"),
    Field(50, "container_volumetric_capacity", "number"),
    Field(51, "cure_wavelength", "int"),
    Field(57, "drying_temperature", "int"),
    Field(58, "drying_time", "int"),
)

# Main keys the specification retired. They're never reused, and they decode as unknown
# keys. Key 63 is the first unused one.
RETIRED_MAIN_KEYS = frozenset({12, 25, 26, 61, 62})

AUX_FIELDS = (
    Field(0, "consumed_weight", "number"),
    Field(1, "workgroup", "string", max_length=8),
    Field(2, "general_purpose_range_user", "string", max_length=8),
    Field(3, "last_stir_time", "timestamp"),
    Field(4, "storage_location", "string", max_length=8),
    Field(5, "purchase_time", "timestamp"),
    Field(6, "purchase_price", "number"),
    Field(7, "purchase_currency", "string", max_length=3),
)

MATERIAL_CLASSES = {"FFF": 0, "SLA": 1}

# By abbreviation, which the specification uses as the item's name.
MATERIAL_TYPES = {
    "PLA": 0,
    "PETG": 1,
    "TPU": 2,
    "ABS": 3,
    "ASA": 4,
    "PC": 5,
    "PCTG": 6,
    "PP": 7,
    "PA6": 8,
    "PA11": 9,
    "PA12": 10,
    "PA612": 42,
    "PA66": 11,
    "CPE": 12,
    "TPE": 13,
    "HIPS": 14,
    "PHA": 15,
    "PET": 16,
    "PEI": 17,
    "PBT": 18,
    "PVB": 19,
    "PVA": 20,
    "PEKK": 21,
    "PEEK": 22,
    "BVOH": 23,
    "TPC": 24,
    "PPS": 25,
    "PPSU": 26,
    "PVC": 27,
    "PEBA": 28,
    "PVDF": 29,
    "PPA": 30,
    "PCL": 31,
    "PES": 32,
    "PMMA": 33,
    "POM": 34,
    "PPE": 35,
    "PS": 36,
    "PSU": 37,
    "TPI": 38,
    "SBS": 39,
    "OBC": 40,
    "EVA": 41,
}

TAGS = {
    "filtration_recommended": 0,
    "biocompatible": 1,
    "home_compostable": 61,
    "industrially_compostable": 62,
    "bio_based": 63,
    "antibacterial": 2,
    "air_filtering": 3,
    "abrasive": 4,
    "foaming": 5,
    "castable": 67,
    "self_extinguishing": 6,
    "paramagnetic": 7,
    "radiation_shielding": 8,
    "high_temperature": 9,
    "high_speed": 71,
    "uv_resistant": 73,
    "esd_safe": 10,
    "conductive": 11,
    "emi_shielding": 70,
    "blend": 12,
    "water_soluble": 13,
    "ipa_soluble": 14,
    "limonene_soluble": 15,
    "acetone_soluble": 74,
    "low_outgassing": 64,
    "matte": 16,
    "silk": 17,
    # 18 is retired, and decodes as the number.
    "translucent": 19,
    "transparent": 20,
    "without_pigments": 65,
    "iridescent": 21,
    "pearlescent": 22,
    "glitter": 23,
    "glow_in_the_dark": 24,
    "neon": 25,
    "illuminescent_color_change": 26,
    "temperature_color_change": 27,
    "gradual_color_change": 28,
    "coextruded": 29,
    "contains_carbon": 30,
    "contains_carbon_fiber": 31,
    "contains_carbon_nano_tubes": 32,
    "contains_graphene": 72,
    "contains_glass": 33,
    "contains_glass_fiber": 34,
    "contains_kevlar": 35,
    "contains_ptfe": 68,
    "contains_stone": 36,
    "contains_magnetite": 37,
    "contains_organic_material": 38,
    "contains_cork": 39,
    "contains_wax": 40,
    "contains_wood": 41,
    "contains_algae": 66,
    "contains_bamboo": 42,
    "contains_pine": 43,
    "contains_ceramic": 44,
    "contains_boron_carbide": 45,
    "contains_metal": 46,
    "contains_bronze": 47,
    "contains_iron": 48,
    "contains_steel": 49,
    "contains_silver": 50,
    "contains_copper": 51,
    "contains_aluminium": 52,
    "contains_brass": 53,
    "contains_tungsten": 54,
    "imitates_wood": 55,
    "imitates_metal": 56,
    "imitates_marble": 57,
    "imitates_stone": 58,
    "lithophane": 59,
    "recycled": 60,
    "limited_edition": 69,
}

CERTIFICATIONS = {"ul_2818": 0, "ul_94_v0": 1, "ul_2904": 2}

WRITE_PROTECTIONS = {"no": 0, "irreversible": 1, "protect_page_unlockable": 2}

# Each enum field's items, by name.
ENUMS: dict[str, dict[str, int]] = {
    "material_class": MATERIAL_CLASSES,
    "material_type": MATERIAL_TYPES,
    "write_protection": WRITE_PROTECTIONS,
    "tags": TAGS,
    "certifications": CERTIFICATIONS,
}
_ENUM_NAMES = {name: {v: k for k, v in items.items()} for name, items in ENUMS.items()}

_MAIN_BY_KEY = {f.key: f for f in MAIN_FIELDS}
_MAIN_BY_NAME = {f.name: f for f in MAIN_FIELDS}
_AUX_BY_KEY = {f.key: f for f in AUX_FIELDS}
_AUX_BY_NAME = {f.name: f for f in AUX_FIELDS}

# The NFC Forum URI record's prefix codes.
URI_PREFIXES = (
    "",
    "http://www.",
    "https://www.",
    "http://",
    "https://",
    "tel:",
    "mailto:",
    "ftp://anonymous:anonymous@",
    "ftp://ftp.",
    "ftps://",
    "sftp://",
    "smb://",
    "nfs://",
    "ftp://",
    "dav://",
    "news:",
    "telnet://",
    "imap:",
    "rtsp://",
    "urn:",
    "pop:",
    "sip:",
    "sips:",
    "tftp:",
    "btspp://",
    "btl2cap://",
    "btgoep://",
    "tcpobex://",
    "irdaobex://",
    "file://",
    "urn:epc:id:",
    "urn:epc:tag:",
    "urn:epc:pat:",
    "urn:epc:raw:",
    "urn:epc:",
    "urn:nfc:",
)

# UUIDv5 namespaces for the derived UUIDs.
BRAND_NAMESPACE = uuid.UUID("5269dfb7-1559-440a-85be-aba5f3eff2d2")
MATERIAL_NAMESPACE = uuid.UUID("616fc86d-7d99-4953-96c7-46d2836b9be9")
PACKAGE_NAMESPACE = uuid.UUID("6f7d485e-db8d-4979-904e-a231cd6602b2")
INSTANCE_NAMESPACE = uuid.UUID("31062f81-b5bd-4f86-a5f8-46367e841508")


@dataclass(frozen=True)
class Tag:
    """A decoded image.

    Fields are by name, with enum items as their names and an item the table doesn't
    know as its number. UUIDs are `uuid.UUID`, colors bytes, timestamps ints, and numbers
    ints, or floats rounded to three decimals as the reference utilities read them. A key
    the table doesn't know is kept in `unknown_main` or `unknown_aux` with its value. A
    known field whose value has the wrong type, which the printer ignores, is left out of
    `main` or `aux` and kept in `invalid_main` or `invalid_aux` by name, with its value.
    """

    main: dict[str, Any]
    aux: dict[str, Any] = field(default_factory=dict)
    unknown_main: dict[Any, Any] = field(default_factory=dict)
    unknown_aux: dict[Any, Any] = field(default_factory=dict)
    invalid_main: dict[str, Any] = field(default_factory=dict)
    invalid_aux: dict[str, Any] = field(default_factory=dict)
    # The URI of an NDEF URI record before the OpenPrintTag record, if there is one.
    uri: str | None = None
    # The tag size in bytes that the capability container claims.
    size: int = 0
    # The aux region's offset in the image and its size, or None with no aux region.
    aux_offset: int | None = None
    aux_size: int | None = None


# Decoding


def decode(image: bytes) -> Tag:
    """Decode a tag image from block 0. Raises TagError naming what's wrong and where."""
    image = bytes(image)
    if len(image) < 4 or image[0] != 0xE1:
        raise TagError("the image doesn't start with a capability container (0xE1)")
    message, message_offset = _ndef_message(image)
    payload, payload_offset, uri = _records(message, message_offset)
    regions = _regions(payload)
    main_start, main_end = regions["main"]
    main = _region_map(payload, main_start, main_end, "main")
    fields, unknown, invalid = _read_fields(main, _MAIN_BY_KEY)
    aux_fields: dict[str, Any] = {}
    aux_unknown: dict[Any, Any] = {}
    aux_invalid: dict[str, Any] = {}
    aux_offset = aux_size = None
    if "aux" in regions:
        aux_start, aux_end = regions["aux"]
        aux = _region_map(payload, aux_start, aux_end, "aux")
        aux_fields, aux_unknown, aux_invalid = _read_fields(aux, _AUX_BY_KEY)
        aux_offset, aux_size = payload_offset + aux_start, aux_end - aux_start
    return Tag(
        main=fields,
        aux=aux_fields,
        unknown_main=unknown,
        unknown_aux=aux_unknown,
        invalid_main=invalid,
        invalid_aux=aux_invalid,
        uri=uri,
        size=image[2] * 8,
        aux_offset=aux_offset,
        aux_size=aux_size,
    )


def _ndef_message(image: bytes) -> tuple[bytes, int]:
    """The NDEF message TLV's value and its offset in the image."""
    pos = 4
    while pos < len(image):
        tag = image[pos]
        if tag == 0xFE:
            break
        if tag == 0x00:  # a NULL TLV has no length
            pos += 1
            continue
        if pos + 2 > len(image):
            break
        length, pos = image[pos + 1], pos + 2
        if length == 0xFF:
            if pos + 2 > len(image):
                break
            length, pos = int.from_bytes(image[pos : pos + 2], "big"), pos + 2
        if pos + length > len(image):
            raise TagError(f"the TLV at byte {pos} runs past the image's {len(image)} bytes")
        if tag == 0x03:
            return image[pos : pos + length], pos
        pos += length
    raise TagError("the image has no NDEF message TLV")


def _records(message: bytes, offset: int) -> tuple[bytes, int, str | None]:
    """The OpenPrintTag record's payload, its offset in the image, and any URI."""
    pos = 0
    uri = None
    while pos < len(message):
        start = pos
        header = message[pos]
        long_length = not header & 0x10
        has_id = bool(header & 0x08)
        head = 2 + (4 if long_length else 1) + has_id
        if pos + head > len(message):
            raise TagError(f"the NDEF record at byte {offset + start} is cut off")
        type_length = message[pos + 1]
        if long_length:
            length = int.from_bytes(message[pos + 2 : pos + 6], "big")
        else:
            length = message[pos + 2]
        id_length = message[pos + head - 1] if has_id else 0
        pos += head
        record_type = message[pos : pos + type_length]
        pos += type_length + id_length
        payload = message[pos : pos + length]
        pos += length
        if pos > len(message):
            raise TagError(f"the NDEF record at byte {offset + start} runs past the message")
        tnf = header & 0x07
        if tnf == 0x02 and record_type == MIME_TYPE:
            # The firmware skips another chunked record, but not a chunked OpenPrintTag.
            if header & 0x20:
                raise TagError(f"the OpenPrintTag record at byte {offset + start} is chunked")
            return payload, offset + pos - length, uri
        if tnf == 0x01 and record_type == b"U" and payload:
            prefix = URI_PREFIXES[payload[0]] if payload[0] < len(URI_PREFIXES) else ""
            uri = prefix + payload[1:].decode("utf-8", errors="replace")
        if header & 0x40:
            break
    raise TagError("the NDEF message has no application/vnd.openprinttag record")


def _regions(payload: bytes) -> dict[str, tuple[int, int]]:
    """Each region's start and end in the payload."""
    meta_end = _item_end(payload, 0, len(payload), "the meta region")
    meta = _loads(payload[:meta_end], "the meta region")
    if not isinstance(meta, dict):
        raise TagError("the meta region isn't a CBOR map")
    # Only integer keys count: CBOR's false and 0.0 aren't key 0, though Python's dict
    # lookup would match them.
    values: dict[int, int] = {}
    for key, value in meta.items():
        if type(key) is int and key in (0, 1, 2, 3):
            if not _is_int(value):
                raise TagError(f"meta key {key} is {value!r}, not an offset or a size")
            # The firmware reads 0 as unset: a main region right after the meta, no aux
            # region, or a size that runs to the next region.
            if value:
                values[key] = value
    main_offset = values.get(0, meta_end)
    aux_offset = values.get(2)
    stops = sorted({main_offset, len(payload), aux_offset} - {None})

    def region(name: str, offset: int, size: int | None) -> tuple[int, int]:
        if size is None:
            size = next((s for s in stops if s > offset), offset) - offset
        if offset < 0 or size <= 0 or offset + size > len(payload):
            raise TagError(
                f"the {name} region (offset {offset}, size {size}) is outside the "
                f"{len(payload)}-byte payload"
            )
        return offset, offset + size

    regions = {"main": region("main", main_offset, values.get(1))}
    if aux_offset is not None:
        regions["aux"] = region("aux", aux_offset, values.get(3))
    return regions


def _region_map(payload: bytes, start: int, end: int, name: str) -> dict:
    what = f"the {name} region"
    value = _loads(payload[start : _item_end(payload, start, end, what)], what)
    if not isinstance(value, dict):
        raise TagError(f"{what} isn't a CBOR map")
    return value


def _loads(data: bytes, what: str) -> Any:
    try:
        return cbor2.loads(data)
    except cbor2.CBORDecodeError as e:
        raise TagError(f"{what} holds CBOR that doesn't decode: {e}") from e


_MAX_DEPTH = 16


def _item_end(data: bytes, pos: int, stop: int, what: str, depth: int = 0) -> int:
    """Where the CBOR item at `pos` ends, reading no further than `stop`.

    It walks the item's structure without building values, so cbor2 only ever sees one
    whole item. A semantic tag is refused: no OpenPrintTag field uses one, and Spoolman's
    decoder fails a tag that has one.
    """
    if depth > _MAX_DEPTH:
        raise TagError(f"{what} nests CBOR deeper than {_MAX_DEPTH} levels")
    if pos >= stop:
        raise TagError(f"{what} ends inside a CBOR item")
    head = data[pos]
    major, info = head >> 5, head & 0x1F
    if major == 6:
        raise TagError(f"{what} has a CBOR semantic tag at payload byte {pos}")
    if info in (28, 29, 30) or (info == 31 and major in (0, 1, 7)):
        raise TagError(f"{what} has a malformed CBOR item at payload byte {pos}")
    pos += 1
    if info == 31:
        while pos < stop and data[pos] != 0xFF:
            if major in (2, 3) and (data[pos] >> 5 != major or data[pos] & 0x1F == 31):
                raise TagError(f"{what} has a malformed CBOR string chunk at payload byte {pos}")
            pos = _item_end(data, pos, stop, what, depth + 1)
            if major == 5:
                pos = _item_end(data, pos, stop, what, depth + 1)
        if pos >= stop:
            raise TagError(f"{what} ends inside a CBOR item")
        return pos + 1
    if info < 24:
        argument = info
    else:
        size = 1 << (info - 24)
        if pos + size > stop:
            raise TagError(f"{what} ends inside a CBOR item")
        argument = int.from_bytes(data[pos : pos + size], "big")
        pos += size
    if major in (2, 3):
        pos += argument
        if pos > stop:
            raise TagError(f"{what} ends inside a CBOR item")
    elif major in (4, 5):
        for _ in range(argument * (2 if major == 5 else 1)):
            pos = _item_end(data, pos, stop, what, depth + 1)
    return pos


def _read_fields(raw: dict, table: dict[int, Field]) -> tuple[dict, dict, dict]:
    """A region's fields by name, its unknown keys, and its known fields of the wrong type."""
    fields: dict[str, Any] = {}
    unknown: dict[Any, Any] = {}
    invalid: dict[str, Any] = {}
    for key, value in raw.items():
        f = table.get(key) if type(key) is int else None
        if f is None:
            unknown[key] = value
        elif (read := _read_value(f, value)) is _INVALID:
            invalid[f.name] = value
        else:
            fields[f.name] = read
    return fields, unknown, invalid


# What `_read_value` returns for a value of the wrong type.
_INVALID = object()


def _read_value(f: Field, value: Any) -> Any:
    kind = f.type
    if kind == "uuid" and isinstance(value, bytes) and len(value) == 16:
        return uuid.UUID(bytes=value)
    if kind in ("int", "timestamp") and _is_int(value):
        return value
    if kind == "number" and _is_number(value):
        return _round(value)
    if kind == "string" and isinstance(value, str):
        return value
    if kind == "color_rgba" and isinstance(value, bytes) and len(value) in (3, 4):
        return value
    if kind == "enum" and _is_int(value):
        return _ENUM_NAMES[f.name].get(value, value)
    if kind == "enum_array" and isinstance(value, list) and all(map(_is_int, value)):
        return [_ENUM_NAMES[f.name].get(v, v) for v in value]
    if kind == "color_lab" and _is_lab(value):
        return [_round(v) for v in value]
    return _INVALID


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return _is_int(value) or isinstance(value, float)


def _is_lab(value: Any) -> bool:
    return isinstance(value, list) and len(value) == 3 and all(map(_is_number, value))


def _round(value: int | float) -> int | float:
    if isinstance(value, int):
        return value
    return int(value) if value.is_integer() else round(value, 3)


# Encoding


def encode(
    main: Mapping[str, Any],
    aux: Mapping[str, Any] | None = None,
    *,
    size: int = DEFAULT_SIZE,
    aux_size: int = DEFAULT_AUX_SIZE,
    uri: str | None = None,
    unknown_main: Mapping[Any, Any] | None = None,
    unknown_aux: Mapping[Any, Any] | None = None,
    long_record: bool = False,
) -> bytes:
    """Encode fields to a tag image of `size` bytes.

    The record payload is at most 255 bytes, so the record has the short form, which the
    Prusa app on one Android phone read where it refused the long form. The image is padded
    with zeros after the terminator up to `size`. `long_record` lets the payload fill the
    tag, in the long form, which is how the reference utilities lay it out.

    The aux region gets `aux_size` bytes, plus up to 3 so that it starts on a 4-byte block,
    and always exists: the printer writes `consumed_weight` there. A `uri` adds an NDEF URI
    record before the OpenPrintTag record. `unknown_main` and `unknown_aux` carry keys the
    tables don't know, such as a decoded tag's, by key; a key must be an unsigned integer.
    Raises TagError for anything it refuses: a value of the wrong type, size or range,
    naming the field, no `material_class`, or an image that can't hold the fields.
    """
    if "material_class" not in main:
        raise TagError("the main region needs material_class")
    if size % 8 or not 8 <= size <= 255 * 8:
        raise TagError(f"a tag size of {size} bytes can't be written in the capability container")
    if aux_size < MIN_AUX_SIZE:
        raise TagError(f"an aux region of {aux_size} bytes is under {MIN_AUX_SIZE}")
    main_map = _map(_entries(main, unknown_main, _MAIN_BY_NAME, "main"))
    aux_entries = _entries(aux or {}, unknown_aux, _AUX_BY_NAME, "aux")
    aux_map = _map(aux_entries) if aux_entries else b"\xa0"

    # Space left for the NDEF message after the container, the TLV head, and the terminator.
    message_length = size - 4 - 2 - 1
    if message_length > 0xFE:
        message_length -= 2
        tlv = b"\x03\xff" + message_length.to_bytes(2, "big")
    else:
        tlv = bytes([0x03, message_length])
    if uri is not None and not isinstance(uri, str):
        raise TagError(f"the URI takes a str, not {type(uri).__name__}")
    records = _uri_record(uri) if uri is not None else b""
    flags = 0x40 | 0x02 | (0x00 if records else 0x80)  # ME, TNF 2, and MB if it's first
    payload_size = message_length - len(records) - 3 - len(MIME_TYPE)
    if payload_size < MIN_PAYLOAD:
        raise TagError(f"a {size}-byte tag leaves a payload of {payload_size} bytes")
    if payload_size > SHORT_RECORD_PAYLOAD:
        if long_record:
            payload_size -= 3
            record_head = bytes([flags, len(MIME_TYPE)]) + payload_size.to_bytes(4, "big")
        else:
            # The Prusa app on one phone refused a record in the long form, probably because
            # the payload is over 255 bytes, so the payload stops there and the rest of the
            # tag stays empty.
            payload_size = SHORT_RECORD_PAYLOAD
            message_length = len(records) + 3 + len(MIME_TYPE) + payload_size
            tlv = b"\x03\xff" + message_length.to_bytes(2, "big")
            record_head = bytes([flags | 0x10, len(MIME_TYPE), payload_size])
    else:
        record_head = bytes([flags | 0x10, len(MIME_TYPE), payload_size])
    payload_start = 4 + len(tlv) + len(records) + len(record_head) + len(MIME_TYPE)

    # The aux region starts on a block boundary of the whole image, not of the payload.
    aux_offset = payload_size - aux_size
    aux_offset -= (payload_start + aux_offset) % 4
    meta = b"\xa1\x02" + cbor2.dumps(aux_offset)
    main_room = aux_offset - len(meta)
    aux_room = payload_size - aux_offset
    if main_room <= 0:
        raise TagError(
            f"a {size}-byte tag's {payload_size}-byte payload has no room for a main region "
            f"beside an aux region of {aux_size} bytes"
        )
    for name, room in (("main", main_room), ("aux", aux_room)):
        if room > MAX_REGION:
            raise TagError(f"the {name} region would be {room} bytes, over {MAX_REGION}")
    if len(main_map) > main_room:
        raise TagError(f"the main region needs {len(main_map)} bytes and has {main_room}")
    if len(aux_map) > aux_room:
        raise TagError(f"the aux region needs {len(aux_map)} bytes and has {aux_room}")
    payload = (meta + main_map).ljust(aux_offset, b"\0") + aux_map.ljust(aux_room, b"\0")
    image = b"\xe1\x40" + bytes([size // 8, 0x01]) + tlv + records + record_head + MIME_TYPE
    return (image + payload + b"\xfe").ljust(size, b"\0")


def _uri_record(uri: str) -> bytes:
    code = max(
        (i for i, p in enumerate(URI_PREFIXES) if uri.startswith(p)),
        key=lambda i: len(URI_PREFIXES[i]),
    )
    payload = bytes([code]) + uri[len(URI_PREFIXES[code]) :].encode("utf-8")
    if len(payload) > 0xFF:
        return b"\x81\x01" + len(payload).to_bytes(4, "big") + b"U" + payload
    return bytes([0x91, 0x01, len(payload)]) + b"U" + payload


def _entries(
    fields: Mapping[str, Any],
    unknown: Mapping[Any, Any] | None,
    table: dict[str, Field],
    region: str,
) -> list[tuple[bytes, bytes]]:
    entries = []
    for name, value in fields.items():
        f = table.get(name)
        if f is None:
            raise TagError(f"there's no {region} field named {name!r}")
        entries.append((cbor2.dumps(f.key), _field_value(f, value, region)))
    keys = {f.key for f in table.values()}
    for key, value in (unknown or {}).items():
        if not _is_int(key) or not 0 <= key < 2**64:
            raise TagError(f"unknown {region} key {key!r} isn't an unsigned CBOR integer")
        if key in keys:
            raise TagError(f"unknown {region} key {key} is a known field's; give it by name")
        entries.append((_int(key), _value(value)))
    return entries


def _field_value(f: Field, value: Any, region: str) -> bytes:
    where = f"{region} field {f.name!r}"
    kind = f.type
    if kind == "string":
        if not isinstance(value, str):
            raise TagError(f"{where} takes a str, not {type(value).__name__}")
        length = len(value.encode("utf-8"))
        if length > (f.max_length or 0):
            raise TagError(f"{where} is {length} bytes in UTF-8, over its {f.max_length}")
        return cbor2.dumps(value)
    if kind in ("int", "timestamp"):
        if not _is_int(value):
            raise TagError(f"{where} takes an int, not {type(value).__name__}")
        low, high = UINT63_RANGE if kind == "timestamp" or f.name == "gtin" else INT_RANGE
        if not low <= value <= high:
            raise TagError(f"{where} is {value}, outside {low} to {high}")
        return _int(value)
    if kind == "number":
        return _number(value, where)
    if kind == "uuid":
        if not isinstance(value, uuid.UUID):
            raise TagError(f"{where} takes a uuid.UUID, not {type(value).__name__}")
        return cbor2.dumps(value.bytes)
    if kind == "color_rgba":
        if not isinstance(value, bytes) or len(value) not in (3, 4):
            raise TagError(f"{where} takes 3 or 4 bytes, not {value!r}")
        return cbor2.dumps(value)
    if kind == "color_lab":
        if not isinstance(value, list | tuple) or len(value) != 3:
            raise TagError(f"{where} takes three numbers, not {value!r}")
        return b"\x83" + b"".join(_number(v, where) for v in value)
    if kind == "enum":
        return _int(_enum_item(f, value, where))
    if not isinstance(value, list | tuple):
        raise TagError(f"{where} takes a list, not {type(value).__name__}")
    if len(value) > (f.max_length or 0):
        raise TagError(f"{where} has {len(value)} items, over its {f.max_length}")
    return b"\x9f" + b"".join(_int(_enum_item(f, v, where)) for v in value) + b"\xff"


def _enum_item(f: Field, value: Any, where: str) -> int:
    """An enum item's number. A number passes as it is, for an item the table lacks."""
    if _is_int(value) and 0 <= value <= MAX_ENUM_ITEM:
        return value
    items = ENUMS[f.name]
    if isinstance(value, str) and value in items:
        return items[value]
    raise TagError(f"{where} has no item {value!r}")


def _number(value: Any, where: str) -> bytes:
    """A number as the reference utilities write it, and never as a double, which the
    printer's firmware doesn't read: a whole value as an int, a half-precision float when
    it's within 0.001 of the value, and a single otherwise."""
    if not _is_number(value):
        raise TagError(f"{where} takes a number, not {type(value).__name__}")
    if isinstance(value, float) and not math.isfinite(value):
        raise TagError(f"{where} is {value}, not a finite number")
    # Every float this large is whole, so the check also bounds the floats.
    if abs(value) > MAX_WHOLE_NUMBER:
        raise TagError(f"{where} is {value}, beyond the ±2**53 a number field holds")
    if isinstance(value, int) or value.is_integer():
        return _int(int(value))
    try:
        half = struct.pack(">e", value)
        if abs(struct.unpack(">e", half)[0] - value) < 0.001:
            return b"\xf9" + half
    except OverflowError:
        pass
    return b"\xfa" + struct.pack(">f", value)


def _int(value: int) -> bytes:
    # cbor2 writes a larger int as a bignum, which is a semantic tag.
    if not -(2**64) <= value < 2**64:
        raise TagError(f"{value} is too large for a CBOR integer")
    return cbor2.dumps(value)


def _value(value: Any) -> bytes:
    """Any value an unknown key can hold, with containers indefinite as in the main map."""
    if value is None or isinstance(value, bool | str | bytes):
        return cbor2.dumps(value)
    if isinstance(value, int):
        return _int(value)
    if isinstance(value, float):
        return _number(value, "an unknown key's value")
    if isinstance(value, list | tuple):
        return b"\x9f" + b"".join(_value(v) for v in value) + b"\xff"
    if isinstance(value, Mapping):
        return _map([(_value(k), _value(v)) for k, v in value.items()])
    raise TagError(f"an unknown key's value can't be a {type(value).__name__}")


def _map(entries: Iterable[tuple[bytes, bytes]]) -> bytes:
    """An indefinite map, its keys in canonical order: shorter encodings first."""
    ordered = sorted(entries, key=lambda e: (len(e[0]), e[0]))
    return b"\xbf" + b"".join(k + v for k, v in ordered) + b"\xff"


# UUIDs


def parse_uid(uid: str | bytes) -> bytes:
    """A chip's 8-byte UID, the 0xE0 byte first, from bytes or from text such as the tag
    station's `E0-04-01-...`."""
    if isinstance(uid, str):
        text = re.sub(r"[-:\s]", "", uid)
        try:
            uid = bytes.fromhex(text)
        except ValueError:
            raise TagError(f"{uid!r} isn't a UID in hex") from None
    if len(uid) != 8 or uid[0] != 0xE0:
        raise TagError(f"{uid.hex()} isn't an ISO 15693 UID: 8 bytes, 0xE0 first")
    return bytes(uid)


def _uuid5(namespace: uuid.UUID, name: bytes) -> uuid.UUID:
    # uuid.uuid5 takes a bytes name only from Python 3.12.
    digest = hashlib.sha1(namespace.bytes + name, usedforsecurity=False).digest()
    return uuid.UUID(bytes=digest[:16], version=5)


def derive_brand_uuid(brand_name: str) -> uuid.UUID:
    return _uuid5(BRAND_NAMESPACE, brand_name.encode("utf-8"))


def derive_material_uuid(brand: uuid.UUID, material_name: str) -> uuid.UUID:
    return _uuid5(MATERIAL_NAMESPACE, brand.bytes + material_name.encode("utf-8"))


def derive_package_uuid(brand: uuid.UUID, gtin: int) -> uuid.UUID:
    return _uuid5(PACKAGE_NAMESPACE, brand.bytes + str(gtin).encode("utf-8"))


def derive_instance_uuid(uid: str | bytes) -> uuid.UUID:
    """The instance UUID the printer derives from a chip's UID."""
    return _uuid5(INSTANCE_NAMESPACE, parse_uid(uid))


def instance_uuid(tag: Tag, uid: str | bytes) -> uuid.UUID:
    """A decoded tag's instance UUID: the one it stores, or else the one its chip's UID
    derives."""
    stored = tag.main.get("instance_uuid")
    return stored if stored is not None else derive_instance_uuid(uid)
