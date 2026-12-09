import json
import logging
from dataclasses import replace

import pytest

from spoolman_prusalink.conditions import (
    ArchivedLoaded,
    Condition,
    Context,
    Drift,
    HeldForDeleted,
    Lasting,
    LoadedWhileStaged,
    PrinterUnwritable,
    PrintingEmpty,
    ProvisionalCharge,
    SensorsOff,
    SpoolUnwritable,
    StagedNotLoaded,
    TagRefused,
    ToolNotReported,
    UnloadedMovedOut,
    UnloadUnconfirmed,
    UuidConflict,
    WriteAsked,
    WriteDidntTake,
    WritePending,
    WriteWaitsForLoad,
    flags,
    log_changes,
    printing_empty,
    provisional,
    standing,
)
from spoolman_prusalink.drift import Difference, What
from spoolman_prusalink.events import (
    Ambiguous,
    Claimed,
    EventKind,
    HoldEmpty,
    StagedAtPrint,
    StagedAtReboot,
    TagArchived,
    TagInUse,
    TagShared,
)
from spoolman_prusalink.models import Spool

W = logging.WARNING
TAG = "44c406a5-c6f5-4440-bfba-e8060564b717"
OTHER = "9b1d3f6e-0000-4000-8000-000000000000"
DIFFS = (Difference(What.NAME, "PETG", "PLA"), Difference(What.NOZZLE, 230, 215))
DETAIL = "name printer='PETG' spoolman='PLA'; nozzle printer=230 spoolman=215"
SPOOL = Spool(
    id=7, location="Core", name="X", material="PLA", color_hex=None, diameter=1.75, density=1.24
)
CTX = Context("Core", {7: SPOOL})
CLAIMS = replace(CTX, claim_field=True)

