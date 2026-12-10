"""Configuration from a TOML file, with secrets from the environment."""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .errors import BadURL, check_url

# The name of the printer in the single-printer config form, which has no name of its own.
DEFAULT_PRINTER_NAME = "default"
_NAME_PATTERN = r"[A-Za-z0-9_.-]{1,64}"
# Seconds the printer must stay idle before a sync job runs. After a power cut the printer
# reads idle for a moment before it resumes the print, and a job started there drops the
# print (P12): a positive delay holds the job past that window.
SYNC_DELAY = 30.0


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class PrinterConfig:
    """One printer: how to reach it, its tools, how to charge its usage, and how to write
    to it."""

    # Keys the printer's state and appears in ledger records, so it must stay stable.
    name: str
    url: str
    api_key: str
    # Tool index -> exact Spoolman location name.
    tools: dict[int, str]
    # Where the sync job is uploaded, and its file name (overwritten each time).
    sync_storage: str = "usb"
    sync_file: str = "spoolman-sync.gcode"
    # Multiplier applied to the printer's extruded length before charging.
    length_factor: float = 1.0
    # Whether a printer/spool mismatch (drift) is written as a flag.
    flag_drift: bool = True
    # Write the spool to the printer after a swap or unload, once the printer is idle.
    printer_sync: bool = True
    # Seconds the printer must stay idle before the sync job runs; 0 runs it at once.
    sync_delay: float = SYNC_DELAY
    # Also overwrite drift (a mismatch with no swap or unload to explain it).
    sync_drift: bool = False


@dataclass(frozen=True)
class Config:
    spoolman_url: str
    printers: tuple[PrinterConfig, ...]
    db_file: Path = Path("/data/bridge.db")
    poll_printing: float = 30.0
    poll_idle: float = 60.0
    # Spool extra field that holds the OpenPrintTag instance UUID; None disables it.
    uuid_field: str | None = "instance_uuid"
    # Where an evicted spool goes; "" means no location.
    eviction_location: str = ""
    # Spool extra field (type text) the bridge writes flags to; None disables flags.
    flag_field: str | None = "bridge_flag"
    # Spool extra field (type boolean) the user ticks to claim a spool is in a tool;
    # None disables claims.
    claim_field: str | None = "bridge_claim"


def _bool(table: dict, key: str, default: bool, name: str) -> bool:
    """Return a TOML boolean. A string such as "false" is an error, not true."""
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be true or false, got {value!r}")
    return value


def _str(table: dict, key: str, default: str, name: str) -> str:
    """Return a TOML string. Anything else is an error, not str() of it."""
    value = table.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string, got {value!r}")
    return value


def _finite(value: int | float) -> bool:
    """Whether a number fits a float and isn't NaN or infinity.

    A comparison, not math.isfinite, which overflows on an int too large for a float.
    """
    return -sys.float_info.max <= value <= sys.float_info.max


def _number(
    table: dict,
    key: str,
    default: float,
    name: str,
    *,
    above: float | None = None,
    at_least: float | None = None,
) -> float:
    """Return a finite TOML number as a float, greater than `above` or at least `at_least`
    when set. A bool is an error, not 0 or 1."""
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"{name} must be a number, got {value!r}")
    if not _finite(value):
        raise ConfigError(f"{name} must be a finite number, got {value!r}")
    if above is not None and value <= above:
        raise ConfigError(f"{name} must be greater than {above:g}, got {value!r}")
    if at_least is not None and value < at_least:
        raise ConfigError(f"{name} must be {at_least:g} or more, got {value!r}")
    return float(value)


def _table(raw: dict, key: str) -> dict:
    value = raw.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{key}] must be a table")
    return value


