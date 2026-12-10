"""Spoolman client: reads spools, charges usage, moves spools and sets extra fields.

It also has the Spoolman calls of the tag station's steps: a spool's detail, Spoolman's
version, the used weight, and the tag routes, which Spoolman has from 0.27.0.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from .errors import Busy, NotFound, Rejected, check, http_client, parsing, send
from .models import Spool, SpoolDetail

# How a tag scan names its sender. Spoolman registers a reader for each scan and may
# announce it, so every scan gives the same ones.
READER_ID = "spoolman-prusalink"
READER_NAME = "Tag station"
TAG_FORMAT = "openprinttag"


class FieldTypeError(Rejected):
    """A spool extra field's key exists in Spoolman with another type."""


class TagsUnsupported(Rejected):
    """Spoolman has no tag routes: it's older than 0.27.0.

    It's a 404 like `NotFound`, but not one of its kind, so `except NotFound` catches
    only a spool that doesn't exist.
    """


class TagTaken(Rejected):
    """Another spool or a filament holds the tag's UID. One of `spool_id` and
    `filament_id` names it, as Spoolman's answer does."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        summary: str | None = None,
        *,
        spool_id: int | None = None,
        filament_id: int | None = None,
    ) -> None:
        super().__init__(message, status, summary)
        self.spool_id = spool_id
        self.filament_id = filament_id


@dataclass(frozen=True)
class ScanAnswer:
    """What Spoolman made of a tag scan."""

    uid: str  # The chip's UID as Spoolman normalizes it: uppercase hex, no separators.
    spool_id: int | None  # The spool the UID is linked to.
    filament_id: int | None  # The filament the UID is linked to.
    # Whether Spoolman created a spool for the tag. None when Spoolman is older than
    # 0.27.1, which ignores `create` and doesn't say.
    created: bool | None
    # Whether Spoolman decoded the payload. A create that Spoolman refuses also reads as not
    # decoded.
    decoded: bool


def _extra_str(extra: dict | None, key: str | None) -> str | None:
    """Decode a text extra field. Spoolman stores extra values JSON-encoded."""
    if not key or not extra or key not in extra:
        return None
    try:
        value = json.loads(extra[key])
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, str) and value else None


def _extra_true(extra: dict | None, key: str | None) -> bool:
    """Whether a boolean extra field is ticked. Spoolman stores it as JSON `true`."""
    if not key or not extra or key not in extra:
        return False
    try:
        return json.loads(extra[key]) is True
    except (TypeError, ValueError):
        return False


def _timestamp(value: object) -> datetime | None:
    """Parse a Spoolman timestamp such as `2026-11-07T01:47:16Z`, read as UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_spool(
    data: dict,
    uuid_field: str | None = None,
    flag_field: str | None = None,
    claim_field: str | None = None,
) -> Spool:
    filament = data.get("filament") or {}
    vendor = (filament.get("vendor") or {}).get("name")
    name = filament.get("name") or filament.get("material") or f"spool {data['id']}"
    if vendor:
        name = f"{vendor} {name}"
    # Spoolman clamps its own remaining_weight at 0, so work it out from used_weight,
    # which it doesn't. The net weight is the spool's initial weight, else the filament's.
    net = data.get("initial_weight")
    if net is None:
        net = filament.get("weight")
    used = data.get("used_weight")
    return Spool(
        id=int(data["id"]),
        location=data.get("location") or None,
        name=name,
        material=filament.get("material"),
        color_hex=filament.get("color_hex"),
        diameter=filament.get("diameter"),
        density=filament.get("density"),
        instance_uuid=_extra_str(data.get("extra"), uuid_field),
        flag=_extra_str(data.get("extra"), flag_field),
        extruder_temp=filament.get("settings_extruder_temp"),
        bed_temp=filament.get("settings_bed_temp"),
        remaining_weight=None if net is None or used is None else net - used,
        net_weight=net,
        used_weight=used,
        archived=bool(data.get("archived", False)),
        claim=_extra_true(data.get("extra"), claim_field),
        last_used=_timestamp(data.get("last_used")),
    )


def parse_detail(
    data: dict,
    uuid_field: str | None = None,
    flag_field: str | None = None,
    claim_field: str | None = None,
) -> SpoolDetail:
    filament = data.get("filament") or {}
    vendor = filament.get("vendor") or {}
    tare = next(
        (
            w
            for w in (
                data.get("spool_weight"),
                filament.get("spool_weight"),
                vendor.get("empty_spool_weight"),
            )
            if w is not None
        ),
        None,
    )
    hexes = filament.get("multi_color_hexes") or ""
    article = filament.get("article_number")
    return SpoolDetail(
        spool=parse_spool(data, uuid_field, flag_field, claim_field),
        vendor=vendor.get("name") or None,
        filament_name=filament.get("name") or None,
        article_number=None if article is None else str(article),
        filament_weight=filament.get("weight"),
        initial_weight=data.get("initial_weight"),
        tare=tare,
        multi_color_hexes=tuple(h.strip() for h in hexes.split(",") if h.strip()),
        tag_uids=tuple(t["uid"] for t in data.get("tags") or ()),
    )


