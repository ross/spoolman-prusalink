# Live checks

What still has to be watched on the Core One L+ and the production Spoolman,
and why. Most of the old sessions in this document are gone: the scenarios
in [scenarios.md](scenarios.md) are compositions of what the printer reports
and what the bridge does with it, and only the printer's part needs hardware.
That part is now [printer-behaviors.md](printer-behaviors.md), which records
each printer behavior as a trace and checks the simulator against it. Once a
scenario's behaviors are traced, its end-to-end test in `integration/` is
the record, and it runs on every CI turn.

This document shrinks as traces land, and goes away when the integration
tests cover every scenario row. "Tag loads" is the exception: its rows are
end to end already, but the tag behaviors they rest on aren't all traced,
and the tag reader goes with the INDX upgrade. So the bridge's side is
checked once on the printer, and the section goes once each of its checks
has run or been skipped by choice, before that upgrade.

## Sessions done

- **Session 1, 2026-11-07**: W13, S7, S14, W14, S10, S6, S11 and S8, between
  prints. All passed; the scenario rows carry the spool IDs.
- Earlier one-off checks, before the sessions existed: S1 to S4, P1, P2, P6,
  P7, P9, C1, W1, B1 and B2.

No trace was recorded during these. The behaviors they exercised are
recorded again as traces, as printer-behaviors.md says, because a trace is
what the simulator is checked against and a log read by eye isn't.

## What is still live

1. **Traces.** What the capture plan in printer-behaviors.md still has to
   record: sitting E, the tag loads, which runs with checks 9 to 11 below; the
   power-panic resume (F12, then F13), which waits on why the printer didn't
   resume; and F27, in no sitting yet. That document has the steps.
2. **Power-panic resume (P12).** Part of the power cut in the capture plan.
   The trace shows whether the job ID survives (Q5 in scenarios.md) and what
   the counters and state do on the way back.
3. **The `length_factor` scale check.** Weigh the spool before and after a
   print of 200 g or more and compare with Spoolman's used weight. The first
   attempt was inconclusive on a small print. Nothing in the simulator can
   stand in for this: it's the firmware's counter against a scale.
4. **Tag loads (workstream 8 of [nfc-tags.md](nfc-tags.md)).** The bridge
   assigns a spool from a fresh tag load and lets a spool's own tag
   confirm a swap. Both suites cover it against the simulator. The table
   below is the check on the printer, and it has to run before the INDX
   upgrade, whose firmware has no tag reader. Checks 1, 2, 6, 7 and 8
   passed on 2026-12-09, and checks 3 to 5 are skipped by choice. Checks 9
   to 11 are still to run, in a later sitting, with the printer's side of
   them, sitting E in printer-behaviors.md.
5. **A second printer.** Only when there is one with this firmware. For the
   foreseeable future that's the INDX upgrade, which also brings multi-tool
   behavior the simulator copies from source only. Cross-printer rows X1 to
   X18 and the multi-tool rows get end-to-end tests meanwhile.

## Tag loads

Run these checks in order, with current `main` on whale and the probe
recording. Each check starts from the state the one before leaves, which its
Leaves cell gives. Sitting E in printer-behaviors.md is the printer's side of
checks 9 to 11, so run it in the same sitting. The checks use four spools:

- **A** and **B**, tagged. A starts loaded and in the tool's location, and B
  starts on a shelf.
- **C**, a spare tagged spool, on a shelf. Check 2 archives it, and check 4
  uses its record.
- **T**, a throwaway spool in Spoolman with no tag and no location, for
  check 4.

Before check 1, make sure that A is the only spool in the tool's location,
that it was loaded from its tag, that it has no flag, and that the bridge has
polled at least once since it last started. Deploying `main` restarts the
bridge, and an unload that the first poll after a restart sees isn't fresh,
so check 1's tag would do nothing.