def _tools(entries: object, what: str, prefix: str = "") -> dict[int, str]:
    """Parse `[[tools]]` entries: each maps a tool index to a Spoolman location.

    `prefix` names the printer in errors when the entries belong to a listed printer.
    """
    tools: dict[int, str] = {}
    where = f"{prefix}: " if prefix else ""
    if not isinstance(entries, list):
        raise ConfigError(f"{where}tools must be {what} entries")
    for entry in entries:
        if not isinstance(entry, dict) or "index" not in entry or "location" not in entry:
            raise ConfigError(f"{where}each {what} entry needs an index and a location")
        index = entry["index"]
        location = _str(entry, "location", "", f"{where}tool location")
        if isinstance(index, bool) or not isinstance(index, int):
            raise ConfigError(f"{where}tool index must be an integer, got {index!r}")
        if index in tools:
            raise ConfigError(f"{where}tool {index} is configured twice")
        if location in tools.values():
            raise ConfigError(f"{where}location {location!r} is mapped to more than one tool")
        tools[index] = location
    return tools


def _checked_url(url: str, setting: str) -> str:
    """Return `url`, or raise a `ConfigError` that names `setting` if no client can use it."""
    try:
        check_url(url)
    except BadURL as e:
        raise ConfigError(f"{setting} isn't a valid url: {e}") from e
    return url


def _url_key(url: str, prefix: str) -> str:
    """Normalize a printer URL for comparing two entries: scheme and host case, the default
    port, and a trailing slash don't make a different printer."""
    try:
        parts = urlsplit(url.strip())
        # Raises for some URLs httpx accepts, such as a port with a sign or a stray bracket.
        port = parts.port
    except ValueError as e:
        raise ConfigError(f"{prefix}.url isn't a valid url: {e}") from e
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    if ":" in host:  # IPv6 keeps its brackets, so the port stays apart from the address.
        host = f"[{host}]"
    if port is None or (scheme, port) in (("http", 80), ("https", 443)):
        netloc = host
    else:
        netloc = f"{host}:{port}"
    return f"{scheme}://{netloc}{parts.path.rstrip('/')}"


def _printer_settings(table: dict, prefix: str) -> dict:
    """Parse the settings every printer form shares: charging and writes to the printer."""
    sync_file = _str(table, "sync_file", "spoolman-sync.gcode", f"{prefix}.sync_file")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.gcode", sync_file):
        raise ConfigError(f"{prefix}.sync_file must be a plain .gcode file name, got {sync_file!r}")
    length_factor = _number(table, "length_factor", 1.0, f"{prefix}.length_factor")
    if not 0 < length_factor <= 2:
        raise ConfigError(f"{prefix}.length_factor must be in (0, 2], got {length_factor}")
    return {
        "sync_storage": _str(table, "sync_storage", "usb", f"{prefix}.sync_storage"),
        "sync_file": sync_file,
        "length_factor": length_factor,
        "flag_drift": _bool(table, "flag_drift", True, f"{prefix}.flag_drift"),
        "printer_sync": _bool(table, "printer_sync", True, f"{prefix}.printer_sync"),
        "sync_delay": _number(table, "sync_delay", SYNC_DELAY, f"{prefix}.sync_delay", at_least=0),
        "sync_drift": _bool(table, "sync_drift", False, f"{prefix}.sync_drift"),
    }


def _name(table: dict, prefix: str, default: str) -> str:
    name = _str(table, "name", default, f"{prefix}.name")
    if not re.fullmatch(_NAME_PATTERN, name):
        raise ConfigError(f"{prefix}.name must match {_NAME_PATTERN}, got {name!r}")
    return name


def _api_key_from_file(table: dict, prefix: str, env: dict[str, str]) -> str:
    """Return the key from `api_key_env`, else `api_key`, else ""."""
    key = _str(table, "api_key", "", f"{prefix}.api_key")
    key_env = _str(table, "api_key_env", "", f"{prefix}.api_key_env")
    if key and key_env:
        raise ConfigError(f"set {prefix}.api_key or {prefix}.api_key_env, not both")
    if key_env:
        if not env.get(key_env):
            raise ConfigError(f"{prefix}.api_key_env names {key_env}, which isn't set")
        return env[key_env]
    return key


