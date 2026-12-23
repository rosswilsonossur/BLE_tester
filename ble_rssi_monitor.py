#!/usr/bin/env python3
"""
ble_rssi_monitor.py - log the advertising RSSI of one BLE device, without connecting.

The device must NOT be connected to anything while this runs (a connected
peripheral normally stops advertising). Stop ble_link_monitor.py and any app
that talks to it first.

Requires Python 3.10+ and bleak (pip install bleak).

Usage
-----
  python ble_rssi_monitor.py monitor --name "MY-DEVICE"
  python ble_rssi_monitor.py monitor --address AA:BB:CC:DD:EE:FF
      Logs every advert to CSV and prints a live line every second.
      While it runs, type a note and press Enter to drop a marker into the log,
      e.g. "bench 1m", "worn", "behind body", "3m". The report splits results
      at each marker. Ctrl+C to stop.

  python ble_rssi_monitor.py report rssi_log_20261130_161000.csv
      Per-marker statistics: median / spread / weakest RSSI, advert rate, gaps.

Notes
-----
* RSSI is the device's signal as received by THIS laptop. Compare readings taken
  with the same laptop and setup only; adapters are not calibrated.
* Single readings swing 5-10 dB from multipath and orientation; read medians.
* The sample rate is limited by the device's advertising interval and by how
  often the laptop scans.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import csv
import datetime as dt
import os
import statistics
import sys
import threading
import time

try:
    from bleak import BleakScanner
except ImportError:  # pragma: no cover
    print("bleak is not installed. Run:  pip install bleak", file=sys.stderr)
    raise SystemExit(1)

__version__ = "1.2"
FIELDS = ["timestamp", "t_s", "event", "rssi_dbm", "interval_ms", "tx_power_dbm", "detail"]


def pct(v, p):
    v = sorted(v)
    if not v:
        return float("nan")
    k = (len(v) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def bar(rssi, lo=-100, hi=-30, width=30):
    n = int(round((min(max(rssi, lo), hi) - lo) / (hi - lo) * width))
    return "#" * n + "." * (width - n)


class Log:
    def __init__(self, path):
        self.t0 = time.perf_counter()
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        self.f = open(path, "a", newline="", encoding="utf-8")
        self.w = csv.writer(self.f)
        if new:
            self.w.writerow(FIELDS)
        self.n = 0

    def row(self, event, rssi=None, interval_ms=None, tx=None, detail=""):
        now = dt.datetime.now().astimezone()
        self.w.writerow([now.isoformat(timespec="milliseconds"),
                         f"{time.perf_counter() - self.t0:.3f}", event,
                         "" if rssi is None else rssi,
                         "" if interval_ms is None else f"{interval_ms:.1f}",
                         "" if tx is None else tx, detail])
        self.n += 1
        if event != "adv" or self.n % 20 == 0:
            self.f.flush()

    def close(self):
        self.f.flush()
        self.f.close()


class RssiMonitor:
    def __init__(self, args, log: Log):
        self.a = args
        self.log = log
        self.addr = args.address.upper() if args.address else None
        self.name = args.name
        self.last_t = None
        self.intervals = collections.deque(maxlen=50)
        self.window = collections.deque()  # (t, rssi) for the live line
        self.in_gap = False
        self.gap_start = None
        self.total = 0
        self.marker = "start"

    def _match(self, d, adv):
        if self.addr:
            return d.address.upper() == self.addr
        return (adv.local_name or d.name) == self.name

    def on_adv(self, d, adv):
        if not self._match(d, adv):
            return
        now = time.perf_counter()
        # Active scanning reports the advert and its scan response ~1-3 ms apart;
        # count them once.
        if self.last_t is not None and now - self.last_t < 0.010:
            return
        iv = (now - self.last_t) * 1000 if self.last_t is not None else None
        if iv is not None:
            self.intervals.append(iv)
        if self.in_gap:
            self.log.row("gap_end", rssi=adv.rssi, detail=f"silent for {now - self.gap_start:.1f}s")
            print(f"[{dt.datetime.now():%H:%M:%S}] ADVERTISING AGAIN after {now - self.gap_start:.1f}s "
                  f"(rssi {adv.rssi} dBm)", flush=True)
            self.in_gap = False
        self.last_t = now
        self.total += 1
        self.window.append((now, adv.rssi))
        self.log.row("adv", rssi=adv.rssi, interval_ms=iv, tx=adv.tx_power)

    def gap_threshold(self):
        # A laptop scanner typically hears only a fraction of adverts and misses them
        # in bursts, so short silences are normal. 6 s is well clear of that.
        return self.a.gap or 6.0

    async def ticker(self):
        started = time.perf_counter()
        warned = False
        while True:
            await asyncio.sleep(1.0)
            now = time.perf_counter()
            while self.window and self.window[0][0] < now - self.a.window:
                self.window.popleft()
            stamp = f"[{dt.datetime.now():%H:%M:%S}]"
            if self.last_t is None:
                if not warned and now - started > 10:
                    print(f"{stamp} nothing heard from the device yet. Is it connected to "
                          "something (it stops advertising), switched off, or out of range?", flush=True)
                    warned = True
                continue
            silent = now - self.last_t
            if not self.in_gap and silent > self.gap_threshold():
                self.in_gap = True
                self.gap_start = self.last_t
                self.log.row("gap_start", detail=f"no adverts for >{self.gap_threshold():.1f}s")
                print(f"{stamp} GAP: no adverts for {silent:.1f}s (connected elsewhere, reset, "
                      "or out of range)", flush=True)
            if self.window:
                r = [x for _, x in self.window]
                med = statistics.median(r)
                rate = len(r) / self.a.window
                print(f"{stamp} {med:6.0f} dBm  {bar(med)}  min {min(r):4d}  max {max(r):4d}  "
                      f"{rate:4.1f} adv/s  [{self.marker}]", flush=True)

    def stdin_markers(self, loop):
        def reader():
            for line in sys.stdin:
                text = line.strip()
                if text:
                    loop.call_soon_threadsafe(self._marker, text)
        threading.Thread(target=reader, daemon=True).start()

    def _marker(self, text):
        self.marker = text
        self.log.row("marker", detail=text)
        self.log.f.flush()
        print(f"[{dt.datetime.now():%H:%M:%S}] MARKER: {text}", flush=True)

    async def run(self):
        loop = asyncio.get_running_loop()
        target = f"address={self.addr}" if self.addr else f"name={self.name!r}"
        self.log.row("monitor_start", detail=f"{target}; platform={sys.platform}; tool={__version__}; "
                                             f"mode={'passive' if self.a.passive else 'active'}")
        self.stdin_markers(loop)
        kw = {"scanning_mode": "passive"} if self.a.passive else {}
        try:
            while True:
                try:
                    async with BleakScanner(detection_callback=self.on_adv, **kw):
                        await self.ticker()
                except Exception as e:  # noqa: BLE001 - adapter reset etc.; keep going
                    self.log.row("scan_error", detail=f"{type(e).__name__}: {e}")
                    print(f"scan error: {e}; retrying in 5s", flush=True)
                    await asyncio.sleep(5)
        finally:
            self.log.row("monitor_stop", detail=f"adverts={self.total}")


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #

def report(path, gap_s=6.0):
    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8")))
    if not rows:
        print("Log is empty.")
        return
    segs = []  # (label, rows)
    label, cur = "start", []
    for r in rows:
        if r["event"] == "marker":
            segs.append((label, cur))
            label, cur = r["detail"], []
        else:
            cur.append(r)
    segs.append((label, cur))

    print(f"\nRSSI report: {os.path.basename(path)}")
    print("=" * 86)
    print(f"{'segment':<22}{'time':>7}{'adverts':>9}{'adv/s':>7}{'median':>8}{'p10':>6}{'p90':>6}"
          f"{'weakest':>9}{'gaps':>6}{'longest':>9}")
    allr, adv_iv = [], []
    for label, rs in segs:
        adv, last = [], None
        for r in rs:
            if r["event"] != "adv" or not r["rssi_dbm"]:
                continue
            t_ = float(r["t_s"])
            if last is not None and t_ - last < 0.010:
                continue  # scan response duplicate (tool 1.0 logged both)
            adv.append(r)
            last = t_
        if not rs:
            continue
        at = [float(r["t_s"]) for r in adv]
        iv = [(b - a) * 1000 for a, b in zip(at, at[1:])]
        if len(iv) >= 20:
            lo = pct(iv, 5)
            base = [x for x in iv if x < 1.5 * lo]
            if len(base) >= 5:
                adv_iv.append(statistics.median(base))
        t = [float(r["t_s"]) for r in rs]
        span = (max(t) - min(t)) if len(t) > 1 else 0.0
        rssi = [int(r["rssi_dbm"]) for r in adv]
        allr += rssi
        # include silence at the end of the segment (e.g. device went quiet and
        # never came back before the next marker / stop)
        tail = (max(t) - at[-1]) * 1000 if at else 0.0
        sil = iv + [tail]
        longest = max(sil, default=0.0) / 1000
        gaps = [x for x in sil if x > gap_s * 1000]
        if not rssi:
            print(f"{label[:21]:<22}{span:6.0f}s{0:>9}   (no adverts heard)")
            continue
        print(f"{label[:21]:<22}{span:6.0f}s{len(rssi):>9}{len(rssi) / span if span else 0:7.1f}"
              f"{statistics.median(rssi):8.0f}{pct(rssi, 10):6.0f}{pct(rssi, 90):6.0f}"
              f"{min(rssi):9d}{len(gaps):6d}{f'{longest:.1f}s':>9}")
    if adv_iv:
        g = statistics.median(adv_iv)
        n = sum(1 for _ in allr)
        t_all = [float(r["t_s"]) for r in rows if r["event"] == "adv"]
        span = max(t_all) - min(t_all) if len(t_all) > 1 else 0
        if span:
            print(f"\nDevice advertising interval ~{g:.0f}ms; this laptop heard ~{100 * n / (span * 1000 / g):.0f}% "
                  "of adverts.\nMissed adverts are the laptop's scanner, not the device: adv/s and short "
                  "silences say little.")
    if allr:
        print("\nDistribution (all segments)")
        c = collections.Counter((x // 5) * 5 for x in allr)
        top = max(c.values())
        for b in sorted(c, reverse=True):
            print(f"  {b:4d} to {b + 4:4d} dBm  {'#' * max(1, round(40 * c[b] / top)):<40} {c[b]}")
    print("""
