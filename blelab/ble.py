"""BLE engine: advert listening, connection sessions, probing, drop detection.

Read-only towards the device: it reads characteristics and (optionally) enables
notifications. It never writes characteristic values.
"""
from __future__ import annotations

import asyncio
import collections
import dataclasses
import math
import statistics
import struct
import sys
import time

from bleak import BleakClient, BleakScanner  # tests replace these module attributes


def full_uuid(u: str) -> str:
    u = u.strip().lower()
    if len(u) == 4:
        return f"0000{u}-0000-1000-8000-00805f9b34fb"
    if len(u) == 8:
        return f"{u}-0000-1000-8000-00805f9b34fb"
    return u


SAFE_PROBE_UUIDS = [full_uuid(u) for u in ("2a00", "2a24", "2a26", "2a29", "2a19")]
DEVICE_INFO_UUIDS = {
    "manufacturer": full_uuid("2a29"),
    "model": full_uuid("2a24"),
    "serial": full_uuid("2a25"),
    "hardware": full_uuid("2a27"),
    "firmware": full_uuid("2a26"),
    "software": full_uuid("2a28"),
}
BATTERY_UUID = full_uuid("2a19")
PREFERRED_PARAMS_UUID = full_uuid("2a04")
OS_OWNED_UUIDS = {full_uuid("2a05")}  # Service Changed: the OS owns it

PRE_DROP_WINDOW_S = 30.0
PROBE_HISTORY_S = 90.0
SETUP_DROP_S = 2.0
SETUP_LIMIT_S = 90.0  # a stage waits at least this long for its first working connection
DEFAULT_GRID_MS = 50.0


@dataclasses.dataclass
class LinkConfig:
    name: str | None = None
    address: str | None = None
    probe_char: str | None = None
    probe_interval: float = 1.0
    probe_timeout: float = 3.0
    subscribe: bool = True
    connect_timeout: float = 15.0
    scan_while_connected: bool = False
    alert_extra_events: int = 4
    battery_interval: float = 60.0


def setup_limit(duration: float) -> float:
    """Longest a stage waits for its first working connection before giving up."""
    return max(duration, SETUP_LIMIT_S)


