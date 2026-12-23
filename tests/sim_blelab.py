"""End-to-end test of blelab against a simulated peripheral (no Bluetooth hardware needed).

The fake device answers reads on a 52.5 ms connection-event grid and injects a
known number of link-layer retries per read, so the analysis can be checked
against the truth. Scenarios:
  S01 continuous : RF-style drop (retries build up, then the link dies)
  S02 pause      : supply swap (skipped with --no-wait)
  S03 cycle      : connect 3 s / listen 1.5 s cycles
  S04 rssi       : adverts only
  S05 continuous : abrupt drop with a 1 s reboot
Run:  python tests/sim_blelab.py
Exit code 0 = all checks passed.
"""
import asyncio
import math
import os
import random
import re
import struct
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import blelab.ble as ble  # noqa: E402
from blelab import analysis  # noqa: E402
from blelab import report as rpt  # noqa: E402
from blelab.plan import load_plan  # noqa: E402
from blelab.runner import run_plan  # noqa: E402

CI = 0.0525
SCALE = float(os.environ.get("SCALE", "1"))  # stretch durations for slow probe intervals
random.seed(7)


class Char:
    def __init__(self, u, props, desc, handle):
        self.uuid, self.properties, self.description, self.handle = ble.full_uuid(u), props, desc, handle


class Svc:
    def __init__(self, u, chars, desc):
        self.uuid, self.characteristics, self.description = ble.full_uuid(u), chars, desc


SERVICES = [
    Svc("1800", [Char("2a00", ["read"], "Device Name", 3),
                 Char("2a04", ["read"], "Peripheral Preferred Connection Parameters", 5)], "Generic Access"),
    Svc("1801", [Char("2a05", ["indicate"], "Service Changed", 8)], "Generic Attribute"),
    Svc("180a", [Char("2a29", ["read"], "Manufacturer", 12), Char("2a24", ["read"], "Model", 14),
                 Char("2a25", ["read"], "Serial", 16), Char("2a26", ["read"], "Firmware", 18)], "Device Information"),
    Svc("180f", [Char("2a19", ["read", "notify"], "Battery Level", 22)], "Battery"),
    Svc("12345678-0000-1000-8000-00805f9b34fb",
        [Char("12345679-0000-1000-8000-00805f9b34fb", ["notify"], "Vendor stream", 30)], "Vendor"),
]
VALUES = {"2a29": b"Simco", "2a24": b"BT-SIM", "2a25": b"BTSIM0001", "2a26": b"1.2.3",
          "2a19": bytes([87]), "2a04": struct.pack("<4H", 15, 45, 0, 42)}


class World:
    def __init__(self):
        self.connected = False
        self.dead = False
        self.reboot_until = 0.0
        self.phase = time.perf_counter()
        self.p_retry = (0.10, 0.02, 0.005)  # P(1), P(2), P(3) extra events
        self.client = None
        self.notify_cbs = []
        self.injected = []      # per connection: list of injected extras, in read order
        self.connections = 0
        self.stage = 0
        self.rssi = -70

    def advertising(self):
        return (not self.connected) and time.perf_counter() >= self.reboot_until

    def extras(self):
        r = random.random()
        p1, p2, p3 = self.p_retry
        if r < p3:
            return 3
        if r < p3 + p2:
            return 2
        if r < p3 + p2 + p1:
            return 1
        return 0

    async def kill(self, reboot_s=0.0):
        self.dead = True
        if reboot_s:
            self.reboot_until = time.perf_counter() + reboot_s
        await asyncio.sleep(0.42)            # supervision timeout
        self.connected = False
        self.dead = False
        cb = self.client.cb
        cb(self.client)

    async def scenario(self, n):
        await asyncio.sleep(0.05)
        if n == 1:                     # S01: degrade then die
            await asyncio.sleep(3.0 * SCALE)
            self.p_retry = (0.5, 0.25, 0.1)
            self.rssi = -88
            await asyncio.sleep(4.0 * SCALE)
            await self.kill()
            self.p_retry = (0.10, 0.02, 0.005)
            self.rssi = -70
        elif self.stage == 5 and not getattr(self, "s5_done", False):
            self.s5_done = True
            await asyncio.sleep(2.5 * SCALE)
            await self.kill(reboot_s=1.0)

    async def notifier(self):
        while self.connected:
            if not self.dead:
                for c in list(self.notify_cbs):
                    c(None, bytearray(b"\x01"))
            await asyncio.sleep(0.1)