def normalize_uid(uid: str) -> str:
    """A chip's UID as Spoolman stores it: uppercase hex, with no separators."""
    return re.sub(r"[\s:_.-]", "", uid).upper()


def _holds(data: object, uid: str) -> bool:
    """Whether a spool or filament from Spoolman's answer has the tag `uid`."""
    return isinstance(data, dict) and any(
        isinstance(t, dict) and t.get("uid") == uid for t in data.get("tags") or ()
    )


def with_uuid(spools: Iterable[Spool], value: str) -> list[Spool]:
    """The spools whose instance UUID is `value`, ignoring case."""
    return [s for s in spools if (s.instance_uuid or "").lower() == value.lower()]


def _version(text: object) -> tuple[int, ...] | None:
    """Spoolman's version, such as `0.27.1`, as numbers. None for `unknown`."""
    match = re.match(r"v?(\d+(?:\.\d+)*)", text) if isinstance(text, str) else None
    return tuple(int(n) for n in match.group(1).split(".")) if match else None


def _check_tag_answer(resp: httpx.Response) -> None:
    """`check` for the tag routes, which tells a Spoolman without them from a missing
    spool, and names who holds a UID that's taken."""
    try:
        check(resp)
    except NotFound as e:
        # FastAPI's answer for a route it doesn't have. Spoolman's own 404, for a spool
        # that doesn't exist, has a `message` instead.
        if _body(resp).get("detail") == "Not Found":
            raise TagsUnsupported(str(e), e.status, e.summary) from e
        raise
    except Busy as e:
        body = _body(resp)
        raise TagTaken(
            str(e),
            e.status,
            e.summary,
            spool_id=_id(body.get("spool_id")),
            filament_id=_id(body.get("filament_id")),
        ) from e