# Every kind, with its log text and its flag text in the plain context.
KINDS = [
    (ToolNotReported(1, level=W), "printer doesn't report tool index 1", None),
    (
        Lasting(Ambiguous((7, 8)), level=W),
        "location holds spools 7, 8; skipping until it's clear which one is loaded",
        None,
    ),
    (Lasting(HoldEmpty(), level=W), "holding usage until filament is reported", None),
    (
        PrintingEmpty(level=W),
        "printing with no filament reported; that usage is charged to no spool. If the "
        "filament sensors were turned off for this print, turn them back on after it: "
        "while they're off, the printer reports no runout and no unload, so the bridge "
        "misses spool swaps. A power cut with the filament out does this too",
        None,
    ),
    (
        PrintingEmpty(True, level=W),
        "printing with no filament reported; that usage is charged to no spool. The "
        "filament sensors were on when that usage was lost, so a power cut probably did "
        "this: the filament was out of the tool, or a runout was waiting for its reload, "
        "when the power failed",
        None,
    ),
    (
        PrintingEmpty(False, level=W),
        "printing with no filament reported; that usage is charged to no spool. The "
        "filament sensors were off when that usage was lost: while they were off, the "
        "printer reported no runout and no unload",
        None,
    ),
    (
        SensorsOff(level=W),
        "filament sensors are off, so the printer reports no runout and no unload: "
        "filament pulled out or swapped by hand goes unnoticed, and the old spool keeps "
        "being charged. Turn them back on in the printer's settings",
        None,
    ),
    (
        HeldForDeleted(7, 4),
        None,
        "usage is being held because spool 4 was deleted. It goes to this spool at the "
        "next unload or print start, or when this spool is claimed.",
    ),
    (ArchivedLoaded(7), None, "spool is archived but still loaded"),
    (
        UnloadedMovedOut(7),
        None,
        "filament was unloaded, then this spool was moved out. Usage since the unload "
        "goes to the next spool moved into Core.",
    ),
    (
        UnloadUnconfirmed(7),
        None,
        "filament was unloaded with no Spoolman change. If a different spool went in, "
        "move it into Core before the next print.",
    ),
    (
        LoadedWhileStaged(StagedAtPrint(8, 7)),
        None,
        "print started while spool 8 is staged but not loaded; charging spool 7.",
    ),
    (
        StagedNotLoaded(StagedAtReboot(7, 9)),
        None,
        "printer restarted while spool 7 is staged; an unload just before the restart "
        "can be missed, so check which spool is loaded. Still charging spool 9.",
    ),
    (
        ProvisionalCharge(7, 1000, 11),
        None,
        "a print started with no Spoolman change since the unload, so this spool was "
        "assumed reloaded and 1000 mm (≈ 3 g) is charged to it provisionally. If a "
        "different spool is loaded, move the usage in Spoolman by hand. The next unload "
        "keeps the usage here.",
    ),
    (
        UuidConflict(7, TAG, OTHER, level=W),
        f"the tag loaded has instance UUID {TAG}, but spool 7 has {OTHER} in Spoolman",
        f"the loaded tag's instance UUID is {TAG}, but this spool's is {OTHER}. If the "
        "tag is this spool's, set 'Instance UUID' to the tag's UUID or clear it. If not, "
        "move the tag's spool into Core and tick 'Claim held usage' on it. If the tag's "
        "spool isn't in Spoolman, import it, or attach the tag to it, at the tag station.",
    ),
    (
        TagRefused(7, TagShared(TAG, (7, 8))),
        None,
        f"the tag loaded has this spool's instance UUID, {TAG}, and so does spool 8, so the "
        "bridge doesn't take any of them as loaded. Give each spool its own 'Instance "
        "UUID', or rewrite the tag at the tag station, then unload and load again.",
    ),
    (
        TagRefused(7, TagShared(TAG, (8, 7, 9))),
        None,
        f"the tag loaded has this spool's instance UUID, {TAG}, and so do spools 8 and 9, "
        "so the bridge doesn't take any of them as loaded. Give each spool its own "
        "'Instance UUID', or rewrite the tag at the tag station, then unload and load again.",
    ),
    (
        TagRefused(7, TagArchived(TAG, 7)),
        None,
        f"this spool is archived, but the tag loaded has its instance UUID, {TAG}. If the "
        "spool is in use again, unarchive it, then unload and load again. If the tag was "
        "reused, rewrite it at the tag station.",
    ),
    (
        TagRefused(7, TagInUse(TAG, 7, "Other")),
        None,
        f"the tag loaded has this spool's instance UUID, {TAG}, but a print in Other is "
        "charging this spool, so the bridge doesn't move it. If two tags carry the UUID, "
        "rewrite one at the tag station.",
    ),
    (
        PrinterUnwritable(7, "MINI isn't supported", level=W),
        "can't write spool 7 to the printer: MINI isn't supported",
        "can't write to the printer: MINI isn't supported",
    ),
    (
        SpoolUnwritable(7, "spool 7 has no material or name to write", level=W),
        "can't write spool 7 to the printer: spool 7 has no material or name to write",
        "spool 7 has no material or name to write",
    ),
    (
        WritePending(7, DIFFS, level=W),
        f"printer will be set to spool 7 when idle: {DETAIL}",
        None,
    ),
    (
        WriteWaitsForLoad(7, 8, level=W),
        "printer will be set once spool 8 is loaded",
        None,
    ),
    (
        WriteDidntTake(7, 3, DIFFS, level=W),
        f"printer still differs from spool 7 after 3 sync jobs: {DETAIL}",
        f"writing this spool to the printer didn't take: {DETAIL}",
    ),
    (
        WriteDidntTake(7, 1, DIFFS, asked=True, level=W),
        "printer asked about the sync job for spool 7 and it didn't run; check the "
        f"printer's screen and its check settings: {DETAIL}",
        "the printer asked about the sync job writing this spool and it didn't run; check "
        f"the printer's screen and its check settings: {DETAIL}",
    ),
    (
        WriteAsked(7, level=W),
        "printer is asking about the sync job for spool 7; answer it on the printer's screen",
        "the printer is asking about the sync job writing this spool; answer it on the "
        "printer's screen",
    ),
    (Drift(7, DIFFS, level=W), f"printer differs from spool 7: {DETAIL}", None),
]


def test_every_kind_is_listed():
    assert {type(c) for c, _, _ in KINDS} == set(Condition.classes.values())


@pytest.mark.parametrize("condition, log_text, flag_text", KINDS, ids=lambda v: type(v).__name__)
def test_kind_renders_and_round_trips(condition, log_text, flag_text):
    assert condition.log(CTX) == log_text
    assert condition.flag(CTX) == flag_text
    assert Condition.from_json(json.loads(json.dumps(condition.to_json()))) == condition


def test_a_didnt_take_saved_before_asked_loads():
    saved = WriteDidntTake(7, 2, DIFFS, level=W).to_json()
    del saved["asked"]
    assert Condition.from_json(saved) == WriteDidntTake(7, 2, DIFFS, level=W)


def test_a_printing_empty_saved_before_sensors_loads():
    saved = PrintingEmpty(level=W).to_json()
    del saved["sensors"]
    assert Condition.from_json(saved) == PrintingEmpty(level=W)


