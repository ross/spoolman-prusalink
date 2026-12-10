# AGENTS.md

This file provides guidance to coding agents when working with code in this repository.

## What this is

`spoolman-prusalink` is a sidecar service, called the bridge, that charges filament usage
from Prusa printers to spools in [Spoolman](https://github.com/Donkie/Spoolman). It polls
each printer's PrusaLink API, maps each tool to a Spoolman location, charges the spool in
that location, flags problems on the spool, and writes the spool's material back to the
printer. One bridge serves one Spoolman and any number of printers.

The bridge needs `GET /api/v1/filament`, which exists only on the
`prusalink-filament-endpoint` branch of a Prusa-Firmware-Buddy fork. Stock firmware
doesn't have it.

The project is pre-release, so there's no backwards compatibility to keep.

## Commands

The `script/` directory follows the
[Scripts to Rule Them All](https://github.com/github/scripts-to-rule-them-all) pattern.
Every script runs `script/bootstrap` first, which creates the checkout's own `.venv` from
the pins in `requirements-dev.txt`, so a fresh clone or worktree needs no setup step.

| Command | What it does |
| --- | --- |
| `script/test` | Runs the unit suite with branch coverage. Fails below the floor in `pyproject.toml`. |
| `script/test tests/test_app.py -k unload` | Runs one file or test. Arguments go to pytest, and the coverage floor doesn't apply. |
| `script/lint` | Runs `ruff check` and `ruff format --check`. Changes nothing. |
| `script/format` | Applies ruff's formatting and safe fixes. |
| `script/integration` | Runs the end-to-end tests. Arguments go to pytest, for example `-k runout`. |
| `script/cibuild` | Runs what CI runs for each Python version: bootstrap, lint, and the unit suite with coverage. |
| `script/demo` | Runs a Spoolman container, the simulator, and the bridge together. |
| `script/server` | Runs the bridge with `./config.toml`. `script/server once` polls once and exits. |
| `script/firmware-check` | Compares the copied firmware tables with the firmware source. |
| `script/update-requirements` | Regenerates the pins in `requirements.txt` and `requirements-dev.txt` with proviso. Run it after you change dependencies in `pyproject.toml`. |
| `script/tag-station scan` | Says which spool the tag on the tag station is; changes nothing. `import` and `attach SPOOL` change Spoolman. Only `write SPOOL [--overwrite]` writes the tag. `scan` needs `--spoolman-url` and `--uuid-field` too, or the script's own environment variables, as the others do. `--yes` never answers the overwrite question. |
| `script/tag-station read-image` | Prints the tag's raw memory, and `--save FILE` saves it. `write-image FILE` writes an image to the tag. |
| `.venv/bin/python -m integration.table --write` | Regenerates the scenario table in `integration/README.md`. |

Before you finish a change, run `script/test` and `script/lint`. CI also runs
`script/integration` and `docker build .`.

## Layout

| Path | What it holds |
| --- | --- |
| `src/spoolman_prusalink/` | The bridge. The Docker image ships only this code. |
| `simulator/` | A stand-in for Prusa printers. It serves the PrusaLink endpoints the bridge calls, over a physical model of tools, counters, and jobs. The bridge never imports it. |
| `integration/` | The end-to-end tests. The bridge and the simulator run in the test process, against a real Spoolman. |
| `firmware/` | The code behind `script/firmware-check`. |
| `esphome/` | The tag station's ESPHome configuration and local component. It isn't part of the bridge or any test suite. See `docs/nfc-tags.md`. |
| `script/slicer/` | Developer helpers that slice test models in PrusaSlicer, to measure the E moves a stock profile adds. They aren't part of any test suite. |
| `tests/`, `simulator/tests/`, `firmware/tests/` | The unit suite. |
| `docs/` | The scenario list, the printer behaviors, the bridge findings, and plans. |

## Bridge architecture

The poll loop is in `app.py`, in two classes:

- `Bridge` owns the loop and everything keyed by spool: the charge outbox, flags, claims,
  and evictions. `Bridge.poll()` sends charges left from an earlier poll, reads every
  printer, reads Spoolman's spools once, processes each printer, and then reconciles
  Spoolman.
- `PrinterBridge` is one printer's side: it reads the printer, accounts its tools, and
  writes to it. Its `process()` returns a `Plan` of charges, events, and writes for
  `Bridge` to save and carry out.

The decisions are in pure code, and `app.py` does the I/O around them:

- `accounting.account()` is a pure function. It takes one tool's stored state, the
  printer's reading, the spools in the tool's location, the job, and any claim. It
  returns the charges, the events, and the new state. Most behavior changes start here.
- `accounting.violations()` lists what's illegal in a tool state. A fixture in the root
  `conftest.py` checks every state the bridge passes to `account()` and `hold_deleted()`,
  and every state it gets back, in every suite. The fixture doesn't see a test that calls
  `account()` directly. `tests/test_accounting.py` calls it through its own checking
  wrapper, so use that wrapper there.
- `events.py` and `conditions.py` hold typed, frozen records. An event is something that
  happened. It renders its message from its fields, and `Report` in `events.py` says
  whether the bridge logs it and writes it to the ledger. A condition is something that's
  wrong now, and it lasts from the poll that finds it to the poll that doesn't. It
  renders its log line and its Spoolman flag text from its fields. For both, add a field
  instead of formatting a string where the record is created.
- `tags.py` decides when the bridge can trust a tag's instance UUID. A tag's instance
  UUID is the spool's identity (Q10), and the bridge never writes a tool loaded from a
  tag (Q11). A fresh tag load (`ToolState.fresh`, Q13) confirms the assigned spool's
  swap when `account()`'s `matches()` says the tag is that spool's, or, by `owner()`,
  which says which spools have the tag's UUID, names a spool for
  `Bridge.move_tagged()` to move into the location. The move re-reads the spool first,
  as `evict()` does, and runs before it. `PrinterBridge` looks the archived spools with
  the UUID up, and keeps in memory which tools it accounted at every poll
  (`_watched`), so a restart or a missed poll is a blind spell that a tag load can't act
  across; `account()` finds a reboot itself, by the new `boot_id`.
- `drift.py` compares the printer's loaded filament with the assigned spool.
- `printer_sync.py` builds the G-code job that sets the printer's filament. PrusaLink has
  no write endpoint for filament, so the bridge uploads a small `M865` job and runs it as
  a print.
- `openprinttag.py` is the OpenPrintTag codec: it decodes a tag image to fields, encodes
  fields to the image the tag station writes, and derives the specification's UUIDs. It
  needs `cbor2` from the `station` extra, imports nothing else from the bridge, and the
  poll loop doesn't use it yet. Its decoder accepts the layouts real tags have. Its
  encoder refuses a value of the wrong type, size, or range, and an image with no
  `material_class`; whether a tag carries every field a printer needs is the write step's
  check. The default layout is a short NDEF record, which the Prusa app on one
  Android phone read where it refused the long form: a
  payload of at most 255 bytes, then zeros after the terminator. `long_record=True` is what
  matches the reference utilities' output byte for byte, so keep that equal to theirs. The
  field tables are copied from the specification at `SPEC_COMMIT`, and
  `test_tables_match_the_specification` compares them with the specification's YAML in
  `tests/fixtures/openprinttag/spec/`. To move `SPEC_COMMIT`, replace those YAML files
  with the new commit's and let that test name the differences. The images the codec is
  tested against are in `tests/fixtures/openprinttag/`, and `tests/fixtures/README.md`
  says where each came from.
- `tagfields.tag_fields()` is a pure function. It maps a `SpoolDetail` and an instance
  UUID to the main and aux fields the codec encodes for the tag station's write. It
  refuses a spool that lacks a field the printer needs with `CannotTag`, which names every
  such field at once, and it never makes up a value Spoolman lacks, except the
  temperatures. Those are `printer_sync.temperatures()`, which gives the preset's values
  when Spoolman has none. A material that's a printer preset goes on the tag in the
  preset's spelling, upper case, so a tag load and a menu load give the printer the same
  filament. It imports the codec,
  so nothing in the poll loop may import it; a test checks that `app.py` and `__main__.py`
  import neither `cbor2` nor `aioesphomeapi`, nor the modules that need them.
- `tagsteps.py` holds the tag station's steps: `TagSteps.scan()`, `import_tag()`,
  `attach()` and `write()`, over a `TagStation` and a `Spoolman` with a `uuid_field`. Every
  decision is here, and `script/tagstation.py` holds only the options, the prompts and the
  printing. A step asks its questions through a callable it's given, and returns a frozen
  result whose `str()` is its message and whose `ok` sets the exit status; a question is a
  frozen record too, so the unit suite covers its wording. A step lets each
  `ServiceError`, `ImageError`, `TagError` and `CannotTag` through, and `describe_error()`
  words it. Each step changes Spoolman in an order a rerun completes, which "After a
  failure" in the README lists: keep that order. A write makes every check and asks
  before its first change. It refuses a tag that decodes and says it's write-protected. The steps import the codec and the station client, so the
  poll loop mustn't import them either.

The clients, `prusalink.py`, `spoolman.py`, and `tagstation.py`, raise the `ServiceError`
hierarchy in `errors.py`. The PrusaLink and Spoolman constructors raise `BadURL` for a URL
`httpx` can't use, and `config.py` checks the same URLs with `check_url`. The PrusaLink
client also raises `NoFilamentEndpoint` when the firmware has no filament endpoint or no
usage counters, and `PrinterBridge.read()` catches it separately. The Spoolman client
also has the Spoolman steps of the tag station, which the poll loop doesn't call:
`detail()` reads a `SpoolDetail`, `version()` reads Spoolman's version, `set_used_weight()`
sets a spool's used weight, `spools_with_uuid()` looks a UUID up among every spool,
archived ones included, `tag_holder()` finds the spool and the filament that hold a UID, `link_tag()` links a chip's UID to a spool, and `scan_tag()` sends
a tag image to Spoolman's scan route and returns a `ScanAnswer`. On the tag routes a 409
raises `TagTaken`, which names the holder, and a Spoolman older than 0.27.0, which has no
tag routes, raises `TagsUnsupported` rather than `NotFound`. `tagstation.py` is the client
for the tag station, the NFC reader in `esphome/`. It needs the `station` extra, which
installs `aioesphomeapi` and `cbor2`, and the poll loop doesn't use it yet. See
`docs/nfc-tags.md`. The rest of the bridge never
sees `httpx`, `aioesphomeapi`, or parsing errors, and it doesn't catch broader exceptions,
so an error from the bridge's own code isn't mistaken for a bad answer. The codec isn't a
client: it raises its own `TagError`, a `ValueError`, for tag data it can't read or
mustn't write.

The bridge keeps its state in SQLite through `db.py`: per-tool state, flags, runouts,
claims, the charge outbox, and the ledger. `state.py` is the same state in memory. The
bridge saves a charge to the outbox before sending it, so a failed send or a restart
doesn't lose the charge.

`SCHEMA_VERSION` in `db.py` stays at 1 until the first release. Until then, change the
saved state in place, with no migration.

`config.py` reads a TOML file and takes secrets from the environment. Environment
variables alone can configure one single-tool printer.

## Tests

The tests have three layers, and each keeps the one below it honest.
`integration/README.md` has the reasoning.

- **Unit suite.** It covers everything, needs no container, and stays fast. The coverage
  floor, `fail_under` in `pyproject.toml`, counts this suite only. When coverage rises,
  raise the floor. Don't lower it. Remove dead code instead of excluding it from
  coverage.
- **Integration suite.** It checks that the unit suite's fakes haven't diverged from a
  real Spoolman. Both suites test some scenarios, and that's accepted. Don't move
  coverage out of the unit suite to remove the overlap.
- **Live checks.** Traces recorded from the real printer are in
  `simulator/tests/traces/`, and `simulator/tests/test_traces.py` replays them against
  the simulator. Most behaviors have no trace yet, and a replay with no trace is skipped.
  `docs/printer-behaviors.md` is the record of which behaviors are traced.

These points aren't obvious from any one file:

- The unit suite's harness, `tests/harness.py`, runs the real bridge against a fake
  Spoolman and the simulator's `SimPrinter`, in process. It imports
  `integration/station.py`, so a change to that module affects both suites.
- Nothing waits on the wall clock. The simulator's time moves only when a test ticks it,
  and the bridge polls only when a test calls `poll()`.
- Run the integration tests only through `script/integration`. It starts a throwaway
  Spoolman container for each run, with Podman or Docker, because two runs that share a
  Spoolman flag each other's spools. For the same reason, it refuses to run when
  `INTEGRATION_SPOOLMAN_URL` is already set. A plain `pytest integration` skips every
  test.
- Tests and scripts never read the bridge's own settings, such as `SPOOLMAN_URL`, so a
  shell set up for a real bridge can't point them at a real Spoolman. Give a new setting
  its own name, as with `INTEGRATION_SPOOLMAN_URL` and `DEMO_SPOOLMAN_URL`.
- Name an integration test `test_<row>_<short name>`, where the row is a scenario ID from
  `docs/scenarios.md` in lowercase, such as `test_s7_...` for row S7. An uppercase ID
  isn't recognized. Give the test a docstring that says what it checks, and make the
  row's status in `docs/scenarios.md` say "end to end". The table in
  `integration/README.md` is generated from the names and docstrings, and
  `tests/test_integration_table.py` fails when the table or the scenario rows are out of
  step with the tests.

## Scenarios and printer behaviors

`docs/scenarios.md` lists every event the bridge handles, what the bridge does for each,
and how well it's tested. Each row has an ID, and code comments, tests, and commits refer
to rows by ID. The letter is the row's group:

| Letter | Group |
| --- | --- |
| S | Swaps between prints |
| P | During a print |
| C | Printer state and the counters |
| W | Writing to the printer |
| M | Spoolman |
| B | The bridge itself |
| K | Claims |
| X | Several printers |
| T | Multi-tool |
| Q | Questions: decisions, each naming the rows it settles |

When you change a behavior, update its row. When you add a behavior, add a row.

`docs/printer-behaviors.md` lists what the printer reports through PrusaLink. Each
behavior names its firmware source and its trace, or the trace still to record. Its
status says how far the evidence goes, from read in the source to traced on the printer.
Change the simulator's printer behavior only on that evidence: the firmware source or a
trace.

`docs/bridge-findings.md` tracks what the simulator work found the bridge gets wrong, by
BF ID, in priority stages. A new finding gets an entry there, not a GitHub issue.
`docs/bridge-fixes.md` plans the fixes as workstreams, with the decisions they wait on.

## Firmware tables

`printer_sync.py` and the simulator hold copies of tables from the firmware: printer
models, preset filaments, reset defaults, and tag aliases. The bridge keeps one preset
table for every model. Each simulator model keeps its build's presets and extruder
numbers: steps per mm, filament change lengths, ramming sequences, the nozzle cleaner's
purge, the auto-retract's fully-retracted threshold, whether it can unload cold, the
purge before an unload, and the power-panic resume's purge. It also keeps its G-code compatibility group, whether its build
has a compatibility mode, whether its build has power panic, whether its build has human interactions, whether a factory-fresh printer of it has a high-flow nozzle, its feed system (direct, XL or INDX), whether its build has chamber vents and how its base variant works them, and the `M862.6` feature names its build knows. The simulator
also lists the flexible presets, the presets that open the chamber vents, every G-code model name with its group, the shortest
purge a load runs, and the MMU's slot count, which the check compares with an MMU build's
`EXTRUDERS`. The simulator also keeps the MMU3's tool-change and load lengths and its
ramming, which the MK4, Core One and Core One L builds share. `firmware/compare.py` itself keeps each build's main board, which its
board macros follow.
`script/firmware-check` rebuilds the tables from the firmware source and lists each
difference. A weekly workflow runs it.

After you change a copied table, run the check. If a difference is intended, add it to
`EXPECTED` in `firmware/compare.py`. The check also fails when an expected difference no
longer occurs. When the firmware's side of a table changes, look up the flag or table in
"Behaviors that rest on one flag or function" in `docs/printer-behaviors.md`, which names
the simulator code and the bridge findings that the change moves.

A few copied rules are code in the firmware, which the check can't rebuild as a table. For
each, `WATCHED` in `firmware/watch.py` records a fingerprint of the firmware code it came
from: a watched region. Each row also records the firmware commit the region was last
read at. When the check reports a changed region, do these steps in order:

1. In a firmware checkout, run `git fetch` if the checkout doesn't have the newer commit,
   then run the `git diff` that the check prints.
2. Re-read the copy that the check names, and look up the region in "Behaviors that rest
   on one flag or function" in `docs/printer-behaviors.md`, which names the simulator code
   and the bridge findings that a change there moves.
3. If the rule changed, update the copy.
4. Record the new fingerprint and commit that the check prints.

Update a row only when its region changed. A region with the same text at a newer commit
passes, and its row keeps its commit.

When the check says the recorded fingerprint is wrong, the checked commit is the row's
own, and there's no diff to read. Re-read the region at the recorded commit and the copy
it names, then record the fingerprint the check found and keep the commit.

## Conventions

- **Logging.** Log a problem once, when it starts, and stay quiet until it changes or
  ends. Log its end once, at the same level. Never log the same problem on every poll
  above DEBUG. A long outage gets at most one reminder an hour. An action that failed
  logs its later success at INFO. Conditions and `Reachability` in `app.py` do this, so
  use them instead of adding a log call to the poll path.
- **Ruff.** The line length is 100, and the rule sets are `E`, `F`, `I`, `B`, `UP`, and
  `SIM`.
- **Python.** The oldest supported version is 3.11, and the image ships 3.13. CI tests
  both.
- **README.** `README.md` is the user guide, and it describes the bridge's behavior in
  detail. When a change alters what a user sees, update the README in the same change.