world = World()


class Dev:
    address = "AA:BB:CC:00:00:01"
    name = "BT-SIM"


class Adv:
    def __init__(self, rssi):
        self.rssi, self.local_name, self.tx_power = rssi, "BT-SIM", None


ADV_RNG = random.Random(11)


class FakeScanner:
    def __init__(self, detection_callback=None, **kw):
        self.cb = detection_callback

    async def _run(self):
        while True:
            if world.advertising() and ADV_RNG.random() < 0.5:   # laptop hears ~50%
                self.cb(Dev(), Adv(world.rssi + ADV_RNG.randint(-4, 4)))
                await asyncio.sleep(0.002)
                self.cb(Dev(), Adv(world.rssi))                  # scan response duplicate
            await asyncio.sleep(0.105)

    async def __aenter__(self):
        self.t = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *e):
        self.t.cancel()


class FakeClient:
    def __init__(self, dev, disconnected_callback=None, timeout=10.0, **kw):
        self.cb = disconnected_callback
        self.services = SERVICES

    @property
    def is_connected(self):
        return world.connected and world.client is self

    async def connect(self):
        if not world.advertising():
            await asyncio.sleep(0.2)
            raise TimeoutError("device not advertising")
        await asyncio.sleep(0.15)
        world.connected, world.client, world.dead = True, self, False
        world.connections += 1
        world.injected.append([])
        world.notify_cbs = []
        loop = asyncio.get_running_loop()
        loop.create_task(world.notifier())
        loop.create_task(world.scenario(world.connections))

    async def disconnect(self):
        world.connected = False

    async def start_notify(self, c, cb):
        world.notify_cbs.append(cb)

    async def read_gatt_char(self, c):
        u = c.uuid[4:8]
        if world.dead or not world.connected:
            await asyncio.sleep(3600)
        if u != "2a00":
            await asyncio.sleep(0.06)
            return bytearray(VALUES.get(u, b"x"))
        now = time.perf_counter()
        k = world.extras()
        world.injected[-1].append(k)
        nxt = world.phase + math.ceil((now - world.phase) / CI) * CI
        done = nxt + CI * (1 + k) + random.uniform(0.003, 0.006)
        await asyncio.sleep(max(0.0, done - time.perf_counter()))
        if world.dead:
            await asyncio.sleep(3600)
        return bytearray(b"BT-SIM")


ble.BleakScanner = FakeScanner
ble.BleakClient = FakeClient
ble.Engine._win_conn_params = lambda self, client: (52.5, 0, 420.0)   # as Windows 11 reports


PLAN_T = """
name = "sim-test"
description = "Simulated device end-to-end test"
[device]
name = "BT-SIM"
[probe]
interval_s = {interval}
timeout_s = 1.0
[alerts]
stall_extra_events = 3
beep = false
[[stage]]
name = "continuous RF drop"
type = "continuous"
duration_s = 12
labels = { supply = "mains" }
[[stage]]
name = "swap supply"
type = "pause"
[[stage]]
name = "cycling"
type = "cycle"
duration_s = 14
connect_s = 3
listen_s = 1.5
labels = { supply = "battery" }
[[stage]]
name = "adverts only"
type = "rssi"
duration_s = 4
[[stage]]
name = "continuous reset"
type = "continuous"
duration_s = 8
"""


