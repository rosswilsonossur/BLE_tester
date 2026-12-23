#!/usr/bin/env python3
"""
ble_link_monitor.py - log and characterise intermittent BLE link faults on a
peripheral you can connect to but cannot modify.

The tool is read-only towards the device: it periodically reads one
characteristic (the "probe") and, unless told not to, subscribes to the
device's notify/indicate characteristics so it can see data flow stop.
It never writes characteristic values.

Requires Python 3.10+ and bleak (pip install bleak).

Usage
-----
  python ble_link_monitor.py scan
      List nearby BLE devices with name, address and RSSI.

  python ble_link_monitor.py monitor --name "MyDevice"
  python ble_link_monitor.py monitor --address AA:BB:CC:DD:EE:FF
      Connect, probe, log every event to CSV, reconnect after each drop.
      Stop with Ctrl+C. On macOS the "address" is a UUID that CoreBluetooth
      assigns, as shown by the scan command.

  python ble_link_monitor.py report ble_log_20261130_150600.csv
      Summarise a log: drop count, time between drops, downtime, probe
      latency, and whether each drop was abrupt or preceded by degradation.

Run "python ble_link_monitor.py monitor -h" for all options.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import csv
import datetime as dt
import os
import statistics
import struct
import sys
import time

try:
    from bleak import BleakClient, BleakScanner
except ImportError:  # pragma: no cover
    print("bleak is not installed. Run:  pip install bleak", file=sys.stderr)
    raise SystemExit(1)

__version__ = "1.2"

FIELDS = ["timestamp", "t_s", "event", "rssi_dbm", "latency_ms", "duration_s", "detail"]

# Standard characteristics that are safe to read repeatedly, in preference order.
SAFE_PROBE_UUIDS = [
    "00002a00-0000-1000-8000-00805f9b34fb",  # Device Name
    "00002a24-0000-1000-8000-00805f9b34fb",  # Model Number String
    "00002a26-0000-1000-8000-00805f9b34fb",  # Firmware Revision String
    "00002a29-0000-1000-8000-00805f9b34fb",  # Manufacturer Name String
    "00002a19-0000-1000-8000-00805f9b34fb",  # Battery Level
]

# Characteristics the OS manages itself; subscribing just returns Access Denied.
OS_OWNED_UUIDS = {
    "00002a05-0000-1000-8000-00805f9b34fb",  # Service Changed
}

SETUP_DROP_S = 2.0        # a drop this soon after connecting is a setup/security problem
PRE_DROP_WINDOW_S = 30.0  # how far back to look for degradation before a drop
PROBE_HISTORY_S = 90.0    # probe history kept; must exceed window + supervision timeout


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def norm_uuid(u: str) -> str:
    u = u.strip().lower()
    if len(u) == 4:
        return f"0000{u}-0000-1000-8000-00805f9b34fb"
    if len(u) == 8:
        return f"{u}-0000-1000-8000-00805f9b34fb"
    return u


def fmt_dur(s: float | None) -> str:
    if s is None:
        return "-"
    s = float(s)
    if s < 60:
        return f"{s:.1f}s"
    m, sec = divmod(int(round(s)), 60)
    if m < 60:
        return f"{m}m{sec:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def pct(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    v = sorted(values)
    k = (len(v) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _num(x, nd=None) -> str:
    if x is None:
        return ""
    return f"{x:.{nd}f}" if nd is not None else str(x)


class EventLog:
    """Append-only CSV event log, flushed on every row so a crash loses nothing."""

    def __init__(self, path: str, verbose: bool = False):
        # perf_counter: time.monotonic() only ticks every ~15.6 ms on Windows.
        self.t0 = time.perf_counter()
        self.verbose = verbose
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        self.f = open(path, "a", newline="", encoding="utf-8")
        self.w = csv.writer(self.f)
        if new:
            self.w.writerow(FIELDS)
            self.f.flush()
        self.path = path

    def log(self, event, rssi=None, latency_ms=None, duration_s=None, detail="", echo=True):
        now = dt.datetime.now().astimezone()
        t = time.perf_counter() - self.t0
        self.w.writerow([
            now.isoformat(timespec="milliseconds"), f"{t:.3f}", event,
            _num(rssi), _num(latency_ms, 1), _num(duration_s, 3), detail,
        ])
        self.f.flush()
        if echo or self.verbose:
            bits = [f"[{now:%H:%M:%S}]", event.upper()]
            if rssi is not None:
                bits.append(f"rssi={rssi}dBm")
            if latency_ms is not None:
                bits.append(f"latency={latency_ms:.0f}ms")
            if duration_s is not None:
                bits.append(f"dur={fmt_dur(duration_s)}")
            if detail:
                bits.append(f"- {detail}")
            print(" ".join(bits), flush=True)

    def close(self):
        self.f.close()


# --------------------------------------------------------------------------- #
# Monitor
# --------------------------------------------------------------------------- #

class Monitor:
    def __init__(self, args, log: EventLog):
        self.a = args
        self.log = log
        self.target_addr = args.address.upper() if args.address else None
        self.target_name = args.name

        self.loop: asyncio.AbstractEventLoop | None = None
        self.connected = False
        self.disconnected_evt = asyncio.Event()

        # advertising state
        self.found_device = None
        self.device_seen = asyncio.Event()
        self.last_adv_rssi = None
        self.last_adv_logged = 0.0
        self.awaiting_readvert = False
        self.t_disconnect: float | None = None
        self.adv_while_conn = 0

        # session state
        self.session_start = 0.0
        self.recent_probes: collections.deque = collections.deque()  # (t, latency_ms)
        self.session_latencies: list[float] = []
        self.last_probe_ok: float | None = None
        self.consecutive_fail = 0
        self.notify_count = 0
        self.last_notify: float | None = None
        self.notify_intervals: collections.deque = collections.deque(maxlen=50)
        self.stalled_since: float | None = None

        self.client = None
        self.last_conn_params = None
        self.conn_params_na_logged = False

        # run totals
        self.drops = 0
        self.connected_total = 0.0
        self.probes_ok = 0
        self.probes_failed = 0

    # ---- target matching / advertising ------------------------------------ #

    def _matches(self, device, adv) -> bool:
        if self.target_addr:
            return device.address.upper() == self.target_addr
        name = adv.local_name or device.name
        return name is not None and name == self.target_name

    def on_adv(self, device, adv):
        if not self._matches(device, adv):
            return
        now = time.monotonic()
        self.last_adv_rssi = adv.rssi
        if self.connected:
            # Only reachable with --scan-while-connected.
            self.adv_while_conn += 1
            if self.adv_while_conn == 1:
                self.log.log("adv_while_connected", rssi=adv.rssi,
                             detail="device is advertising while the laptop still thinks it is connected")
            elif now - self.last_adv_logged >= 1.0:
                self.log.log("adv_while_connected", rssi=adv.rssi, echo=False)
            self.last_adv_logged = now
            return
        self.found_device = device
        if self.awaiting_readvert and self.t_disconnect is not None:
            self.awaiting_readvert = False
            self.log.log("readvertise", rssi=adv.rssi, duration_s=now - self.t_disconnect,
                         detail="first advert after drop")
            self.last_adv_logged = now
        elif now - self.last_adv_logged >= self.a.adv_log_interval:
            self.log.log("adv", rssi=adv.rssi, echo=False)
            self.last_adv_logged = now
        self.device_seen.set()

    async def find_device(self):
        self.device_seen.clear()
        self.found_device = None
        started = time.monotonic()
        next_note = 30.0
        while True:
            try:
                async with BleakScanner(detection_callback=self.on_adv):
                    while not self.device_seen.is_set():
                        await asyncio.sleep(0.1)
                        waited = time.monotonic() - started
                        if waited >= next_note:
                            self.log.log("searching", duration_s=waited,
                                         detail="target not seen advertising")
                            next_note += 30.0
                return self.found_device
            except Exception as e:  # noqa: BLE001 - e.g. adapter off or reset; keep going
                self.log.log("scan_error", detail=f"{type(e).__name__}: {e}; retrying in 5s")
                await asyncio.sleep(5.0)

    async def _listen(self, duration):
        """Scan for a fixed time (used during backoff so re-advertise timing is kept)."""
        try:
            async with BleakScanner(detection_callback=self.on_adv):
                await asyncio.sleep(duration)
        except Exception as e:  # noqa: BLE001
            self.log.log("scan_error", detail=f"{type(e).__name__}: {e}")
            await asyncio.sleep(duration)

    # ---- connection -------------------------------------------------------- #

    def on_disconnect(self, _client):
        # bleak may call this from another thread on some backends.
        assert self.loop is not None
        self.loop.call_soon_threadsafe(self._mark_disconnected)

    def _mark_disconnected(self):
        if self.connected:
            self.connected = False
            self.t_disconnect = time.monotonic()
            self.disconnected_evt.set()

    async def connect(self, device):
        t0 = time.monotonic()
        client = BleakClient(device, disconnected_callback=self.on_disconnect,
                             timeout=self.a.connect_timeout)
        try:
            await client.connect()
        except Exception as e:  # noqa: BLE001 - every failure is worth logging
            self.log.log("connect_fail", duration_s=time.monotonic() - t0,
                         detail=f"{type(e).__name__}: {e}")
            return None
        # Mark connected before anything else awaits, so an early drop is not missed.
        self._reset_session()
        self.disconnected_evt.clear()
        self.connected = True
        self.log.log("connected", rssi=self.last_adv_rssi, duration_s=time.monotonic() - t0,
                     detail="duration = connection setup time; rssi = last advert")
        if self.t_disconnect is not None:
            self.log.log("link_restored", duration_s=time.monotonic() - self.t_disconnect,
                         detail="downtime since last drop")
        return client

    def pick_probe_char(self, client):
        chars = [c for s in client.services for c in s.characteristics]
        if self.a.probe_char:
            want = norm_uuid(self.a.probe_char)
            for c in chars:
                if c.uuid.lower() == want:
                    if "read" not in c.properties:
                        raise SystemExit(f"--probe-char {want} is not readable ({c.properties})")
                    return c
            raise SystemExit(f"--probe-char {want} not found on device")
        readable = [c for c in chars if "read" in c.properties]
        for u in SAFE_PROBE_UUIDS:
            for c in readable:
                if c.uuid.lower() == u:
                    return c
        if readable:
            self.log.log("probe_warning", detail=(
                f"no standard characteristic found; probing custom {readable[0].uuid}. "
                "Check that reading it has no side effects, or pick one with --probe-char"))
            return readable[0]
        return None

    def win_conn_params(self, client):
        """Actual link parameters as Windows 11 reports them; None elsewhere."""
        if sys.platform != "win32":
            return None
        try:
            p = client._backend._requester.get_connection_parameters()
            return (p.connection_interval * 1.25, int(p.connection_latency), p.link_timeout * 10)
        except Exception:  # noqa: BLE001 - older Windows / bleak internals changed
            return None

    def log_conn_params(self, client, force=False):
        cp = self.win_conn_params(client)
        if cp is None:
            if force and not self.conn_params_na_logged:
                self.log.log("conn_params", detail="not available (Windows 11 needed; not on macOS/Linux)")
                self.conn_params_na_logged = True
            return
        if force or cp != self.last_conn_params:
            self.log.log("conn_params", detail=(
                f"interval={cp[0]:g}ms peripheral_latency={cp[1]} supervision_timeout={cp[2]:g}ms "
                "(actual, reported by Windows)"))
            self.last_conn_params = cp

    async def log_preferred_params(self, client):
        for s in client.services:
            for c in s.characteristics:
                if c.uuid.lower() != "00002a04-0000-1000-8000-00805f9b34fb":
                    continue
                try:
                    b = bytes(await asyncio.wait_for(client.read_gatt_char(c), timeout=3.0))
                    mn, mx, lat, to = struct.unpack("<4H", b[:8])
                    f = lambda v, k: "none" if v == 0xFFFF else f"{v * k:g}"  # noqa: E731
                    self.log.log("preferred_params", detail=(
                        f"interval={f(mn, 1.25)}-{f(mx, 1.25)}ms "
                        f"peripheral_latency={'none' if lat == 0xFFFF else lat} "
                        f"supervision_timeout={f(to, 10)}ms (what the device asks for)"))
                except Exception as e:  # noqa: BLE001
                    self.log.log("preferred_params", detail=f"unreadable: {type(e).__name__}: {e}")
                return

    def print_gatt(self, client):
        print("\nGATT table (use a harmless readable UUID with --probe-char if needed):")
        for s in client.services:
            print(f"  service {s.uuid}  {s.description}")
            for c in s.characteristics:
                print(f"    char {c.uuid}  [{','.join(c.properties)}]  {c.description}")
        print(flush=True)

    def on_notify(self, _char, _data):
        now = time.monotonic()
        if self.last_notify is not None:
            self.notify_intervals.append(now - self.last_notify)
        self.last_notify = now
        self.notify_count += 1
        if self.stalled_since is not None:
            self.log.log("data_resume", duration_s=now - self.stalled_since,
                         detail="notifications resumed")
            self.stalled_since = None

    async def subscribe_all(self, client):
        n = 0
        for s in client.services:
            for c in s.characteristics:
                if not self.connected:
                    break  # link dropped mid-setup; the rest would only fail too
                if c.uuid.lower() in OS_OWNED_UUIDS:
                    continue
                if "notify" in c.properties or "indicate" in c.properties:
                    try:
                        await client.start_notify(c, self.on_notify)
                        n += 1
                    except Exception as e:  # noqa: BLE001
                        self.log.log("subscribe_fail", detail=f"{c.uuid}: {type(e).__name__}: {e}")
        self.log.log("subscribed", detail=f"{n} notify/indicate characteristic(s)")
        return n

    # ---- background tasks during a session --------------------------------- #

    async def probe_loop(self, client, char):
        while self.connected:
            t0 = time.monotonic()
            p0 = time.perf_counter()  # high resolution; monotonic is ~15.6 ms on Windows
            try:
                await asyncio.wait_for(client.read_gatt_char(char), timeout=self.a.probe_timeout)
                lat = (time.perf_counter() - p0) * 1000.0
                self.probes_ok += 1
                self.last_probe_ok = time.monotonic()
                self.recent_probes.append((t0, lat))
                self.session_latencies.append(lat)
                recovered = self.consecutive_fail > 0
                if recovered:
                    self.log.log("probe_recovered", latency_ms=lat,
                                 detail=f"after {self.consecutive_fail} failed probe(s)")
                self.consecutive_fail = 0
                self.log.log("probe", latency_ms=lat, echo=lat >= self.a.slow_ms and not recovered)
            except asyncio.TimeoutError:
                if not self.connected:
                    return
                self.probes_failed += 1
                self.consecutive_fail += 1
                self.recent_probes.append((t0, None))
                self.log.log("probe_timeout", duration_s=self.a.probe_timeout,
                             detail=f"consecutive={self.consecutive_fail}")
            except Exception as e:  # noqa: BLE001
                if not self.connected:
                    return
                self.probes_failed += 1
                self.consecutive_fail += 1
                self.recent_probes.append((t0, None))
                self.log.log("probe_error", detail=f"{type(e).__name__}: {e}")
            # trim probe history
            cutoff = time.monotonic() - PROBE_HISTORY_S
            while self.recent_probes and self.recent_probes[0][0] < cutoff:
                self.recent_probes.popleft()
            await asyncio.sleep(max(0.0, self.a.probe_interval - (time.monotonic() - t0)))

    def stall_threshold(self) -> float | None:
        st = self.a.stall_timeout
        if st == "0":
            return None
        if st != "auto":
            return float(st)
        if self.notify_count < 20 or not self.notify_intervals:
            return None  # not enough data to know what "normal" looks like
        return max(2.0, 10.0 * statistics.median(self.notify_intervals))

    async def stall_watch(self):
        while self.connected:
            await asyncio.sleep(0.25)
            thr = self.stall_threshold()
            if thr is None or self.last_notify is None or self.stalled_since is not None:
                continue
            silent = time.monotonic() - self.last_notify
            if silent > thr:
                self.stalled_since = self.last_notify
                self.log.log("data_stall", duration_s=silent,
                             detail=f"link up but no notifications for >{thr:.1f}s")

    async def scan_while_connected(self):
        try:
            async with BleakScanner(detection_callback=self.on_adv):
                while self.connected:
                    await asyncio.sleep(0.5)
        except Exception as e:  # noqa: BLE001
            self.log.log("scan_error", detail=f"scan while connected failed: {type(e).__name__}: {e}")

    # ---- one connected session -------------------------------------------- #

    def _reset_session(self):
        self.session_start = time.monotonic()
        self.recent_probes.clear()
        self.session_latencies = []
        self.last_probe_ok = None
        self.consecutive_fail = 0
        self.notify_count = 0
        self.last_notify = None
        self.notify_intervals.clear()
        self.stalled_since = None
        self.adv_while_conn = 0
        self.last_session_len = None

    def _last_activity(self) -> float | None:
        times = [t for t in (self.last_probe_ok, self.last_notify) if t is not None]
        return max(times) if times else None

    def _pre_drop_pattern(self, t_dead: float | None) -> str:
        """Classify the PRE_DROP_WINDOW_S before the link went silent.

        Probes that fail *after* the last sign of life are the drop itself (the
        laptop only notices once the supervision timeout expires), so they are
        excluded. Failures or latency spikes *before* it mean the link was
        struggling and recovered at least once: "degraded".
        """
        if t_dead is None:
            if (self.t_disconnect or time.monotonic()) - self.session_start < SETUP_DROP_S:
                return "setup (dropped while the connection was being set up)"
            return "unknown (no successful traffic this session)"
        window = [(t, lat) for t, lat in self.recent_probes
                  if t_dead - PRE_DROP_WINDOW_S <= t <= t_dead]
        if not window:
            return "unknown (no probes)"
        failed = sum(1 for _, lat in window if lat is None)
        lats = [lat for _, lat in window if lat is not None]
        base = statistics.median(self.session_latencies) if self.session_latencies else None
        if failed:
            return f"degraded ({failed} failed probe(s) in the {PRE_DROP_WINDOW_S:.0f}s before)"
        if base and lats and max(lats) > max(3 * base, base + 100):
            return f"degraded (latency up to {max(lats):.0f}ms vs median {base:.0f}ms)"
        return "abrupt (probes normal right up to the drop)"

    async def _wait_for_drop(self, client):
        # Rely on the disconnect callback, but poll is_connected as a backstop.
        while not self.disconnected_evt.is_set():
            try:
                await asyncio.wait_for(self.disconnected_evt.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                if not client.is_connected:
                    self._mark_disconnected()

    async def run_session(self, client, first: bool):
        tasks = []
        try:
            try:
                self.client = client
                if first:
                    self.print_gatt(client)
                    await self.log_preferred_params(client)
                self.log_conn_params(client, force=True)
                probe = self.pick_probe_char(client)
                if probe is None:
                    self.log.log("probe_warning", detail="no readable characteristic; only drops and stalls will be detected")
                elif first:
                    self.log.log("probe_char", detail=f"{probe.uuid} ({probe.description})")
                if not self.a.no_subscribe:
                    await self.subscribe_all(client)
                if probe is not None:
                    tasks.append(asyncio.create_task(self.probe_loop(client, probe)))
                tasks.append(asyncio.create_task(self.stall_watch()))
                if self.a.scan_while_connected:
                    tasks.append(asyncio.create_task(self.scan_while_connected()))
            except Exception as e:  # noqa: BLE001 - often the link dropping mid-setup
                self.log.log("setup_error", detail=f"{type(e).__name__}: {e}")

            await self._wait_for_drop(client)

            # ---- link dropped: record context ----
            t_disc = self.t_disconnect or time.monotonic()
            session_len = t_disc - self.session_start
            self.drops += 1
            self.connected_total += session_len
            t_dead = self._last_activity()
            silent = t_disc - t_dead if t_dead is not None else None
            pattern = self._pre_drop_pattern(t_dead)
            self.log.log("disconnect", duration_s=session_len, detail=(
                f"pre_drop={pattern}; silent_before_drop={_num(silent, 1) or '?'}s; "
                f"notifications={self.notify_count}; adv_while_connected={self.adv_while_conn}"))
            self.awaiting_readvert = True
            self.last_session_len = session_len
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.connected:  # we are stopping (Ctrl+C), not dropping
                self.connected_total += time.monotonic() - self.session_start
                self.connected = False
                try:
                    await asyncio.wait_for(client.disconnect(), timeout=5)
                except Exception:  # noqa: BLE001
                    pass

    # ---- host watchdog / status -------------------------------------------- #

    async def host_watch(self):
        # Wall-clock is used deliberately: monotonic clocks pause during sleep.
        last = time.time()
        while True:
            await asyncio.sleep(1.0)
            now = time.time()
            if now - last > 5.0:
                self.log.log("host_stall", duration_s=now - last, detail=(
                    "laptop slept or this process was paused; ignore drops around here"))
            last = now

    async def status(self):
        while True:
            await asyncio.sleep(self.a.status_interval)
            up = fmt_dur(time.monotonic() - self.session_start) if self.connected else "down"
            p95 = (f"{pct(self.session_latencies[-300:], 95):.0f}ms"
                   if self.connected and self.session_latencies else "-")
            print(f"[{dt.datetime.now():%H:%M:%S}] status: link={up} drops={self.drops} "
                  f"probes ok/failed={self.probes_ok}/{self.probes_failed} "
                  f"recent p95={p95} notifications={self.notify_count}", flush=True)
            self.log.log("status", echo=False, detail=(
                f"link={'up' if self.connected else 'down'}; drops={self.drops}; "
                f"probes_ok={self.probes_ok}; probes_failed={self.probes_failed}; "
                f"notifications_this_session={self.notify_count}"))
            if self.connected and self.client is not None:
                self.log_conn_params(self.client)

    # ---- main loop --------------------------------------------------------- #

    async def run(self):
        self.loop = asyncio.get_running_loop()
        from importlib.metadata import version
        target = f"address={self.target_addr}" if self.target_addr else f"name={self.target_name!r}"
        self.log.log("monitor_start", detail=(
            f"{target}; probe_interval={self.a.probe_interval}s; probe_timeout={self.a.probe_timeout}s; "
            f"platform={sys.platform}; python={sys.version.split()[0]}; bleak={version('bleak')}; "
            f"tool={__version__}"))
        bg = [asyncio.create_task(self.host_watch()), asyncio.create_task(self.status())]
        t_start = time.monotonic()
        first = True
        rapid = 0
        try:
            while True:
                device = await self.find_device()
                client = await self.connect(device)
                if client is None:
                    await asyncio.sleep(self.a.retry_delay)
                    continue
                self.last_session_len = None
                await self.run_session(client, first)
                first = False

                # Back off if the device keeps dropping us straight after connecting,
                # rather than hammering it in a tight reconnect loop.
                if self.last_session_len is not None and self.last_session_len < SETUP_DROP_S:
                    rapid += 1
                elif self.last_session_len is not None and self.last_session_len > 10.0:
                    rapid = 0
                if rapid == 3:
                    self.log.log("setup_drops", detail=(
                        "device drops the link straight after connecting. Causes: lost pairing or "
                        "security (re-pair in the OS Bluetooth settings), or the device resetting or "
                        "stopping as soon as the link is used (power, clock, firmware). To test whether "
                        "a protected characteristic is the trigger, rerun with --no-subscribe"))
                if rapid >= 3:
                    delay = min(30.0, 2.0 ** (rapid - 2))
                    self.log.log("backoff", duration_s=delay, echo=rapid == 3,
                                 detail="listening for adverts before reconnecting")
                    await self._listen(delay)  # keeps the re-advertise gap measurable
        finally:
            for t in bg:
                t.cancel()
            total = time.monotonic() - t_start
            mtbf = f"{fmt_dur(self.connected_total / self.drops)}" if self.drops else "n/a"
            self.log.log("monitor_stop", duration_s=total, detail=(
                f"drops={self.drops}; connected={fmt_dur(self.connected_total)}; "
                f"mean_connected_between_drops={mtbf}; probes_ok={self.probes_ok}; "
                f"probes_failed={self.probes_failed}"))


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #

def _f(row, key):
    v = row.get(key, "")
    return float(v) if v not in ("", None) else None


def _probe_runs(rows):
    """Split successful probes into unbroken runs (no reconnect or failed probe between)."""
    runs, cur = [], []
    for r in rows:
        e = r["event"]
        if e == "probe":
            cur.append(r)
        elif e in ("connected", "disconnect", "monitor_start", "monitor_stop",
                   "probe_timeout", "probe_error"):
            if cur:
                runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    return runs


def delayed_read_analysis(rows):
    """Estimate the link's response grid and count reads that needed extra events.

    Read responses can only arrive at connection events, so consecutive probe
    completions are a whole number of events apart. Deviations from the usual
    spacing therefore cluster at multiples of the grid (the connection interval,
    or interval x (peripheral latency + 1)). A read that took one or more grid
    steps longer than its neighbours needed extra connection events: a retry
    after a lost packet, or the device answering late.
    """
    old = any(r["event"] == "monitor_start" and "tool=1.0" in r["detail"] for r in rows)
    runs = _probe_runs(rows)

    def tsec(r):  # tool 1.0 t_s was coarse on Windows; its wall clock was better
        return r["_ts"].timestamp() if old else float(r["t_s"])

    devs = []
    for run in runs:
        iv = [tsec(b) - tsec(a) for a, b in zip(run, run[1:])]
        if len(iv) < 10:
            continue
        med = statistics.median(iv)
        devs += [abs(x - med) * 1000 for x in iv if abs(x - med) * 1000 > 5]
    grid = None
    if len(devs) >= 5:
        g0 = statistics.median(devs)
        per_step = [d / round(d / g0) for d in devs if round(d / g0) >= 1]
        grid = statistics.mean(per_step) if per_step else g0
        # Trust it only if deviations really cluster on one grid, and the grid is a
        # legal BLE interval (>= 7.5 ms).
        cv = statistics.pstdev(per_step) / grid if len(per_step) > 1 and grid else 1.0
        if grid < 7.5 or cv > 0.25:
            grid = None

    delayed = []  # (row, excess_ms, steps)
    n = 0
    for run in runs:
        lats = [float(r["latency_ms"]) for r in run]
        n += len(lats)
        for i, r in enumerate(run):
            base = statistics.median(lats[max(0, i - 3):i + 4])
            exc = lats[i] - base
            if exc >= (0.6 * grid if grid else 30.0):
                delayed.append((r, exc, max(1, round(exc / grid)) if grid else None))
    return grid, delayed, n, old


def report(path: str, slow_ms: float) -> None:
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        print("Log is empty.")
        return
    for r in rows:
        r["_ts"] = dt.datetime.fromisoformat(r["timestamp"])

    # monitored time per run
    monitored, start = 0.0, None
    runs = 0
    for r in rows:
        if r["event"] == "monitor_start":
            if start is not None:
                monitored += (prev_ts - start).total_seconds()
            start, runs = r["_ts"], runs + 1
        prev_ts = r["_ts"]
    if start is not None:
        monitored += (rows[-1]["_ts"] - start).total_seconds()

    ev = collections.defaultdict(list)
    for r in rows:
        ev[r["event"]].append(r)

    drops = ev["disconnect"]
    sessions = [_f(r, "duration_s") for r in drops]
    downtimes = [_f(r, "duration_s") for r in ev["link_restored"]]
    readverts = [_f(r, "duration_s") for r in ev["readvertise"]]
    lats = [_f(r, "latency_ms") for r in ev["probe"]]
    timeouts = len(ev["probe_timeout"]) + len(ev["probe_error"])
    adv_rssi = [_f(r, "rssi_dbm") for r in ev["adv"] + ev["readvertise"] if _f(r, "rssi_dbm") is not None]

    def stats(v):
        v = [x for x in v if x is not None]
        if not v:
            return "-"
        return f"median {fmt_dur(statistics.median(v))}, min {fmt_dur(min(v))}, max {fmt_dur(max(v))}"

    print(f"\nBLE link report: {os.path.basename(path)}")
    print("=" * 64)
    print(f"Monitored            {fmt_dur(monitored)} over {runs} run(s)")
    # total connected time: each "connected" until the next disconnect / stop / end of log
    conn_total, t_up = 0.0, None
    for r in rows:
        if r["event"] == "connected":
            t_up = r["_ts"]
        elif r["event"] in ("disconnect", "monitor_stop", "monitor_start") and t_up is not None:
            conn_total += (r["_ts"] - t_up).total_seconds()
            t_up = None
    if t_up is not None:
        conn_total += (rows[-1]["_ts"] - t_up).total_seconds()

    def awc(r):  # adverts seen while the laptop thought it was connected
        d = r["detail"]
        return int(d.split("adv_while_connected=")[1].split(";")[0]) if "adv_while_connected=" in d else 0

    print(f"Connected            {fmt_dur(conn_total)}")
    print(f"Link drops           {len(drops)}")
    if drops:
        print(f"Mean time between    {fmt_dur(conn_total / len(drops))} of connected time per drop")
        print(f"Session length       {stats(sessions)}")
        print(f"Downtime per drop    {stats(downtimes)}")
        print(f"Re-advertise gap     {stats(readverts)}")
    print(f"Connect failures     {len(ev['connect_fail'])}")
    if lats:
        print(f"Probe latency        n={len(lats)}, median {statistics.median(lats):.0f}ms, "
              f"p95 {pct(lats, 95):.0f}ms, p99 {pct(lats, 99):.0f}ms, max {max(lats):.0f}ms")
        print(f"Slow probes          {sum(1 for x in lats if x >= slow_ms)} (>= {slow_ms:.0f}ms)")
    print(f"Failed probes        {timeouts}")

    grid, delayed, n_runs, old = delayed_read_analysis(rows)
    for r in ev["preferred_params"][:1]:
        print(f"Device asks for      {r['detail'].replace(' (what the device asks for)', '')}")
    cps = sorted({r["detail"].replace(" (actual, reported by Windows)", "")
                  for r in ev["conn_params"]})
    for d in cps:
        print(f"Link parameters      {d}")
    if grid:
        print(f"Response grid        ~{grid:.1f}ms (connection interval, or interval x (latency+1))")
    if n_runs:
        two = sum(1 for _, _, k in delayed if k and k >= 2)
        print(f"Delayed reads        {len(delayed)} of {n_runs} ({100 * len(delayed) / n_runs:.1f}%) "
              f"needed >=1 extra connection event; {two} needed >=2")
        if delayed:
            worst = max(delayed, key=lambda x: x[1])
            print(f"Worst delay          +{worst[1]:.0f}ms above normal"
                  + (f" (~{worst[2]} extra events)" if worst[2] else "")
                  + f" at {worst[0]['_ts']:%H:%M:%S}")
            per_min = collections.Counter(r["_ts"].strftime("%H:%M") for r, _, _ in delayed)
            probes_min = collections.Counter(r["_ts"].strftime("%H:%M") for r in ev["probe"])
            m, k = per_min.most_common(1)[0]
            print(f"Busiest minute       {m} - {k} delayed of {probes_min[m]} reads")
    if old and "win32" in "".join(r["detail"] for r in ev["monitor_start"]):
        print("   note: tool 1.0 on Windows measured latency in ~15.6ms steps; delayed-read")
        print("   counts still hold, absolute latencies are approximate")
    stall_d = [_f(r, "duration_s") for r in ev["data_resume"]]
    print(f"Data stalls          {len(ev['data_stall'])}" + (f" ({stats(stall_d)})" if stall_d else ""))
    if ev["adv_while_connected"] or any(awc(r) for r in drops):
        print(f"Device dropped first {sum(1 for r in drops if awc(r))} drop(s) had adverts while the "
              "laptop still thought it was connected")
    if adv_rssi:
        print(f"Advert RSSI          median {statistics.median(adv_rssi):.0f}dBm, "
              f"weakest {min(adv_rssi):.0f}dBm, strongest {max(adv_rssi):.0f}dBm")
    if ev["host_stall"]:
        print(f"!! Host stalls       {len(ev['host_stall'])} - laptop slept/paused; "
              "disable sleep for long runs")

    if drops:
        # Per-drop table: pair each disconnect with the next readvertise / link_restored
        print("\nDrops  (after = connected time; silent = no traffic before the laptop noticed;")
        print("        re-adv = first advert after the laptop noticed; down = until reconnected)")
        print("        adv* = device advertised before the laptop noticed the drop")
        print(f"{'time':<10}{'after':>9}  {'pre-drop':<10}{'silent':>8}{'re-adv':>8}{'down':>8}"
              f"{'adv rssi':>10}{'adv*':>6}")
        idx = {id(r): i for i, r in enumerate(rows)}
        abrupt = degraded = setup = 0
        for d in drops:
            i = idx[id(d)]
            ra = rs = None
            rssi = None
            for r in rows[i + 1:]:
                if r["event"] == "disconnect":
                    break
                if r["event"] == "readvertise" and ra is None:
                    ra, rssi = _f(r, "duration_s"), _f(r, "rssi_dbm")
                if r["event"] == "link_restored" and rs is None:
                    rs = _f(r, "duration_s")
            det = d["detail"]
            kind = det.split("pre_drop=")[1].split(" ")[0] if "pre_drop=" in det else "?"
            silent = None
            if "silent_before_drop=" in det:
                s = det.split("silent_before_drop=")[1].split("s;")[0]
                silent = float(s) if s not in ("", "?") else None
            abrupt += kind == "abrupt"
            degraded += kind == "degraded"
            setup += kind == "setup"
            print(f"{d['_ts']:%H:%M:%S}  {fmt_dur(_f(d, 'duration_s')):>9}  {kind:<10}"
                  f"{fmt_dur(silent):>8}{fmt_dur(ra):>8}{fmt_dur(rs):>8}"
                  f"{(f'{rssi:.0f}' if rssi is not None else '-'):>10}"
                  f"{('yes' if awc(d) else '-'):>6}")
        print(f"\nAbrupt {abrupt}, degraded {degraded}, setup {setup}, "
              f"other {len(drops) - abrupt - degraded - setup}")
        if setup:
            print(f"!! {setup} drop(s) happened while the connection was being set up: lost "
                  "pairing/security,\n   or the device resetting/stopping as soon as the link is "
                  "used. Re-pair first; if it\n   persists with normal advert RSSI, suspect the device.")

    print("""