def test_flag_texts_that_depend_on_the_settings():
    assert Drift(7, DIFFS, level=W).flag(replace(CTX, flag_drift=True)) == (
        f"printer filament differs: {DETAIL}"
    )
    assert (
        StagedNotLoaded(StagedAtPrint(7, 9))
        .flag(CLAIMS)
        .endswith(
            "charging spool 9. If this spool is the one loaded, tick 'Claim held usage' on it."
        )
    )
    charge = ProvisionalCharge(7, 1000, 11)
    assert (
        "If a different spool is loaded, move that spool into Core and tick "
        "'Claim held usage' on it to move the usage there." in charge.flag(CLAIMS)
    )
    # The length factor scales the amount, and a spool that isn't listed has no weight.
    assert "and 1100 mm (≈ 3 g) is charged" in charge.flag(replace(CTX, length_factor=1.1))
    assert "and 1000 mm is charged" in charge.flag(Context("Core", {}))


def test_special_differences_have_their_own_wording():
    assert str(Difference(What.TAG, TAG, 8)) == f"the loaded tag is spool 8's ({TAG})"
    assert str(Difference(What.EDIT)) == "spool changed in Spoolman since the last write"
    assert str(Difference(What.UUID, TAG, None)) == f"uuid printer={TAG} spoolman=None"


def test_flags_are_grouped_by_spool_in_order_with_the_location():
    found = flags(
        [
            ToolNotReported(1, level=W),
            UnloadUnconfirmed(7),
            ArchivedLoaded(8),
            Drift(7, DIFFS, level=W),
            ArchivedLoaded(7),
            LoadedWhileStaged(StagedAtPrint(8, 7)),
            StagedNotLoaded(StagedAtPrint(8, 7)),
        ],
        CTX,
    )
    assert found == {
        7: [
            "Core: filament was unloaded with no Spoolman change. If a different spool "
            "went in, move it into Core before the next print.",
            "Core: spool is archived but still loaded",
            "Core: print started while spool 8 is staged but not loaded; charging spool 7.",
        ],
        8: [
            "Core: spool is archived but still loaded",
            "Core: print started while spool 8 is staged but not loaded; charging spool 7.",
        ],
    }


def test_provisional_amount_stands_during_a_print():
    shown = ProvisionalCharge(7, 100, 11)
    assert provisional(7, 250, 11, [shown], printing=True) is shown
    # Between prints the amount follows the charge.
    assert provisional(7, 250, 11, [shown], printing=False) == ProvisionalCharge(7, 250, 11)
    # Another spool's or another print's charge, or none yet, starts at its own amount.
    assert provisional(8, 250, 11, [shown], printing=True) == ProvisionalCharge(8, 250, 11)
    assert provisional(7, 250, 12, [shown], printing=True) == ProvisionalCharge(7, 250, 12)
    assert provisional(7, 250, 11, [ArchivedLoaded(7)], printing=True) == (
        ProvisionalCharge(7, 250, 11)
    )


def test_printing_empty_starts_with_lost_usage_and_stands_while_the_tool_prints_empty():
    shown = PrintingEmpty(level=W)
    # An empty tool in a print, with no usage lost on it, as a toolchanger's idle tool.
    assert printing_empty(False, True, [], level=W) is None
    assert printing_empty(True, True, [], level=W) == shown
    # It stands through a poll with no new usage, as it was.
    assert printing_empty(False, True, [shown], level=W) is shown
    # The print's end, or the material's return, ends it, even with the print's tail lost.
    assert printing_empty(True, False, [shown], level=W) is None
    assert printing_empty(False, False, [shown], level=W) is None
    # A tail lost with nothing standing doesn't raise it: the print is over.
    assert printing_empty(True, False, [ArchivedLoaded(7)], level=W) is None


def test_printing_empty_keeps_the_sensors_setting_it_was_raised_with(caplog):
    off = printing_empty(True, True, [], sensors=False, level=W)
    assert off == PrintingEmpty(False, level=W)
    # The sensors turned back on mid-print, or the setting unknown after a firmware
    # change, don't change it, so its text isn't logged again.
    assert printing_empty(True, True, [off], sensors=True, level=W) is off
    assert printing_empty(False, True, [off], sensors=None, level=W) is off
    logged = log_changes({}, [off], CTX)
    caplog.clear()
    for sensors in (True, None, False, True):
        kept = printing_empty(True, True, [off], sensors=sensors, level=W)
        logged = log_changes(logged, [kept], CTX)
    assert caplog.records == []


def test_compared_conditions_stand_while_a_poll_cant_compare():
    drift = Drift(7, DIFFS, level=W)
    last = [UnloadUnconfirmed(7), drift, UuidConflict(8, TAG, OTHER, level=W)]
    now = [ArchivedLoaded(7)]
    assert standing(last, now, compared=True) == now
    assert standing(last, now, compared=False) == [*now, drift, last[2]]
    # One found this poll replaces the one that stood, by key.
    pending = WritePending(7, DIFFS, level=W)
    assert standing(last, [pending], compared=False) == [pending, last[2]]