def main():
    tmp = tempfile.mkdtemp(prefix="blelab_sim_")
    plan_path = os.path.join(tmp, "plan.toml")
    interval = float(os.environ.get("PROBE_INTERVAL", "0.3"))
    with open(plan_path, "w") as f:
        txt = PLAN_T.replace("{interval}", str(interval))
        txt = re.sub(r"(duration_s|connect_s|listen_s) = ([\d.]+)",
                     lambda m: f"{m.group(1)} = {float(m.group(2)) * SCALE:g}", txt)
        f.write(txt)
    plan = load_plan(plan_path)

    async def go():
        orig = ble.Engine.__init__

        def tracking_init(self, *a, **k):
            orig(self, *a, **k)
            world.engine = self
        ble.Engine.__init__ = tracking_init
        # mark stage numbers for scenarios
        async def stage_watch():
            while True:
                lab = getattr(world, "engine", None) and world.engine.log.stage
                if lab:
                    world.stage = int(lab[1:3])
                await asyncio.sleep(0.05)
        t = asyncio.create_task(stage_watch())
        sess = await run_plan(plan, plan_path, root=tmp, wait=bool(os.environ.get("WAIT")),
                              use_rich=bool(os.environ.get("USE_RICH")))
        t.cancel()
        return sess

    sess = asyncio.run(go())
    ds = analysis.load([sess.dir])
    stages = analysis.analyse(ds)
    print(analysis.summary_text(ds, stages))
    html = rpt.build(ds, stages)
    out = os.path.join(sess.dir, "report.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)

    # ---------------- checks
    fails = []

    def check(cond, msg):
        print(("PASS " if cond else "FAIL ") + msg)
        if not cond:
            fails.append(msg)

    by = {s.label[:3]: s for s in stages}
    check(set(by) == {"S01", "S03", "S04", "S05"}, "data stages present (pause stage has no data)")
    s1, s3, s4, s5 = by.get("S01"), by.get("S03"), by.get("S04"), by.get("S05")
    check(len(s1.drops) == 1 and s1.drops[0]["kind"] == "degraded", "S01: one drop, classified degraded")
    check(len(s5.drops) == 1 and s5.drops[0]["kind"] == "abrupt", "S05: one drop, classified abrupt")
    rv = s5.drops[0]["readvertise_s"] if s5.drops else None
    check(rv is not None and 0.3 < rv < 1.2, f"S05: re-advertise gap reflects the 1 s reboot ({rv})")
    check(s3.planned >= 2 and len(s3.drops) == 0, f"S03: planned disconnects counted, not drops ({s3.planned})")
    check(len(s3.cycles) >= 2 and all(c["rssi_median"] is not None for c in s3.cycles if c["connected"]),
          f"S03: cycles have RSSI from the listen window ({len(s3.cycles)} cycles)")
    check(s4.reads == 0 and len(s4.adv) > 5, f"S04: adverts only ({len(s4.adv)} adverts)")
    check(abs((s1.grid_ms or 0) - 52.5) < 0.01 and abs((s1.limit_events or 0) - 8) < 0.01,
          "grid 52.5 ms and limit 8 events from link parameters")
    info = [r for r in ds.rows if r.event == "device_info"]
    check(bool(info) and "serial=BTSIM0001" in info[0].detail, "device info logged (serial, firmware)")
    check(any(r.event == "battery" for r in ds.rows), "battery level logged")
    check(any(r.event == "preferred_params" and "supervision_timeout=420" in r.detail for r in ds.rows),
          "preferred connection parameters decoded")
    check(not any(r.event == "subscribe_fail" and "2a05" in r.detail for r in ds.rows),
          "Service Changed not subscribed")

    # detection accuracy against injected retries (clean connections only)
    tp = fp = fn = exact = n = 0
    runs = analysis.connection_runs(ds.rows)
    for run, inj in zip(runs, world.injected):
        reads = [r for r in run if r.event == "probe"]
        for r, k in list(zip(reads, inj))[analysis.SETTLE_READS:]:
            n += 1
            if r.k >= 1 and k >= 1:
                tp += 1
            elif r.k >= 1:
                fp += 1
            elif k >= 1:
                fn += 1
            exact += (r.k == k)
    recall = tp / (tp + fn) if tp + fn else 1.0
    precision = tp / (tp + fp) if tp + fp else 1.0
    print(f"retry detection over {n} reads: recall {recall:.2f}, precision {precision:.2f}, "
          f"exact k {exact / n:.2f}")
    check(recall >= 0.85 and precision >= 0.85, "delayed-read detection recall and precision >= 0.85")
    check("Compare by label" in html and "By supply" in html and "supply = battery" in html,
          "report has the compare-by-label section for the supply label")
    groups = rpt.compare_groups(stages)
    check(list(groups.get("supply", {})) == ["mains", "battery"], "stages grouped by supply label")
    check(os.path.getsize(out) > 5000, f"report written: {out}")
    print("\nALL CHECKS PASSED" if not fails else f"\n{len(fails)} CHECK(S) FAILED")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
