# ble-link-tools

Laptop-side tools for characterising intermittent Bluetooth LE link faults on a
peripheral you can connect to but cannot modify. Written for investigating
intermittent disconnects.

| Tool | Version | What it does |
|---|---|---|
| **`blelab`** (package) | 0.3.1 | Plan-driven test runs (continuous / connect-disconnect cycles / adverts-only / pause stages), session folders with unit and setup details, live console with alerts and notes, analysis, self-contained HTML report. **Use this.** |
| `ble_link_monitor.py` | 1.1 | Original single-run link monitor (still works; `blelab report` reads its logs) |
| `ble_rssi_monitor.py` | 1.2 | Original advert RSSI monitor (still works; `blelab report` reads its logs) |

**Status:** engineering investigation tools. Not validated for use as formal V&V
evidence. If results are to be used that way, validate under the QMS first
(see *Verification* and *Known limitations*).

## Requirements

- Python **3.11+** (plans use the built-in TOML reader)
- `pip install -r requirements.txt` (bleak; rich for the live panel, optional)
- Windows 11 recommended (reports the actual link parameters); Windows 10, macOS
  and Linux work without that.

If the device needs a pairing passkey, pair it once in the OS Bluetooth settings
first. The tools never handle the passkey.

## Quick start

### Desktop app

Double-click `Start BLE Tester.bat`, or run `python -m blelab app`.

1. Pick the device from the live list. There are no names to type.
2. Pick a test: connection check, repeated connections, compare two conditions, or
   signal check.
3. Press **Start test**. The timer starts once the device is connected and answering,
   so the time you choose is testing time. The result page gives a plain-language summary, with buttons
   for the full report and the sniffer recording. **Past results** lists earlier tests.

If an nRF52840 Dongle with Nordic's sniffer firmware is plugged in, the app records
the test to `capture.pcap` in the session folder and compares it with the laptop's
connection attempts. This needs `nrfutil` with the `ble-sniffer` and `device` commands,
and Wireshark. The app works without the sniffer.

- The sniffer misses some whole connections. "Not captured" is not evidence of a fault.
- "No reply heard" can also mean the reply was too weak for the sniffer.
- The dongle replays packets stored from its previous recording. The app removes them;
  captures made directly in Wireshark or `nrfutil` may still start with them.
- The summary's thresholds are rules of thumb, not acceptance limits.
- Recordings can include the addresses of other nearby Bluetooth devices.

### Console menu

From the repo folder:

```
python -m blelab
```

opens a menu:

```
What do you want to do?
  1. Run a test plan
  2. Set up a test (simple)
  3. Make a report from a past session
  4. Scan for nearby Bluetooth devices
  5. Quit
```

**Set up a test** starts with three common choices: a connection check, an alternating
A/B comparison, or a signal-only check. It asks only for the settings needed for that
test, shows the estimated duration, and saves the plan with a unique filename. Press
Enter to accept the suggested defaults. The selected device is remembered. Choose
**Advanced** for the original stage-by-stage builder and its additional presets.
Durations can be typed as `5` (minutes), `90s`, `5m` or `1h30m`.

Before a test starts, blelab scans for the exact device name or address in the
plan, for up to 90 seconds, and starts as soon as it is heard. If it is not found,
the test does not start: retry the scan, or cancel and set up a new test with the
correct name. A device may be missed if it is not
advertising, is already connected, or is out of range; finding it does not
guarantee that a connection will succeed. With `--no-wait`, a failed check exits
without prompting.

The same things as direct commands:

```
python -m blelab new-plan                      # short guided setup
python -m blelab new-plan --advanced           # full stage-by-stage builder
python -m blelab run plans/01_quick_check.toml # run a plan
python -m blelab report sessions/<session>     # rebuild a report
python -m blelab scan                          # list devices
python -m blelab report old1.csv old2.csv --labels "mains idle,battery idle" --set supply=mains,battery   # old-tool logs
```

