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

The plan also adds two bridge changes. Loading a tagged spool on a
printer with a tag reader assigns the spool, and the bridge drives the
station itself ([workstreams 8 and 9](#workstreams)).

Draft, 2026-12-08. The device is built and its firmware runs. The
station client has read the Prusament factory tag, and it has written a
blank tag and read it back. Workstreams 1 to 4 are done, and the four
commands of the command line have run on the station against a throwaway
Spoolman. The printer has loaded the factory tag and tags the station
wrote for three spools, and reported the factory tag's instance UUID as the codec derives
it. Workstream 5 is part done. [What has run](#what-has-run) has the
results, and [`esphome/README.md`](../esphome/README.md#status) has the
device's status. The codec is written and tested against the
specification's images, the firmware's, and Spoolman's decoder. The
command line (workstream 4) is tested against a fake device and a real
Spoolman. Workstream 8, the bridge assigning a spool from its tag, is
built and tested against the simulator. Its live check ran in part on
2026-12-09: checks 1, 2, 6, 7 and 8 passed, checks 3 to 5 are skipped by
choice, and checks 9 to 11 are still to run. Workstream 9 doesn't exist yet. [What isn't verified](#what-isnt-verified) says where
each fact comes from and what wasn't tested.

## Decisions for Ross

Each decision blocks the workstreams it names. When a decision is made,
rewrite its row as the answer and update the workstreams it changes.

| ID | Question | Recommendation | Blocks |
| --- | --- | --- | --- |
| D1 | Where does the Python tool live? | Answered, 2026-12-05: in three parts. The codec and the station client are permanent, and they live in the bridge's package, `src/spoolman_prusalink/`, because the bridge is expected to drive tag writing (D19). The command line is a thin developer script over those two modules. | Workstreams 2, 3, and 4. |
| D2 | Does the tool use its own encoder, or the reference utilities from the specification's repository? | Answered, 2026-12-05: its own, on `cbor2`. The reference utilities aren't packaged, and they depend on numpy, jinja2, and five other libraries. To keep those out of the development and CI environments, generate a few images with the reference utilities once, commit them as fixtures with the script that made them, and test the codec against the fixtures. Write it with an eye on making it its own package later, if others would use it. | Workstream 3. |
| D3 | What `instance_uuid` does a tag the station writes carry? | Answered, 2026-12-05: the spool's instance UUID from Spoolman, stored in the tag. The tool mints one if the spool has none. The spool then has one identity for a menu load and a tag load. | Workstreams 3 and 4. |
| D4 | When the station imports a factory tag, who creates the spool? | Answered, 2026-12-05: Spoolman does, through its scan endpoint with `create: true`. The bridge's code then sets the used weight (D6) and stores the instance UUID, which Spoolman doesn't do. The create first shipped in Spoolman 0.27.1, and an import on an older Spoolman refuses and says so. The create reuses a filament only when the vendor's name matches exactly and the filament's name, material, color, diameter, and weight all match the tag, so reuse is expected only between rolls imported from tags. A filament entered by hand almost always gets a second filament, and a second vendor if the vendor's name differs. Ross accepted that: attach is for a spool whose filament is already entered. [Importing a factory tag](#importing-a-factory-tag) has the rule in full. | Workstream 4. |
| D5 | Does the station write-protect the tags it writes? | No. A tag you wrote is a tag you can rewrite when the spool's data changes in Spoolman. | Nothing, if the answer is no. A yes adds a lock action to workstreams 2 and 4. |
| D6 | How do the tag's consumed weight and Spoolman's used weight meet? | Answered, 2026-12-05: once in each direction. A write sets the tag's `consumed_weight` from Spoolman's used weight. An import sets the new spool's used weight from the tag's `consumed_weight`. The station doesn't keep the two in step after that. | Workstreams 3 and 4. |
| D7 | Does the tool register the chip's UID as a Spoolman tag? | Answered, 2026-12-05: yes. A write and an attach register it when Spoolman is 0.27.0 or later, and skip the step on an older Spoolman. An import needs 0.27.1, where Spoolman's create registers it (D4). Spoolman's own scan flow then finds the spool too. The bridge's poll loop doesn't use it. | Workstreams 4 and 9. |
| D8 | On a printer with no tag reader, how do you choose the tool a scanned spool goes to? | Open. The options are one reader per printer, a prompt in the command line, and a tag for each location. Decide it in workstream 6. | Workstream 6. |
| D9 | Do the generic parts go upstream to the ESPHome component? | After workstream 2 works on hardware, open an issue upstream that asks whether a pull request is welcome. On hold since 2026-12-05, until the pull request for the write fix (D14) gets a response. See [Upstream](#upstream). Each step needs your approval when it comes. | Workstream 7. |
| D10 | Does the bridge assign a spool to a tool from its tag's UUID? | Answered, 2026-12-04: yes, as workstream 8, which is built. A fresh tag load of a spool that isn't in the tool's location moves the spool there and takes it as loaded, wherever the spool was, even active in a running print on another printer: the tag is definitive. An archived spool's tag and a UUID two spools share are flagged instead. See [Loading a tagged spool](#loading-a-tagged-spool) and rows S15 to S19, X17 and X18 in [scenarios.md](scenarios.md). | Workstream 8. |
| D11 | The bridge writes nothing to an INDX today (BF14). Does the flow for printers with no tag reader target the INDX, or only the MK4 family? | Answered, 2026-12-04: the INDX. Workstream 6 waits on workstream 7 of [bridge-fixes.md](bridge-fixes.md), "Writes to toolchangers", for the write to the printer. | Workstream 6. |
| D12 | The Core One L has no tag reader fitted. Does it get one? | Answered, 2026-12-04: yes, before the INDX upgrade. Fitting it is a prerequisite of workstream 5 and of workstream 8's live check, and the upgrade is the deadline for both. The reader was fitted by 2026-12-08. | Workstreams 5 and 8. |
| D13 | What does the tool do when a spool in Spoolman lacks a field its tag needs? | Answered, 2026-12-05: it refuses to write and names the field. Spoolman leaves the vendor, the filament's name, its material, and its weight optional, and the material must also fit the printer's name rule: one to seven characters from `a-zA-Z0-9_-`. Ross confirmed that the bridge does the same in workstream 9: a tap on a spool with a missing field writes nothing, and the bridge names the field. | Workstreams 4 and 9. |
| D14 | If the upstream `pn5180` component fails workstream 2, what replaces it? | Answered, 2026-12-05: it failed, because a write between polls never reached the tag. The fix is one call, so it's sent upstream as [randybb/esphome-components pull request 1](https://github.com/randybb/esphome-components/pull/1), and the device pins a fork that has it until upstream has the fix and builds on a released ESPHome ([The device](#the-device)). | Nothing. |
| D15 | Does a tag with the assigned spool's UUID confirm an unconfirmed swap? | Answered, 2026-12-08: yes, when the swap is open on the spool that's both active and assigned, the unload that opened it had no job showing, the load is a tag load with that spool's instance UUID, and no job shows. A tag never confirms a runout swap. A blind spell between the unload and the tag load, meaning a bridge restart, a poll that couldn't read the printer or Spoolman, or a printer reboot, means no confirmation; Ross confirmed on 2026-12-08 that a printer reboot and a poll that couldn't read Spoolman both count. The signal proposed here, a reading with no UUID between the unload and the load, was dropped: the `F8-change-filament` and `F9-m600` traces show such a reading in a filament change during a print, whose reload brings the old spool's UUID back, so it can't tell a runout reload from a tag load. Whether a job showed at the unload is the test instead, and an unload with a job showing bars the confirmation. A runout, its reload and a cancel that all fall between two polls look like an idle unload, an accepted limit. Q13 in [scenarios.md](scenarios.md). | Workstream 8. |
| D16 | Can the attach choice replace an instance UUID that a spool already has? | Answered, 2026-12-05: yes, after a confirmation that shows both UUIDs. A spool the bridge has written to a printer already has a UUID, and its factory tag can't be rewritten to match. | Workstream 4. |
| D17 | Where is a capability container that overstates the tag's size refused? | Answered, 2026-12-05: in the station client, which refuses to write an image whose container claims more than the chip has. Every driver then gets the check, and the device stays a transport. | Workstream 2. |
| D18 | Does a tag the station writes copy the factory tag's layout: a size byte of `0x27`, so a 312-byte image, and a URI record before the OpenPrintTag record? | Answered, 2026-12-06, after the Prusa app test: a 312-byte container, `E1 40 27 01`, no URI record, and a record payload of at most 255 bytes, so the record is in the short NDEF form. The image holds zeros after the terminator. On one Android phone, the Prusa app answered "scan failed" to the record in the long form, which a payload over 255 bytes needs, and read the same fields in the short form with and without a URI record. The likely cause is the long form, so the station writes the short form and leaves the URI record out. The specification's reference utilities write the long form. The first answer, 2026-12-05, copied the size and left the URI record out. [What has run](#what-has-run) has the app test. | Workstream 3. |
| D19 | What makes the bridge write a tag? | Open. The direction: fields on a spool in Spoolman, such as a checkbox, tell the bridge what to write to a blank tag that it sees at the station, so a tap makes a tag for a spool that has none. Still to decide: what happens when two spools ask at once, whether a tag that isn't blank can be written, and what a tap does when no spool asks. | Workstream 9. |
| D20 | How does the package carry `cbor2` and `aioesphomeapi`? | Answered, 2026-12-05: as an optional extra named `station`, which the `dev` extra includes so that the unit suite can import them. The image installs no extras, so it doesn't carry them before the bridge uses them. Workstream 9 then chooses between making them requirements of every bridge and keeping the extra for bridges that have a station. | Workstreams 2, 3, and 9. |

## Goals and non-goals

The goals:

- A tag the station writes loads on a Core One, Core One Oak, or Core
  One L as a tag load, the printer tracks usage on it, and the bridge
  never writes over it. A spool that isn't active, assigned to the
  tool's Spoolman location and then loaded, is charged with no flag.
  Since workstream 8, the load alone is enough, and a reload of the
  active spool from its tag confirms it (D15).
- A spool with a factory tag gets into Spoolman from one scan, with the
  identity the printer reports for it.
- For a printer with no tag reader, a scan at the station assigns the
  spool to a tool, and the bridge charges that spool and writes the
  printer.
- The ESPHome configuration and the wiring are in this repository.

Not in scope:

- **Other bridge changes.** The codec and the station client live in
  the bridge's package, and the poll loop doesn't use them until
  workstream 9. The plan's bridge changes are workstreams 8 and 9, and
  it depends on one that's planned elsewhere: writes to multi-tool
  printers (BF14).
- **Charging from the tag.** The bridge charges from the printer's
  extrusion counters. The tag's consumed weight is the printer's own
  record.
- **Other tag formats.** The station handles OpenPrintTag on ISO 15693
  tags only.
- **Home Assistant.** The tool talks to the device directly. The device
  can also join Home Assistant, but nothing depends on it.
- **A user interface.** The command line is a developer script, and
  Spoolman's own fields are the expected way to ask for a tag (D19). A
  page or a display on the device can come later.

## What exists already

No existing project does what's needed. Two supply parts: the `pn5180`
ESPHome component is the transport, and Spoolman's decoder checks the
codec.

| Project | What it offers | Why it isn't enough |
| --- | --- | --- |
| [SpoolSense](https://github.com/SpoolSense/spoolsense_scanner) | ESP32 firmware and middleware that read and write several tag formats, with Spoolman sync. | It targets Klipper. It finds a spool by its own `nfc_id` field, and its OpenPrintTag library declares no setter for the tag's `instance_uuid`. |
| Spoolman 0.27.0 and later | A tag table keyed on the chip's UID, a scan endpoint, and since 0.27.1 an OpenPrintTag decoder. | It decodes, and since 0.27.1 it can create a spool from a decoded tag. It never writes a tag, and it doesn't store the instance UUID. |
| [randybb/esphome-components](https://github.com/randybb/esphome-components) | ESPHome components for the PN5180 and for OpenPrintTag, MIT licensed. The reader reads a tag's whole memory and writes bytes at an offset. | It encodes only the aux region, and it does that in a Home Assistant integration. |
| [phoenix-opentag](https://github.com/Ricky1966/phoenix-opentag) | The same split as this plan: the host builds the tag image and the ESP32 writes bytes. | It's AGPL, so it's a precedent and not code to copy. |

## Design

The device is a transport. It reports the tag on the reader, returns the
tag's memory, and writes bytes. The tool does everything that needs to
know what a tag means.

| Part | Where | What it does |
| --- | --- | --- |
| Device | ESP32 with a PN5180, on ESPHome | Reads the chip's UID and the tag's memory. Writes bytes at an offset. |
| Codec | Python, in the bridge's package | Decodes a tag image to fields, and encodes fields to a tag image. Derives the UUIDs the way the firmware does. |
| Station client | Python, in the bridge's package | Talks to the device with `aioesphomeapi`. Reads a tag, writes an image, and applies the device's caller rules: the size check (D17), the retries, the read-back, and the two writes for a tag whose reader copy is smaller than the image, such as a blank tag. |
| Spoolman steps | Python, in the bridge's package, beside its Spoolman modules. Ross confirmed the place on 2026-12-05: the bridge owns these steps. | The parts of a write, an import, and an attach that touch Spoolman: refusing a spool with a missing field (D13), minting and storing the UUID, registering the chip's UID for a write and an attach (D7), and for an import, the create call and the used weight (D4, D6). |
| Command line | A developer script, in `script/` | An add-on to the bridge. Runs the scan, import, attach, and write commands by hand, over the bridge's package, and holds only the prompts. It could later ask a running bridge to act instead of driving the station itself. The bridge serves no requests today, so that needs a design first. |
| Bridge | Python | Later, drives the station client itself and writes tags from Spoolman's fields (D19, workstream 9). |

In this plan, "the tool" means the codec and the station client with
whatever drives them: the command line now, and the bridge after
workstream 9. The codec needs `cbor2` and the station client needs
`aioesphomeapi`. How the package carries them is D20.

The tool calls the device's ESPHome API actions directly. An action
returns a response, and an action's arguments fit in one API message of
up to 32,768 bytes, so a 316-byte image as hex fits.

### Identity

The printer reports a tag's `instance_uuid` field as it's stored. When a
tag has no such field, the printer derives a version 5 UUID from the
chip's 8-byte UID, in the namespace
`31062f81-b5bd-4f86-a5f8-46367e841508`, with the `0xE0` byte first.

The bridge keeps a spool's instance UUID in the spool's extra field,
which `uuid_field` names and which defaults to `instance_uuid`. It
compares the UUID the printer reports with the UUID of the spool in the
tool's location. It doesn't choose the loaded spool by the reported
UUID. See
[Loading a tagged spool](#loading-a-tagged-spool).

The tool follows from that:

- **A tag the station writes** carries the spool's instance UUID from
  Spoolman (D3).
- **A factory tag** keeps its identity. The tool stores the tag's
  instance UUID, given or derived, on the spool that Spoolman creates
  for it.

Store the UUID lowercase, hyphenated, and JSON-encoded, so the stored
value includes the quotation marks. The bridge reads a value that isn't a
JSON string as no UUID. A JSON string that isn't a hyphenated UUID is
worse: it never matches the printer, the bridge flags the spool, and the
bridge can't write that spool to a printer.

The bridge registers the extra field in Spoolman, as a text field named
"Instance UUID", before it first stores a UUID. It does that only for a
printer with a tag reader. The tool registers the field the same way
when Spoolman doesn't have it. The command line needs the field for
every command. It takes the field's name and Spoolman's URL from its own
options, not from the bridge's settings, and with no field name set it
stops and says so.

On a printer with no tag reader, the bridge neither writes nor compares
UUIDs. There, the stored UUID serves the station's own lookup, and a
later load of the spool on a printer with a reader.

### What a tag must carry

A tag that lacks one of these fails in a way that's hard to see, so a
write refuses a spool that can't supply them (D13). That check is one of
the Spoolman steps, not the codec's: the codec's encoder refuses a value
of the wrong type or size and an image with no `material_class`, and it
encodes any other set of fields. The decoder is more lenient than the
encoder: a factory tag can carry the brand, material, and package UUIDs
with no names, and the decoder accepts it.

| Field | Why |
| --- | --- |
| `brand_name`, and `material_name` or `gtin` | The firmware derives the material and package UUIDs from them when the tag doesn't store those UUIDs. The bridge recognizes a tag load by those UUIDs, not by the instance UUID. Without them the bridge sees a menu load and writes over the tag's values. |
| `material_type` or `material_abbreviation`, as a name the printer can set | The printer uses it as the filament's name. The printer applies the tag only when it can set the name, and either the name is a preset's or no temperature below is missing. Otherwise the load stops at the tag's detail screen. As read in the firmware source, that holds for builds without the HT hotend option; [What isn't verified](#what-isnt-verified) has the Core One and Core One L case. |
| `min_print_temperature`, `max_print_temperature`, `min_bed_temperature`, `max_bed_temperature`, and `preheat_temperature` | For a name that isn't a preset's, the load needs them. For every tag, the printer shows and uses the tag's values, not Spoolman's. |
| `primary_color` | The printer shows the tag's color, not Spoolman's. |
| `nominal_netto_full_weight` or `actual_netto_full_weight` | Without a full weight the printer can't track usage. It warns and stops tracking. |
| A full length, or `density` and `filament_diameter` | The printer converts extrusion to grams with the full weight and the full length. With no length it estimates one from the density and diameter, which default to 1.24 g/cm³ and 1.75 mm. A tag with neither counts wrong for a material that isn't close to PLA. |
| An aux region that's present, well formed, and writable | The printer writes `consumed_weight` there. If it can't, it warns and stops tracking. A tag with no aux region can make that write fail in a path that looks like a crash: the firmware's usage tracker calls `bsod_unreachable()` when the region is missing. That's read in source, at `7d9a6f1`, and not confirmed on a printer. The encoder always writes an aux region. |

The bridge doesn't write a tool loaded from a tag (Q11), so a change to
a spool's name, color, or temperatures in Spoolman doesn't reach the
printer. Write the tag again after such a change.

Q11 has one exception. After a runout, the reload keeps the old spool's
tag data on the tool, and the bridge writes the new spool over it (P2).

The image has a capability container, an NDEF message with one record of
type `application/vnd.openprinttag`, and a payload of three CBOR maps:
meta, main, and aux. On an ICODE SLIX2 tag the image can't be longer
than 316 bytes, blocks 0 to 78, and the station writes 312, blocks 0 to
77 (D18). Block 79 is a counter that can't be written. The aux region
starts on a block boundary.

The station's record payload is at most 255 bytes, so the record is in
the short NDEF form. The image is 312 bytes: the container `E1 40 27 01`,
the message TLV `03 FF 01 1E`, the record head `D2 1C FF`, the type, the
payload, the terminator `FE`, and zeros up to the end. The payload leaves
a main region of 217 bytes beside the aux region, which starts at payload
byte 221. That's 13 bytes less than a payload that fills the tag, and
the largest mapping needs 223 when a spool has five secondary colors, so
`write` refuses such a spool.

The Prusament factory tag, read at the station on 2026-12-05, has the
size the station writes: its capability container is `E1 40 27 01`. Its aux region is an empty map at
byte 276, the start of block 69. It differs from a station tag in three
ways: its NDEF message has a URI record before the
`application/vnd.openprinttag` record, its payload fills the tag, and the
terminator is the last byte (D18).

### What a scan leads to

The tool looks the tag's instance UUID up among every spool in Spoolman,
archived spools included. Spoolman leaves archived spools out of a list
unless asked, and a lookup that misses one imports a duplicate.

| What the scan finds | What the tool does |
| --- | --- |
| A tag whose instance UUID is on a spool in Spoolman | Shows the spool. After workstream 6, offers to assign it to a tool's location. |
| An OpenPrintTag that Spoolman doesn't know | Offers two choices: import it as a new spool, or attach it to a spool that's already in Spoolman. |
| A blank tag, or a tag that isn't an OpenPrintTag | The command line offers to write it from a spool you choose. In the bridge, Spoolman's fields choose the spool (D19). |

The attach choice is for a spool you entered by hand before you scanned
its factory tag. An import would give that spool a twin, and the bridge
would then flag every load of it.

Attach can replace a UUID that the spool already has, after a
confirmation (D16). What the bridge then does depends on the spool:

- If the spool isn't loaded, the bridge has nothing to write.
- If it's loaded from the menu on a tool the bridge last wrote, the
  change is an edit (W14). The printer still holds the old UUID, and the
  bridge writes the tool again when the printer is idle.
- If it's loaded from its factory tag, the bridge writes nothing (Q11),
  and the new UUID ends the conflict that Q10 flagged.

### Writing a tag

1. The tool reads the chip's UID and the tag's memory from the device.
2. It reads the spool, its filament, and its vendor from Spoolman. If a
   field the tag needs is missing, it stops (D13).
3. If the spool has no instance UUID, the tool mints one and stores it on
   the spool, before it writes anything to the tag.
4. It encodes the image, with `consumed_weight` set from Spoolman's used
   weight (D6).
5. It writes the image through the device, then reads the tag back and
   compares it with the image.
6. It registers the chip's UID as a Spoolman tag (D7).

The UUID goes on the spool first so that a tag never carries a UUID that
Spoolman lacks. If a later step fails, do the write again: it finds the
spool's UUID and writes the same image.

A blank tag takes two writes. The reader sizes its copy of the memory
from the capability container, so on a blank tag it holds only blocks 0
and 1, 8 bytes, and refuses a write past them. The tool writes the
4-byte capability container first, waits for the reader to read the tag
again at its new size, and then writes the rest. The same two writes
apply to any tag whose new container claims more than the reader holds,
such as a tag that's rewritten at a larger size. On an ICODE SLIX2 tag,
the reader holds 312 bytes with the factory tag's size byte, `0x27`, and
would need `0x28` to hold a 316-byte image. The station writes 312-byte
images (D18). The size byte must not
claim more than the chip has (D17). See
"What a caller must know" in
[`esphome/README.md`](../esphome/README.md#what-a-caller-must-know) for
why.

### Importing a factory tag

1. The tool reads the chip's UID and the tag's memory from the device.
2. It decodes the image, and derives the instance UUID if the tag stores
   none.
3. For an import, it checks that Spoolman is 0.27.1 or later, and
   refuses if it isn't. It sends the image to Spoolman's scan endpoint
   with the format `openprinttag` and `create: true` (D4). Spoolman
   decodes nothing when the request doesn't name the format. It answers
   200 whether or not it created anything, so the tool reads the answer:
   - **`created` is true.** Spoolman made the spool, with its filament
     and vendor, and registered the chip's UID (D7). The tool sets the
     spool's used weight to the tag's `consumed_weight` (D6), so a
     part-used spool arrives with the right remainder.
   - **The UID is already linked to a spool.** Nothing new was created.
     The tool names the spool it found and asks whether to attach the
     tag to it, whether or not that spool has a UUID. That one prompt
     shows the old and new UUID when it replaces one (D16). If you decline, it
     changes nothing and says so. A spool linked by hand in Spoolman and
     an import that stopped after the create both arrive here, and the
     tool can't tell them apart. So when the spool has no instance UUID
     and a used weight of 0, and the tag has a `consumed_weight`, the
     tool shows that weight and offers to set it. Otherwise it leaves the
     used weight alone.
   - **The UID is linked to a filament, or nothing was created.** The
     tool stops and says which. Spoolman creates nothing for a tag that
     isn't FFF, for values it refuses, and for a payload it can't decode.
4. For an attach, it takes the spool you chose, and registers the chip's
   UID as a Spoolman tag when Spoolman is 0.27.0 or later (D7). It stops
   if another spool or a filament holds the UID.
5. It stores the instance UUID on the spool. An attach asks first when
   that replaces a UUID (D16).

Spoolman reuses a vendor whose name equals the tag's `brand_name`, case
and spaces included. It reuses a filament of that vendor when all of
these match the tag: the name, the material, the color as six lowercase
hex digits with no alpha, the diameter within 0.01 mm (1.75 when the tag
has none), and the nominal weight within 1 g. A tag with no name or no
material type reuses nothing. The created spool gets the tag's actual
full weight and the empty spool's weight, and no location, lot number,
or comment.

A new spool takes three calls: Spoolman's create, the used weight, and
the UUID. An import that stops between them leaves a spool with no
instance UUID, and after a stop before the second call, a used weight
of 0 as well. Run the import again in both cases. The scan finds the
linked spool, the tool offers the tag's weight when the spool's is 0,
and it stores the UUID.

The tool writes nothing to a factory tag. Its main region can be
write-protected, and the specification forbids moving a tag's regions.

### Loading a tagged spool

Since workstream 8, the bridge takes the loaded spool from a tag load as
well as from the tool's Spoolman location. The README's [Loading a tagged
spool](../README.md#loading-a-tagged-spool) is the user's description,
and rows S4 and S15 to S19, X17 and X18 in [scenarios.md](scenarios.md)
are the bridge's.

It acts on a *fresh tag load* only: the first material a tool shows
after an unload that wasn't during a print the bridge saw, when that
material is a tag's with an instance UUID, no job shows, no print has
started since the unload, and the bridge accounted the tool at every
poll since the unload, with no restart and no printer reboot. Q10's
trust rules don't apply: they need the active spool certain and no other
spool with the UUID, and a spool loaded from outside the location fails
both.

- A tag with the assigned spool's own UUID confirms the unconfirmed
  swap the unload opened (D15, S4).
- A tag whose UUID one unarchived spool has, and no archived one, moves
  that spool into the tool's location, wherever it is: no location, a
  shelf, or another tool's location on this printer or another. At the
  next poll the bridge takes it as loaded, as a claim: the usage since
  the unload moves to it, and the spool that was in the location, a
  staged one included, is moved out (S15, S16, X17). The move re-reads
  the spool first, as an eviction does. The tag overrides a Spoolman move
  made since the unload: the tag's spool goes back in, and a spool moved
  in gives way (S15, S16). A spool that a running print on another
  printer is charging moves too (X18). If that printer still has it
  loaded, which means two tags share a UUID, it keeps charging the spool
  until its next unload, and the spool is flagged as active in both
  tools. If that printer's print changed filament, its unconfirmed swap
  takes the S3 path: no active spool, the print's usage held for the next
  spool, and the flag that the spool was unloaded, then moved out.
- An archived spool's UUID (S17) and a UUID two or more spools have (S18)
  are flagged until the next unload or a claim, and nothing moves.
- A UUID no spool has is logged with a pointer to the tag station (S19).

The bridge reads the archived spools with the tag's UUID once per tag
load, since the spool list it reads each poll leaves them out. A failed
read is logged once and retried, and the load waits for it.

### Printers with no tag reader

The station assigns a scanned spool by moving it to the tool's Spoolman
location. The bridge then charges that spool and writes the filament to
the printer, as it does for any spool. How you choose the tool is open
(D8).

Assign before you load. A spool moved into the location of a tool that's
already loaded is only staged (S13), and the bridge writes the printer
at the next unload.

The bridge refuses every write to an INDX today (BF14). On an INDX the
assignment and the charges are expected to work, but charging on an INDX
is untested. The write to the printer waits on workstream 7 of
bridge-fixes.md (D11). The flow works in full on the
models with no tag reader that the bridge writes to: the MK4, MK4S,
MK3.9, and MK3.9S.

Only tool 0 of a Core One, Core One Oak, or Core One L reports UUIDs
today. The firmware has no tag reader on its INDX builds.

On a printer with no tag reader, nothing updates the tag's
`consumed_weight`. Spoolman stays the record of what's left.

## The device

These files go in the repository:

| Path | What it holds |
| --- | --- |
| `esphome/tag-station.yaml` | The device's configuration. Wi-Fi and API keys come from `!secret`, so the file holds nothing private. |
| `esphome/secrets.example.yaml` | A template for `secrets.yaml`, which git ignores. |
| `esphome/components/tag_station/` | A small local ESPHome component, described below. |
| `esphome/README.md` | The wiring, how to flash the device, the two actions, and how the tool reaches it. |

The configuration pins the external `pn5180` component to a commit of a
fork, `ross/esphome-components` at `6655b0a`. That commit is upstream's
`7cecbc4` plus one fix. The upstream repository changes often and has one
author, so the device doesn't follow its main branch.

- **Why `7cecbc4`.** The plan was read at commit `fcdc3c0`. Commit
  `4933f76` and later, `fcdc3c0` among them, call `setup_wake_interrupt`,
  which ESPHome 2026.11.2 doesn't have, so they don't compile on it.
  `7cecbc4` is the parent of `4933f76`. Between `7cecbc4` and `fcdc3c0`
  only the reader's `pn5180.cpp` and `pn5180.h` differ, in helper
  substitutions, and nothing in `openprinttag`.
- **Why a fork.** Upstream's `write()` sends its frames in the RF
  configuration that's loaded, and each poll ends with the ISO 14443A one
  loaded, so a write from an API action never reached the tag. The fix
  loads the ISO 15693 configuration first. When upstream has the fix and
  builds on a released ESPHome, pin upstream again.

The `pn5180` component gives a tag's memory only to C++ listeners, and
its `openprinttag` component passes on only the decoded record. The local
component is a small listener. It keeps the memory of the tag on the
reader and offers two API actions: one returns the UID and the memory,
and one writes bytes at an offset. It needs only the reader's public
API, `add_listener` and `write`. The fork is for the fix inside the
reader, not for the local component.

Both stages are in the one file, `tag-station.yaml`. The first stage is
the upstream `pn5180` and `openprinttag` components, which report the UID
and the decoded fields of a tag. That's enough to check the hardware. The
second stage is the `tag_station` component and two `api` actions,
`read_tag` and `write_tag`. [`esphome/README.md`](../esphome/README.md)
is the reference for both actions.

### Wiring

There are two mappings: one for an ESP-WROOM-32 development board, and
one for an ESP32-DevKitC with a WROVER module, which is the board the
station is built on. The PN5180's pin names come from the component's
documentation, so check them against the labels on your module.

#### ESP-WROOM-32 development board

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
them for its memory, so BUSY and RST move on such a board. The mapping
for a WROVER module below also works here.

#### ESP32-DevKitC with a WROVER module

The module keeps GPIO16 and GPIO17 for its PSRAM, and the board doesn't
connect those header pins. That comes from Espressif's
[ESP32-DevKitC V4 guide](https://docs.espressif.com/projects/esp-dev-kits/en/latest/esp32/esp32-devkitc/user_guide.html),
which describes them as available only on boards with a WROOM or SOLO
module. The board has no LCD, microSD slot, camera, or on-board JTAG, so
nothing else shares these pins. This mapping also works on a WROOM-32
board.

| PN5180 pin | ESP32 pin | Note |
| --- | --- | --- |
| 5V | 5V | Powers the RF driver. The field stays on all the time. |
| 3.3V | 3V3 | The logic supply. |
| GND | GND | |
| SCK | GPIO18 | |
| MISO | GPIO19 | |
| MOSI | GPIO23 | |
| NSS | GPIO5 | The chip select. GPIO5 is a strapping pin, and it's the usual chip select on these boards. |
| BUSY | GPIO34 | Required. An input-only pin, which suits a line the PN5180 drives. |
| RST | GPIO27 | Optional, and recommended. |
| IRQ | GPIO35 | Optional, and recommended. An input-only pin, which suits a line the PN5180 drives. |
| REQ | Not connected | A high level at reset starts the chip's firmware download mode. |
| AUX, GPIO | Not connected | |

## Risks

- **The ESPHome component is new.** Its PN5180 and OpenPrintTag work
  dates from October 2026, it has one author, and it has no issue
  history to judge its writes by. Workstream 2 tests it before anything
  is built on it. It did fail there: a write between polls never reached
  the tag. The device pins a fork with the fix (D14), and with it every
  write in workstream 2 read back.
- **A badly formed tag can upset the printer.**
  [Spoolman issue 1315](https://github.com/Donkie/Spoolman/issues/1315)
  reports a tag, written by another application, that made a Core One
  restart with a thermistor error. A tag written by the Prusa app worked.
  Workstream 5's comparison of the station's image with one from the
  Prusa app is still to do. Two station tags, one for a preset material and
  one not, have loaded on the Core One L with no fault.
- **The INDX upgrade is a deadline.** The Core One L becomes an INDX in a
  few months, and the INDX firmware has no tag reader. Workstream 5,
  workstream 8's live check, and the tag traces must finish before the
  upgrade.
- **Range.** The specification's reader has a 75 mm antenna and 1 W of
  RF power. A PN5180 module reaches a few centimeters, so hold the tag
  against it.
- **Two usage counters.** The printer adds to the tag's
  `consumed_weight`, and the bridge charges Spoolman from the extrusion
  counters. They agree when the tag is written and drift afterward.

## Workstreams

Each workstream ends with something that works without the next one.

| # | Workstream | Waits on | Done when |
| --- | --- | --- | --- |
| 1 | Hardware bring-up: the wiring, and the first-stage configuration. | Nothing. | The device reports the UID and the fields of the factory tag on a Prusament spool. |
| 2 | The local component, its two actions, and the station client. | Workstream 1. | The unit suite covers the station client with a fake device. A developer script in `script/` reads the factory tag's memory and saves it as a test fixture. It writes a copy of that image to a blank tag in two steps and reads the same bytes back. It then writes a 316-byte image with a size byte of `0x28` over that copy, which is a transport check that needs no codec. That write also takes two steps, because the new container claims more than the reader holds. A read of block 79 after the container step, and again after the image, shows it unchanged. The client refuses an image whose capability container overstates the tag (D17). `AGENTS.md` describes the new module and the script. |
| 3 | The codec, in the bridge's package. | Nothing. | It decodes the firmware's stub tag, the specification's sample tag, the reference utilities' fixtures (D2), and the factory tag's fixture. It derives the instance UUID in the specification's example from that example's UID. In the integration suite, Spoolman's decoder reads its images to the same fields, which needs Spoolman 0.27.1 or later. `AGENTS.md` describes the new module. |
| 4 | The command line: scan, import, attach, and write, with the Spoolman updates. | Workstreams 2 and 3. | Each command works against the device and a Spoolman. A write reads the tag back and compares it. A write and an attach skip the Spoolman tag on a Spoolman older than 0.27.0, and an import refuses on one older than 0.27.1. The Spoolman steps of a write, an import, and an attach go where the design table says, and the unit suite covers them. The script, in `script/`, holds only the prompts. The README has a section for the station, and `AGENTS.md` describes the new module and the script. |
| 5 | Acceptance on the printer. | Workstream 4. A tag reader fitted to the Core One L (D12). | The station's image matches a Prusa app image of the same data in every field the printer reads. The printer reports the instance UUID that the codec derived for the factory tag. A tag the station wrote goes on a spool that isn't the active one. That spool is assigned to the tool's location and then loaded. It loads on the Core One L as a tag load, the printer tracks usage on it, and the bridge charges the spool with no flag. |
| 6 | Assigning a scanned spool to a tool. | Workstream 4. D8. For an INDX, workstream 7 of bridge-fixes.md (D11). | A scan at the station moves the spool to a tool's location, and after the next load the bridge charges that spool and writes the printer. |
| 7 | Upstream. | Workstream 2. D9. | The issue is answered, and the local component is removed or kept. |
| 8 | The bridge assigns a spool from its tag (D10). | D15, answered 2026-12-08. Workstream 5's reader for a live check. | Loading a tagged spool that isn't in the tool's location moves it there, with scenario rows, tests in both suites, and the README updated. Done in both suites on 2026-12-08; of the live check, checks 1, 2, 6, 7 and 8 passed on 2026-12-09, checks 3 to 5 are skipped by choice, and checks 9 to 11 are still to run. Its steps are "Tag loads" in [live-checks.md](live-checks.md#tag-loads). |
| 9 | The bridge drives the station (D1). | Workstreams 2, 3, and 4. D19, D20. | With a station configured, the bridge writes a blank tag at the station for the spool that Spoolman's fields name, with scenario rows, tests in both suites, and the README and `AGENTS.md` updated. The two libraries are packaged as D20 says. With no station configured, the bridge behaves as it does today. |

Workstream 5 and workstream 8's live check must finish before the INDX
upgrade.

Workstreams 3 and 8 need no station hardware.

A Prusament spool with a factory tag is on hand. It's the first tag the
device reads, the codec's real sample, and the import command's test.
The station never writes to it.

[printer-behaviors.md](printer-behaviors.md) has two tag traces.
`F4-load-tag`, recorded on 2026-12-08 with the printer's tag reader
fitted (D12), covers F4 and F24's idle tag check. `F4c-load-factory-tag`,
recorded on 2026-12-09, is a factory tag's load with a slow insertion
(F49). F24 across a
filament change with a tagged spool is still to record, and it shares
workstream 5's deadline.

### What has run

Workstreams 1 to 4 are done. Workstream 3, the codec, needed no
hardware, and its tests are its record. Workstream 4's steps and command
line are in `tagsteps.py` and `script/tag-station`. The unit suite runs
them over a fake device and a fake Spoolman, and the integration suite
runs an import, an attach, and a write over a fake device against
Spoolman 0.27.1 (M13 to M15). Spoolman's decoder reads the written image
as the spool. On 2026-12-06 all four commands ran on the station against a
throwaway Spoolman 0.27.1. The results are below. Workstream 5 ran
on 2026-12-08: a load from the factory tag, loads from two tags the
station wrote, and a short print. On 2026-12-09 the printer reported the
factory tag's instance UUID, and one criterion is still open: the
comparison with a Prusa app image. For workstreams 1 and 2, these
ran on hardware on 2026-12-05, with the fork's fix. The reads and writes went through the station client and
`script/tag-station`:

- A blank ICODE SLIX2 tag read as 8 zero bytes. The copy of the factory
  image went on in two steps and read back with the same 312 bytes.
- The Prusa phone app then showed the factory spool's data for that
  tag, checked by eye. Workstream 5 compares the fields.
- On the same tag, a 4-byte write changed the size byte to `0x28`. The
  reader then held 320 bytes, and block 79 was `00 00 00 00`. A 316-byte
  image with a nonzero last block went on and read back, and block 79
  was still `00 00 00 00`.
- One ISO 14443A tag showed its UID on the sensor. `read_tag` reported
  no tag, and nothing was written.

For workstream 4, on 2026-12-06, with the station and a throwaway
Spoolman 0.27.1:

- On the factory Prusament tag, `scan` reported an OpenPrintTag that no
  spool has. `import` created spool 1 in Spoolman, with its vendor,
  filament, initial weight of 1074 g, and spool weight of 277 g, linked the
  UID, and stored the derived instance UUID on the spool. A second `scan`
  named spool 1. A second `import` found the tag already on spool 1 and
  changed nothing. Nothing was written to the factory tag.
- A test tag held a copy of the factory image. `write 2` refused without
  `--overwrite`. `attach 3` linked the UID and stored the UUID, and a second
  `attach 3` changed nothing. `attach 2` refused, because the UUID is on
  spool 3. `write 2 --overwrite` refused while Spoolman linked the UID to
  spool 3. `write 2 --overwrite --yes`, run off a terminal, showed the tag's
  contents, answered no, and changed nothing.
- After an unlink, `write 2 --overwrite` with a typed yes wrote spool 2,
  whose material is `petg` in Spoolman and went on the tag as `PETG`. It read
  the tag back and linked the UID. `scan` then named spool 2, and a second
  `write 2` found the tag already holds the image.

The Prusa app on Android read that test tag as the station's layout changed:

| Image | URI record | Record head | Result |
| --- | --- | --- | --- |
| The station's write, 312 bytes, a 269-byte payload | No | Long | "Scan failed", twice |
| The same fields plus the factory tag's URI record, 312 bytes | Yes | Short | Read, and showed the tag's own data |
| The same fields, 288 bytes, a 248-byte payload | No | Short | Read |
| The same fields, a 312-byte container, a payload capped at 255, zeros after the terminator | No | Short | Read |

So the likely cause of the failure is the long form, which a payload over
255 bytes needs. The four images don't separate the long form from the
payload size, and the run covers one phone, one app version, and one test
tag. The app read the short form with and without the URI record. The
station writes the last layout (D18). The image the app read is
`tests/fixtures/station-written-tag.bin`.

On 2026-12-08 the Core One L, with a tag reader fitted (D12), loaded the
Prusament spool from its factory tag. This is the first run toward
workstream 5, and by itself it meets none of the workstream's criteria:

- The spool was in Spoolman already, entered by hand, with the instance
  UUID `37bbcd29-f15a-5674-988a-d0bae73466cd`. That's the UUID `scan`
  derived for the factory tag on the station, from the chip's UID.
- The spool was assigned to the tool's location in Spoolman first, and then
  loaded. The printer recognized the tag and loaded the spool.
- The bridge wasn't polling during the load: the printer's network cable was
  out. At its first poll afterward the bridge logged a reboot, one unload,
  and a swap from the spool it had as active to the factory spool. It
  charged the 342 mm that the tool counted after the unload to the factory
  spool, moved the old spool, which was still in the location, to no
  location, and flagged neither spool.

The bridge saw the result of the load and not its sequence. Its log names
no UUID, so the run shows that the bridge raised no UUID conflict, not what
the printer reported. The printer's answer wasn't recorded.

Later on 2026-12-08 the printer loaded a tag the station wrote, with the
bridge polling:

- `script/tag-station write 10 --overwrite`, against the deployed Spoolman
  0.27.1, wrote spool 10 to the test tag: Printed Solid, Black, PETG, the
  spool's own instance UUID, and a consumed weight of 591.2 g. `scan` then
  named spool 10, and the tag's image equaled a fresh encode of the spool.
  The Prusa app on the same Android phone read the tag.
- The tag went on the spool. The spool was assigned to the tool's location
  in Spoolman, and then the factory spool was unloaded and spool 10 loaded.
  The printer took the load from the tag.
- The bridge logged the spool as staged, then one unload and a swap from
  the factory spool to spool 10. It held usage while the tool reported no
  filament, then charged 119 mm and 22 mm to spool 10. It moved the
  factory spool to no location, flagged neither spool, raised no UUID
  conflict, and sent the printer no write.

After the load, the printer's `GET /api/v1/filament` answered this for the
tool, less its `index`. `boot_id` and `sensors_enabled` sit outside the
tool's entry:

```json
{
  "extruded": 483,
  "unload_count": 2,
  "extruded_at_unload": 342,
  "filament_present": true,
  "material": {
    "name": "PETG",
    "nozzle_temperature": 230,
    "preheat_temperature": 170,
    "bed_temperature": 85,
    "color": "#181818",
    "material_uuid": "99abc1b3-c9b6-51d5-a44f-833589b5fa55",
    "instance_uuid": "57d6a76c-e0a2-4438-bd78-41c55917125e"
  },
  "tag": {
    "full_weight": 1000.0,
    "full_weight_is_nominal": false,
    "remaining_weight": 408.7
  }
}
```

Against what the station wrote:

- `instance_uuid` is the tag's, which is spool 10's in Spoolman.
- `material_uuid` is the UUID the printer derived from the brand name,
  Printed Solid, and the tag's `material_name`, Black, which the station
  took from the filament's name. The codec derives the same value. The tag
  stores no brand or material UUID. There's no `package_uuid`, and the tag
  has no GTIN.
- The name and the three temperatures equal the tag's. They also equal the
  printer's PETG preset, so the answer doesn't tell the two apart. The tag's color is
  `1b1b1b`, and the printer reports `#181818`, which is the rounding the
  bridge's color comparison already allows for.
- The full weight is the tag's actual full weight. The remaining weight is
  0.1 g under the full weight less the tag's consumed weight.

That meets these of workstream 5's criteria: a tag the station wrote goes
on a spool that isn't the active one, the spool is assigned and then
loaded, it loads on the Core One L as a tag load, and the bridge charges
the spool with no flag.

The printer then printed from spool 10, and the print was canceled after
about five minutes of extrusion:

- The tool counted 324 mm. Over the same polls the printer's
  `remaining_weight` for the tag fell from 408.7 g to 407.8 g, in steps of
  0.1 g.
- The bridge charged spool 10 those 324 mm in ten charges, about 1 g, and
  flagged nothing.
- After the unload, `script/tag-station read-image` read the tag at the
  station. Its consumed weight was 592.24 g, up from the 591.2 g the
  station wrote. Three bytes of the image differed, all in that value. The
  main region was the same, and the image decoded.

So the printer writes usage back to a tag the station wrote, and it
changes nothing else on the tag.

A load counts for little on the tag. Over each of three loads from tags the station
wrote that day the tool counted 128 mm to 201 mm, which is 0.4 g to 0.6 g, and the
tag's remaining weight fell by about 0.1 g. The bridge charges a load's
whole count to the spool, so Spoolman runs ahead of the tag by most of
each load's purge. The likely cause, read in the firmware source and
not confirmed: the printer's usage tracker takes the tool's counter as its
base when it notices the tag's assignment, which comes after the load's
purge is counted, and counts from there. F4 in
[printer-behaviors.md](printer-behaviors.md) has the citations.

A slow insertion at a tag load is charged though the extruder's sensor
read no filament. While the filament is pushed in, the printer turns the
gears, and the tool counts that motion with the sensor reading none. On
2026-12-09 it counted 81 mm that way in the trace `F4c-load-factory-tag`,
about 0.24 g, and 254 mm, under a gram, at an earlier load known from a
summary of its samples only. The bridge doesn't read the sensor: it holds
usage until the printer reports the load's `material`, then charges all
of it to the spool loaded. F49 in
[printer-behaviors.md](printer-behaviors.md) has the numbers and the
source, and BF31 in [bridge-findings.md](bridge-findings.md) records the
limit, which Ross accepted on 2026-12-09 as one that could be resolved.
Either of two changes would resolve it, and neither is planned: the
firmware could leave the moves of the assisted insertion uncounted until
the sensor reads filament, or the bridge could read `filament_present`
and discount what a tool counts while it's `false` during a load.

The same day, the printer loaded a tag whose material isn't a preset:

- A spool made for the test in the deployed Spoolman, with the vendor Tag
  Test, the name Custom PETG, the material `TPETG`, 230 °C and 85 °C, and
  1000 g, was written to a second blank tag. The filament loaded was PETG.
- The printer stopped with "Some of the parameters on the OpenPrintTag
  were missing or invalid", with OK as the only choice. OK opened the
  tag's detail screen, which showed the tag's values with no field marked
  and no field for an idler door, and a Confirm at the bottom.
- Left alone, that screen gave way to the list of presets. The second
  time, Confirm carried the load on to its purge.
- The printer then reported the name `TPETG`, 230, 170 and 85, the color
  `#ff6b10` for the tag's `ff6a13`, the tag's instance UUID, the
  `material_uuid` that the codec derives from the brand name and the
  tag's `material_name`, and a `tag` object with the tag's weights. No
  preset has that name, so the temperatures came from the tag.
- The bridge charged the load to the test spool, flagged nothing, and
  sent the printer no write. The test spool was deleted afterward.

So on the Core One L a tag whose material isn't a preset loads as a tag
load with the tag's values, after one Confirm.

The last load of the day, of spool 10 from its tag after a menu unload of
the `TPETG` filament, is the trace `F4-load-tag`. F4 in
[printer-behaviors.md](printer-behaviors.md) has what it shows.

On 2026-12-09, live check 1 of workstream 8 loaded the Prusament spool,
spool 23, from its factory tag again, with the bridge polling and the
probe recording. The printer answered this for the tool:

- `material`: PLA, 215, 170 and 50, the color `#393939`, the
  `instance_uuid` `37bbcd29-f15a-5674-988a-d0bae73466cd`, the
  `material_uuid` `1aaca54a-431f-5601-adf5-85dd018f487f`, and the
  `package_uuid` `6e0aece2-1daf-5f2a-ba20-697968ec7d14`.
- `tag`: `full_weight` 1074.0, `full_weight_is_nominal` `false`, and
  `remaining_weight` 1073.9.

The instance UUID is the one `scan` derived for the factory tag from the
chip's UID, and the one Spoolman holds for spool 23. The material and
package UUIDs are the ones derived for the brand Prusament, the material
name PLA Prusa Galaxy Black, and the GTIN 8594173675001; the answer
doesn't show whether the tag stores them or the printer derived them. The
full weight equals the initial weight that `import` took from the tag on
2026-12-06. That load's trace was lost before it was committed, and the
values above are from its saved summary. Live check 8 loaded the same tag
later that day, and its trace, `F4c-load-factory-tag`, shows the same
`material` and `tag` full weight; F4 in
[printer-behaviors.md](printer-behaviors.md) has both loads' sequences.

That meets the criterion that the printer reports the instance UUID the
codec derived for the factory tag. Of workstream 5's criteria, the
comparison with a Prusa app image of the same data is still open.

## Upstream

The upstream component's design matches this plan: the reader hands over
memory, and encoding happens off the device. Three generic changes would
remove the need for the local component:

- A trigger that gives a tag's memory to YAML.
- A write action that YAML can call.
- A write to a blank tag that doesn't need the caller's two steps.

The encoder and everything about Spoolman stay here.

Don't open the pull request for these first. Ask in an issue (D9).
Whether the author takes outside changes is unknown, and nothing in this
plan waits on a merge.
The fix to the reader's write (D14) is a separate, smaller pull request.

## What isn't verified

The device's firmware and the station client have run, as far as
[What has run](#what-has-run) and the device's own status say. These were read in source,
at the version named:

- **The bridge**, at `1f4d51d`.
- **The firmware's tag code**, at `7d9a6f1` on the upstream main branch.
  The printer's branch is based on `7d8bf6858`. GitHub's comparison of
  those two upstream commits shows no change under the tag code. The
  printer's branch itself wasn't compared.
- **The OpenPrintTag specification**, at `9794821`: the data format, the
  UUID derivation, and the reader's 75 mm antenna and 1 W. The expected
  values of its worked UUID example are in
  `tests/encode_decode/01_info.yaml`, and the codec's unit tests derive
  them.
- **Spoolman**, on its main branch at 2026-11-30: the tag table, the scan
  endpoint, the decoder, and that the instance UUID isn't stored. The
  0.27.0 and 0.27.1 boundaries come from Spoolman's wiki and its release
  tags. The integration suite checks the tag routes and the scan on
  0.27.1 (M9 to M11), and that Spoolman refuses a value for an extra
  field that isn't registered (M12). The answers of 0.26.1 and 0.27.0
  to the tag routes were seen once by hand, and the unit suite's fake
  copies them.
- **The ESPHome components**, at `fcdc3c0`, with the code the device
  pins, the fork's `6655b0a`, differing only in helper substitutions in
  the reader and in the fork's fix to `write()`: the listener interface, the
  write call, how the reader sizes a tag's memory, and "a few
  centimeters" of range, which is the component's own claim.
- **ESPHome and `aioesphomeapi`**, on their main branches: action
  responses and the 32,768-byte message limit.
- **SpoolSense**: its OpenPrintTag header and its Spoolman lookup. The
  header declares no `instance_uuid` setter, and the implementation file
  wasn't read.
- **The reference utilities**: their scripts and their dependency list.
- **Spoolman issue 1315**: the report as its author wrote it. Its cause
  isn't known.

These are inferred or untested:

- Tags the station wrote for three spools have been loaded on one
  printer: spool 10's, a preset material, twice on 2026-12-08, with one
  short print; a test spool's, a material that isn't a preset, once on
  2026-12-08; and spool 18's, a preset material, on 2026-12-09, written
  over the test spool's chip. A load on another model isn't checked. The Prusa
  app on one Android phone has read one test tag the station wrote, in
  several images, and Spoolman's decoder reads the codec's images.
  Workstream 5 is the check.
- What the printer does with a record in the long form isn't checked. The
  app answered "scan failed" to it on one phone, and the station doesn't
  write it.
- On the Core One L, a tag whose name isn't a preset's stopped at the
  tag's detail screen with every temperature on the tag, and loaded after
  a Confirm. That was seen once, on 2026-12-08. The cause is read in the
  firmware source at `7d9a6f1` and not confirmed: Core One and Core One L
  builds start `requires_ht_idler_door` as missing, and no tag field sets it. A Core
  One isn't checked. This qualifies "or no temperature below is missing"
  in [What a tag must carry](#what-a-tag-must-carry).
- `Spoolman.tag_holder()` finds a UID's holder with the `tag` filter of
  Spoolman's spool and filament lists, which 0.27.0 added. The integration
  suite runs it on 0.27.1. An older Spoolman is expected to ignore a query
  parameter it doesn't know and list spools and filaments with no tags, so
  none matches. The unit suite's fake does that, and no older Spoolman has
  run it.
- What size byte the Prusa app writes isn't known. The factory tag's is
  `0x27`.
- That block 79 is a counter comes from another project's notes. The
  station has never written it, and it read as zeros on the one blank
  tag tested.
- The WROVER pin table is wired, and the reader reads a tag on it. The
  WROOM-32 table hasn't been wired.
- Spoolman's `create: true` was read at `9fabf3d` on its main branch
  (D4), where `spoolman/` is the same as in 0.27.1, the first release
  with it. The integration suite runs it on 0.27.1 with the factory tag's
  fixture (M11): Spoolman creates the spool, links the UID, and leaves a
  used weight of 0. The filament reuse rule in
  [Importing a factory tag](#importing-a-factory-tag) isn't tested.
- Charging on an INDX has never run: the README lists it as untested.
- That the INDX has no tag support in released firmware comes from the
  firmware's build options and from secondary sources.
