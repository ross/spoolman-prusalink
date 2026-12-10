# spoolman-prusalink

A sidecar service that charges filament usage from one or more Prusa
printers to the spools [Spoolman](https://github.com/Donkie/Spoolman) assigns
to their tools. It reads the per-tool `extruded` counter from PrusaLink's
`GET /api/v1/filament` endpoint and maps each tool to a Spoolman location.

The bridge charges usage to Spoolman, writes flags such as an unconfirmed swap
to a text extra field on the spool, moves the old spool out of the tool's
location when a swap takes effect, and writes the loaded spool's name, color,
temperatures and UUID to the printer. It does all of this from the first run,
so point it at a test Spoolman first if you want to try it safely.

## Requirements

- A Prusa MK4, MK4S, MK3.9, MK3.9S, Core One or Core One L running firmware
  with `GET /api/v1/filament`, which is on the
  [`prusalink-filament-endpoint` branch](https://github.com/ross/Prusa-Firmware-Buddy/tree/prusalink-filament-endpoint).
  Stock firmware doesn't have the endpoint. Only the Core One L has been run
  with the bridge.

  | Model | Charging | Printer writes | Instance UUIDs |
  | --- | --- | --- | --- |
  | Core One, Core One Oak, Core One L | Yes | Yes | Yes |
  | MK4, MK4S, MK3.9, MK3.9S | Yes | Yes | No: the firmware drops them |
  | MINI, MK3.5, MK3.5S | No: the endpoint has no usage counters | No | No |
  | XL, XLP, Core One (L) INDX | Untested | No: multi-tool isn't supported yet | No |
  | iX | Untested | No: not supported yet | No |

  On firmware without the endpoint or its counters, the bridge logs an error
  once and charges nothing, then resumes on its own if they appear.

  The endpoint's `sensors_enabled` field, the filament sensors setting, is
  optional. Builds of the fork that include its commit `2ef028181` serve
  it, and with it the bridge warns while the sensors are off (see
  [How usage is attributed](#how-usage-is-attributed)). Older builds work
  as before, without that warning.
- Each printer's PrusaLink API key.
- One Spoolman, reachable from the bridge over HTTP. A bridge serves one
  Spoolman and any number of printers.

## Run it

The image needs only environment variables for one single-tool printer:

```sh
docker build -t spoolman-prusalink .
docker run -d --name spoolman-prusalink --restart unless-stopped \
  -e PRUSALINK_URL=http://PRINTER_HOST \
  -e PRUSALINK_API_KEY=API_KEY \
  -e SPOOLMAN_URL=http://SPOOLMAN_HOST:7912 \
  -e "SPOOLMAN_PRUSALINK_LOCATION=Core One L+" \
  -v spoolman-prusalink-data:/data \
  spoolman-prusalink
```

Replace `PRINTER_HOST`, `API_KEY` and `SPOOLMAN_HOST`. The location must match
the spool's Spoolman location exactly, including case. The bridge doesn't use
Spoolman's location filter, because that filter matches partial text.

| Variable | Meaning |
|---|---|
| `PRUSALINK_URL` | The printer's PrusaLink URL. Single-printer form only. |
| `PRUSALINK_API_KEY` | The printer's PrusaLink API key. Single-printer form only. |
| `SPOOLMAN_URL` | Spoolman's base URL. |
| `SPOOLMAN_PRUSALINK_LOCATION` | The Spoolman location that stands for the printer's single tool. Single-printer form only. |
| `SPOOLMAN_PRUSALINK_CONFIG` | Optional path to a TOML config file. `/config/config.toml` is read if it exists. |
| `LOG_LEVEL` | `INFO` by default. `DEBUG` also logs every HTTP request. |

Keep `/data` on a persistent volume: it holds the database, which the
bridge needs to avoid dropping or repeating charges across restarts. The
container runs as UID 1000, so a bind-mounted directory must be writable by
that user. Run only one bridge per printer: two would charge the same usage
twice. Run only one bridge per Spoolman, too: flags, claims and evictions
are keyed by spool, and a spool moves between printers, so two bridges would
overwrite each other's flags. One bridge serves every printer (see [Several
printers](#several-printers)).

To run the container as another user, with `user:` in Compose or `--user`,
`/data` must be writable by that user. Each time Docker creates a container
on an empty named volume, it resets the volume's owner to the image's UID
1000, so a `chown` on an empty volume doesn't last, and the bridge exits
with `Permission denied: '/data/bridge.db.lock'`. Set the owner and leave a
file in the volume, so later containers keep it. Replace `UID:GID` with the
user the bridge runs as:

```sh
docker run --rm -u 0 -v spoolman-prusalink-data:/data --entrypoint sh \
  spoolman-prusalink -c 'chown UID:GID /data && touch /data/.keep'
```

With Compose, run it through the service, so it uses the service's own
volume and image:

```sh
docker compose run --rm --no-deps -u 0 --entrypoint sh spoolman-prusalink \
  -c 'chown UID:GID /data && touch /data/.keep'
```

Do this again whenever you empty the volume.

For multi-tool printers and the other settings, mount a config file based on
`config.example.toml` at `/config/config.toml`. `PRUSALINK_URL`,
`PRUSALINK_API_KEY` and `SPOOLMAN_URL` override the file.
`SPOOLMAN_PRUSALINK_LOCATION` applies only when the file has no
`[[tools]]` entries, because the file's tools take precedence. In the file,
`[printer]` also takes `api_key`, or `api_key_env` naming the variable that
holds the key, and an optional `name` (`default` if unset) that keys the
printer's state and appears in ledger records. The settings that describe a
printer (writes to it, drift, `length_factor`) go in `[printer]` too; under
`[bridge]` they're an error. `compose.example.yaml` runs
the bridge next to Spoolman.

To verify, look for a `baseline` line for each tool in the log. After the
printer extrudes, look for lines like this one:

```text
[Core One L+] CHARGE spool 7 (Prusament Galaxy Black): +1000 mm ≈ +2.98 g (extruded)
```

To poll once and exit, for example while testing the config, run the command
with `once` in place of the default `run`.

### Several printers

To serve several printers from one bridge, replace `[printer]` and `[[tools]]`
in the config file with a `[[printers]]` list. Each entry has a `name`, a
`url`, the API key as `api_key` or as `api_key_env` naming the environment
variable that holds it, its own `[[printers.tools]]` entries, and any of
the other `[printer]` settings: `sync_storage`, `sync_file`,
`printer_sync`, `sync_delay`, `sync_drift`, `flag_drift` and
`length_factor`. Each printer has its own value, and an entry that doesn't set
one takes the default, as in `config.example.toml`:

```toml
[[printers]]
name = "core-one-l"
url = "http://192.168.1.22"
api_key_env = "PRUSALINK_API_KEY_CORE_ONE_L"
[[printers.tools]]
index = 0
location = "Core One L+"

[[printers]]
name = "mk4s"
url = "http://192.168.1.23"
api_key_env = "PRUSALINK_API_KEY_MK4S"
[[printers.tools]]
index = 0
location = "MK4S"
```

With a `[[printers]]` list, `PRUSALINK_URL`, `PRUSALINK_API_KEY` and
`SPOOLMAN_PRUSALINK_LOCATION` are an error, because there's no one printer
for them to apply to. Each location must name exactly one tool across all
printers, and two entries can't share a URL: the bridge refuses to start
otherwise. It also refuses to start, naming the setting, when a Spoolman or
printer URL doesn't start with `http://` or `https://`, has no host, has a
port above 65535, or has a host that isn't valid IDNA. A URL that passes
can still be unreachable, which the bridge logs while it keeps polling.

The name keys the printer's state in the database and appears in every
ledger record, so keep it stable. Renaming a printer leaves the old name's
state in the database, which the bridge keeps and warns about at each start, and
starts the new name from a baseline.

Every printer is polled each tick, and Spoolman is read once for all of
them. When no printer can be read, whether it's off, answers with an error,
or lacks the filament endpoint, the tick ends there. The interval is the
printing rate while any printer that can be reached is busy or hasn't
reported its state yet. A printer that's off is logged as an outage, once
and then hourly; one that answers with an error is logged the same way, and
again when the error changes. Either way it's skipped until it can be read, its
flags in Spoolman stay as they were, and the others carry on. When a printer
or Spoolman can be read again, one warning says so and how long the trouble
lasted. Other ongoing problems end with one line at the level they started
at; an action on one spool that failed, such as moving it out, logs its
success at INFO. Log lines about a tool keep the `[location]` prefix; lines
about a whole printer name it when there are several. A spool active in two
tools at once, which happens when one printer misses an unload across a
reboot, is logged once and flagged on the spool naming both locations.

### Run from source

The example config is set up for the container. After copying it, edit
`config.toml`: point `[printer] url` and `[spoolman] url` at your printer and
Spoolman, and set `db_file` to a directory you can write to, such as
`./data`.

```sh
cp config.example.toml config.toml
PRUSALINK_API_KEY=API_KEY script/server once
```

`script/server` creates `.venv` on first use and runs the bridge with
`./config.toml`, or with `$SPOOLMAN_PRUSALINK_CONFIG` if that's set. Its
arguments go to `spoolman-prusalink`: with none it polls until stopped, and
`once` polls once and exits. Only one bridge may run against a printer,
because two would charge the same usage twice, so stop any other bridge
first. See [Development](#development) for the other scripts.

## How usage is attributed

Usage is charged to the spool physically in the tool. Spoolman decides which
spool that is, and the printer's unload signal decides when a change takes
effect.

**Change Spoolman first, then swap the filament.** Scan or move the new spool
into the tool's location while the old filament is still loaded. The bridge
stages the new spool and keeps charging the old one. When the printer reports
an unload, usage up to the unload goes to the old spool, and everything after
it, including the load and purge, goes to the new one. The old spool can stay
in the location until then. After the unload, the bridge ignores it and
moves it to `eviction_location`, which is no location by default. Set `eviction_location` in the config file.

If you swap the filament first, the bridge flags an unconfirmed swap and keeps
charging the assigned spool. Move the new spool into the location before the
next print starts, and the usage since the unload moves to it. If a print
starts first, the bridge assumes you reloaded the same spool, for example
after clearing a jam. It charges that spool provisionally and flags it with
the amount. The next unload keeps the usage there. If a different spool was
loaded, claim it (see [Claims](#claims)). On a printer with a tag reader,
after an unload outside a print, a load from a spool's NFC tag settles the
swap by itself (see [Loading a tagged spool](#loading-a-tagged-spool)). A
reload after a jam or a runout in a print never does.

A print starts at its first extrusion, not when its job appears: once a
tool's counter has risen more than 23 mm since the bridge first saw the job,
that tool's print has started. The usage before that is charged as usual;
only the start waits. Preheat and bed leveling count nothing, so they leave
time to fix Spoolman. A print cancelled before it extrudes changes nothing,
even on a Nextruder, whose cancel rams the filament back and counts up to
about 22 mm while the job still shows. A load at the print preview, on a
tool that had no filament, isn't the first extrusion either: the bridge
counts from the first poll that sees the filament. A print that counts
23 mm or less on a tool never starts on that tool, so an unconfirmed swap
there stays open until you change Spoolman or the next unload.

An unload before the first extrusion, such as a runout in the preheat or a
filament change on a toolchanger tool the print hasn't used yet, starts the
print but doesn't close a swap: the swap the unload opens stays open, as for
any runout during a print. It also counts as a runout for the flag on a
spool with plenty left (see [Charging and flags](#charging-and-flags)). So
does a toolchanger's idle sensor clear while its tools-mapping screen shows
a job, and a Change at the preview's wrong-filament question, which unloads
and loads, when a poll saw the job at the question and none lands during
the change. This needs a poll to have seen the job before the unload: an unload
the bridge first sees together with the job is a swap before the print, as
when you unload, start a print and load at the preview. So a runout before
any poll has seen the job is treated as a swap too, and with no Spoolman
change the print's start assumes you reloaded the same spool.

You can also move the old spool out of the location before moving the new
one in. While the location is empty, the bridge holds usage, even during a
print, and the next spool you move in takes everything since the unload.

Other rules:

- The first poll of each tool records the current counter as a baseline.
  Usage from before the bridge started isn't charged.
- When `boot_id` changes, the printer has rebooted and its counters restart
  at 0. Usage between the last poll and the reboot is lost, so a shorter poll
  interval loses less.
- While the tool reports no filament, no spool is active, or the location is
  ambiguous, usage is held. It's charged once the tool reports filament, a
  spool is active, and the location is clear. Usage held when the printer
  reboots is kept, and charged as soon as a spool is active, even before the
  tool reports filament. An unload with no spool active first
  reports it lost.
- Usage that a tool reporting no filament counts while a print runs,
  printing or paused, is reported lost instead: that filament came from no spool, so it isn't held for the
  next one. The bridge logs it at INFO and records `lost_empty` in the ledger.
  A print runs through an empty tool when you turn the filament sensors off
  at the filament-not-inserted screen or a toolchanger's tools-mapping
  screen, when the filament is pulled out during a power cut and the print
  resumes, or when the power fails while a runout waits for its reload. The
  usage of a load stays held, including a filament change's reload during a
  print, which feeds before the printer reports the type. A tool the print
  doesn't use counts nothing, so its held usage stays held. Once the print
  counts on the empty tool, usage held at its earlier polls goes with the
  print's, and so does the print's last stretch, which the bridge first sees
  at the poll after the print ends. That needs the tool to have counted at a
  poll during the print: a tool the print never used has no last stretch, so
  a load started on it right after the print is held and charged as usual.
  A print that counts on the empty tool only after its last poll, such as a
  very short print, leaves that usage held for the next spool.
  The feed back of a resume after a power cut counts while the printer is
  busy, which holds, and goes with the print's usage once it prints on. If
  the power fails again during the resume, that feed back, about 8 mm, is
  charged to the active spool.
  If the filament is really in the tool but the printer reports none, the
  usage is reported lost, not charged: for example, when a sensor fault
  cleared the type and the print then ran with the sensors off.
- While the printer's filament sensors are off, the bridge logs a warning,
  once when it first reads them off and once when they're back on. If you
  turned the sensors off to start a print, turn them back on after it. The
  printer keeps the setting, and while the sensors are off it reports no
  runout and no unload, even for filament you pull out by hand, so the bridge
  misses every swap and keeps charging the old spool. The warning is the
  printer's, so it flags no spool. It needs firmware that reports the
  setting (see [Requirements](#requirements)); on older firmware the bridge
  can't read it and logs nothing.
- While a print loses usage on an empty tool, the bridge also logs a warning
  that the tool is printing with no filament reported, once when it starts
  and once when the print ends or the filament comes back. Usage first seen
  after the print raises no warning. The warning says what the sensors
  setting was when the usage was lost, even if the setting has changed
  since. With the sensors off then, it says the printer reported no runout
  and no unload while they were off. With them on, it says a power cut
  probably caused it: the filament was out of the tool, or a runout was
  waiting for its reload, when the power failed. On firmware that doesn't report the setting, it says the sensors
  may be off and allows for a power cut too.
- On a toolchanger, the INDX or the XL, filament pulled out by hand from a
  docked or parked tool counts no unload, because the printer checks only the
  picked tool's sensor. The bridge misses the swap and keeps charging the old
  spool, and a spool moved into that tool's location stays staged. Unload
  from the printer's menu instead, or [claim](#claims) the new spool. The
  next menu load, unload or pick of that tool also counts the unload, and a
  staged swap takes effect there.
- If the location holds two spools and neither is the loaded one, or more
  than two, the bridge skips the tool and logs a warning until it clears.
- A Spoolman change with no unload switches immediately only if the printer
  already reports the new spool's instance UUID, which fixes a wrong
  assignment. Name and color aren't enough, because two spools of the same
  product look the same.
- If a print starts while a swap is staged, the bridge warns and keeps
  charging the old spool.

The bridge also logs when the printer's filament name, color, nozzle, preheat
or bed temperature, or instance UUID differs from the loaded spool. A menu load
replaces the color and UUID with the preset's, so expect this after every menu
load. Colors are compared after the printer's rounding to 5 bits per channel.
The temperatures compared are the ones the bridge would write (see
[Writing to the printer](#writing-to-the-printer)). A spool loaded from its tag
is compared only by instance UUID, and not at all with UUIDs off: the bridge
never writes it, so its name, color and temperatures stay the tag's. The UUID is read from the spool
extra field named by `uuid_field`, `instance_uuid` by default, which must be a
text field.

### Loading a tagged spool

A tag's instance UUID is its spool's identity, so on a printer with a tag
reader, loading a spool from its NFC tag tells the bridge which spool is in
the tool. That works on tool 0 of a Core One, Core One Oak, or Core One L,
with `uuid_field` set. The bridge acts on a fresh tag load only: the first
load after an unload outside a print, with no print job showing and no
print started since, while the bridge read the printer and Spoolman at every
poll. What it does depends on whose the tag is:

- **The spool Spoolman assigns.** The load confirms the unconfirmed swap
  that the unload opened. The flag clears, nothing moves, and the next
  print start charges nothing provisionally.
- **Another spool in Spoolman.** The bridge moves that spool into the
  tool's location, wherever Spoolman has it: no location, a shelf, or
  another tool's location. At the next poll it takes the spool as loaded,
  as a claim does: the usage since the unload moves to it, and the spool
  that was there, a staged spool included, is moved out of the location.
  A tag is definitive: it also overrides a
  move you made in Spoolman since the unload: if you moved the spool out of this tool's location,
  or another spool in, the tag's spool stays or goes back in, and every
  other spool goes out. The spool moves even from a print running on another printer:
  - If that printer still has the spool loaded, which means two tags carry
    one UUID, it keeps charging the spool until its next unload, and the
    spool is flagged as active in both tools.
  - If that printer's print changed filament and you carried the old spool
    here, it has an unconfirmed swap open on the spool. It then treats the
    move as the old spool leaving (S3 in the scenarios): it holds the
    print's usage for the next spool you move into its location, and flags
    the spool that it was unloaded and then moved out.

  The tool the spool came from sees it leave, as when you move a spool in
  Spoolman. You don't need to move the spool first.
- **No spool in Spoolman.** If the spool in the location is certainly the
  one loaded, with no unconfirmed swap open, the spool takes the tag's UUID
  and nothing is logged. Otherwise the bridge charges as before, and logs
  that you can import the tag's spool, or attach the tag to its spool, at
  the [tag station](#tag-station).

The bridge doesn't act on a tag, and charges as before, after these:

- A runout or filament change during a print, or any unload while a print
  job shows. The reload keeps the old spool's tag data, whatever was
  loaded. A runout, its reload and a cancel that all happen between two
  polls look like an unload outside a print, though: the old spool's tag
  then confirms or assigns that spool.
- A restart of the bridge, a poll that couldn't read the printer or
  Spoolman, or a reboot of the printer, between the unload and the load.
- A menu load, or the bridge's own write, since the unload.

In these cases the bridge flags the spool instead of moving it, until the
next unload or a claim:

- An archived spool has the tag's UUID. The bridge doesn't unarchive, move,
  or charge it, and flags the archived spool. If the spool is in use again,
  unarchive it, then unload and load again. If the tag was reused, rewrite
  it at the tag station.
- Two or more spools have the tag's UUID. Each of them is flagged. Give each
  spool its own UUID, or rewrite the tag, then unload and load again.

If the bridge can't move the spool, it logs the error once and tries again
at each poll, until the next unload ends the retry. That unload leaves
every charge where it was. Before each try it reads the spool again, and it doesn't move
a spool that was deleted, archived, or moved by you since its last read.

### Claims

A claim tells the bridge which spool is in a tool when it can't know. To
claim a spool, move it into the tool's location, then tick **Claim held
usage** on it in Spoolman. Everything charged to that tool since the later of
its last unload and the printer's last reboot moves to the claimed spool. The
claimed spool becomes active, the old spool is moved out of the location, the
box is cleared, and the spool is written to the printer when it's idle.
Claiming the spool that's already active confirms it, and nothing moves.

- A ticked spool that isn't in a tool's location is flagged and left alone
  until it is.
- If several spools are claimed for one tool between two polls, the one with
  the most recent `last_used` wins, and the other boxes are cleared.
  Spoolman doesn't record when a box was ticked.
- If the location holds two spools and neither is active, the claim waits
  until the location is resolved.
- The bridge flags a staged spool when a print starts, or when the printer
  reboots, while it's staged: the unload can be lost across a reboot. Claim
  the staged spool if it's the one loaded.

## Charging and flags

Each charge is saved to the database before it's sent to Spoolman, in the
same transaction as the counters it came from, and removed once
Spoolman accepts it, in the same transaction as its ledger record. If Spoolman is unreachable or returns a server error, a timeout (408), or a
rate limit (429), charges stay queued and are retried in order on the next
poll, including after a restart. If Spoolman rejects a charge with any other
client error (4xx), the bridge logs an error, records it in the ledger with `failed`, and drops it.
The exception is a 404 on a charge to the tool's active spool, or to a spool
already found deleted, described next.

If the active spool is deleted in Spoolman, found either from Spoolman's
spool list or from a 404 on a charge, the tool is left with no active spool.
The rejected charge, any usage since an unconfirmed swap's unload, and later
usage are held, and charged to the next spool that becomes active in the
tool, with the reason "held after spool N was deleted". Charges accepted
before the deletion, including a provisional one, stay where they are. An
archived active spool keeps being charged until the next unload.

A charge that Spoolman applied but whose response was lost is sent again, so
it can be counted twice. Every other failure delays charges rather than
losing or repeating them.

Flags go to the `flag_field` extra field (`bridge_flag` by default), which
the bridge creates on first use and treats as its own: don't keep your own
notes there, since a flag replaces them and clearing it empties the field.
The flags are:

- An unconfirmed swap, on the spool still assigned, until Spoolman changes,
  a print starts, or the next unload. If that spool is moved out of the
  location, the flag says so and lasts until a spool is moved in or the next
  unload.
- A provisional charge, on the spool assumed reloaded at print start, until
  the next unload or a claim. The amount shown updates between prints.
- A print started with a swap staged, on both spools. The active spool's flag
  lasts until the next print start or unload. The staged spool's lasts until
  it stops being staged. A reboot while a spool is staged also flags it.
- A claimed spool that isn't in a tool's location.
- An unload during a print while Spoolman shows more than 5% of the spool's
  net weight left. That usually means an earlier swap charged the wrong
  spool, though a jam or tangle, or a planned color change, looks the same.
  Correcting the spool's weight in Spoolman clears the flag, as does another
  spool becoming active and then this one. Reloading the same spool keeps it. A loaded spool going below 0 g remaining is only logged, once:
  spool weights are inexact.
- Usage held because the active spool was deleted, on the spool staged in
  the location, until it becomes active at the next unload or print start.
- An archived spool that's still loaded, until the next unload.
- A tag load the bridge won't act on: an archived spool's, or one two
  spools share (see [Loading a tagged
  spool](#loading-a-tagged-spool)). It lasts until the next unload or a
  claim.
- With `flag_drift = true`, a mismatch between the printer's filament and the
  loaded spool. A menu load always causes one, because it drops the color and
  UUID.

The bridge only changes the field on spools it flagged itself, and doesn't
rewrite a flag that hasn't changed.

Claims use the `claim_field` extra field (`bridge_claim` by default), a
boolean field the bridge creates on first use and shows as **Claim held
usage**. The bridge clears the box after it handles a claim. Set
`claim_field = ""` to turn claims off.

## Writing to the printer

PrusaLink has no write endpoint for filament, so the bridge uploads a small
G-code job, `spoolman-sync.gcode` on the USB drive, and runs it as a print.
The printer only accepts it while idle or finished, and each run appears in
the printer's job history. The job starts with the compatibility checks for
the printer's model, then `G28 O` to home only if the position isn't
known: every job ends by lowering the bed, and with Z unhomed (as after a
boot) the printer would drive the bed into its stop. It then sets the
filament with `M865` without moving any, and sets the instance UUID with
`M865.1` on tool 0. The job shows no message on the printer screen: each job
is logged, and problems are flagged on the spool in Spoolman.

The bridge writes a tool once the printer is idle, after a swap takes effect
or the tool unloads. A menu load replaces the filament with a preset, which
drops the color and UUID, so a write is expected then. It waits while a swap
is staged and while the tool is empty. During an unconfirmed swap it writes
the spool Spoolman still assigns, so the printer shows what Spoolman
thinks is loaded; confirming a different spool rewrites the printer.

When a job doesn't change the printer, the bridge stops and flags the spool:

- **Didn't take.** The printer still differs after two jobs, as when the
  job ran but changed nothing. The flag lists the differences.
- **The printer is asking about the sync job.** The printer stopped the job
  at a question on its screen, such as a failed compatibility check, and
  waits there until someone answers. Answer it on the printer: Print, or
  No on an MMU's unload question, runs the job and clears the flag. The job's own checks pass under the
  printer's default check settings, so this shouldn't happen on a supported
  single-tool printer, but a printer with an MMU asks when filament is
  loaded past its selector.
- **The printer asked about the sync job and it didn't run.** Someone
  answered the question with Abort, or the printer's check settings made
  the check fatal, so Abort was the only answer. The bridge can't tell
  which, and it doesn't upload another job, which would ask again. Check
  the printer's screen and its check settings.

Each flag clears when the printer matches the spool. A new spool, an unload,
or a change to the spool in Spoolman starts the write again. A change on the
printer alone doesn't.

The bridge never writes a tool loaded from an NFC tag, whatever Spoolman says
about its name, color or temperatures. The job's `M865` would clear the
tool's link to the tag, and the printer would stop tracking usage on the tag
until the spool is loaded from it again. A spool with no instance UUID in
Spoolman still takes the tag's, which writes only to Spoolman. One exception:
a runout reload keeps the old spool's tag data while a different spool may be
loaded. When the printer shows the UUID it showed with another spool, and the
tool has unloaded during a print the bridge saw, the bridge writes the
loaded spool over it. Any other unload, including a runout in a print no poll
saw before the unload (the bridge was down, or the print had only just
started), leaves the tag alone. The
new spool is then flagged only if the old spool has the tag's UUID in
Spoolman. This
holds whatever the UUID settings: with `uuid_field = ""`, the bridge still
leaves a tagged tool alone.

The bridge remembers what it last wrote to each tool. If the
printer still shows that write but the spool has changed in Spoolman (color,
name, material, temperatures or UUID), the bridge writes the change when
idle.

Any other mismatch, with no swap, unload or Spoolman edit behind it, is drift:
something changed on the printer. The bridge flags it and leaves the printer
alone, unless `sync_drift = true`.

The job takes over the printer, so the bridge checks the printer's state
again just before uploading it and holds the job if a print has started.
`sync_delay` sets how many seconds the printer must stay idle before the
job runs, 30 by default. The wait starts at the first poll that sees the
printer idle. It starts over after any poll that couldn't read the printer,
and after the printer reboots. It's checked once per poll, so with the
default `poll_idle` of 60 a write runs at the second idle poll.

The wait protects a print interrupted by a power cut. When the power comes
back, the printer reads idle with no job for a moment before it resumes the
print, and a job started in that moment takes the printer: the print never
resumes. The first idle poll after a reboot only starts the wait, so the
job can't run there. The wait also keeps a job from interrupting you while
you choose a print in the printer's menus, which read as idle too.

`sync_delay = 0` runs the job at the first idle poll, including one in the
moment after a power cut, so a write due during a print can lose that print.

On a printer whose chamber vents move on their own, a Core One L or a Core
One set to automatic vent control, a print's start reads idle with no job
for about 13 s while the vents move, unless the print's preview asked a
question. A write that comes due then is uploaded, and the printer
ignores it, so the write is made after the print. If the retry is ignored
too, the spool is flagged "didn't take", as for any write that didn't take.

Requirements for a write:

- The bridge must support the printer's model. At startup and after each
  printer reboot, it reads the model from `GET /api/version`. On a model
  that's unsupported or unknown, it doesn't write to the printer and flags
  any spool waiting to be written. Charging isn't affected.
- The job's compatibility checks come from the printer's model:
  `M862.3 P"<model>"`, `M862.5 P2` and `M862.6 P"Input shaper"`. They pass
  under the printer's default check settings, so the job runs without a
  question on the printer's screen.
- The spool's material must be a printer preset (PLA, PETG, ASA, PC, PVB,
  ABS, HIPS, PP, FLEX, PA, PVA, BVOH; TPU maps to FLEX), or its
  filament must have extruder and bed temperatures in Spoolman. `M865 X R`
  resets every filament parameter, so the job writes them all: the preset's
  nozzle, preheat, bed and chamber temperatures and its filtration and
  flexible settings, with Spoolman's extruder and bed temperatures taking
  priority. PPS and PPA need the HT idler-door setting, which `M865` can't
  set, so load them from the printer's menu. Otherwise the bridge flags the
  spool and doesn't write.
- The printer's name is the material, cut to the 7 characters from
  `a-zA-Z0-9_-` the firmware accepts, so `PLA+` is written as `PLA`.
- With `uuid_field` set, on a model that keeps instance UUIDs (Core One, Core
  One Oak and Core One L), a spool with no instance UUID gets a new one in
  Spoolman before it's written.

The bridge's own job doesn't count as a print start: it's recognized by
`sync_file`.

## Files

The `/data` volume holds these files:

- `bridge.db` is an SQLite database that stores each printer's tools, by
  printer name, with their counters and swap state, what the bridge last wrote
  to each, the conditions it's reporting, the queue of charges not yet
  accepted by Spoolman, the spools the bridge has flagged, and the ledger.
  Keep it across restarts: without it, the bridge takes a new baseline, drops
  queued charges, loses track of open swaps, and starts a new ledger. SQLite
  keeps `bridge.db-wal` and `bridge.db-shm` beside it while it's open; keep
  them with it. You can read it with the `sqlite3` command-line tool, which
  the image includes, while the bridge runs. A database with a schema version this bridge doesn't know stops
  it at startup.
- `bridge.db.lock` is held by the running bridge. A second bridge on the same
  database refuses to start and names the lock file. Run only one bridge per
  printer and Spoolman, too.

### Ledger

The `ledger` table in `bridge.db` has one row for every charge and every
event, such as a reboot or swap, in the order they happened. Rows are never
changed or removed. Each row has these columns:

- `kind`: `charge`, or the event's name, such as `unload`.
- `time`: when the bridge computed the charge or saw the event, as an ISO
  8601 string in UTC.
- `printer`: the printer's name; `default` when `[printer]` sets none.
- `tool`: the tool index.
- `spool_id` and `use_length`: for a charge, the spool and the millimeters
  charged to it.
- `applied`: for a charge Spoolman accepted, when it accepted it.
- `failed`: for a charge Spoolman rejected, the HTTP status. A charge held
  for a deleted spool has `"held": true` in `extra` and is charged again
  later as part of a new charge.
- `extra`: the record's other fields as JSON, such as `location`, `message`,
  `reason`, `grams` and `extruded_mm`. Read them with `->>`, as in
  `extra ->> 'reason'`. An event's `extra` also holds the facts its message
  is written from, such as `spool`, `from_spool`, `to_spool`, and `mm`, so
  `extra ->> 'to_spool'` finds the swaps to a spool.

The bridge writes a charge's row when Spoolman answers it, and an event's
row in the same transaction as the state it changed.

To total what Spoolman received for each spool, add up `use_length` over
the charges it accepted:

```sh
sqlite3 /data/bridge.db \
  "SELECT spool_id, sum(use_length) FROM ledger
   WHERE applied IS NOT NULL GROUP BY spool_id"
```

Compare that against the slicer's `filament used [mm]` to validate the
counts.

The ledger grows with printing time, not with idle printers: while a tool
prints, it adds about one charge row per `poll_printing` (30 seconds by
default), plus a few event rows per print. A row takes about 300 bytes with
its indexes, so a tool that prints around the clock adds about 300 MB a year,
and one that prints 5 hours a day adds about 65 MB. The bridge keeps every
row.

## Tag station

The tag station reads and writes [OpenPrintTag](https://openprinttag.org/)
NFC tags against Spoolman. Use it to write a tag for a spool that's in
Spoolman, so a printer with a tag reader knows what's loaded, or to add a
spool that came with a factory tag. [docs/nfc-tags.md](docs/nfc-tags.md) is
the plan behind it.

The bridge's poll loop doesn't use the station. You run it by hand with
`script/tag-station` from a checkout.

### What it needs

- The device: an ESP32 with a PN5180 reader, flashed as
  [esphome/README.md](esphome/README.md) describes. Its API encryption key
  comes from `--key`, else `$TAG_STATION_SCRIPT_KEY`, else the
  `api_encryption_key` line of `esphome/secrets.yaml`. `--host` names the
  station, `tag-station.local` by default.
- The `station` extra, which installs `aioesphomeapi` and `cbor2`.
  `script/bootstrap` installs it with the `dev` extras. The image doesn't
  carry it.
- Spoolman 0.27.0 or later to link a chip's UID to a spool as a Spoolman
  tag, and 0.27.1 or later to import a factory tag. On an older Spoolman,
  `attach` and `write` skip the link and say so, and `import` refuses.
- Spoolman's URL, from `--spoolman-url` or
  `$TAG_STATION_SCRIPT_SPOOLMAN_URL`, and the extra field that holds a
  spool's instance UUID, from `--uuid-field` or
  `$TAG_STATION_SCRIPT_UUID_FIELD`. Give it the bridge's `uuid_field`,
  `instance_uuid` by default. The script never reads the bridge's own
  settings, and without either value it stops and says so. It registers the
  field in Spoolman, as the bridge does, when Spoolman doesn't have it.

### Commands

Hold the tag against the reader, then run one command.

**`scan`** says what the tag is and changes nothing:

```sh
script/tag-station scan --spoolman-url http://SPOOLMAN_HOST:7912 --uuid-field instance_uuid
```

It looks up the tag's instance UUID, the one the tag stores or else the one
the printer derives from the chip's UID, among every spool, archived ones
included. It names the spool that has it. For a tag that no spool has, it
shows the tag's brand, material, name and weights, and suggests `import` or
`attach`. For a blank tag, or one that isn't an OpenPrintTag, it suggests
`write`. A UUID that's on two spools is an error: clear it from every spool
but the tag's own in Spoolman.

The examples below leave out the two settings. Set them in the environment
once:

```sh
export TAG_STATION_SCRIPT_SPOOLMAN_URL=http://SPOOLMAN_HOST:7912
export TAG_STATION_SCRIPT_UUID_FIELD=instance_uuid
```

**`import`** adds a factory tag's spool to Spoolman:

```sh
script/tag-station import
```

Spoolman creates the spool, with a vendor and a filament, and links the
chip's UID to it. Spoolman reuses a vendor and a filament only when they
match the tag exactly, so a filament you entered by hand usually gets a
twin: use `attach` for a spool you entered by hand. The script then sets
the spool's used weight from the tag's consumed weight, if the tag has one,
and stores the tag's instance UUID on it. The new spool has no location.

If Spoolman already links the chip's UID to a spool, nothing is created.
The script names that spool and asks whether to attach the tag to it. When
that spool has no instance UUID and a used weight of 0, and the tag has a
consumed weight, it also offers to set the used weight from the tag.

`import` stops, with nothing changed, when a spool already has the tag's
instance UUID, when Spoolman links the UID to a filament, or when Spoolman
creates nothing for the tag. Spoolman creates nothing for a tag that isn't
for FFF filament, or that holds values it refuses.

**`attach SPOOL`** gives the tag to a spool that's already in Spoolman:

```sh
script/tag-station attach 42
```

It links the chip's UID to spool 42, then stores the tag's instance UUID on
it. If the spool has a different instance UUID, it shows both and asks
before it replaces it. A spool the bridge has written to a printer has one,
and a factory tag can't be rewritten to match. It stops, with nothing
changed, when another spool has the tag's instance UUID, or another spool
or a filament holds the chip's UID.

**`write SPOOL`** writes a spool to the tag:

```sh
script/tag-station write 42
```

It reads the spool, its filament and its vendor from Spoolman. If the spool
has no instance UUID, it gives it one in Spoolman before it writes anything
to the tag, so a tag never carries a UUID that Spoolman lacks. It writes
the image, with the tag's consumed weight set from the spool's used weight,
reads the tag back and compares it, and then links the chip's UID to the
spool. A blank tag is one whose bytes the reader holds are all zero.

`write` refuses, with nothing changed:

- A spool that lacks a field the printer needs from a tag. It names every
  such field at once, so you can fix them in Spoolman in one pass: the
  vendor, the filament's name or a GTIN as its article number, a material
  the printer can take as a name (1 to 7 letters, digits, `_` or `-`), a
  color, a weight of filament, and temperatures for a material that isn't
  a printer preset. Without these, the printer treats the tag as a menu
  load, stops at the tag's detail screen, or stops tracking usage. On a
  Core One L, a tag whose material isn't a preset stops at the detail
  screen even with every temperature on the tag, and loads with the tag's
  values once you press **Confirm**.
- A spool whose names, GTIN, and colors together don't fit the tag. The record
  payload is at most 255 bytes, which leaves the main region 217 bytes, and a
  spool with the longest names and five secondary colors needs 223.
- A tag that isn't blank, unless you pass `--overwrite`. With it, the
  script shows what's on the tag, its brand, material name and instance
  UUID, or why it isn't an OpenPrintTag, and asks before it writes. A tag
  that already holds the spool's image, byte for byte, is no overwrite.
- A tag that decodes and says it's write-protected, or has a protection
  value the station can't read. A tag that doesn't decode is read as not
  protected, so the question shows why it doesn't decode.
- A chip whose UID another spool or a filament holds in Spoolman.

Don't write over a factory tag. `import` and `attach` never write to the
tag, and a factory tag's main region can be write-protected. A factory tag
you've imported carries its spool's instance UUID, and `write` still treats
it as a tag that isn't blank.

### Questions and exit status

Each question shows `[y/N]` and defaults to no. When stdin isn't a
terminal, a question isn't asked: the answer is no, and the output says so.
`--yes` answers yes to the attach and used-weight questions. It never
answers the one before an overwrite: writing over a tag that isn't blank
needs `--overwrite` and a yes that you type at a terminal. `--host` and
`--key` go before the command, as in `script/tag-station --host
tag-station.local write 42`. A command that does what you asked exits with
0, and that includes a `scan` that finds no tag. A refusal, a declined
question, or an error exits with 1. A usage error, such as a missing
argument, exits with 2.

### After a failure

Run the same command again. Each command changes Spoolman in an order that
a rerun completes:

- An `import` that stopped after Spoolman's create leaves a spool with no
  instance UUID. The rerun finds the spool by the chip's UID, asks to attach
  the tag, offers the tag's weight if the used weight is still 0, and
  stores the UUID.
- An `attach` that stopped after the link finds the link in place and
  stores the UUID.
- A `write` that stopped after the UUID was stored finds that UUID and
  writes the same image. If the tag no longer reads as blank, because the
  write stopped partway, pass `--overwrite`. A `write` that stopped after
  the tag was written finds the image on the tag, doesn't write it again,
  and links the UID. If the spool changed in Spoolman meanwhile, such as its
  used weight, the image differs and the rerun needs `--overwrite`.

### Raw images

Two more commands read and write a tag's memory as bytes, with no Spoolman.
`read-image` prints the tag's UID and memory, and `--save FILE` writes the
memory to a file. `write-image FILE` writes a file to the start of the tag,
reads it back, and refuses a tag that isn't blank unless you pass
`--overwrite`. It doesn't ask first.

### Limits

- `scan`, `import`, `attach` and `write` have run on the station, on
  2026-12-06, against a test Spoolman 0.27.1. The Prusa app on one
  Android phone has read one test tag the station wrote. A Core One L
  has loaded a factory tag and tags the station wrote for three spools,
  the last written over the chip of an earlier test tag, and the bridge
  charged and flagged the spools as the tag checks expect. After a short print, the printer had
  added the print's usage to the tag's consumed weight.
- On a Core One L, a tag whose material isn't a preset stops at the
  printer's detail screen even with every temperature on the tag. The printer
  says some parameters are missing or invalid and marks none. Press
  **Confirm** before the screen gives way to the preset list, and the
  load goes on with the tag's values. That was seen once. A Core One isn't
  checked; its firmware reads the same way in the source.
- The printer counts little of a load's purge against the tag's weight,
  and the bridge charges all of it, so Spoolman's used weight runs ahead
  of the tag's by about 0.4 g a load.
- While you push filament in for a tag load, the printer turns the
  extruder and counts that motion before its sensor sees the filament. The
  bridge charges it, so a slow insertion adds usage counted while the
  sensor saw no filament: 81 mm in the traced case, and 254 mm in an
  earlier one known only from a summary of its samples, each under a
  gram.
- A consumed weight on a tag that's negative or not finite is ignored, and
  the output says so.
- On a printer with a tag reader, the bridge assigns a spool from its tag
  when you load it (see [Loading a tagged spool](#loading-a-tagged-spool)).
  That's tested against the simulator. On a Core One L these cases have
  run: an assignment from a shelf, the refusal of an archived
  spool's tag, a reload whose spool is kept while another is moved in
  beside it, a reload of a spool moved out of the location, and a reload
  that confirms the same spool. Tag loads around a print haven't run on
  the printer yet.
- The station doesn't keep the tag's consumed weight and Spoolman's used
  weight in step. Each is copied once: from the tag by `import`, and to the
  tag by `write`. Write the tag again after you change the spool's name,
  color or temperatures in Spoolman, because the bridge never writes a tool
  loaded from a tag.

## Simulator

`simulator/` holds a stand-in for one or more printers, for developing and
testing without hardware: it serves the PrusaLink endpoints the bridge
uses, keeps each tool's counters and filament, and has a page with buttons
for loads, unloads, prints, runouts, jams, reboots and outages. See
[simulator/README.md](simulator/README.md).

`script/demo` runs everything with no hardware: a Spoolman container, the
simulator, and the bridge pointed at both. Open the simulator's page at
`http://127.0.0.1:8000` and watch the bridge's log as you load and print.

## Development

The `script/` directory follows the
[Scripts to Rule Them All](https://github.com/github/scripts-to-rule-them-all)
pattern, so the same commands work in every checkout and in CI:

| Script | What it does |
| --- | --- |
| `script/bootstrap` | Creates `.venv` and installs the pinned versions in `requirements-dev.txt`, then the package. Reinstalls only when `pyproject.toml` or `requirements-dev.txt` changes. |
| `script/setup` | Deletes `.venv` and runs `script/bootstrap`, for a clean start. |
| `script/update` | Brings `.venv` up to date after a pull or a branch switch. |
| `script/server` | Runs the bridge with `./config.toml`. See [Run from source](#run-from-source). |
| `script/demo` | Runs Spoolman, the simulator, and the bridge together. See [Simulator](#simulator). |
| `script/test` | Runs the unit suite. |
| `script/integration` | Runs the end-to-end tests in `integration/` against a Spoolman. See [Tests](#tests). |
| `script/lint` | Checks lint rules and formatting with ruff. Changes nothing. |
| `script/firmware-check` | Compares the model and preset tables the bridge and the simulator copy from the firmware with the firmware source. A weekly workflow runs it. |
| `script/format` | Formats the code and applies ruff's safe fixes. |
| `script/update-requirements` | Pins every dependency with proviso. See [Dependencies](#dependencies). |
| `script/tag-station` | Drives the tag station. See [Tag station](#tag-station). |
| `script/cibuild` | Runs what CI runs: bootstrap, lint, and the unit suite with coverage. |

Every script runs `script/bootstrap` first, so a fresh clone needs no other
step. Set `PYTHON` to pick the interpreter that creates `.venv`, for example
`PYTHON=python3.11 script/setup`. Each checkout or worktree gets its own
`.venv`, so the tests always import that checkout's code.

### Dependencies

`pyproject.toml` lists the dependencies and their allowed ranges.
[proviso](https://github.com/octodns/proviso) resolves them into exact pins
that work on every supported Python version:

- `requirements.txt` holds the bridge's own dependencies. The image installs
  it.
- `requirements-dev.txt` adds every extra. `script/bootstrap` installs it.

Don't edit either file by hand. After changing a dependency in
`pyproject.toml`, or to pick up new releases, run:

```sh
script/update-requirements
```

proviso skips releases less than 7 days old, so a version from this week
isn't picked up yet. To pin one anyway, pass `--cooldown-days 0`, which turns
the wait off for every package.

### Tests

```sh
script/test
```

That's the unit suite: the bridge's tests in `tests/`, the simulator's in
`simulator/tests`, and the firmware check's in `firmware/tests`, self-contained
and quick. Run it before every change.

With no arguments, `script/test` measures branch coverage of the bridge, the
simulator and the firmware check, as CI does, and fails below the `fail_under` floor in
`pyproject.toml`. When coverage rises, raise the floor to match. Arguments go
to pytest without coverage, so a single file or test isn't held to the floor:

```sh
script/test tests/test_app.py -k unload
```

The end-to-end tests in `integration/` run the bridge, the simulator and a
real Spoolman together, one scenario from `docs/scenarios.md` per test. They
need a Spoolman to talk to and take longer, so they run only when asked:

```sh
script/integration
```

It starts a throwaway Spoolman container with Podman or Docker for each run
and removes it afterwards.

CI runs both, as separate jobs. See [integration/README.md](integration/README.md).
