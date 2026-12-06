# Tag station firmware

This is the ESPHome configuration for the tag station: an ESP32 with a
PN5180 NFC reader that reads and writes OpenPrintTag tags for a Python
tool. [docs/nfc-tags.md](../docs/nfc-tags.md) is the plan.

## Wiring

The default mapping is for an ESP32-DevKitC with a WROVER module.
Connect the PN5180 like this:

| PN5180 pin | ESP32-DevKitC pin |
| --- | --- |
| 5V | 5V |
| 3.3V | 3.3V |
| GND | GND |
| SCK | GPIO18 |
| MISO | GPIO19 |
| MOSI | GPIO23 |
| NSS | GPIO5 |
| BUSY | GPIO34 |
| RST | GPIO27 |
| IRQ | GPIO35 |
| REQ, AUX, GPIO | Not connected |

The plan's [Wiring section](../docs/nfc-tags.md#wiring) has the mapping
for an ESP-WROOM-32 development board, which this mapping also works on.
The pins are substitutions at the top of `tag-station.yaml`, so change
them there to match your board.

## Flash the device

Before you start, install ESPHome. The configuration is written against
ESPHome 2026.11.2, and its `min_version` is 2026.11.0:

```shell
pip install esphome
```

The configuration pins the reader component to a commit of a fork,
`ross/esphome-components`. That commit is an upstream commit that works
with these versions, plus one fix: without it, a write from the
`write_tag` action never reaches the tag. Later upstream commits call a
helper that ESPHome 2026.11.2 doesn't have, so don't move the pin without
checking that the build still works and that it has the fix.

To flash the device:

1. Copy `secrets.example.yaml` to `secrets.yaml` and replace each value.
   Git ignores `secrets.yaml`. The file explains how to make the API
   encryption key.
2. Connect the board over USB and run the first flash from this
   directory:

   ```shell
   esphome run tag-station.yaml
   ```

   The first build downloads the ESP-IDF toolchain, so it's slow.
3. After the first flash, the same command updates the device over
   Wi-Fi.

To watch the device's log over Wi-Fi, run
`esphome logs tag-station.yaml --device tag-station.local`. To watch it
over USB, pass the serial port as the device. Opening the serial port
resets the board, so the USB log starts with a boot.

The board has one serial port, through a CP2102 chip. On the Linux host
that wrote this configuration it's `/dev/ttyUSB0`.

## Check the hardware

To check the wiring, watch the log while the device boots and then hold a
tag against the reader. The antenna reaches a few centimeters, so hold
the tag against the module.

A good boot logs the reader's firmware version:

```text
Firmware MAJOR.MINOR
```

`MAJOR` and `MINOR` are the version numbers of the reader's own
firmware, which depend on the module. The module this was first run on
logs `Firmware 4.0`. If the reader doesn't answer, the device marks the
reader as failed and logs this message:

```text
No response, check SPI, BUSY and the 5 V supply
```

The firmware line doesn't prove that the module has power. A module
with its 5V and 3.3V pins unconnected still logged `Firmware 4.0`,
because the signal lines powered its logic. Only a tag scan checks the
RF side.

If the USB log shows the boot banner again and again, or
`Brownout detector was triggered`, the board is resetting because its
supply dips. Check the power wiring, and try another USB cable or port.
The serial log viewer can also print one fragment of a line many times
while that happens. The device isn't logging that.

A tag on the reader logs the tag's UID and type. For an ISO 15693 tag,
which an OpenPrintTag is, the `tag_station` component then logs how many
bytes of memory the reader read, and the decoder logs how many fields
the tag holds. Both of those lines are at the debug level:

```text
Tag E0-04-01-08-00-00-00-00 (ISO 15693)
Tag E0-04-01-08-00-00-00-00: 312 bytes
OpenPrintTag E0-04-01-08-00-00-00-00: 12 main, 4 aux fields
```

The UIDs and counts here are placeholders. The byte count is the size of
the reader's copy of the tag's memory. The reader logs
`Tag E0-04-01-08-00-00-00-00 removed` when the tag leaves. A tag with no
OpenPrintTag record logs `Tag UID holds no OpenPrintTag record` at the
debug level instead of the field counts, where `UID` is the tag's UID.