class Engine:
    def __init__(self, cfg: LinkConfig, log, live):
        self.cfg = cfg
        self.log = log
        self.live = live
        self.addr = cfg.address.upper() if cfg.address else None
        self.loop: asyncio.AbstractEventLoop | None = None

        self.found = None
        self.seen = asyncio.Event()
        self.last_adv_rssi = None
        self._last_adv_t = None

        self.client = None
        self.connected = False
        self.disc_evt = asyncio.Event()
        self.t_disc: float | None = None
        self.last_disc_planned = True
        self.awaiting_readvert = False
        self.adv_while_conn = 0

        self.device_info: dict = {}
        self.preferred_params: dict = {}
        self.conn_params: tuple | None = None
        self._info_done = False
        self._probe_logged = False

        self.timing = False      # the stage timer starts at the first working connection
        self.duration = 0.0
        self.deadline = 0.0      # end of the wait for a connection, then end of the timed test

        self._reset_session()

    # ------------------------------------------------------------------ util
    def grid_ms(self) -> float:
        if self.conn_params:
            return self.conn_params[0] * (self.conn_params[1] + 1)
        return DEFAULT_GRID_MS

    def _begin(self, duration: float):
        """Start waiting for a working connection; the stage timer is not running yet."""
        self.timing, self.duration = False, duration
        limit = setup_limit(duration)
        self.deadline = time.perf_counter() + limit
        self.live.begin_setup(limit)

    def _start_timer(self):
        if self.timing:
            return
        self.deadline = time.perf_counter() + self.duration
        self.timing = True
        self.log.log("runner", "timer_start", value=self.duration, detail="connection ready; stage timer starts")
        self.live.start_timer()

    def _reset_session(self):
        self.session_start = time.perf_counter()
        self.recent = collections.deque()  # (t, latency_ms or None)
        self.lat_hist = collections.deque(maxlen=15)
        self.last_probe_ok = None
        self.consecutive_fail = 0
        self.notify_count = 0
        self.last_notify = None
        self.notify_iv = collections.deque(maxlen=50)
        self.stalled_since = None
        self.adv_while_conn = 0
        self.last_session_len = None

    # --------------------------------------------------------------- adverts
    def _match(self, d, adv) -> bool:
        if self.addr:
            return d.address.upper() == self.addr
        return (adv.local_name or d.name) == self.cfg.name

    def on_adv(self, d, adv):
        if not self._match(d, adv):
            return
        now = time.perf_counter()
        # Active scanning reports an advert and its scan response ~1-3 ms apart.
        if self._last_adv_t is not None and now - self._last_adv_t < 0.010:
            return
        self._last_adv_t = now
        self.last_adv_rssi = adv.rssi
        if self.connected:
            self.adv_while_conn += 1
            if self.adv_while_conn == 1:
                self.log.log("link", "adv_while_connected", rssi=adv.rssi,
                             detail="device advertising while the laptop thinks it is connected")
                self.live.event("Device advertising while 'connected' - it dropped or reset first", True)
            return
        self.found = d
        if self.awaiting_readvert and self.t_disc is not None:
            self.awaiting_readvert = False
            self.log.log("link", "readvertise", rssi=adv.rssi, duration_s=now - self.t_disc,
                         detail=("first advert after planned disconnect" if self.last_disc_planned
                                 else "first advert after drop"))
        self.log.log("adv", "adv", rssi=adv.rssi)
        self.live.on_adv(adv.rssi)
        self.seen.set()

    async def scan(self, *, until_seen: bool, duration: float | None) -> bool:
        """Listen to adverts. Returns True if the target was heard."""
        self.seen.clear()
        t0 = time.perf_counter()
        next_note = 30.0
        while True:
            try:
                async with BleakScanner(detection_callback=self.on_adv):
                    while True:
                        if until_seen and self.seen.is_set():
                            return True
                        el = time.perf_counter() - t0
                        if duration is not None and el >= duration:
                            return self.seen.is_set()
                        if until_seen and el >= next_note:
                            self.log.log("link", "searching", duration_s=el,
                                         detail="target not seen advertising")
                            self.live.event(f"Searching for device ({el:.0f}s)", False)
                            next_note += 30.0
                        await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # adapter off / reset: keep going
                self.log.log("link", "scan_error", detail=f"{type(e).__name__}: {e}")
                self.live.event(f"Scan error: {e}", True)
                await asyncio.sleep(3.0)
                if duration is not None and time.perf_counter() - t0 >= duration:
                    return self.seen.is_set()

    # ------------------------------------------------------------ connection
    def _on_disc_cb(self, _client):
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._mark_disc)

    def _mark_disc(self):
        if self.connected:
            self.connected = False
            self.t_disc = time.perf_counter()
            self.disc_evt.set()
            self.live.set_connected(False)

    async def connect(self):
        t0 = time.perf_counter()
        self.log.log("link", "connect_attempt")
        client = BleakClient(self.found, disconnected_callback=self._on_disc_cb,
                             timeout=self.cfg.connect_timeout)
        try:
            await client.connect()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.log.log("link", "connect_fail", duration_s=time.perf_counter() - t0,
                         detail=f"{type(e).__name__}: {e}")
            self.live.event(f"Connect failed: {type(e).__name__}", True)
            return None
        self._reset_session()
        self.disc_evt.clear()
        self.connected = True
        self.client = client
        self.live.set_connected(True)
        self.log.log("link", "connected", rssi=self.last_adv_rssi,
                     duration_s=time.perf_counter() - t0,
                     detail="duration = connection setup time; rssi = last advert")
        if self.t_disc is not None and not self.last_disc_planned:
            self.log.log("link", "link_restored", duration_s=time.perf_counter() - self.t_disc,
                         detail="downtime since last drop")
        return client

    async def _read(self, client, char, timeout=3.0) -> bytes:
        return bytes(await asyncio.wait_for(client.read_gatt_char(char), timeout=timeout))

    def _chars(self, client):
        return [c for s in client.services for c in s.characteristics]

    async def _read_device_info(self, client):
        chars = {c.uuid.lower(): c for c in self._chars(client) if "read" in c.properties}
        for key, u in DEVICE_INFO_UUIDS.items():
            if u in chars:
                try:
                    v = (await self._read(client, chars[u])).decode("utf-8", "replace").strip("\x00 ").strip()
                    self.device_info[key] = v
                except Exception as e:  # noqa: BLE001
                    self.device_info[key] = f"(unreadable: {type(e).__name__})"
        if self.device_info:
            self.log.log("link", "device_info",
                         detail="; ".join(f"{k}={v}" for k, v in self.device_info.items()))
        if PREFERRED_PARAMS_UUID in chars:
            try:
                b = await self._read(client, chars[PREFERRED_PARAMS_UUID])
                mn, mx, lat, to = struct.unpack("<4H", b[:8])
                na = 0xFFFF
                self.preferred_params = {
                    "interval_min_ms": None if mn == na else mn * 1.25,
                    "interval_max_ms": None if mx == na else mx * 1.25,
                    "peripheral_latency": None if lat == na else lat,
                    "supervision_timeout_ms": None if to == na else to * 10,
                }
                p = self.preferred_params
                self.log.log("link", "preferred_params", detail=(
                    f"interval={p['interval_min_ms']}-{p['interval_max_ms']}ms "
                    f"peripheral_latency={p['peripheral_latency']} "
                    f"supervision_timeout={p['supervision_timeout_ms']}ms (what the device asks for)"))
            except Exception as e:  # noqa: BLE001
                self.log.log("link", "preferred_params", detail=f"unreadable: {type(e).__name__}: {e}")

    def _win_conn_params(self, client):
        if sys.platform != "win32":
            return None
        try:
            p = client._backend._requester.get_connection_parameters()
            return (p.connection_interval * 1.25, int(p.connection_latency), p.link_timeout * 10)
        except Exception:  # noqa: BLE001 - Windows 10, or bleak internals changed
            return None

    def _log_conn_params(self, client, force=False):
        cp = self._win_conn_params(client)
        if cp is None:
            if force and self.conn_params is None and not getattr(self, "_cp_na", False):
                self._cp_na = True
                self.log.log("link", "conn_params",
                             detail="not available (needs Windows 11; not on macOS/Linux)")
            return
        if force or cp != self.conn_params:
            self.conn_params = cp
            self.live.grid_ms = self.grid_ms()
            self.live.conn_params = cp
            self.log.log("link", "conn_params", value=f"{cp[0]:g}", detail=(
                f"interval={cp[0]:g}ms peripheral_latency={cp[1]} "
                f"supervision_timeout={cp[2]:g}ms (actual, reported by Windows)"))

    def _pick_probe(self, client):
        chars = self._chars(client)
        if self.cfg.probe_char:
            want = full_uuid(self.cfg.probe_char)
            for c in chars:
                if c.uuid.lower() == want and "read" in c.properties:
                    return c
            raise SystemExit(f"probe characteristic {want} not found or not readable")
        readable = [c for c in chars if "read" in c.properties]
        for u in SAFE_PROBE_UUIDS:
            for c in readable:
                if c.uuid.lower() == u:
                    return c
        if readable:
            if not self._probe_logged:
                self.log.log("link", "probe_warning", detail=(
                    f"no standard characteristic; probing custom {readable[0].uuid}. "
                    "Check reading it has no side effects, or set probe.characteristic"))
            return readable[0]
        return None

    def on_notify(self, _c, _d):
        now = time.perf_counter()
        if self.last_notify is not None:
            self.notify_iv.append(now - self.last_notify)
        self.last_notify = now
        self.notify_count += 1
        self.live.notifications += 1
        if self.stalled_since is not None:
            self.log.log("link", "data_resume", duration_s=now - self.stalled_since)
            self.stalled_since = None

    async def _subscribe(self, client):
        n = 0
        for c in self._chars(client):
            if not self.connected:
                break
            if c.uuid.lower() in OS_OWNED_UUIDS:
                continue
            if "notify" in c.properties or "indicate" in c.properties:
                try:
                    await client.start_notify(c, self.on_notify)
                    n += 1
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    self.log.log("link", "subscribe_fail", detail=f"{c.uuid}: {type(e).__name__}: {e}")
        self.log.log("link", "subscribed", value=n)

    # ---------------------------------------------------------- background
    async def _probe_loop(self, client, char):
        while self.connected:
            t0 = time.perf_counter()
            try:
                await asyncio.wait_for(client.read_gatt_char(char), timeout=self.cfg.probe_timeout)
                lat = (time.perf_counter() - t0) * 1000.0
                self.last_probe_ok = time.perf_counter()
                base = statistics.median(self.lat_hist) if len(self.lat_hist) >= 5 else None
                self.lat_hist.append(lat)
                self.recent.append((t0, lat, (lat - base) / self.grid_ms() if base is not None else 0.0))
                if self.consecutive_fail:
                    self.log.log("link", "probe_recovered", latency_ms=lat,
                                 value=self.consecutive_fail)
                self.consecutive_fail = 0
                self.log.log("link", "probe", latency_ms=lat)
                self._start_timer()
                extra = (lat - base) / self.grid_ms() if base is not None else 0.0
                self.live.on_probe(lat, extra)
                if extra >= self.cfg.alert_extra_events - 0.4:
                    msg = f"Long stall: read took {lat:.0f} ms (~{extra:.0f} extra connection events)"
                    self.log.log("link", "alert", latency_ms=lat, value=round(extra), detail=msg)
                    self.live.alert(msg)
            except asyncio.TimeoutError:
                if not self.connected:
                    return
                self.consecutive_fail += 1
                self.recent.append((t0, None, None))
                self.log.log("link", "probe_timeout", duration_s=self.cfg.probe_timeout,
                             value=self.consecutive_fail)
                self.live.on_probe(None, None)
                self.live.alert(f"Read timed out ({self.cfg.probe_timeout:g}s)")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if not self.connected:
                    return
                self.consecutive_fail += 1
                self.recent.append((t0, None, None))
                self.log.log("link", "probe_error", detail=f"{type(e).__name__}: {e}")
            cutoff = time.perf_counter() - PROBE_HISTORY_S
            while self.recent and self.recent[0][0] < cutoff:
                self.recent.popleft()
            await asyncio.sleep(max(0.0, self.cfg.probe_interval - (time.perf_counter() - t0)))

    async def _stall_watch(self):
        while self.connected:
            await asyncio.sleep(0.25)
            if self.notify_count < 20 or not self.notify_iv or self.stalled_since is not None:
                continue
            thr = max(2.0, 10.0 * statistics.median(self.notify_iv))
            silent = time.perf_counter() - self.last_notify
            if silent > thr:
                self.stalled_since = self.last_notify
                self.log.log("link", "data_stall", duration_s=silent,
                             detail=f"link up but no notifications for >{thr:.1f}s")
                self.live.event("Data stall: notifications stopped", True)

    async def _battery_loop(self, client, char):
        while self.connected:
            try:
                b = await self._read(client, char)
                if b:
                    self.log.log("link", "battery", value=b[0], detail="battery level %")
                    self.live.battery = b[0]
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(self.cfg.battery_interval)

    async def _scan_connected(self):
        try:
            async with BleakScanner(detection_callback=self.on_adv):
                while self.connected:
                    await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.log.log("link", "scan_error", detail=f"scan while connected: {e}")

    # -------------------------------------------------------------- session
    def _pre_drop(self, t_dead):
        """Provisional live label; the report re-classifies with better retry detection."""
        if t_dead is None:
            if (self.t_disc or time.perf_counter()) - self.session_start < SETUP_DROP_S:
                return "setup (dropped while the connection was being set up)"
            return "unknown (no successful traffic this session)"
        win = [x for x in self.recent if x[0] <= t_dead]
        failed = sum(1 for x in win if x[1] is None and x[0] >= t_dead - PRE_DROP_WINDOW_S)
        last = [x for x in win if x[1] is not None][-10:]
        k1 = sum(1 for x in last if x[2] >= 0.6)
        k2 = sum(1 for x in last if x[2] >= 1.5)
        if failed:
            return f"degraded ({failed} failed read(s) before the link went silent)"
        if k2 >= 3 or (len(last) >= 5 and k1 >= 0.6 * len(last)):
            return f"degraded ({k1} of the last {len(last)} reads delayed)"
        return "abrupt (reads normal right up to the drop)"

    async def session(self, client, hold_s: float | None = None) -> str:
        """Hold a connection until it drops ('dropped') or time is up ('deadline').

        Time is up at the end of the stage, or after hold_s if that is sooner.
        """
        tasks = []
        hold_end = math.inf if hold_s is None else time.perf_counter() + hold_s
        try:
            try:
                if not self._info_done:
                    await self._read_device_info(client)
                    self._info_done = True
                self._log_conn_params(client, force=True)
                probe = self._pick_probe(client)
                if probe is not None and not self._probe_logged:
                    self.log.log("link", "probe_char", detail=f"{probe.uuid} ({probe.description})")
                    self._probe_logged = True
                if self.cfg.subscribe:
                    await self._subscribe(client)
                if probe is not None:
                    tasks.append(asyncio.create_task(self._probe_loop(client, probe)))
                tasks.append(asyncio.create_task(self._stall_watch()))
                batt = [c for c in self._chars(client)
                        if c.uuid.lower() == BATTERY_UUID and "read" in c.properties]
                if batt and (probe is None or probe.uuid.lower() != BATTERY_UUID):
                    tasks.append(asyncio.create_task(self._battery_loop(client, batt[0])))
                if self.cfg.scan_while_connected:
                    tasks.append(asyncio.create_task(self._scan_connected()))
            except SystemExit:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - often the link dropping mid-setup
                self.log.log("link", "setup_error", detail=f"{type(e).__name__}: {e}")

            next_cp = time.perf_counter() + 30
            while not self.disc_evt.is_set():
                now = time.perf_counter()
                if now - self.session_start >= SETUP_DROP_S:
                    self._start_timer()      # link is holding, but no read has been answered
                rem = min(hold_end, self.deadline if self.timing else math.inf) - now
                if rem <= 0:
                    return "deadline"
                try:
                    await asyncio.wait_for(self.disc_evt.wait(), timeout=min(1.0, rem))
                except asyncio.TimeoutError:
                    if not client.is_connected:
                        self._mark_disc()
                    elif time.perf_counter() > next_cp:
                        self._log_conn_params(client)
                        next_cp = time.perf_counter() + 30

            # ---- unplanned drop ----
            t_disc = self.t_disc or time.perf_counter()
            self.last_session_len = t_disc - self.session_start
            acts = [t for t in (self.last_probe_ok, self.last_notify) if t is not None]
            t_dead = max(acts) if acts else None
            silent = t_disc - t_dead if t_dead is not None else None
            pattern = self._pre_drop(t_dead)
            self.log.log("link", "disconnect", duration_s=self.last_session_len, detail=(
                f"pre_drop={pattern}; silent_before_drop="
                f"{'?' if silent is None else f'{silent:.2f}'}s; "
                f"notifications={self.notify_count}; adv_while_connected={self.adv_while_conn}"))
            self.live.drops += 1
            dur_s = (f"{self.last_session_len:.2f}s" if self.last_session_len < 10
                     else f"{self.last_session_len:.0f}s")
            self.live.alert(f"LINK DROPPED after {dur_s} "
                            f"(looks {pattern.split(' (')[0]}; report confirms)")
            self.awaiting_readvert = True
            self.last_disc_planned = False
            return "dropped"
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.connected:  # deadline reached or run cancelled: planned disconnect
                dur = time.perf_counter() - self.session_start
                self.connected = False
                self.live.set_connected(False)
                try:
                    await asyncio.wait_for(client.disconnect(), timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                self.t_disc = time.perf_counter()
                self.last_disc_planned = True
                self.awaiting_readvert = True        # healthy baseline for the re-advertise gap
                self.log.log("link", "disconnect_planned", duration_s=dur)

    # ---------------------------------------------------------------- modes
    async def run_continuous(self, duration: float):
        self._begin(duration)
        rapid = 0
        while time.perf_counter() < self.deadline:
            if not await self.scan(until_seen=True, duration=self.deadline - time.perf_counter()):
                break
            client = await self.connect()
            if client is None:
                await asyncio.sleep(min(1.0, max(0.0, self.deadline - time.perf_counter())))
                continue
            res = await self.session(client)
            if res != "dropped":
                break
            if self.last_session_len is not None and self.last_session_len < SETUP_DROP_S:
                rapid += 1
            elif self.last_session_len is not None and self.last_session_len > 10:
                rapid = 0
            if rapid == 3:
                self.log.log("link", "setup_drops", detail=(
                    "device drops the link straight after connecting. Causes: lost pairing/security "
                    "(re-pair in the OS), or the device resetting/stopping as soon as the link is used "
                    "(power, clock, firmware). Advert RSSI and the re-advertise gap help tell them apart"))
                self.live.event("Repeated drops during setup - pairing, or device resetting?", True)
            if rapid >= 3:
                delay = min(30.0, 2.0 ** (rapid - 2), max(0.0, self.deadline - time.perf_counter()))
                self.log.log("link", "backoff", duration_s=delay, detail="listening for adverts")
                await self.scan(until_seen=False, duration=delay)   # keeps re-advertise timing

    async def run_cycles(self, duration: float, connect_s: float, listen_s: float):
        self._begin(duration)
        n = 0
        while time.perf_counter() < self.deadline:
            n += 1
            self.live.cycle = n
            self.log.log("runner", "cycle_start", value=n)
            heard = await self.scan(until_seen=False,
                                    duration=min(listen_s, max(0.0, self.deadline - time.perf_counter())))
            if time.perf_counter() >= self.deadline:
                self.log.log("runner", "cycle_end", value=n, detail="stage ended during listen")
                break
            if not heard:
                heard = await self.scan(until_seen=True,
                                        duration=min(15.0, max(0.0, self.deadline - time.perf_counter())))
            if not heard:
                self.log.log("runner", "cycle_end", value=n, detail="device not heard")
                continue
            client = await self.connect()
            res = "connect_fail"
            if client is not None:
                res = await self.session(client, connect_s)
            self.log.log("runner", "cycle_end", value=n, detail=res)

    async def run_rssi(self, duration: float):
        await self.scan(until_seen=False, duration=duration)