def _body(resp: httpx.Response) -> dict:
    """An error answer's JSON object, or an empty one."""
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _id(value: object, strict: bool = False) -> int | None:
    """An ID from an answer, or None. With `strict`, a value that's neither raises."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if strict and value is not None:
        raise TypeError(f"{value!r} isn't an ID")
    return None


class Spoolman:
    """The Spoolman client. The constructor raises `BadURL` for a URL that can't be used."""

    def __init__(
        self,
        url: str,
        *,
        uuid_field: str | None = None,
        flag_field: str | None = None,
        claim_field: str | None = None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._uuid_field = uuid_field
        self._flag_field = flag_field
        self._claim_field = claim_field
        self._client = http_client(url.rstrip("/"), timeout=timeout, transport=transport)

    @property
    def uuid_field(self) -> str | None:
        """The extra field that holds a spool's instance UUID, if the client has one."""
        return self._uuid_field

    async def aclose(self) -> None:
        await self._client.aclose()

    async def spools(self, archived: bool = False) -> list[Spool]:
        """Return every non-archived spool, or with `archived`, every spool.

        The bridge reads the full list rather than filtering by location: Spoolman's
        location filter matches partial text, and a location rename sends no websocket
        events, so a full read is the only reliable reconcile.
        """
        params = {"allow_archived": "true"} if archived else None
        resp = await send(self._client, "GET", "/api/v1/spool", params=params)
        check(resp)
        with parsing("Spoolman's spool list"):
            return [self._parse(s) for s in resp.json()]

    async def spool(self, spool_id: int) -> Spool | None:
        """Return one spool, archived or not, or None if it doesn't exist (404)."""
        resp = await send(self._client, "GET", f"/api/v1/spool/{spool_id}")
        if resp.status_code == 404:
            return None
        check(resp)
        with parsing(f"spool {spool_id}"):
            return self._parse(resp.json())

    def _parse(self, data: dict) -> Spool:
        return parse_spool(data, self._uuid_field, self._flag_field, self._claim_field)

    async def detail(self, spool_id: int) -> SpoolDetail | None:
        """Return one spool with what a tag needs, or None if it doesn't exist (404)."""
        resp = await send(self._client, "GET", f"/api/v1/spool/{spool_id}")
        if resp.status_code == 404:
            return None
        check(resp)
        with parsing(f"spool {spool_id}"):
            return parse_detail(resp.json(), self._uuid_field, self._flag_field, self._claim_field)

    async def spools_with_uuid(self, value: str) -> list[Spool]:
        """Return every spool whose instance UUID is `value`, archived spools included.

        Needs the client's `uuid_field`.
        """
        if not self._uuid_field:
            raise ValueError("the Spoolman client has no uuid_field to look UUIDs up in")
        return with_uuid(await self.spools(archived=True), value)

    async def version(self) -> tuple[int, ...] | None:
        """Return Spoolman's version, such as (0, 27, 1), or None if it doesn't know it."""
        resp = await send(self._client, "GET", "/api/v1/info")
        check(resp)
        with parsing("Spoolman's info"):
            return _version(resp.json()["version"])

    async def set_used_weight(self, spool_id: int, grams: float) -> None:
        """Set a spool's used weight."""
        resp = await send(
            self._client, "PATCH", f"/api/v1/spool/{spool_id}", json={"used_weight": grams}
        )
        check(resp)

    async def tag_holder(self, uid: str) -> tuple[int | None, int | None]:
        """Return the spool and the filament that the tag `uid` is linked to, either or both
        None. The spool may be archived.

        A Spoolman older than 0.27.0 has no tags, and ignores the filter, so it lists every
        spool and filament and none matches.
        """
        normal = normalize_uid(uid)
        found: list[int | None] = []
        for path, params in (
            ("/api/v1/spool", {"tag": uid, "allow_archived": "true"}),
            ("/api/v1/filament", {"tag": uid}),
        ):
            resp = await send(self._client, "GET", path, params=params)
            check(resp)
            with parsing(f"Spoolman's {path.rsplit('/', 1)[1]}s with tag {uid}"):
                found.append(next((int(d["id"]) for d in resp.json() if _holds(d, normal)), None))
        return found[0], found[1]

    async def link_tag(self, spool_id: int, uid: str, tag_format: str | None = None) -> str:
        """Link a chip's UID to a spool as a Spoolman tag. Returns the UID as Spoolman
        normalizes it. Linking it to the same spool again changes nothing, except that a
        different format replaces the stored one.

        Raises `TagTaken` if another spool or a filament holds the UID, `NotFound` if the
        spool doesn't exist, and `TagsUnsupported` on a Spoolman older than 0.27.0.
        """
        body = {"uid": uid} if tag_format is None else {"uid": uid, "format": tag_format}
        resp = await send(self._client, "POST", f"/api/v1/spool/{spool_id}/tag", json=body)
        _check_tag_answer(resp)
        with parsing(f"spool {spool_id}'s tag"):
            return str(resp.json()["uid"])

    async def scan_tag(self, uid: str, image: bytes, *, create: bool = False) -> ScanAnswer:
        """Send an OpenPrintTag image to Spoolman's scan route, as the tag station's scan.

        With `create`, Spoolman 0.27.1 and later creates a vendor, a filament and a spool
        for a tag whose UID is linked to nothing, and links the UID to the spool. Raises
        `TagsUnsupported` on a Spoolman older than 0.27.0.
        """
        body: dict = {
            "uid": uid,
            "reader_id": READER_ID,
            "name": READER_NAME,
            "format": TAG_FORMAT,
            "payload_b64": base64.b64encode(image).decode("ascii"),
        }
        if create:
            body["create"] = True
        resp = await send(self._client, "POST", "/api/v1/tag/scan", json=body)
        _check_tag_answer(resp)
        with parsing("Spoolman's tag scan"):
            data = resp.json()
            created = data.get("created")
            if created is not None and not isinstance(created, bool):
                raise TypeError(f"created is {created!r}, not a bool")
            return ScanAnswer(
                uid=str(data["uid"]),
                spool_id=_id(data.get("matched_spool_id"), strict=True),
                filament_id=_id(data.get("matched_filament_id"), strict=True),
                created=created,
                decoded=data.get("decoded") is not None,
            )

    async def use_length(self, spool_id: int, mm: float) -> float | None:
        """Charge (or, with a negative value, refund) filament length.

        Returns the spool's used weight after the charge, if Spoolman reports one.
        """
        # A generous timeout: a charge Spoolman applies after a timeout is sent again.
        resp = await send(
            self._client,
            "PUT",
            f"/api/v1/spool/{spool_id}/use",
            json={"use_length": mm},
            timeout=30.0,
        )
        check(resp)
        try:
            used = resp.json().get("used_weight")
        except (ValueError, AttributeError):
            return None
        return float(used) if isinstance(used, int | float) else None

    async def ensure_field(self, key: str, name: str, field_type: str = "text") -> None:
        """Register a spool extra field of `field_type`, unless it already exists."""
        resp = await send(self._client, "GET", "/api/v1/field/spool")
        check(resp)
        with parsing("Spoolman's spool fields"):
            types = {f.get("key"): f.get("field_type") for f in resp.json()}
        if key in types:
            if types[key] != field_type:
                raise FieldTypeError(
                    f"spool extra field {key!r} exists but isn't a {field_type} field"
                )
            return
        resp = await send(
            self._client,
            "POST",
            f"/api/v1/field/spool/{key}",
            json={"name": name, "field_type": field_type},
        )
        check(resp)

    async def set_location(self, spool_id: int, location: str | None) -> None:
        """Move a spool. None (or "") leaves it with no location."""
        resp = await send(
            self._client, "PATCH", f"/api/v1/spool/{spool_id}", json={"location": location or None}
        )
        check(resp)

    async def set_extra(self, spool_id: int, key: str, value: object) -> None:
        """Set an extra field to a JSON value, or delete it with None."""
        resp = await send(
            self._client,
            "PATCH",
            f"/api/v1/spool/{spool_id}",
            json={"extra": {key: None if value is None else json.dumps(value)}},
        )
        check(resp)
