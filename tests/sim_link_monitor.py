"""Drive ble_link_monitor against a simulated peripheral.

Scenario (one per connection):
  1. RF-style drop: latency climbs and one probe times out, then the link dies.
     Device re-advertises as soon as the laptop notices.
  2. Reset-style drop: link dies abruptly, device silent for 2.0 s (reboot),
     laptop notices after a 1.0 s supervision timeout. Device advertises while
     the laptop still thinks it's connected (tests --scan-while-connected).
  3. Data stall: notifications stop for 3 s while probes keep working, then the
     run is stopped by the test (Ctrl+C equivalent).
"""
import asyncio
import os
import random
import tempfile
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ble_link_monitor as m  # noqa: E402

SUPERVISION = 1.0


class Dev:
    address = "AA:BB:CC:DD:EE:FF"
    name = "SimDevice"


class Adv:
    def __init__(self, rssi):
        self.rssi = rssi
        self.local_name = "SimDevice"


class Char:
    def __init__(self, uuid, props, desc):
        self.uuid, self.properties, self.description = uuid, props, desc


class Svc:
    def __init__(self, uuid, chars, desc):
        self.uuid, self.characteristics, self.description = uuid, chars, desc


SERVICES = [
    Svc("00001801-0000-1000-8000-00805f9b34fb",
        [Char("00002a05-0000-1000-8000-00805f9b34fb", ["indicate"], "Service Changed")],
        "Generic Attribute"),
    Svc("0000180a-0000-1000-8000-00805f9b34fb",
        [Char("00002a24-0000-1000-8000-00805f9b34fb", ["read"], "Model Number String")],
        "Device Information"),
    Svc("00001800-0000-1000-8000-00805f9b34fb",
        [Char("00002a04-0000-1000-8000-00805f9b34fb", ["read"], "Peripheral Preferred Connection Parameters")],
        "Generic Access Profile"),
    Svc("12345678-0000-1000-8000-00805f9b34fb",
        [Char("12345679-0000-1000-8000-00805f9b34fb", ["notify"], "Vendor stream")],
        "Vendor"),
]


class World:
    def __init__(self):
        self.session = 0
        self.dead = False          # link silently dead
        self.connected = False
        self.rebooting_until = 0.0
        self.adv_rssi = -55
        self.latency_s = 0.02
        self.hang_next_read = False
        self.notify_cb = None
        self.notify_paused = False
        self.client = None

    def advertising(self):
        if time.monotonic() < self.rebooting_until:
            return False
        # A real peripheral stops advertising while connected; after a reset it
        # advertises even though the laptop has not noticed the drop yet.
        return not self.connected or (self.dead and self.session == 2)

    async def notifier(self):
        while self.connected and not self.dead:
            if self.notify_cb and not self.notify_paused:
                self.notify_cb(None, bytearray(b"\x01"))
            await asyncio.sleep(0.05)

    async def kill(self, reboot_s=0.0):
        self.dead = True
        if reboot_s:
            self.rebooting_until = time.monotonic() + reboot_s
        await asyncio.sleep(SUPERVISION)
        self.connected = False
        self.client.cb(self.client)
        self.dead = False

    async def scenario(self):
        s = self.session
        if os.environ.get("SETUP_DROP"):
            s = 0
        asyncio.get_running_loop().create_task(self.notifier())
        if s == 1:
            await asyncio.sleep(2.0)
            self.latency_s = 0.4
            self.adv_rssi = -88
            self.hang_next_read = True
            await asyncio.sleep(1.5)
            await self.kill()
            self.latency_s = 0.02
        elif s == 2:
            self.adv_rssi = -50
            await asyncio.sleep(2.5)
            await self.kill(reboot_s=float(os.environ.get("REBOOT_S", "0.6")))
        elif s == 3:
            await asyncio.sleep(2.0)
            self.notify_paused = True
            await asyncio.sleep(3.0)
            self.notify_paused = False


world = World()


class FakeScanner:
    def __init__(self, detection_callback=None, **kw):
        self.cb = detection_callback
        self.task = None

    async def _run(self):
        while True:
            if world.advertising():
                self.cb(Dev(), Adv(world.adv_rssi + random.randint(-2, 2)))
            await asyncio.sleep(0.05)

    async def __aenter__(self):
        self.task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *exc):
        self.task.cancel()


class FakeClient:
    def __init__(self, device, disconnected_callback=None, timeout=10.0, **kw):
        self.cb = disconnected_callback
        self.services = SERVICES

    @property
    def is_connected(self):
        return world.connected

    async def connect(self):
        await asyncio.sleep(0.1)
        world.session += 1
        world.connected = True
        world.client = self
        asyncio.get_running_loop().create_task(world.scenario())

    async def disconnect(self):
        world.connected = False

    async def start_notify(self, char, cb):
        if char.uuid.startswith("00002a05"):
            raise RuntimeError("Service Changed should have been skipped")
        if os.environ.get("SETUP_DROP") and world.session <= 5:
            await asyncio.sleep(0.1)
            world.connected = False
            self.cb(self)
            await asyncio.sleep(0)
            raise RuntimeError("disconnected")
        world.notify_cb = cb

    async def read_gatt_char(self, char):
        if world.dead or world.hang_next_read:
            world.hang_next_read = False
            await asyncio.sleep(3600)
        await asyncio.sleep(world.latency_s * random.uniform(0.8, 1.2))
        if char.uuid.startswith("00002a04"):
            import struct
            return bytearray(struct.pack("<4H", 24, 40, 0, 400))  # 30-50 ms, lat 0, 4 s
        return bytearray(b"SIM")


m.BleakScanner = FakeScanner
m.BleakClient = FakeClient


async def main(log_path):
    args = m.build_parser().parse_args([
        "monitor", "--name", "SimDevice", "--log", log_path,
        "--probe-interval", "0.2", "--probe-timeout", "0.5",
        "--scan-while-connected", "--status-interval", "4",
    ])
    log = m.EventLog(log_path)
    try:
        await asyncio.wait_for(m.Monitor(args, log).run(), timeout=float(os.environ.get("SIM_T", "16")))
    except asyncio.TimeoutError:
        pass
    log.close()


if __name__ == "__main__":
    path = os.path.join(tempfile.gettempdir(), "ble_sim_log.csv")
    if os.path.exists(path):
        os.remove(path)
    asyncio.run(main(path))
    m.report(path, 250.0)
