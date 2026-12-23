# Changelog

## blelab
- Unreleased - The stage timer starts once the device is connected and answering,
  so finding the device and connecting no longer use up the test time. The report
  shows that time as Setup. Link up now leaves setup out, so it reads higher than in
  sessions recorded before this change; those sessions still report as they did.
- Unreleased - Check that the selected device is advertising before starting a
  test; allow retry or cancellation when it is not found or the scan fails.
  The scan lasts up to 90 s, stopping once the device is heard, because the
  laptop went over 30 s without hearing a nearby thermometer.
- Unreleased - Desktop app (`python -m blelab app` or `Start BLE Tester.bat`):
  pick a device from a live list, choose one of four tests, read a plain-language
  result. Records with an nRF52840 sniffer when one is plugged in, and the report
  shows whether the device answered each connection attempt.
- Unreleased - Replaced the default plan-builder flow with a short guided setup
  for connection checks, alternating A/B comparisons, and signal-only checks.
  The original presets and stage-by-stage questionnaire remain available with
  `new-plan --advanced`.
- 0.3.1 - Setup drops no longer hidden. When every connection died moments
  after connecting, the report filed them as "setup" and summarised them as 0 drops. Now: a warning banner when a
  stage has 3+ setup drops or no successful read; Link drops tile shows
  "in use + setup"; new Link up % (tile, stage table, compare table); setup drops
  marked on the timeline and grouped in the events table with time-to-drop in
  connection events and re-advertise gaps. Live message no longer blames pairing
  alone. During reconnect backoff the monitor keeps scanning, so the re-advertise
  gap is measured after every drop; it is also logged after planned disconnects
  (cycle stages), giving a healthy baseline. Wide tables scroll instead of
  overflowing. New test: tests/sim_setup_fault.py.
- 0.3.0 - Interactive use. `python -m blelab` with no command opens a menu (run a
  plan, build a plan, report a past session, scan). `new-plan` is now a question-
  and-answer plan builder with presets (quick check, mains vs battery, on-arm drop
  hunt, arm positions, distance map, overnight soak, build your own); durations as
  5 / 90s / 1h30m; remembers the last device; device picked from a scan or typed;
  validates the saved plan. `new-plan --example` writes the commented example file.
- 0.2.0 - Report: "Compare by label" section. For every stage label with 2+
  values (e.g. supply, condition, distance_m): scatter of delayed reads vs reads
  needing 2+ extra events, one point per stage plus the pooled average per group,
  and a table (pooled rates, range across stages, worst stall, drops, RSSI).
  Numeric labels use an ordered blue ramp. `report --set KEY=V1,V2,...` labels
  CSV files from the older tools.
- 0.1.0 - First release. TOML test plans with continuous, cycle, rssi and pause
  stages; session folders (plan copy, session.json with unit serial/firmware,
  computer, OS, Bluetooth adapter and driver, link parameters); unified events.csv;
  live console (rich) with alerts on long stalls and drops, typed notes, prompts
  between stages; battery level logging; grid-phase retry detection (fallback:
  rolling median); drop re-classification from per-read retries; near-miss ladder;
  self-contained HTML report (timeline, stages, ladder, signal margin, cycles,
  events; light/dark); reads old-tool CSVs; simulated-device end-to-end test.

## ble_link_monitor.py
- 1.2 - Setup-drop message and report text name both causes (lost pairing, or the
  device resetting when the link is used). Keeps scanning during reconnect
  backoff so every re-advertise gap is logged.
- 1.1 - High-resolution latency timing (Windows monotonic clock is ~15.6 ms).
  Logs preferred (0x2A04) and actual (Windows 11) connection parameters. Status
  rows in CSV. Report: response grid, delayed reads, worst delay, busiest minute.
  Skips OS-owned Service Changed; "setup" drop class; reconnect back-off.
- 1.0 - Initial: scan / monitor / report, drop classification, stall detection.

## ble_rssi_monitor.py
- 1.2 - Report counts trailing silence as a gap.
- 1.1 - Ignores scan-response duplicates, 6 s gap threshold, advertising interval
  and capture estimate in report.
- 1.0 - Initial: advert RSSI logging, markers, per-segment report.