The expected lines assume the defaults for `flag_drift` and `printer_sync`
(both on), `poll_idle` and `poll_printing`, and no `eviction_location`.
Note whale's settings in the record. By default the bridge polls every 60 s
while the printer is idle, and every 30 s after a poll reads it busy, as an
unload or a load does. A poll with nothing new logs nothing, so tell one poll
from the next by the log, not the clock. Most checks start by waiting for the
poll that records the unconfirmed swap, which logs this warning:

> [location] filament unloaded but Spoolman still assigns spool N; if a
> different spool went in, move it into this tool's location before the next
> print starts

Each tag event logs one line, after the tool's location in brackets. Its
kind, such as `tag_assigned`, goes only to the ledger, so search the log for
the line's text. N and M stand for spool IDs, X for a length, and U for the
tag's instance UUID.

| Kind | Level | Log line |
| --- | --- | --- |
| `tag_assigned` | INFO | the tag loaded is spool N's: moving it into this location and taking it as the spool loaded in place of spool M |
| `tag_claimed` | INFO | spool N loaded from its tag in place of spool M: moved X mm from spool M (usage since the last unload) |
| `tag_kept` | INFO | the tag loaded is spool N's, which is still in this location: keeping it as the spool loaded, and moving spool M out |
| `tag_confirmed` | INFO | the tag loaded is spool N's: the unload was a reload of the same spool, so the X mm charged to it since the unload stays there |
| `tag_archived` | WARNING | the tag loaded has instance UUID U, which archived spool N has; not unarchiving, moving or charging it |
| `tag_unknown` | INFO | the tag loaded has instance UUID U, which no spool in Spoolman has; import its spool, or attach the tag to its spool, at the tag station |

With no spool active, `tag_assigned` ends at "the spool loaded", and
`tag_claimed` reads "spool N loaded from its tag with no spool active: moved
nothing (usage since the last unload)", as in check 7. Note 4 gives a third
form of `tag_assigned`. When the bridge moves a tagged spool in, it also
logs "moved spool N here from 'Shelf': its tag was loaded", and when it
moves a spool out, "moved spool M to no location".

Checks 1, 7 and 9, and check 10 when the printer reads the tag in time,
take two polls: `tag_assigned` at the poll that first shows the tag, after
which the bridge moves the spool in, and `tag_claimed` at the next poll. The
other checks act at the poll that first shows the tag.