The device also publishes the UID and the decoded fields as text sensors
and sensors, such as `Tag UID`, `Brand`, and `Remaining weight`.

## Actions

The device offers two ESPHome API actions. The tool talks to the device
through them, and the device keeps no knowledge of what a tag means.

### `read_tag`

`read_tag` takes no arguments and returns:

| Field | Meaning |
| --- | --- |
| `uid` | The UID of the ISO 15693 tag on the reader, as `E0-04-...`, the 0xE0 byte first. Empty when no tag is on the reader, and also empty from when a new tag arrives until the reader has read its memory. |
| `memory` | The tag's memory from block 0, as a hex string with no separators. Empty when `uid` is empty. |
| `write_pending` | `true` after the device accepts a write, until the reader has read the tag again. |

### `write_tag`

`write_tag` takes these arguments:

| Argument | Type | Meaning |
| --- | --- | --- |
| `uid` | string | The UID of the tag to write, in the form `read_tag` returns. |
| `offset` | int | The byte offset in the tag's memory. |
| `data` | string | The bytes to write, as hex. |

The action responds with success, or with failure and one of these error
messages:

| Error message | Meaning |
| --- | --- |
| `that tag isn't on the reader` | `uid` doesn't match the tag whose memory the device holds, or the device holds none. |
| `the last write hasn't been read back` | `write_pending` is still `true`. |
| `the data isn't hex bytes` | `data` is empty, has an odd number of characters, or isn't hex. |
| `the write goes past the memory the reader holds` | `offset` is negative, or `offset` plus the data's length is past the end of `memory`. |
| `the reader is busy, try again` | A poll is in progress. Retry. If retries keep failing, the reader can't load its RF configuration, and the device's log says so. |

### What the reader holds

The reader sizes its copy of the tag's memory from the tag's capability
container, which is in block 0. Assume 4-byte blocks:

| Block 0 | The reader holds |
| --- | --- |
| Byte 0 isn't `E1` or `E2`, and byte 2 is 0, as on a blank tag, which is all zero | 8 bytes, blocks 0 and 1 |
| Byte 0 isn't `E1` or `E2`, and byte 2 isn't 0 | 4 bytes, block 0 |
| Byte 0 is `E1` or `E2`, and byte 2 is N | N x 8 bytes, counted from block 0, so the container is included |
| Byte 0 is `E1` or `E2`, and byte 2 is 0 | An 8-byte container: bytes 6 and 7 are the size in 8-byte units, so the reader holds that number x 8 bytes, and never fewer than 8 |

The reader stops at block 256, so with 4-byte blocks it holds at most
1,024 bytes. Only larger blocks reach its 2,048-byte limit.

### What a caller must know

- **A container that claims more memory than the chip has makes the tag
  unreadable at the station.** The reader reads up to the claimed size.
  The read past the chip's last block fails, and the reader retries from
  the start on every poll. What you see depends on how the tag got that
  way. A tag that arrives with such a container shows an empty `uid`.
  A tag that the station's own write put in that state keeps its `uid`
  and the memory from before the write, with `write_pending` `true`,
  until it leaves the reader. Either way every write is refused, so
  stop waiting for `write_pending` after a few seconds.
  The station can't repair such a tag: another reader or a phone must
  rewrite block 0. Before a write that touches the first 8 bytes, check
  that the container's size doesn't exceed the chip. On an ICODE SLIX2
  tag, which has 80 blocks of 4 bytes, byte 2 must be at most `0x28`.
- **A 316-byte image needs byte 2 to be exactly `0x28` on that tag.** A
  value of `0x27`, which the Prusament factory tag has, makes the reader
  hold 312 bytes, and a 316-byte write is refused. With `0x28` the
  reader also reads block 79, and it never
  writes that block unless the data covers it.
- **A blank tag takes two writes.** Write the 4-byte capability
  container first, wait for `write_pending` to clear, and then write the
  rest. A blank tag holds only 8 bytes, so the first write can't be
  larger than that.