Reading it (indications, not proof)
  degraded, weak advert RSSI       -> RF: range, antenna, enclosure, shadowing
  abrupt, long re-adv gap similar  -> device reset / brownout
    to a deliberate power-cycle
  abrupt, near-instant re-adv      -> either the link was ended on purpose, or a
                                      fast reboot hidden inside the supervision
                                      timeout ("silent" ~ that timeout). Rerun with
                                      --scan-while-connected: adverts while
                                      "connected" mean the device dropped first
  data stalls with no drop         -> device stopped sending; link was fine
  setup                            -> dropped while connecting/subscribing:
                                      lost pairing/security, or the device
                                      resetting as soon as the link is used
  delayed reads                    -> packet retries, or the device answering
                                      late. Compare between test phases rather
                                      than against an absolute figure
""")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

async def do_scan(seconds: float) -> None:
    print(f"Scanning for {seconds:.0f}s...")
    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    items = sorted(found.values(), key=lambda da: da[1].rssi, reverse=True)
    print(f"{'RSSI':>6}  {'address':<38} name")
    for d, adv in items:
        print(f"{adv.rssi:>4}dBm  {d.address:<38} {adv.local_name or d.name or '-'}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Monitor and characterise intermittent BLE link faults.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="list nearby BLE devices")
    s.add_argument("--seconds", type=float, default=8.0)

    m = sub.add_parser("monitor", help="connect, probe and log until Ctrl+C")
    tgt = m.add_mutually_exclusive_group(required=True)
    tgt.add_argument("--name", help="exact advertised name of the device")
    tgt.add_argument("--address", help="device address (a UUID on macOS)")
    m.add_argument("--log", help="CSV path (default: ble_log_<timestamp>.csv)")
    m.add_argument("--probe-char", help="UUID of a harmless readable characteristic to probe")
    m.add_argument("--probe-interval", type=float, default=1.0, help="seconds between probes (default 1)")
    m.add_argument("--probe-timeout", type=float, default=3.0, help="probe read timeout in s (default 3)")
    m.add_argument("--slow-ms", type=float, default=250.0, help="echo probes slower than this (default 250)")
    m.add_argument("--stall-timeout", default="auto",
                   help="seconds without notifications before flagging a stall; 'auto' (default) "
                        "learns the normal rate, 0 disables")
    m.add_argument("--no-subscribe", action="store_true",
                   help="do not subscribe to notifications (use if subscribing changes device behaviour)")
    m.add_argument("--scan-while-connected", action="store_true",
                   help="keep scanning while connected; adverts from a 'connected' device suggest it reset")
    m.add_argument("--connect-timeout", type=float, default=15.0)
    m.add_argument("--retry-delay", type=float, default=1.0, help="wait after a failed connect")
    m.add_argument("--adv-log-interval", type=float, default=1.0,
                   help="seconds between logged adverts while disconnected")
    m.add_argument("--status-interval", type=float, default=60.0, help="console status line period")
    m.add_argument("-v", "--verbose", action="store_true", help="echo every logged event")

    r = sub.add_parser("report", help="summarise a CSV log")
    r.add_argument("log")
    r.add_argument("--slow-ms", type=float, default=250.0)
    return p


def main(argv=None) -> None:
    args = build_parser().parse_args(argv)
    if args.cmd == "scan":
        asyncio.run(do_scan(args.seconds))
        return
    if args.cmd == "report":
        report(args.log, args.slow_ms)
        return

    path = args.log or f"ble_log_{dt.datetime.now():%Y%m%d_%H%M%S}.csv"
    log = EventLog(path, verbose=args.verbose)
    print(f"Logging to {os.path.abspath(path)}  (Ctrl+C to stop)")
    try:
        asyncio.run(Monitor(args, log).run())
    except KeyboardInterrupt:
        pass
    finally:
        log.close()
        print(f"\nStopped. Summarise with:  python {os.path.basename(sys.argv[0])} report {path}")


if __name__ == "__main__":
    main()