def _single_identity(env: dict[str, str], file_api_key: str, file_url: str) -> tuple[str, str]:
    """Return the `[printer]` form's API key and URL, with the environment on top."""
    api_key = env.get("PRUSALINK_API_KEY") or file_api_key
    if not api_key:
        raise ConfigError("set PRUSALINK_API_KEY or printer.api_key")
    url = env.get("PRUSALINK_URL") or file_url
    if not url:
        raise ConfigError("set printer.url or PRUSALINK_URL")
    return api_key, url


def _single_printer(raw: dict, env: dict[str, str]) -> PrinterConfig:
    """Parse the `[printer]` and `[[tools]]` form, with the environment on top."""
    printer = _table(raw, "printer")
    # Check the file's values even when the environment overrides them.
    api_key, url = _single_identity(
        env,
        _api_key_from_file(printer, "printer", env),
        _str(printer, "url", "", "printer.url"),
    )
    _checked_url(url, "PRUSALINK_URL" if env.get("PRUSALINK_URL") else "printer.url")
    tools = _tools(raw.get("tools", []), "[[tools]]")
    if not tools and env.get("SPOOLMAN_PRUSALINK_LOCATION"):
        tools[0] = env["SPOOLMAN_PRUSALINK_LOCATION"]
    if not tools:
        raise ConfigError("set SPOOLMAN_PRUSALINK_LOCATION or configure [[tools]] entries")
    return PrinterConfig(
        name=_name(printer, "printer", DEFAULT_PRINTER_NAME),
        url=url,
        api_key=api_key,
        tools=tools,
        **_printer_settings(printer, "printer"),
    )


def _listed_printer(entry: object, index: int, env: dict[str, str]) -> PrinterConfig:
    """Parse one `[[printers]]` entry. Nothing in the environment applies to it."""
    prefix = f"printers[{index}]"
    if not isinstance(entry, dict):
        raise ConfigError(f"{prefix} must be a table")
    if not entry.get("name"):
        raise ConfigError(f"{prefix} needs a name")
    name = _name(entry, prefix, "")
    prefix = f"printers[{name}]"
    url = _str(entry, "url", "", f"{prefix}.url")
    if not url:
        raise ConfigError(f"{prefix} needs a url")
    _checked_url(url, f"{prefix}.url")
    api_key = _api_key_from_file(entry, prefix, env)
    if not api_key:
        raise ConfigError(f"set {prefix}.api_key or {prefix}.api_key_env")
    tools = _tools(entry.get("tools", []), "[[printers.tools]]", prefix)
    if not tools:
        raise ConfigError(f"{prefix} needs [[printers.tools]] entries")
    return PrinterConfig(
        name=name, url=url, api_key=api_key, tools=tools, **_printer_settings(entry, prefix)
    )


# Settings that were under [bridge] before they moved to each printer. One left there is an
# error rather than ignored, so a config written for the old layout can't silently lose it.
_PRINTER_ONLY = ("length_factor", "flag_drift", "printer_sync", "sync_delay", "sync_drift")

# Environment variables that configure the single-printer form only.
_SINGLE_PRINTER_VARS = ("PRUSALINK_URL", "PRUSALINK_API_KEY", "SPOOLMAN_PRUSALINK_LOCATION")


def _listed_printers(raw: dict, env: dict[str, str]) -> tuple[PrinterConfig, ...]:
    """Parse the `[[printers]]` list."""
    entries = raw["printers"]
    if "printer" in raw or "tools" in raw:
        raise ConfigError("use [printer] and [[tools]] or [[printers]], not both")
    for var in _SINGLE_PRINTER_VARS:
        if env.get(var):
            raise ConfigError(
                f"{var} configures a single [printer]; with [[printers]], set each "
                "printer's url, api_key and tools in the file"
            )
    if not isinstance(entries, list):
        raise ConfigError("printers must be a list of [[printers]] tables")
    if not entries:
        raise ConfigError("[[printers]] needs at least one entry")
    printers = tuple(_listed_printer(entry, i, env) for i, entry in enumerate(entries))
    seen_locations: dict[str, str] = {}
    seen_urls: dict[str, str] = {}
    for printer in printers:
        if sum(p.name == printer.name for p in printers) > 1:
            raise ConfigError(f"printer {printer.name!r} is configured twice")
        url = _url_key(printer.url, f"printers[{printer.name}]")
        if url in seen_urls:
            raise ConfigError(
                f"printers {seen_urls[url]!r} and {printer.name!r} have the same url; "
                "the printer's usage would be counted twice"
            )
        seen_urls[url] = printer.name
        for location in printer.tools.values():
            if location in seen_locations:
                raise ConfigError(
                    f"location {location!r} is mapped to a tool on both "
                    f"{seen_locations[location]!r} and {printer.name!r}"
                )
            seen_locations[location] = printer.name
    return printers


