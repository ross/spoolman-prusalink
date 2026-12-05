# Test fixtures

`prusament-factory-tag.bin` is the memory of a Prusament spool's factory OpenPrintTag,
312 bytes from block 0, as the tag station's `read_tag` returned it on 2026-12-05. The
tag station never writes to that tag, so the file stays a record of a factory tag.

## OpenPrintTag images

`openprinttag/` holds the images that `tests/test_openprinttag.py` decodes and encodes.
The tests write the values they expect as Python literals, so they don't read the YAML
files here. The YAML files record what each image holds.

These come from the OpenPrintTag specification,
[prusa3d/OpenPrintTag](https://github.com/prusa3d/OpenPrintTag), at commit `9794821`.
They're under its MIT license, which is in `openprinttag/LICENSE`.

| File | Where it is upstream |
| --- | --- |
| `01_data.bin` to `05_data.bin`, with each one's `_input.yaml` and `_info.yaml` | `tests/encode_decode/` |
| `sample_tag.bin` | `docs_src/sample_data/sample_tag.bin` |
| `sample_tag_input.yaml` | `docs_src/sample_data/data_to_fill.yaml` |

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

These come from Prusa-Firmware-Buddy at commit `7d9a6f1`, which is under the GPL v3:

| File | Where it is upstream |
| --- | --- |
| `firmware_stub.bin` | The `default_tag_data` bytes in `src/module/nfc/openprinttag_stub/openprinttag_stub/opt_stub.cpp`, which the firmware's stub tag reader serves. The comment above them lists the fields. The stub reports the chip's UID least significant byte first, `BC 6F 2F 66 08 01 04 E0`. |
| `firmware_regression_1.bin` | `tests/unit/module/nfc/openprinttag/regression_1.bin`, a 320-byte image of a Prusament PETG tag that the firmware's reader tests use. Unlike the reference images, its main map is definite and unsorted, and its aux region isn't on a block boundary. |