- **Success means the write started, and it can be partly applied.** The
  reader sends the changed blocks in ascending order in the background.
  It logs `Writing block N not confirmed` for a block the tag didn't
  acknowledge and doesn't retry it. A frame that the PN5180 won't take
  logs `Write aborted` and drops the remaining blocks. When
  `write_pending` clears, read back, compare with what you wrote, and
  send the same write again if they differ. The reader rewrites only the
  blocks that differ, so a resend repairs a torn write, but only while
  the tag stays readable.
- **Change block 0 on its own, before the rest.** The reader sizes the
  tag from block 0, and also from block 1 when byte 2 is 0. If one write
  changes both blocks and only one of them lands, the size can come from
  a mix of old and new bytes and claim more than the chip has, and the
  station can't read or repair the tag. A write of block 0 alone lands or
  doesn't. Once block 0 holds a 4-byte container, whose byte 2 isn't 0,
  no other block changes the size. So use a 4-byte container: with byte 2
  = 0 in the new block 0, the size comes from the old block 1 until
  block 1 is written too.
- **The reader writes only the blocks that changed.** It compares your
  bytes with its copy of the memory and writes each block that differs,
  in whole blocks. A write of identical bytes writes nothing, but it
  still sets `write_pending`.
- **The memory is old until the reader reads the tag again.** After it
  accepts a write, the reader reads the tag again on its next poll, which
  is every second. Until then `memory` is the content from before the
  write and `write_pending` is `true`. A second write in that time fails
  with `the last write hasn't been read back`.
- **`write_pending` also clears when the tag leaves or is swapped.** The
  reader counts three polls with no answer as a removal. After a write,
  check that `uid` is still the tag you wrote, and not only that
  `write_pending` is `false`.
- **Retry when the reader is busy.** The reader refuses a write while a
  poll is in progress. A poll keeps it busy for roughly 50 to 60 ms of
  each second. That's inferred from the 50 ms receive timeout and the
  1 s poll interval, and it isn't measured. One retry after about
  100 ms is normally enough. The same message also covers a reader that
  can't load its RF configuration, which a retry doesn't fix and the
  device's log names. Other refusals come from the checks before it, so
  a failed read doesn't show as this message. It shows as an empty
  `uid`, which gives `that tag isn't on the reader`, or as `write_pending`
  staying `true`.

## How the tool reaches it

The tool uses the native ESPHome API, with the
[`aioesphomeapi`](https://pypi.org/project/aioesphomeapi/) library. The
API listens on port 6053, which is the ESPHome default, and the device's
hostname is `tag-station.local`, from the `name` substitution. The
connection is encrypted with the key in `api_encryption_key`, which the
tool needs.

The station client is `src/spoolman_prusalink/tagstation.py`.
`script/tag-station` uses it to scan, import, attach and write tags
against Spoolman, and to read a tag's raw memory and write an image file
to a tag. The README's
[Tag station section](../README.md#tag-station) describes the commands.

## Status

As of 2026-12-05:

- The firmware compiles with ESPHome 2026.11.2 and runs on an
  ESP32-DevKitC with a WROVER module, wired as above.
- The reader answers over SPI and reports firmware 4.0.
- Both actions answer over the API with no tag on the reader:
  `read_tag` returns an empty `uid`, and `write_tag` with an unknown
  UID fails with `that tag isn't on the reader`.
- With the Prusament factory tag on the reader, `read_tag` returns its
  UID and 312 bytes of memory, and the sensors show its brand, material,
  color, weights, and print temperatures.
- With the reader pinned to the fork, the station client wrote a blank
  ICODE SLIX2 tag: a copy of the factory tag's 312 bytes in two steps,
  and then a 316-byte image with a size byte of `0x28`. Each read back
  with the same bytes, and block 79 was unchanged. The Prusa phone app
  showed the factory spool's data for the copy, checked by eye.
- An ISO 14443A tag showed its UID on the sensor, and `read_tag`
  reported no tag.