| # | Row | Do | Expect | Leaves | Status |
| --- | --- | --- | --- | --- | --- |
| 1 | S15 | Unload A, and wait for the poll that records the unconfirmed swap. Load B from its tag. Change nothing in Spoolman. | `tag_assigned` for B in place of A, and B moves into the location. At the next poll, `tag_claimed`: B is charged from the unload, and A moves out. Neither spool is flagged. | B loaded and active. A out of the location. | Passed, 2026-12-09: A spool 10, B spool 23 |
| 2 | S17 | Archive C in Spoolman. Unload B, and wait for the poll that records the unconfirmed swap. Load C from its tag, and wait for `tag_archived`. Unload C, unarchive it, and load B from its tag. Move the usage of C's load from B to C. | `tag_archived` for C, and C is flagged as archived until its unload. Nothing unarchives, moves or charges C: B stays active, is charged for C's load, and keeps the unconfirmed-swap flag, with a drift flag beside it while C is loaded (note 1). B's own tag then gives `tag_confirmed`, which clears B's flag. | B loaded and active, with no flag. | Passed, 2026-12-09: B spool 23, C spool 18 |
| 3 | S19 | Unload B, and wait for the poll that records the unconfirmed swap. Note B's instance UUID, and clear it in Spoolman. Load B from its tag, and wait for `tag_unknown`. Set B's instance UUID back. | `tag_unknown` for B's UUID. Nothing moves, and B keeps the unconfirmed-swap flag, as in S4 without a tag. | B loaded and active, with the unconfirmed-swap flag. | To run |
| 4 | S11, S15 | Unload B, and wait for the poll that records the unconfirmed swap. Right after that line, move T and C into the tool's location in Spoolman, saving the two edits within a few seconds (note 2). Wait for the warning "location holds spools ...; skipping until it's clear which one is loaded". Load B from its tag, wait 60 s after the load ends, and move T back to no location and C back to its shelf, again within a few seconds. | While three spools are in the location the bridge skips the tool, so the tag does nothing: no `tag_confirmed`, and B keeps the unconfirmed-swap flag. Once T and C are out, the load's usage, held while the tool was skipped, is charged to B. Check 6 is the next reload that acts on a tag. | B loaded and active, with the unconfirmed-swap flag. | To run |
| 5 | S4, S15 | Unload B, and wait for the poll that records the unconfirmed swap. Tell whoever runs whale's deploy (the `composed` session), then restart the bridge (`ssh whale sudo /usr/local/bin/docker restart spoolman-prusalink`), and load B from its tag. | No tag line: a restart is a blind spell, so the tag confirms and moves nothing (Q13). B keeps the unconfirmed-swap flag. | B loaded and active, with the unconfirmed-swap flag. | To run |
| 6 | S16 | Unload B, and wait for the poll that records the unconfirmed swap. Load B from its tag, and as the load's purge starts, move A into the location in Spoolman, leaving B there (note 3). | `tag_kept` and `tag_confirmed` in one poll: B stays active, and A moves out. No spool is flagged. A miss is correct too, and note 3 says what it logs. | B loaded and active. A out of the location. | Passed, 2026-12-09: A spool 10, B spool 23 |
| 7 | S15 | Unload B. Move B to a shelf in Spoolman, then load B from its tag. | `tag_assigned` for B, and B moves back into the location. At the next poll, `tag_claimed` with no spool active, moving nothing, and the load's usage is charged to B. This holds whether or not a poll saw the unload before the move; only the lines differ (note 4). | B loaded and active. | Passed, 2026-12-09: B spool 23 |
| 8 | S4 | Unload B, and wait for the poll that records the unconfirmed swap. Load B again from its tag. | `tag_confirmed` for B, and the unconfirmed-swap flag clears. Nothing moves. | B loaded and active, with no flag. | Passed, 2026-12-09: B spool 23 |
| 9 | S4, S15 | Run a short print with B, and let it finish. Unload from the finished screen before dismissing it, if the printer allows; if it doesn't, dismiss the screen, unload, and note that. Load A from its tag. | No `swap_assumed` at the print's start, since the check before it left no swap open on B (S4). After the load, as check 1 with A and B swapped. If the status shows a job at the unload, see note 5. | A loaded and active. B out of the location. | To run |
| 10 | S15 | Unload A, pull its filament out of the sensor, and wait for the poll that records the unconfirmed swap. Start a print of about ten minutes at the printer. Choose Print at the warning that the tool has no filament, then Yes at the filament-not-inserted screen, and load B from its tag. Wait at the color question for 60 s, then let the print go on. | One of the three cases in note 6; record which. In the first, `tag_assigned` for B in place of A, then `tag_claimed`. | B loaded and active, printing, once note 6's claim is done. | To run |
| 11 | P4 | During check 10's print, run Tune > Change filament, and reload with A from its tag. After the print, move A into the location in Spoolman. | The bridge confirms nothing and moves nothing: the swap stays open and flagged until the next print start (P4). The rest of the print is charged to B. Moving A in afterward confirms the swap, moves that usage to A, and moves B out (P2); note 7 lists the other lines. | A loaded and active. The tool reads as the bridge's sync job wrote it, not as loaded from A's tag. B out of the location. | To run |

Notes:

1. While C is loaded in check 2, the printer shows C's tag with B active,
   so the bridge warns "printer differs from spool B: ...", and B's flag
   adds "printer filament differs: ..." to the unconfirmed-swap text. Both
   end at C's unload. Note 6's cases 2 and 3 show the same drift on A until
   the claim.
