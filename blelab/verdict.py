"""Plain-language summary of a test. The thresholds are rules of thumb, not acceptance limits."""
from __future__ import annotations

import dataclasses
import statistics

MIN_READS = 30
MULTI_EVENT_PCT = 1.0
WEAK_RSSI = -85

AIR_TEXT = {
    "no_reply": "No reply heard from the device",
    "replied": "Device replied",
    "request_only": "Only the connection request was captured",
    "not_captured": "Not captured by the sniffer",
}


@dataclasses.dataclass
class Verdict:
    level: str  # good | warn | bad | unknown
    headline: str
    points: list


def _n(count, noun):
    return f"{count} {noun}{'' if count == 1 else 's'}"


def verdict(stages, sniff=None, completed=True, silent_s=0.0) -> Verdict:
    drops = sum(len(s.drops) for s in stages)
    setup = sum(s.setup_drops for s in stages)
    failed_connects = sum(s.connect_fail for s in stages)
    connects = sum(s.connects for s in stages)
    attempts = sum(s.attempts for s in stages)
    reads = sum(s.reads for s in stages)
    failed_reads = sum(s.failed for s in stages)
    multi = sum(s.multi for s in stages)
    adverts = [v for s in stages for v in s.adv]
    signal_only = bool(stages) and all(s.type == "rssi" for s in stages)
    rssi = statistics.median(adverts) if adverts else None
    points = []

    if signal_only:
        if rssi is None:
            level, head = "bad", "The device was not heard"
        elif rssi < WEAK_RSSI:
            level, head = "warn", "The signal is weak"
        else:
            level, head = "good", "The device was heard with a usable signal"
    elif drops or setup or failed_connects:
        level = "bad"
        if setup or failed_connects:
            head = "There was trouble connecting"
            if drops:
                head += ", and the connection dropped while in use"
        else:
            head = "The connection dropped while in use"
    elif not connects:
        level, head = "unknown", "No connection was made, so there is no result"
    elif failed_reads or (reads and 100 * multi / reads >= MULTI_EVENT_PCT):
        level, head = "warn", "The connection held, but some responses were slow or missing"
    elif reads < MIN_READS:
        level, head = "unknown", "Not enough data for a result. Run a longer test"
    else:
        level, head = "good", "No problems seen in this test"

    if attempts:
        bad = setup + failed_connects
        points.append(f"{_n(attempts, 'connection attempt')}: {bad} failed during connection."
                      if bad else f"{_n(attempts, 'connection attempt')}, none failed.")
    waits = [s.setup_s for s in stages if s.setup_s is not None]
    if waits:
        points.append(f"Finding the device and connecting took {'up to ' if len(waits) > 1 else ''}"
                      f"{_n(round(max(waits)), 'second')}, before the timer started.")
    if drops:
        points.append(f"The connection dropped {_n(drops, 'time')} while in use.")
    if silent_s:
        points.append(f"The laptop waited at least {silent_s:.0f} seconds at one point without hearing the device.")
    if reads:
        points.append(f"{reads} test reads: {100 * multi / reads:.1f}% were noticeably late"
                      f" and {failed_reads} got no answer.")
    if rssi is not None:
        points.append(f"Typical signal {rssi:.0f} dBm" + (" (weak)." if rssi < WEAK_RSSI else "."))
    if any(s.host_stalls for s in stages):
        points.append("The laptop paused or slept during the test, so results near that time are unreliable.")

    if sniff and sniff.get("error"):
        points.append(f"Sniffer: {sniff['error']}")
    elif sniff and not signal_only:
        rows = sniff.get("attempts", [])
        captured = sum(r["air"] != "not_captured" for r in rows)
        points.append(f"The sniffer captured {captured} of {_n(len(rows), 'connection attempt')}.")
        silent = sum(r["air"] == "no_reply" and r["result"] in ("dropped", "connect failed") for r in rows)
        if silent:
            points.append(f"In {silent} of the failures the laptop was transmitting but the sniffer"
                          " heard no reply from the device.")
        answered = sum(r["air"] == "replied" and r["result"] in ("dropped", "connect failed") for r in rows)
        if answered:
            points.append(f"In {answered} of the failures the device did reply before the connection was lost.")
    elif sniff:
        points.append(f"The sniffer heard {_n(sniff.get('adverts', 0), 'advert')} from the device.")

    if not completed:
        points.append("The test was stopped early.")
    return Verdict(level, head, points)
