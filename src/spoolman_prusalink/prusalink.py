"""PrusaLink client: reads status, filament and job, and uploads and starts sync jobs."""

from __future__ import annotations

from typing import NamedTuple

import httpx

from .errors import check, http_client, parsing, send
from .models import FilamentReading, Material, ToolReading

# Printer states in which a job file can start, such as the sync job.
IDLE_STATES = frozenset({"IDLE", "FINISHED", "STOPPED"})
BUSY_STATES = frozenset({"PRINTING", "PAUSED", "BUSY", "ATTENTION"})
# States in which a job's usage on a tool with no filament is the print's, not a load's.
# `ATTENTION` is left out: a filament change's reload counts its feed before the type comes
# back. So is `BUSY`: the printer's status shows no job while it's busy, so a state not
# seen with a job holds.
PRINTING_STATES = frozenset({"PRINTING", "PAUSED"})


class PrinterStatus(NamedTuple):
    state: str
    job_id: int | None
    # The printer's job is the bridge's own sync job. Set by `PrinterBridge.read()`,
    # which then reports `job_id` as None.
    sync_job: bool = False


def parse_filament(data: dict) -> FilamentReading:
    tools: dict[int, ToolReading] = {}
    for raw in data.get("tools", []):
        mat = raw.get("material")
        material = (
            None
            if not mat
            else Material(
                name=mat.get("name", ""),
                color=mat.get("color"),
                instance_uuid=mat.get("instance_uuid"),
                nozzle_temperature=int(mat["nozzle_temperature"]),
                preheat_temperature=int(mat["preheat_temperature"]),
                bed_temperature=int(mat["bed_temperature"]),
                material_uuid=mat.get("material_uuid"),
                package_uuid=mat.get("package_uuid"),
            )
        )
        index = int(raw["index"])
        tools[index] = ToolReading(
            index=index,
            extruded=int(raw["extruded"]),
            material=material,
            unload_count=int(raw["unload_count"]),
            extruded_at_unload=raw.get("extruded_at_unload"),
        )
    # Older builds of the fork don't serve `sensors_enabled`, so a missing key is unknown.
    sensors = data.get("sensors_enabled")
    if "sensors_enabled" in data and not isinstance(sensors, bool):
        raise TypeError(f"sensors_enabled is {sensors!r}, not a bool")
    return FilamentReading(boot_id=int(data["boot_id"]), tools=tools, sensors_enabled=sensors)


class NoFilamentEndpoint(Exception):
    """The printer's firmware has no `/api/v1/filament`, or it has no usage counters."""


class PrusaLink:
    """The PrusaLink client. The constructor raises `BadURL` for a URL that can't be used."""

    def __init__(
        self,
        url: str,
        api_key: str,
        *,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = http_client(
            url.rstrip("/"),
            headers={"X-Api-Key": api_key},
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def filament(self) -> FilamentReading:
        resp = await send(self._client, "GET", "/api/v1/filament")
        if resp.status_code == 404:
            raise NoFilamentEndpoint("firmware has no /api/v1/filament")
        check(resp)
        with parsing("the printer's filament"):
            data = resp.json()
            # MINI and MK3.5 firmware report only the loaded material, with no counters.
            # Firmware that reports `extruded` without `unload_count` isn't supported either.
            counters = "boot_id" in data and all(
                "extruded" in t and "unload_count" in t for t in data.get("tools", [])
            )
            if counters:
                return parse_filament(data)
        raise NoFilamentEndpoint("/api/v1/filament has no usage counters")

    async def printer_type(self) -> str | None:
        """Return the printer type code from `GET /api/version`, such as `8.1.0`."""
        resp = await send(self._client, "GET", "/api/version")
        check(resp)
        with parsing("the printer's version"):
            value = resp.json().get("printer")
        return None if value is None else str(value)

    async def job_display_name(self) -> str | None:
        """Return the current job's long file name, or None when no job is running."""
        resp = await send(self._client, "GET", "/api/v1/job")
        if resp.status_code == 204:
            return None
        check(resp)
        with parsing("the printer's job"):
            file = resp.json().get("file") or {}
            return file.get("display_name") or file.get("name")

    async def upload_and_print(self, storage: str, name: str, gcode: str) -> None:
        """Upload a G-code file, overwriting any old copy, and start it as a print.

        The printer refuses with `Busy` (409) unless it's idle or finished.
        """
        resp = await send(
            self._client,
            "PUT",
            f"/api/v1/files/{storage}/{name}",
            content=gcode.encode(),
            headers={"Print-After-Upload": "?1", "Overwrite": "?1", "Content-Type": "text/x.gcode"},
        )
        check(resp)

    async def status(self) -> PrinterStatus:
        """Return the printer state and the current job's id from `GET /api/v1/status`."""
        resp = await send(self._client, "GET", "/api/v1/status")
        check(resp)
        with parsing("the printer's status"):
            data = resp.json()
            state = str(data.get("printer", {}).get("state", "UNKNOWN")).upper()
            job = data.get("job") or {}
            job_id = job.get("id")
            return PrinterStatus(state, None if job_id is None else int(job_id))