def messages(caplog):
    found = [(r.levelno, r.getMessage()) for r in caplog.records]
    caplog.clear()
    return found


def test_changes_are_logged_once_at_the_conditions_level(caplog):
    caplog.set_level(logging.INFO)
    drift = Drift(7, DIFFS, level=W)
    logged = log_changes({}, [UnloadUnconfirmed(7), drift], CTX)
    assert messages(caplog) == [(W, f"[Core] printer differs from spool 7: {DETAIL}")]
    # Unchanged: nothing more.
    logged = log_changes(logged, [drift], CTX)
    assert messages(caplog) == []
    # New detail for the same key is logged as a change, not as an end and a start.
    less = replace(drift, differences=DIFFS[:1])
    logged = log_changes(logged, [less], CTX)
    assert messages(caplog) == [
        (W, "[Core] printer differs from spool 7: name printer='PETG' spoolman='PLA'")
    ]
    # So is another kind with the same key, at its own level.
    pending = WritePending(7, DIFFS[:1], level=logging.INFO)
    logged = log_changes(logged, [pending], CTX)
    assert messages(caplog) == [
        (
            logging.INFO,
            "[Core] printer will be set to spool 7 when idle: name printer='PETG' spoolman='PLA'",
        )
    ]
    # Its end is logged at the level its text was logged at.
    assert log_changes(logged, [], CTX) == {}
    assert messages(caplog) == [
        (
            logging.INFO,
            "[Core] no longer: printer will be set to spool 7 when idle: "
            "name printer='PETG' spoolman='PLA'",
        )
    ]


def test_a_printers_condition_is_logged_with_the_printer(caplog):
    logged = log_changes({}, [SensorsOff(level=W)], CTX, where="printer:")
    log_changes(logged, [], CTX, where="printer:")
    assert [r.getMessage().split(",")[0] for r in caplog.records] == [
        "printer: filament sensors are off",
        "printer: no longer: filament sensors are off",
    ]


def test_a_condition_with_no_spool_is_logged_by_what_its_about(caplog):
    missing = ToolNotReported(1, level=W)
    ambiguous = Lasting(Ambiguous((7, 8)), level=W)
    logged = log_changes({}, [missing, ambiguous], CTX)
    assert set(logged) == {"tool_not_reported", EventKind.AMBIGUOUS}
    caplog.clear()
    # The same event with other spools is a change. Another tool index is too.
    log_changes(logged, [ToolNotReported(2, level=W), Lasting(Ambiguous((7, 9)), level=W)], CTX)
    assert [r.getMessage() for r in caplog.records] == [
        "[Core] printer doesn't report tool index 2",
        "[Core] location holds spools 7, 9; skipping until it's clear which one is loaded",
    ]


def test_a_poll_that_cant_compare_ends_only_what_it_could_have_found(caplog):
    drift = Drift(7, DIFFS, level=W)
    ambiguous = Lasting(Ambiguous((7, 8)), level=W)
    last = [drift, ambiguous]
    logged = log_changes({}, last, CTX)
    caplog.clear()
    # The location is clear again, but the tool is skipped: the drift stands.
    kept = standing(last, [], compared=False)
    logged = log_changes(logged, kept, CTX)
    assert [r.getMessage() for r in caplog.records] == [
        "[Core] no longer: location holds spools 7, 8; skipping until it's clear which "
        "one is loaded"
    ]
    assert flags(kept, replace(CTX, flag_drift=True)) == {
        7: [f"Core: printer filament differs: {DETAIL}"]
    }


def test_an_end_is_logged_at_the_level_the_text_was_logged_at(caplog):
    caplog.set_level(logging.INFO)
    logged = log_changes({}, [ToolNotReported(1, level=W)], CTX)
    # The same text found at another level isn't logged again, so its level stands.
    logged = log_changes(logged, [ToolNotReported(1, level=logging.INFO)], CTX)
    log_changes(logged, [], CTX)
    assert messages(caplog) == [
        (W, "[Core] printer doesn't report tool index 1"),
        (W, "[Core] no longer: printer doesn't report tool index 1"),
    ]


def test_an_events_nested_sequences_load_as_tuples():
    lasting = Lasting(Claimed(7, None, None, ((1, 2), (3, 4)), "unload"), level=W)
    loaded = Condition.from_json(json.loads(json.dumps(lasting.to_json())))
    assert loaded == lasting
    assert hash(loaded) == hash(lasting)