`run` creates `sessions/<date_time>_<plan-name>/` containing `plan.toml` (copy of
the plan), `session.json` (operator, computer, OS, Bluetooth adapter and driver,
software versions, device model/serial/firmware read from the unit, link
parameters, stage list), `events.csv` (every event) and `report.html` (opened
automatically when the run ends, or when you stop it with Ctrl+C).

### Stage timing
A `continuous` or `cycle` stage waits for its first working connection, then starts
its timer at the first answered read (or after 2 s connected if none is answered).
The time spent finding the device and connecting is reported separately as **Setup**,
and left out of Duration and Link up. Attempts and drops during setup still count in
the results. If there is no working connection within the stage's own duration, or
90 s if that is longer, the stage ends. In a `cycle` stage only the first connection is
setup; later reconnections are part of the test. An `rssi` stage is timed from the start.

### During a run
- Before each stage the console shows its instructions; press **Enter** to start
  (`--no-wait` runs straight through). Type a note before pressing Enter and it is
  logged.
- While a stage runs, type a note and press Enter at any time; it goes into the
  log and the report timeline.
- The live panel shows link state, reads, delayed-read rate, worst stall, link
  parameters, a latency sparkline, RSSI and recent events. It **beeps** on a long
  stall (`[alerts] stall_extra_events`, default 4) or a drop.
- Keep the laptop awake; pauses are detected and flagged.

## Test plans

TOML (plain text; open in Notepad or VS Code). Ready-made plans in `plans/`, each
commented line by line:

| Plan | Tests | Time |
|---|---|---|
| `00_TEMPLATE_all_options.toml` | every setting with its default | - |
| `01_quick_check.toml` | 5 min idle on the bench; the simplest plan | 5 min |
| `02_supply_ab.toml` | mains vs battery, device clamped, A/B/A/B with pauses to swap | ~25 min |
| `03_arm_drop_hunt.toml` | worn on the arm, resting then moving at 1-2 m and 3-4 m | ~35 min |
| `04_arm_positions_rssi.toml` | signal cost of each arm pose (adverts only) | ~10 min |
| `05_distance_cycles.toml` | connect/disconnect cycles at 1, 3, 5 m: RSSI vs link quality | ~20 min |
| `06_overnight_soak.toml` | 8 h unattended continuous run (use `--no-wait`) | 8 h |

```toml
name = "supply-ab"
description = "Mains vs battery, device clamped, idle"
repeat = 2                     # repeat the stage list (A/B/A/B)

[device]
name = "MY-DEVICE"             # or address = "..."

[probe]
interval_s = 1.0
timeout_s = 3.0
characteristic = ""            # blank = a standard harmless one (Device Name etc.)
subscribe = true

[alerts]
stall_extra_events = 4
beep = true

[[stage]]
name = "battery, still"
type = "continuous"            # continuous | cycle | rssi | pause
duration_s = 300
instructions = "Shown before the stage starts"
labels = { supply = "battery", condition = "still" }
```

| Stage type | Does | Gives |
|---|---|---|
| `continuous` | Connects and holds the link, reconnecting after a drop | Drops, delayed reads, near-miss ladder; the drop-hunting mode |
| `cycle` | Repeats: listen to adverts `listen_s`, connect for `connect_s`, disconnect cleanly | Connect success/time and one paired point per cycle (RSSI before connecting vs delayed reads); maps link quality against signal |
| `rssi` | Adverts only, no connection | Signal margin per stage |
| `pause` | Shows instructions, waits for Enter | e.g. "swap supply without moving the device" |

## The report

- **Tiles:** monitored time, drops, delayed reads, worst stall vs limit, RSSI.
- **Stages table:** reads, delayed %, 2+ events %, worst stall, failed reads, drops,
  connects, RSSI median / p10 / weakest, with stage labels.
- **Timeline:** every read (coloured by extra connection events) and every advert,
  stage bands, drops, failed reads and notes; hover for details.
- **Near-miss ladder:** reads per 1000 needing 1, 2, ... 8+ extra events, with the
  supervision-timeout limit column outlined.
