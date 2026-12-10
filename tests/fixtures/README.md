# Test fixtures

`prusament-factory-tag.bin` is the memory of a Prusament spool's factory OpenPrintTag,
312 bytes from block 0, as the tag station's `read_tag` returned it on 2026-12-05. The
tag station never writes to that tag, so the file stays a record of a factory tag.

`station-written-tag.bin` is the image `script/tag-station` wrote to a test ICODE SLIX2 tag
on 2026-12-06, 312 bytes in the capped layout (a record payload of at most 255 bytes, then
zeros after the terminator). It holds a made-up spool in a throwaway Spoolman: "Test
Vendor", "Station Orange", PETG. The Prusa app on one Android phone then read the tag.
`test_reencodes_the_station_written_tag_byte_for_byte` checks that the encoder reproduces it.

## OpenPrintTag images

`openprinttag/` holds the images that `tests/test_openprinttag.py` decodes and encodes.
The tests write the values they expect from each image as Python literals, so they don't
read the images' YAML files, which record what each image holds. They do read the
specification's tables in `openprinttag/spec/`.

These come from the OpenPrintTag specification,
[prusa3d/OpenPrintTag](https://github.com/prusa3d/OpenPrintTag), at commit `9794821`.
They're under its MIT license, which is in `openprinttag/LICENSE` and covers every file
in `openprinttag/` except the two `firmware_` images.

| File | Where it is upstream |
| --- | --- |
| `01_data.bin` to `05_data.bin`, with each one's `_input.yaml` and `_info.yaml` | `tests/encode_decode/` |
| `sample_tag.bin` | `docs_src/sample_data/sample_tag.bin` |
| `sample_tag_input.yaml` | `docs_src/sample_data/data_to_fill.yaml` |
| `spec/*.yaml` | `data/`: the field lists and the five enums that the codec's tables copy. `test_tables_match_the_specification` compares the tables with them. |

The reference utilities made each image from its input file, and `_info.yaml` is their
`rec_info.py` reading of it. From the upstream repository's root, with `NN` the fixture's
number:

```sh
python3 utils/nfc_initialize.py --size=312 --aux-region=32 [--ndef-uri=URI] \
    | python3 utils/rec_update.py tests/encode_decode/NN_input.yaml > NN_data.bin
python3 utils/nfc_initialize.py --size=304 --aux-region=32 \
    | python3 utils/rec_update.py docs_src/sample_data/data_to_fill.yaml > sample_tag.bin
```

`URI` is the `uri` under `test_config` in the input file: 01, 02, and 04 have one, and 03
and 05 don't. `tests/run_tests.py` upstream runs the first command for each input file.
In 05, the input's `unknown_fields` writes `transmission_distance` as a double, which the
codec never writes, so 05 is the one reference image the codec doesn't reproduce.

These come from the printer firmware,
[prusa3d/Prusa-Firmware-Buddy](https://github.com/prusa3d/Prusa-Firmware-Buddy), at
commit `7d9a6f1`. They're under its GPL-3.0 license, not the MIT license above:

| File | Where it is upstream |
| --- | --- |
| `firmware_stub.bin` | Rebuilt from the `std::byte(N)` literals of `default_tag_data` in `src/module/nfc/openprinttag_stub/openprinttag_stub/opt_stub.cpp`, the tag that the firmware's stub reader serves. It isn't a file upstream. The comment above them lists the fields. The stub reports the chip's UID least significant byte first, `BC 6F 2F 66 08 01 04 E0`. |
| `firmware_regression_1.bin` | `tests/unit/module/nfc/openprinttag/regression_1.bin`, a 320-byte image of a Prusament PETG tag that the firmware's reader tests use. Unlike the reference images, its main map is definite and unsorted, and its aux region isn't on a block boundary. |
