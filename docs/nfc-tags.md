# NFC tag station

This is the plan for a tag station: an ESP32 with a PN5180 reader, and a
Python tool that drives it, to read and write
[OpenPrintTag](https://openprinttag.org/) NFC tags from Spoolman's spool
data. The station does three things:

- It writes a blank tag for a spool that's in Spoolman, so a printer with
  a tag reader knows what's loaded.
- It reads a tag that came on a spool from the factory and adds the spool
  to Spoolman.
- It reads a tag and assigns its spool to a tool, for a printer with no
  tag reader, such as the INDX.

Draft, 2026-12-04. Nothing here is built, and nothing has run on
hardware. The facts come from the firmware source, the OpenPrintTag
specification, and the source of the projects named below.
[What isn't verified](#what-isnt-verified) lists what was inferred from
code and not tested.

## Decisions for Ross

Each decision blocks the workstreams it names. When a decision is made,
rewrite its row as the answer and update the workstreams it changes.

| ID | Question | Recommendation | Blocks |
| --- | --- | --- | --- |
| D1 | Where does the Python tool live? | In this repository, as its own top-level package next to `simulator/`. The bridge doesn't import it, and the tool reads the bridge's `uuid_field` name from its own setting. It starts as a command-line tool with no server. | Workstream 4. |
| D2 | Does the tool use its own encoder, or the reference utilities from the specification's repository? | Its own, on `cbor2`. The reference utilities aren't packaged, and they depend on numpy, jinja2, and five other libraries. Use them in tests to check the encoder's output. | Workstream 3. |
| D3 | What `instance_uuid` does a tag the station writes carry? | The spool's instance UUID from Spoolman, stored in the tag. The tool mints one if the spool has none. The spool then has one identity for a menu load and a tag load. The alternative leaves the field out, and readers derive the UUID from the chip's UID. | Workstream 3. |
| D4 | When the station imports a factory tag, who creates the spool? | Open. Spoolman's scan endpoint creates a spool from a decoded tag with `create: true`. Workstream 4 first checks how that picks or reuses the vendor and filament. If it duplicates them, the tool creates the records itself. | Workstream 4. |
| D5 | Does the station write-protect the tags it writes? | No. A tag you wrote is a tag you can rewrite when the spool's data changes in Spoolman. | Nothing. |
| D6 | Does the station write the tag's consumed weight? | Once, when it writes the tag, from Spoolman's used weight. It doesn't keep the two counters in step after that. | Workstream 3. |
| D7 | Does the tool register the chip's UID as a Spoolman tag? | Yes, when Spoolman is 0.27.0 or later. Spoolman's own scan flow then finds the spool too. The bridge doesn't use it. | Workstream 4. |
| D8 | On a printer with no tag reader, how do you choose the tool a scanned spool goes to? | Open. The options are one reader per printer, a prompt in the tool, and a tag for each location. Decide it in workstream 6. | Workstream 6. |
| D9 | Do the generic parts go upstream to the ESPHome component? | After workstream 2 works on hardware, open an issue upstream that asks whether a pull request is welcome. See [Upstream](#upstream). Each step needs your approval when it comes. | Workstream 7. |

## Goals and non-goals

The goals:

- A tag the station writes loads on a Core One or Core One L as a tag
  load, the printer tracks usage on it, and the bridge matches it to its
  spool with no other step.
- A spool with a factory tag gets into Spoolman from one scan, with the
  identity the printer reports for it.
- A printer with no tag reader gets the same result from a scan at the
  station: the spool is assigned to a tool, and the bridge does the rest.
- The ESPHome configuration and the wiring are in this repository.

Not in scope:

- **Changes to the bridge.** The bridge already matches a tag by its
  instance UUID (Q10) and never writes a tool loaded from a tag (Q11).
  This plan needs neither to change.
- **Charging from the tag.** The bridge charges from the printer's
  extrusion counters. The tag's consumed weight is the printer's own
  record.
- **Other tag formats.** The station handles OpenPrintTag on ISO 15693
  tags only.
- **Home Assistant.** The tool talks to the device directly. The device
  can also join Home Assistant, but nothing depends on it.
- **A user interface.** The tool is a command line. A page or a display
  on the device can come later.

## What exists already

No existing project does what's needed. Two supply parts.

| Project | What it offers | Why it isn't enough |
| --- | --- | --- |
| [SpoolSense](https://github.com/SpoolSense/spoolsense_scanner) | ESP32 firmware and middleware that read and write several tag formats, with Spoolman sync. | It targets Klipper. It finds a spool by its own `nfc_id` field, and it has no setter for the tag's `instance_uuid`. |
| Spoolman 0.27.0 and later | A tag table keyed on the chip's UID, a scan endpoint, and since 0.27.1 an OpenPrintTag decoder. | It only decodes. It never writes a tag, and it doesn't store the instance UUID. |
| [randybb/esphome-components](https://github.com/randybb/esphome-components) | ESPHome components for the PN5180 and for OpenPrintTag, MIT licensed. The reader reads a tag's whole memory and writes bytes at an offset. | It encodes only the aux region, and it does that in a Home Assistant integration. This plan uses its `pn5180` component as the transport. |
| [phoenix-opentag](https://github.com/Ricky1966/phoenix-opentag) | The same split as this plan: the host builds the tag image and the ESP32 writes bytes. | It's AGPL, so it's a precedent and not code to copy. |

## Design

The device is a transport. It reports the tag on the reader, returns the
tag's memory, and writes bytes. The tool does everything that needs to
know what a tag means.

| Part | Where | What it does |
| --- | --- | --- |
| Device | ESP32 with a PN5180, on ESPHome | Reads the chip's UID and the tag's memory. Writes bytes at an offset. |
| Codec | Python | Decodes a tag image to fields, and encodes fields to a tag image. Derives the UUIDs the way the firmware does. |
| Tool | Python | Talks to the device with `aioesphomeapi` and to Spoolman over its REST API. Runs the scan, import, write, and assign commands. |

The tool calls the device's ESPHome API actions directly. An action
returns a response, and an action's arguments fit in one API message of
up to 32,768 bytes, so a 316-byte image as hex fits.

### Identity

The printer reports a tag's `instance_uuid` field as it's stored. When a
tag has no such field, the printer derives a version 5 UUID from the
chip's 8-byte UID, in the namespace
`31062f81-b5bd-4f86-a5f8-46367e841508`, with the `0xE0` byte first. The
bridge looks the reported UUID up in the spool's extra field, which
`uuid_field` names and which defaults to `instance_uuid`.

The tool follows from that:

- **A tag the station writes** carries the spool's instance UUID from
  Spoolman (D3).
- **A factory tag** keeps its identity. The tool stores the tag's
  instance UUID, given or derived, on the spool it creates.

Store the UUID the way the bridge reads it: lowercase, hyphenated, and
JSON-encoded, so the stored value includes the quotation marks. The
bridge treats a value in any other form as no UUID.

The bridge already takes a tag's UUID for a spool that has none, but only
on a load it watches, on a printer with a tag reader. The tool sets the
UUID when it imports the tag, so the spool also works on a printer with
no reader.

### What a tag must carry

A tag that lacks one of these fails in a way that's hard to see, so the
encoder refuses to build an image without them.

| Field | Why |
| --- | --- |
| `brand_name`, and `material_name` or `gtin` | The firmware derives the material and package UUIDs from them. The bridge recognizes a tag load by those UUIDs, not by the instance UUID. Without them the bridge sees a menu load and writes over the tag's values. |
| `material_type` or `material_abbreviation`, as a name the printer can set | The printer uses it as the filament's name. If the printer can't set the name, it marks the tag's data unsafe to use. |
| `nominal_netto_full_weight` or `actual_netto_full_weight` | Without a full weight the printer can't track usage. It warns and stops tracking. |
| An aux region that's present, well formed, and writable | The printer writes `consumed_weight` there. If it can't, it warns and stops tracking. |
| `primary_color`, the print and bed temperature ranges, and `preheat_temperature` | The bridge never writes a tool loaded from a tag, so the printer shows the tag's values, not Spoolman's. |

Because the bridge doesn't write a tag-loaded tool, a change to a spool's
name, color, or temperatures in Spoolman doesn't reach the printer. Write
the tag again after such a change.

The image has a capability container, an NDEF message with one record of
type `application/vnd.openprinttag`, and a payload of three CBOR maps:
meta, main, and aux. On an ICODE SLIX2 tag the image must fit in 316
bytes, blocks 0 to 78. Block 79 is a counter that can't be written. The
aux region starts on a block boundary.

### What a scan leads to

| What the scan finds | What the tool does |
| --- | --- |
| A tag whose instance UUID is on a spool in Spoolman | Shows the spool, and offers to assign it to a tool's location. |
| An OpenPrintTag that Spoolman doesn't know | Imports it as a new spool. |
| A blank tag, or a tag that isn't an OpenPrintTag | Offers to write it from a spool you choose. |

### Writing a tag

1. The tool reads the chip's UID and the tag's memory from the device.
2. It reads the spool, its filament, and its vendor from Spoolman, and
   mints an instance UUID if the spool has none.
3. It encodes the image, with `consumed_weight` set from Spoolman's used
   weight (D6).
4. It writes the image through the device, then reads the tag back and
   compares it with the image.
5. It stores the instance UUID on the spool, and registers the chip's UID
   as a Spoolman tag (D7).

A blank tag takes two writes. The reader sizes its copy of the memory
from the capability container, so on a blank tag it holds only block 0
and refuses a write past it. The tool writes the 4-byte capability
container first, waits for the reader to read the tag again at its new
size, and then writes the rest.

### Importing a factory tag

1. The tool reads the chip's UID and the tag's memory from the device.
2. It decodes the image, and derives the instance UUID if the tag stores
   none.
3. It creates the spool, with its filament and vendor, from the tag's
   fields (D4). The tag's `consumed_weight` becomes the spool's used
   weight, so a part-used spool arrives with the right remainder.
4. It stores the instance UUID on the spool, and registers the chip's UID
   as a Spoolman tag (D7).

The tool writes nothing to a factory tag. Its main region can be
write-protected, and the specification forbids moving a tag's regions.

### Printers with no tag reader

The bridge decides what's loaded from the spool in the tool's Spoolman
location. So the station assigns a scanned spool by moving it to that
location, and the bridge then writes the filament to the printer as it
does for any spool. How you choose the tool is open (D8).

Only tool 0 of a Core One or Core One L reports UUIDs today. The firmware
has no tag reader on its INDX builds.

On such a printer nothing updates the tag's `consumed_weight`. Spoolman
stays the record of what's left.

## The device

These files go in the repository:

| Path | What it holds |
| --- | --- |
| `esphome/tag-station.yaml` | The device's configuration. Wi-Fi and API keys come from `!secret`, so the file holds nothing private. |
| `esphome/components/` | A small local ESPHome component, described below. |
| `esphome/README.md` | The wiring, how to flash the device, and how the tool reaches it. |

The configuration pins the external `pn5180` component to a commit. The
upstream repository changes often and has one author, so the device
doesn't follow its main branch. The plan was read at commit `fcdc3c0`.

The `pn5180` component gives a tag's memory only to C++ listeners, and
its `openprinttag` component passes on only the decoded record. The local
component is a listener of about a hundred lines. It keeps the memory of
the tag on the reader and offers two API actions: one returns the UID and
the memory, and one writes bytes at an offset. It uses only the reader's
public API, so it needs no fork.

The configuration comes in two stages. The first uses only the upstream
components, and reports the UID and the decoded fields of a tag. That's
enough to check the hardware. The second adds the local component and its
actions.

### Wiring

The table is for an ESP-WROOM-32 development board. The PN5180's pin
names come from the component's documentation, so check them against the
labels on your module.

| PN5180 pin | ESP32 pin | Note |
| --- | --- | --- |
| 5V | 5V or VIN | Powers the RF driver. The field stays on all the time. |
| 3.3V | 3V3 | The logic supply. |
| GND | GND | |
| SCK | GPIO18 | |
| MISO | GPIO19 | |
| MOSI | GPIO23 | |
| NSS | GPIO5 | The chip select. GPIO5 is a strapping pin, and it's the usual chip select on these boards. |
| BUSY | GPIO16 | Required. |
| RST | GPIO17 | Optional, and recommended. |
| IRQ | GPIO4 | Optional, and recommended. The component waits on it instead of polling. |
| REQ | Not connected | A high level at reset starts the chip's firmware download mode. |
| AUX, GPIO | Not connected | |

GPIO16 and GPIO17 are free on a WROOM-32 module. A WROVER module uses
them for its memory, so move BUSY and RST on such a board.

## Risks

- **The ESPHome component is new.** Its PN5180 and OpenPrintTag work
  dates from October 2026, it has one author, and it has no issue
  history to judge its writes by. Workstream 2 tests it before anything
  is built on it. If it fails, the local component grows into a reader
  of its own.
- **A badly formed tag can upset the printer.**
  [Spoolman issue 1315](https://github.com/Donkie/Spoolman/issues/1315)
  reports a tag, written by another application, that made a Core One
  restart with a thermistor error. A tag written by the Prusa app worked.
  Workstream 5 compares the station's image with one from the Prusa app
  before the tag goes on a printer.
- **Range.** The specification's reader has a 75 mm antenna and 1 W of
  RF power. A PN5180 module reaches a few centimeters, so hold the tag
  against it.
- **Two usage counters.** The printer adds to the tag's
  `consumed_weight`, and the bridge charges Spoolman from the extrusion
  counters. They agree when the tag is written and drift afterward.
- **A tag load must be watched to be trusted.** The bridge trusts a
  tag's UUID only when it sees the UUID appear, so a tag that's already
  loaded when the bridge starts isn't matched until the next load (Q12).

## Workstreams

Each workstream ends with something that works without the next one.

| # | Workstream | Done when |
| --- | --- | --- |
| 1 | Hardware bring-up: the wiring, and the first-stage configuration. | The device reports the UID and the fields of the factory tag on a Prusament spool. |
| 2 | The local component and its two actions. | A script reads the factory tag's memory and saves it as a test fixture. It writes a blank tag in two steps and reads the same bytes back. It also confirms that an image of 316 bytes writes and that block 79 is left alone. |
| 3 | The codec. | It decodes the firmware's stub tag, the specification's sample tag, and the factory tag's fixture. Spoolman's decoder and the reference utilities read its images to the same fields. It derives the instance UUID that the printer reports for the same tag. |
| 4 | The tool: scan, import, and write, with the Spoolman updates. | Each command works against the device and a Spoolman, and the unit suite covers the tool with a fake device. |
| 5 | Acceptance on the printer. | A tag the station wrote loads on the Core One L as a tag load, the printer tracks usage on it, and the bridge matches the spool. |
| 6 | Assigning a scanned spool to a tool. | A scan at the station moves the spool to a tool's location, and the bridge writes the printer. |
| 7 | Upstream. | The issue is answered, and the local component is removed or kept. |

A Prusament spool with a factory tag is on hand. It's the first tag the
device reads, the codec's real sample, and the import command's test.
The station never writes to it.

Workstream 3 doesn't need the hardware, so it can run beside workstreams
1 and 2. Workstream 5 also unblocks the tag traces that
[printer-behaviors.md](printer-behaviors.md) still lacks, F4's and F24's
tag rows, which need a tag to load.

When workstream 4 lands, the README gets a section for the station, and
`AGENTS.md` gets rows for the new directories.

## Upstream

The upstream component's design matches this plan: the reader hands over
memory, and encoding happens off the device. Three generic changes would
remove the need for the local component:

- A trigger that gives a tag's memory to YAML.
- A write action that YAML can call.
- A write to a blank tag that doesn't need the caller's two steps.

The encoder and everything about Spoolman stay here.

Don't open the pull request first. Whether the author takes outside
changes is unknown, the right interface isn't known until a blank tag has
been written on hardware, and nothing in this plan waits on a merge.

## What isn't verified

- The blank-tag behavior is read from the component's code, not tested.
- No write has run on a PN5180. The 316-byte limit and block 79 come from
  another project's notes.
- The pin table hasn't been wired.
- How Spoolman's `create: true` picks the vendor and filament wasn't read
  (D4).
- The firmware's tag code was read on a checkout whose branch isn't the
  one the bridge targets. The tag reader is expected to be the same code.
- That the INDX has no tag support in released firmware comes from the
  firmware's build options and from secondary sources.