- **Compare by label:** for each stage label with 2+ values (`supply`, `condition`,
  `distance_m`, ...): one point per stage (delayed reads vs 2+ events) plus the pooled
  average per group, and a table with pooled rates and the range across stages. Labels
  come from the plan; for CSV logs add them with `--set KEY=V1,V2,...` (one value per
  file, in order; leave a value empty to skip a file).
- **Signal margin:** RSSI p10-p90, median and weakest per stage against the typical
  receiver limit.
- **Cycles:** scatter of RSSI before connecting vs delayed reads, plus a table.
- **Events:** drops (classified), long stalls, notes, connect failures, pauses.
- Works offline, light and dark mode; print to PDF from the browser.

### Definitions
- **Extra connection events (k):** read responses arrive on a fixed time grid
  (connection interval x (peripheral latency + 1)). The on-time slot for a read is
  the first slot at least the shortest observed latency after it started; each
  slot beyond that is one extra event (link-layer retry, device answering late, or
  a delay on the computer side). Older logs without the grid fall back to
  comparing each read with the median of the 7 around it.
- **Delayed** = k >= 1. **First 2 reads after each connect are excluded.**
- **Drop types:** `degraded` = failed reads, or 6+ of the last 10 reads delayed, or
  3+ needing 2+ events, before the link went silent (points to RF); `abrupt` =
  normal right up to the drop (reset, power, deliberate disconnect); `setup` =
  dropped while connecting (pairing/security). The live console shows a provisional
  label; the report's classification is authoritative.

## Verification

```
python tests/test_app.py                                # desktop app with a simulated device, ~1 min
python tests/test_wizard.py                             # plan builder and menu, scripted answers, ~20 s
python tests/sim_blelab.py                              # full plan against a simulated device, ~45 s
PROBE_INTERVAL=1.0 SCALE=5 python tests/sim_blelab.py   # realistic 1 s reads, ~3.5 min
python tests/sim_setup_fault.py                         # device that dies on every connection, ~1 min
python tests/sim_link_monitor.py                        # original link monitor
python tests/sim_rssi_monitor.py                        # original RSSI monitor
```
(PowerShell: `$env:PROBE_INTERVAL="1.0"; $env:SCALE="5"` first.)

`sim_blelab.py` simulates a device that answers on a 52.5 ms grid with a known,
injected number of retries per read, an RF-style drop, a reset drop with a 1 s
reboot, cycles and adverts, then checks the analysis against the truth. Results at
release: retry detection recall 0.92, precision 1.00, exact count 96-97% (0.3 s and
1 s reads); drop classes and re-advertise gap correct; exit code 0 = pass.

Recommended independent check before relying on results: run a Bluetooth LE sniffer
(nRF52840 Dongle + nRF Sniffer for Bluetooth LE) alongside and confirm drops and
multi-event stalls agree.

## Known limitations

- Laptop view only: cannot see which side lost packets, or the disconnect reason
  code (needs a sniffer or HCI capture: Windows BTVS, Linux `btmon`, macOS PacketLogger).
- Windows reports no RSSI on a live connection; RSSI comes from adverts only, on the
  3 advertising channels.
- The laptop hears a fraction (~15% observed) of adverts, in bursts.
- Laptop Bluetooth usually shares the radio with Wi-Fi.
- "Extra connection events" includes computer-side delays as well as radio retries.
- Run-to-run variation exceeds counting noise (position/orientation sensitivity): fix
  the device position and alternate conditions when comparing.
- Logs from ble_link_monitor 1.0 on Windows have latency quantised to ~15.6 ms; the
  report notes this and uses the fallback method.

## Logs

`events.csv`: one row per event, flushed per row. Columns: timestamp (local, with
offset), t_s (high-resolution seconds since start), source, stage, event, rssi_dbm,
latency_ms, duration_s, value, detail. Session folders and CSVs are git-ignored;
store raw data with the investigation record and do not edit it.
