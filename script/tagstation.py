"""Drive the tag station: scan, import, attach or write a tag, or read and write its raw
image. Run it through script/tag-station.

The steps and their messages are in spoolman_prusalink.tagsteps. This script holds the
options, the prompts and the printing.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

from spoolman_prusalink.errors import ServiceError
from spoolman_prusalink.openprinttag import TagError
from spoolman_prusalink.spoolman import Spoolman
from spoolman_prusalink.tagfields import CannotTag
from spoolman_prusalink.tagstation import ImageError, TagStation
from spoolman_prusalink.tagsteps import Question, TagSteps, describe_error

SECRETS = Path(__file__).resolve().parent.parent / "esphome" / "secrets.yaml"
KEY_LINE = re.compile(r"""^api_encryption_key:\s*["']?([^"'\s#]+)""", re.MULTILINE)
# The script's own settings. It never reads the bridge's, such as SPOOLMAN_URL.
URL_ENV = "TAG_STATION_SCRIPT_SPOOLMAN_URL"
FIELD_ENV = "TAG_STATION_SCRIPT_UUID_FIELD"


def find_key(given: str | None) -> str:
    key = given or os.environ.get("TAG_STATION_SCRIPT_KEY")
    if key:
        return key
    match = KEY_LINE.search(SECRETS.read_text()) if SECRETS.exists() else None
    if not match:
        sys.exit(f"No key: pass --key, set TAG_STATION_SCRIPT_KEY, or fill in {SECRETS}")
    return match.group(1)


def setting(given: str | None, env: str, option: str, what: str) -> str:
    value = given or os.environ.get(env)
    if not value:
        sys.exit(f"No {what}: pass {option} or set {env}.")
    return value


def asker(yes: bool) -> Callable[[Question], bool]:
    """Ask on the terminal, defaulting to no. With `yes`, answer yes without asking. When
    stdin isn't a terminal, answer no and say the question wasn't asked."""

    def ask(question: Question) -> bool:
        print(question)
        if yes:
            print("[y/N] y (--yes)")
            return True
        if not sys.stdin.isatty():
            print("[y/N] Not asked: stdin isn't a terminal, so the answer is no. Pass --yes.")
            return False
        try:
            answer = input("[y/N] ")
        except EOFError:
            answer = ""
        return answer.strip().lower() in ("y", "yes")

    return ask


async def read_image(station: TagStation, args: argparse.Namespace) -> bool:
    reading = await station.read()
    if reading is None:
        print("No tag on the reader")
        return True
    print(f"UID {reading.uid}, {len(reading.memory)} bytes, write pending: {reading.write_pending}")
    for i in range(0, len(reading.memory), 16):
        print(f"{i:04x}  {reading.memory[i : i + 16].hex(' ')}")
    if args.save:
        Path(args.save).write_bytes(reading.memory)
        print(f"Saved to {args.save}")
    return True


async def write_image(station: TagStation, args: argparse.Namespace) -> bool:
    image = Path(args.file).read_bytes()
    reading = await station.read()
    if reading is None:
        sys.exit("No tag on the reader")
    if any(reading.memory) and not args.overwrite:
        sys.exit(f"Tag {reading.uid} isn't blank. Pass --overwrite to write it anyway.")
    await station.write_image(reading.uid, image)
    print(f"Wrote {len(image)} bytes to tag {reading.uid} and read them back")
    return True


async def step(station: TagStation, args: argparse.Namespace) -> bool:
    url = setting(args.spoolman_url, URL_ENV, "--spoolman-url", "Spoolman URL")
    field = setting(args.uuid_field, FIELD_ENV, "--uuid-field", "UUID field")
    spoolman = Spoolman(url, uuid_field=field)
    try:
        steps = TagSteps(station, spoolman, asker(args.yes))
        if args.step == "scan":
            result = await steps.scan()
        elif args.step == "import":
            result = await steps.import_tag()
        elif args.step == "attach":
            result = await steps.attach(args.spool)
        else:
            result = await steps.write(args.spool, overwrite=args.overwrite)
    finally:
        await spoolman.aclose()
    print(result)
    return result.ok


async def run(args: argparse.Namespace) -> bool:
    station = TagStation(args.host, find_key(args.key))
    try:
        return await args.command(station, args)
    finally:
        await station.aclose()


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="script/tag-station", description=__doc__.split("\n\n")[0].replace("\n", " ")
    )
    top.add_argument("--host", default="tag-station.local", help="the station's host name")
    top.add_argument(
        "--key", help="the API encryption key; else $TAG_STATION_SCRIPT_KEY or secrets.yaml"
    )
    commands = top.add_subparsers(required=True, metavar="COMMAND")

    def spoolman_command(name: str, help: str) -> argparse.ArgumentParser:
        cmd = commands.add_parser(name, help=help, description=help)
        cmd.add_argument("--spoolman-url", help=f"Spoolman's URL; else ${URL_ENV}")
        cmd.add_argument(
            "--uuid-field",
            help=f"the spool extra field for the instance UUID, as the bridge's; else ${FIELD_ENV}",
        )
        cmd.add_argument("--yes", action="store_true", help="answer yes to every question")
        cmd.set_defaults(command=step, step=name)
        return cmd

    spoolman_command("scan", "say which spool the tag on the reader is; changes nothing")
    spoolman_command("import", "add the tag's spool to Spoolman (Spoolman 0.27.1 or later)")
    attach = spoolman_command("attach", "give the tag to SPOOL, a spool already in Spoolman")
    attach.add_argument("spool", metavar="SPOOL", type=int, help="the spool's ID in Spoolman")
    write = spoolman_command("write", "write SPOOL to the tag, link it and read it back")
    write.add_argument("spool", metavar="SPOOL", type=int, help="the spool's ID in Spoolman")
    write.add_argument(
        "--overwrite", action="store_true", help="write a tag that isn't blank, after asking"
    )

    read_cmd = commands.add_parser("read-image", help="print the tag's UID and raw memory")
    read_cmd.add_argument("--save", metavar="FILE", help="write the tag's memory to FILE")
    read_cmd.set_defaults(command=read_image)
    write_cmd = commands.add_parser("write-image", help="write FILE to the start of the tag")
    write_cmd.add_argument("file", metavar="FILE")
    write_cmd.add_argument("--overwrite", action="store_true", help="write a tag that isn't blank")
    write_cmd.set_defaults(command=write_image)
    return top


def main() -> None:
    args = parser().parse_args()
    try:
        ok = asyncio.run(run(args))
    except (ServiceError, ImageError, TagError, CannotTag) as e:
        sys.exit(describe_error(e))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