Reading it
  median      typical signal in that condition; compare segments, not single values
  p10         the weak end of normal fading - the number that decides drops
  weakest     the worst fade seen; typical receivers give up around -90 to -95 dBm
  gaps        silences longer than 6 s (--gap): out of range, device reset, or
              it connected to something. 'longest' includes normal scanner misses
  A drop in median between segments (e.g. bench -> worn) is the shadowing loss
  the link has to absorb.
""")


def main(argv=None):
    p = argparse.ArgumentParser(description="Log advertising RSSI of one BLE device.")
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("monitor")
    g = m.add_mutually_exclusive_group(required=True)
    g.add_argument("--name")
    g.add_argument("--address")
    m.add_argument("--log", help="CSV path (default: rssi_log_<timestamp>.csv)")
    m.add_argument("--window", type=float, default=3.0, help="seconds averaged in the live line (default 3)")
    m.add_argument("--gap", type=float, help="seconds of silence that count as a gap (default 6)")
    m.add_argument("--passive", action="store_true",
                   help="passive scanning (Windows/Linux); does not send scan requests")
    r = sub.add_parser("report")
    r.add_argument("log")
    r.add_argument("--gap", type=float, default=6.0, help="silence counted as a gap (default 6 s)")
    a = p.parse_args(argv)

    if a.cmd == "report":
        report(a.log, a.gap)
        return
    path = a.log or f"rssi_log_{dt.datetime.now():%Y%m%d_%H%M%S}.csv"
    log = Log(path)
    print(f"Logging to {os.path.abspath(path)}")
    print("Type a note + Enter to add a marker (e.g. 'worn'). Ctrl+C to stop.\n")
    try:
        asyncio.run(RssiMonitor(a, log).run())
    except KeyboardInterrupt:
        pass
    finally:
        log.close()
        print(f"\nStopped. Summarise with:  python {os.path.basename(sys.argv[0])} report {path}")


if __name__ == "__main__":
    main()
