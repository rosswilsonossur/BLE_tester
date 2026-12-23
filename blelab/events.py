"""Unified event log: one CSV per session, one row per event, flushed per row."""
from __future__ import annotations

import csv
import datetime as dt
import os
import time

FIELDS = ["timestamp", "t_s", "source", "stage", "event", "rssi_dbm",
          "latency_ms", "duration_s", "value", "detail"]


def _fmt(x, nd=None):
    if x is None:
        return ""
    if nd is not None and isinstance(x, (int, float)):
        return f"{x:.{nd}f}"
    return str(x)


class EventLog:
    """Append-only CSV event log.

    t_s uses time.perf_counter() (time.monotonic() only ticks every ~15.6 ms on
    Windows). timestamp is local wall-clock time with UTC offset.
    """

    def __init__(self, path: str):
        self.path = path
        self.t0 = time.perf_counter()
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        self.f = open(path, "a", newline="", encoding="utf-8")
        self.w = csv.writer(self.f)
        if new:
            self.w.writerow(FIELDS)
            self.f.flush()
        self.stage = ""
        self.listeners = []  # callables(row: dict)

    def log(self, source, event, *, rssi=None, latency_ms=None, duration_s=None,
            value=None, detail=""):
        now = dt.datetime.now().astimezone()
        row = {
            "timestamp": now.isoformat(timespec="milliseconds"),
            "t_s": f"{time.perf_counter() - self.t0:.4f}",
            "source": source,
            "stage": self.stage,
            "event": event,
            "rssi_dbm": _fmt(rssi),
            "latency_ms": _fmt(latency_ms, 2),
            "duration_s": _fmt(duration_s, 3),
            "value": _fmt(value),
            "detail": detail,
        }
        self.w.writerow([row[k] for k in FIELDS])
        self.f.flush()
        for cb in self.listeners:
            try:
                cb(row)
            except Exception:  # a display problem must never stop logging
                pass
        return row

    def close(self):
        try:
            self.f.flush()
            self.f.close()
        except Exception:
            pass
