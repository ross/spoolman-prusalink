"""Read or write the tag on the tag station's reader. Run it through script/tag-station."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path

from spoolman_prusalink.errors import ServiceError
from spoolman_prusalink.tagstation import ImageError, TagStation

SECRETS = Path(__file__).resolve().parent.parent / "esphome" / "secrets.yaml"
KEY_LINE = re.compile(r"""^api_encryption_key:\s*["']?([^"'\s#]+)""", re.MULTILINE)


def find_key(given: str | None) -> str:
    key = given or os.environ.get("TAG_STATION_SCRIPT_KEY")
    if key:
        return key
    match = KEY_LINE.search(SECRETS.read_text()) if SECRETS.exists() else None
    if not match:
        sys.exit(f"No key: pass --key, set TAG_STATION_SCRIPT_KEY, or fill in {SECRETS}")
    return match.group(1)


async def read(station: TagStation, args: argparse.Namespace) -> None:
    reading = await station.read()
    if reading is None:
        print("No tag on the reader")
        return
    print(f"UID {reading.uid}, {len(reading.memory)} bytes, write pending: {reading.write_pending}")
    for i in range(0, len(reading.memory), 16):
        print(f"{i:04x}  {reading.memory[i : i + 16].hex(' ')}")
    if args.save:
        Path(args.save).write_bytes(reading.memory)
        print(f"Saved to {args.save}")


async def write(station: TagStation, args: argparse.Namespace) -> None:
    image = Path(args.file).read_bytes()
    reading = await station.read()
    if reading is None:
        sys.exit("No tag on the reader")
    if any(reading.memory) and not args.overwrite:
        sys.exit(f"Tag {reading.uid} isn't blank. Pass --overwrite to write it anyway.")
    await station.write_image(reading.uid, image)
    print(f"Wrote {len(image)} bytes to tag {reading.uid} and read them back")


async def run(args: argparse.Namespace) -> None:
    station = TagStation(args.host, find_key(args.key))
    try:
        await args.command(station, args)
    finally:
        await station.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="tag-station.local")
    parser.add_argument("--key", help="the API encryption key")
    commands = parser.add_subparsers(required=True)
    read_cmd = commands.add_parser("read", help="print the tag on the reader")
    read_cmd.add_argument("--save", metavar="FILE", help="write the tag's memory to FILE")
    read_cmd.set_defaults(command=read)
    write_cmd = commands.add_parser("write", help="write FILE to the start of the tag")
    write_cmd.add_argument("file", metavar="FILE")
    write_cmd.add_argument("--overwrite", action="store_true", help="write a tag that isn't blank")
    write_cmd.set_defaults(command=write)
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except (ServiceError, ImageError) as e:
        sys.exit(f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