2. Spoolman moves one spool at a time, and a poll that sees B with only one
   of T and C confirms B's swap to that spool. Make the two moves in quick
   succession right after the unconfirmed-swap warning, so that the next
   poll sees both. Skipped polls log nothing, so the moves out have no line
   to follow: save the two edits within a few seconds of each other, which
   leaves a few seconds' chance in each poll interval. A miss logs
   `swap_confirmed` ("swap confirmed: X mm moved from spool B to T", or to
   C), and B moves out. On the way in, the second spool is then only staged
   ("spool C staged; still charging spool T until the printer reports an
   unload"), and the skip warning never comes. To get back, move T and C
   out, then unload B and load it from its tag, which assigns B again
   (S15), and go on with check 5. A miss on the way out also charges the
   load's usage, held while the tool was skipped, to the spool that took
   the swap: move that usage back to B. That spool is flagged "printer
   filament differs: the loaded tag is spool B's" until the recovery's
   unload.
3. Check 6 needs the poll that first shows B's tag to be the first to show
   A in the location. The printer shows a tag's filament only once the
   nozzle has heated and the purge starts (F4), so move A in then. Two
   misses are correct behavior too (S16):
   - A poll sees A before the tag: `swap_confirmed` ("swap confirmed: X mm
     moved from spool B to A"), and B moves out. The tag then gives
     `tag_assigned` for B in place of A and `tag_claimed`, as in check 1,
     and A moves out. The spools end as the hit leaves them.
   - A poll sees the tag before A: `tag_confirmed` alone, as in check 8.
     A is then only staged ("spool A staged; still charging spool B until
     the printer reports an unload"). Move A out of the location before
     check 7, or its unload commits the swap to A.
4. The poll that first shows B out of the location decides the lines of
   check 7.
   - When a poll saw the unload first, and the next poll is the first to
     show both the move and the tag, that poll logs `tag_assigned` as "the
     tag loaded is spool B's, which was moved out of this location since
     the unload: moving it back in and taking it as the spool loaded". It
     also logs "spool B is no longer in the location; holding usage until a
     spool is assigned, which also takes the X mm since the unload", and B
     is flagged "filament was unloaded, then this spool was moved out"
     until the next poll.
   - Otherwise B is no longer active by the poll that shows the tag. The
     poll that sees the move alone logs the same "spool B is no longer in
     the location" line, or, when one poll sees the unload and the move
     together, "spool B unloaded with no spool in the location; holding
     usage until one is assigned". `tag_assigned` then reads "the tag loaded
     is spool B's: moving it into this location and taking it as the spool
     loaded".

   In every order, the poll that logs `tag_assigned` also logs the warning
   "holding usage: no spool assigned", since no spool is active there and
   the load has counted, and the next poll ends it. `tag_claimed` reads
   "spool B loaded from its tag with no spool active: moved nothing (usage
   since the last unload)", and the load's usage shows at the same poll as
   a `CHARGE` line to B with the reason "extruded".
5. If the status shows a job at check 9's unload, the bridge takes the
   unload as a runout, and the tag does nothing. Record what the status
   read. With more than 5% of B left in Spoolman, the bridge also warns
   "spool B unloaded mid-print with N g left in Spoolman" and flags B (M5a).
   Then move A into the location in Spoolman: the bridge confirms the swap
   to A, moves the usage since the unload to it, and moves B out (P2).
6. Whether the preview's load reads the tag is the printer's side, sitting
   E's step 2. The bridge's side follows from the code and the
   `F28-load-then-decline` trace, in which the load reads `BUSY` with no
   `job`:
   1. The printer reads the tag, and a poll lands in the load:
      `tag_assigned` for B in place of A, then `tag_claimed` at the next
      poll, even with the job showing by then. Waiting at the color question
      makes this the case whenever the printer reads the tag.
   2. The printer reads the tag, and no poll lands in the load: the tag
      waits while the job shows, and the print's start ends its chance. A
      gets `swap_assumed` and a provisional charge.
   3. The printer doesn't read the tag: it's a menu load, and the print's
      start gives A `swap_assumed` and a provisional charge, as in S4
      without a tag.

   In cases 2 and 3, claim B, as Claims in the README says: the claim moves
   the usage since the unload to B, and moves A out. Until then, the bridge
   may show drift on A, as note 1 says.
7. Check 11's filament change is an unload in a print. With more than 5% of
   B left in Spoolman, the bridge warns "spool B unloaded mid-print with N g
   left in Spoolman" and flags B (M5a). That flag stays on B after the
   sitting. When A is moved in, the printer still shows B's tag data, a
   runout leftover, so the bridge warns "printer will be set to spool A when
   idle: ..." and, once the printer is idle, runs its sync job,
   `spoolman-sync.gcode`, which writes A's filament to the tool. Let the job
   finish.

Checks 4 and 5 load the active spool's own tag, so they show that a skipped
poll and a restart stop a confirmation. They don't show that either stops an
assignment from the shelf; only the suites cover that.

After check 11, delete T in Spoolman if check 4 made one, and move B to
its shelf in Spoolman. If B has check 11's runout flag, correct B's weight
in Spoolman, which clears it (M5a). When check 11 reloads with A, C is on
its shelf already. When it reloads with C, A is in no location, where the
bridge moved it in check 10: move A back to its shelf in Spoolman.

For each check, record what the rules below list, and set the check's Status
cell in this table to the date and the spool IDs. Scenario rows don't take
live results (scenarios.md). A check that fails gets an entry in
[bridge-findings.md](bridge-findings.md).

X17 and X18 can't run here: each needs a second printer with a tag reader.
S18 isn't run either: instance UUIDs are assumed unique, so a UUID two
spools have is left to the suites. The suites cover all three.

### The sitting of 2026-12-09

The bridge ran `main` at `e535aec` on whale, and the printer ran firmware
`9.0.0+17079.LOCAL`. Whale's settings aren't noted yet. Times are PST. The
bridge started at 10:27:30 and first reached the printer at 10:39:04, after
the printer's reboot, before check 1's unload.

The sitting's spools:

- **A**: spool 10, Printed Solid Black, PETG, with a tag the station wrote.
- **B**: spool 23, Prusament Galaxy Black, PLA, with its factory tag.
- **C**: spool 18, PolySonic, PLA, with a tag the station wrote.

Checks 3, 4, and 5 are skipped at this sitting by choice, to save load
cycles, and are left to the suites. With check 4 skipped there's no T. Check
11 reloads with C instead of A, so that the PLA print stays PLA: read C for A
in check 11's row and in note 7.

Checks 1, 8, 2, 6 and 7 ran, in that order, and passed. The sitting stopped
there for the day, with spool 23 loaded and active in Core One L+ with no
flag, and spools 10 and 18 on the shelf "Out". The owner moved them there
by hand, spool 10 after the bridge moved it to no location in check 6. There's nothing to clean up, since no T
was made. Checks 9, 10 and 11 are still to run in a later
sitting, with sitting E's three traces in printer-behaviors.md:
`F4b-load-tag-after-print`, `F28b-load-tag-at-preview` and
`F24-change-filament-tag`. Checks 3, 4 and 5 stay skipped.

**Check 1.** The probe recorded it as `F4c-load-factory-tag`, which was lost
before it was committed, and check 8 recorded the trace again (F49 in
printer-behaviors.md). From the trace's saved
summary: the menu unload of A ran from 10:49:38 to 10:49:41, and the
filament was pulled at 10:49:58. The load of B from its tag started at
10:52:23, the extruder's sensor read filament at 10:53:44, and the printer
first reported B's tag at 10:56:22.
The bridge logged:

```
10:50:07 INFO [Core One L+] 1 unload(s); 0 mm before the unload goes to spool 10
10:50:07 WARNING [Core One L+] filament unloaded but Spoolman still assigns spool 10; if a different spool went in, move it into this tool's location before the next print starts
10:50:07 INFO set flag on spool 10: Core One L+: filament was unloaded with no Spoolman change. If a different spool went in, move it into Core One L+ before the next print.
10:53:08 WARNING [Core One L+] holding usage until filament is reported
10:56:39 INFO [Core One L+] the tag loaded is spool 23's: moving it into this location and taking it as the spool loaded in place of spool 10
10:56:39 INFO [Core One L+] CHARGE spool 10 (Printed Solid Black): +390 mm ≈ +1.17 g (extruded)
10:56:39 WARNING [Core One L+] no longer: holding usage until filament is reported
10:56:42 INFO [Core One L+] moved spool 23 here from 'Out': its tag was loaded
10:57:12 INFO [Core One L+] spool 23 loaded from its tag in place of spool 10: moved 390 mm from spool 10 (usage since the last unload)
10:57:12 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +390 mm ≈ +1.16 g (tagged usage since load)
10:57:12 INFO [Core One L+] CHARGE spool 10 (Printed Solid Black): -390 mm ≈ -1.17 g (moved to tagged spool)
10:57:12 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +22 mm ≈ +0.07 g (extruded)
10:57:16 INFO [Core One L+] moved spool 10 to no location
10:57:17 INFO cleared flag on spool 10
```

Afterward Spoolman had spool 23 in Core One L+, with 2.25 g used and no
flag, and spool 10 in no location with no flag. Spool 23's instance UUID in
Spoolman equals the one the printer reported. The poll that logged
`tag_assigned` charged the 390 mm since the unload to A, and `tag_claimed`
moved them to B at the next poll, so A's net charge is 0 and B's is 412 mm.
The bridge held usage until filament was reported, that is, until the
printer reported the load's `material`. The 390 mm include the 254 mm that
the saved summary shows counted with the sensor reading none, the load's
slow insertion (F49): an accepted limit, BF31 in
[bridge-findings.md](bridge-findings.md).

**Check 8.** It ran out of order, right after check 1, to record the trace
again. It left B loaded and active with no flag, as check 1 had, so the
other checks start as their rows say. The probe recorded it as
`F4c-load-factory-tag`. The menu unload of B ran from 12:50:42 to 12:50:45,
and the filament was pulled at 12:50:50. By the owner's account, in the
trace header's note, the filament went in about 30 s after the tag was
read: the load started at 12:52:15, the extruder's
sensor read filament at 12:52:47, the printer first reported B's tag at
12:53:41, and the load ended at 12:54:39. The bridge logged:

```
12:51:03 INFO [Core One L+] 1 unload(s); 0 mm before the unload goes to spool 23
12:51:03 WARNING [Core One L+] filament unloaded but Spoolman still assigns spool 23; if a different spool went in, move it into this tool's location before the next print starts
12:51:04 INFO set flag on spool 23: Core One L+: filament was unloaded with no Spoolman change. If a different spool went in, move it into Core One L+ before the next print.
12:53:04 WARNING [Core One L+] holding usage until filament is reported
12:54:04 INFO [Core One L+] the tag loaded is spool 23's: the unload was a reload of the same spool, so the 0 mm charged to it since the unload stays there
12:54:04 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +217 mm ≈ +0.65 g (extruded)
12:54:04 WARNING [Core One L+] no longer: holding usage until filament is reported
12:54:07 INFO cleared flag on spool 23
12:54:37 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +22 mm ≈ +0.07 g (extruded)
```

Afterward Spoolman had spool 23 in Core One L+ with no flag, and nothing
had moved. The bridge charged B the load's 239 mm, the trace's count. It
held usage until filament was reported, that is, until the printer
reported the load's `material`, which covered the insertion's 122 mm, the
heat wait, and the fast feed's 19 mm; 81 of the insertion's mm were counted with the sensor reading none
(F49, BF31).

**Check 2.** A isn't in it. C was archived in Spoolman, and B was unloaded.
C was then loaded from its tag, unloaded, unarchived in Spoolman, and B
loaded from its tag. The bridge logged:

```
12:57:09 INFO [Core One L+] 1 unload(s); 0 mm before the unload goes to spool 23
12:57:09 WARNING [Core One L+] filament unloaded but Spoolman still assigns spool 23; if a different spool went in, move it into this tool's location before the next print starts
12:57:10 INFO set flag on spool 23: Core One L+: filament was unloaded with no Spoolman change. If a different spool went in, move it into Core One L+ before the next print.
12:58:41 WARNING [Core One L+] holding usage until filament is reported
12:59:12 WARNING [Core One L+] the tag loaded has instance UUID 9ff9da12-6723-41fc-9375-a7aafd5dd9fc, which archived spool 18 has; not unarchiving, moving or charging it
12:59:12 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +134 mm ≈ +0.40 g (extruded)
12:59:12 WARNING [Core One L+] no longer: holding usage until filament is reported
12:59:12 WARNING [Core One L+] printer differs from spool 23: uuid printer=9ff9da12-6723-41fc-9375-a7aafd5dd9fc spoolman=37bbcd29-f15a-5674-988a-d0bae73466cd
12:59:15 INFO set flag on spool 18: Core One L+: this spool is archived, but the tag loaded has its instance UUID, 9ff9da12-6723-41fc-9375-a7aafd5dd9fc. If the spool is in use again, unarchive it, then unload and load again. If the tag was reused, rewrite it at the tag station.
12:59:15 INFO set flag on spool 23: Core One L+: filament was unloaded with no Spoolman change. If a different spool went in, move it into Core One L+ before the next print. | Core One L+: printer filament differs: uuid printer=9ff9da12-6723-41fc-9375-a7aafd5dd9fc spoolman=37bbcd29-f15a-5674-988a-d0bae73466cd
12:59:45 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +22 mm ≈ +0.07 g (extruded)
13:00:47 INFO [Core One L+] 1 unload(s); 0 mm before the unload goes to spool 23
13:00:47 WARNING [Core One L+] filament unloaded but Spoolman still assigns spool 23; if a different spool went in, move it into this tool's location before the next print starts
13:00:47 WARNING [Core One L+] no longer: printer differs from spool 23: uuid printer=9ff9da12-6723-41fc-9375-a7aafd5dd9fc spoolman=37bbcd29-f15a-5674-988a-d0bae73466cd
13:00:48 INFO cleared flag on spool 18
13:00:48 INFO set flag on spool 23: Core One L+: filament was unloaded with no Spoolman change. If a different spool went in, move it into Core One L+ before the next print.
13:01:49 WARNING [Core One L+] holding usage until filament is reported
13:02:19 INFO [Core One L+] the tag loaded is spool 23's: the unload was a reload of the same spool, so the 0 mm charged to it since the unload stays there
13:02:19 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +125 mm ≈ +0.37 g (extruded)
13:02:19 WARNING [Core One L+] no longer: holding usage until filament is reported
13:02:20 INFO cleared flag on spool 23
13:05:51 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +22 mm ≈ +0.07 g (extruded)
```

The bridge never moved or charged spool 18. It charged C's load to B, 134
mm and then 22 mm, 156 mm or about 0.47 g, with the drift flag beside the
unconfirmed-swap flag on B while C was loaded (note 1). Those 0.47 g were
then moved from spool 23 to spool 18 in Spoolman by hand.

**Check 6.** B was unloaded, then loaded from its tag, and as the purge
started A was moved into the location in Spoolman. This is the hit: one
poll logged `tag_kept` and `tag_confirmed`.

```
13:18:24 INFO [Core One L+] 1 unload(s); 0 mm before the unload goes to spool 23
13:18:24 WARNING [Core One L+] filament unloaded but Spoolman still assigns spool 23; if a different spool went in, move it into this tool's location before the next print starts
13:18:25 INFO set flag on spool 23: Core One L+: filament was unloaded with no Spoolman change. If a different spool went in, move it into Core One L+ before the next print.
13:19:25 WARNING [Core One L+] holding usage until filament is reported
13:19:55 INFO [Core One L+] the tag loaded is spool 23's, which is still in this location: keeping it as the spool loaded, and moving spool 10 out
13:19:55 INFO [Core One L+] the tag loaded is spool 23's: the unload was a reload of the same spool, so the 0 mm charged to it since the unload stays there
13:19:55 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +138 mm ≈ +0.41 g (extruded)
13:19:55 WARNING [Core One L+] no longer: holding usage until filament is reported
13:19:57 INFO [Core One L+] moved spool 10 to no location
13:19:58 INFO cleared flag on spool 23
13:20:28 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +21 mm ≈ +0.06 g (extruded)
```

**Check 7.** B was unloaded and moved to "Out" in Spoolman, then loaded
from its tag. One poll saw the unload and the move together, which is note
4's second case: the unload's line names no spool in the location, and
`tag_assigned` takes its plain form.

```
13:27:00 INFO [Core One L+] 1 unload(s); 0 mm before the unload goes to spool 23
13:27:00 INFO [Core One L+] spool 23 unloaded with no spool in the location; holding usage until one is assigned
13:28:01 WARNING [Core One L+] holding usage until filament is reported
13:28:31 INFO [Core One L+] the tag loaded is spool 23's: moving it into this location and taking it as the spool loaded
13:28:31 WARNING [Core One L+] no longer: holding usage until filament is reported
13:28:31 WARNING [Core One L+] holding usage: no spool assigned
13:28:31 INFO [Core One L+] moved spool 23 here from 'Out': its tag was loaded
13:29:02 INFO [Core One L+] spool 23 loaded from its tag with no spool active: moved nothing (usage since the last unload)
13:29:02 INFO [Core One L+] CHARGE spool 23 (Prusament Galaxy Black): +130 mm ≈ +0.39 g (extruded)
13:29:02 WARNING [Core One L+] no longer: holding usage: no spool assigned
```

The one charge is the whole load: read from `/api/v1/filament` after the check, the printer's
counter showed `extruded` 1243 and `extruded_at_unload` 1113, 130 mm since the
unload, so the load, its auto-retract included, ended before the
`tag_claimed` poll, and no later charge came.

## Rules for anything live

- **Run current `main` on whale**, and note the commit. The homelab deploy
  belongs to the `composed` session; ask it to redeploy.
- **Run only the production bridge.** A second bridge double-charges
  and muddies the logs. The probe in `simulator/probe.py` only
  reads, so it can run beside the bridge.
- **Use a cheap filament**, and a throwaway Spoolman spool where a check
  needs a record you can delete or archive. Move the usage back afterwards. The moves are
  easy to put on the wrong spool, so after each one check the used weights
  of every spool in the sitting.
- **Record**: the date, the bridge commit, the firmware version (the probe
  puts `/api/version` in the trace header), the job and spool IDs, the steps
  with their times, and the bridge log lines from those times
  (`ssh whale sudo /usr/local/bin/docker logs spoolman-prusalink`, or Loki
  with the syslog tag `spoolman-prusalink`).

## When they happen

Don't set these up. Run the probe if there's time, and check the logs and
ledger afterwards:

- **C2**: the printer off overnight.
- **C8**: the next firmware update. A trace of the first boot afterwards is
  worth having.
- **P2** with a real runout at the end of a spool, and **P6**, a jam. Both
  were seen live once. The filament change behavior they share is traced
  from a Tune menu change instead (F8 in printer-behaviors.md).
- **M5**: a spool going past empty in Spoolman.
- **S12**: the printer reports one spool's UUID while Spoolman has another
  active. A menu reload clears the UUID, so it's hard to set up on purpose.

## Not checked live

- **W10, M2**: they need a different printer or a broken Spoolman. The
  simulator has both.
- **M1, M3, M3a, M4, M6, S5, S13, S9, P8, P10, P11, W2 to W9, W11, W12**: bridge
  and Spoolman logic over printer behaviors that are traced or seen. They
  go straight to end-to-end tests, as scenarios.md tracks.
- **X1 to X18**: no second printer; end-to-end tests with two simulated
  printers.
- **B3, B4, M7**: known limits or deployment problems, as scenarios.md says.