def load(path: str | os.PathLike | None, env: dict[str, str] | None = None) -> Config:
    """Load the config from a TOML file, or from the environment alone if `path` is None.

    A file configures one printer with `[printer]` and `[[tools]]`, or several with
    `[[printers]]`. The environment overrides the one-printer form for the basic settings:
    PRUSALINK_URL, PRUSALINK_API_KEY, SPOOLMAN_URL, SPOOLMAN_PRUSALINK_LOCATION (the
    location of a single-tool printer, used when the file has no [[tools]]). With
    `[[printers]]`, the printer variables are an error.
    """
    env = dict(os.environ) if env is None else env
    raw: dict = {}
    if path is not None:
        with open(path, "rb") as f:
            try:
                raw = tomllib.load(f)
            # ValueError covers TOMLDecodeError, UnicodeDecodeError, and an int too long
            # to convert, which tomllib raises bare.
            except ValueError as e:
                raise ConfigError(f"can't parse {path}: {e}") from e

    # The sections are checked in turn: the printers, then Spoolman, then the bridge.
    if raw.get("printers") is None:
        printers: tuple[PrinterConfig, ...] = (_single_printer(raw, env),)
    else:
        printers = _listed_printers(raw, env)
    spoolman = _table(raw, "spoolman")
    # Check the file's value even when the environment overrides it.
    file_spoolman_url = _str(spoolman, "url", "", "spoolman.url")
    spoolman_url = env.get("SPOOLMAN_URL") or file_spoolman_url
    if not spoolman_url:
        raise ConfigError("set spoolman.url or SPOOLMAN_URL")
    _checked_url(spoolman_url, "SPOOLMAN_URL" if env.get("SPOOLMAN_URL") else "spoolman.url")
    bridge = _table(raw, "bridge")

    for key in _PRINTER_ONLY:
        if key in bridge:
            raise ConfigError(
                f"bridge.{key} is a printer setting: set it in [printer] or in each "
                "[[printers]] entry"
            )

    uuid_field = _str(bridge, "uuid_field", "instance_uuid", "bridge.uuid_field") or None
    flag_field = _str(bridge, "flag_field", "bridge_flag", "bridge.flag_field") or None
    claim_field = _str(bridge, "claim_field", "bridge_claim", "bridge.claim_field") or None
    fields = (("uuid_field", uuid_field), ("flag_field", flag_field), ("claim_field", claim_field))
    for name, key in fields:
        if key is not None and not re.fullmatch(r"[a-z0-9_]{1,64}", key):
            raise ConfigError(f"{name} must match [a-z0-9_]{{1,64}}, got {key!r}")
    keys = [key for _, key in fields if key is not None]
    if len(keys) != len(set(keys)):
        raise ConfigError("uuid_field, flag_field and claim_field must differ")
    return Config(
        spoolman_url=spoolman_url,
        printers=printers,
        db_file=Path(_str(bridge, "db_file", "/data/bridge.db", "bridge.db_file")),
        poll_printing=_number(bridge, "poll_printing", 30, "bridge.poll_printing", above=0),
        poll_idle=_number(bridge, "poll_idle", 60, "bridge.poll_idle", above=0),
        uuid_field=uuid_field,
        eviction_location=_str(bridge, "eviction_location", "", "bridge.eviction_location"),
        flag_field=flag_field,
        claim_field=claim_field,
    )
