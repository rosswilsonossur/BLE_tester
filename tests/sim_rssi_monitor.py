import asyncio, random, sys, time, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ble_rssi_monitor as m

class D: address = "AA:BB:CC:DD:EE:FF"; name = "MY-DEVICE"
class A:
    def __init__(s, r): s.rssi, s.local_name, s.tx_power = r, "MY-DEVICE", None
state = {"base": -60, "on": True}
class FakeScanner:
    def __init__(s, detection_callback=None, **kw): s.cb = detection_callback
    async def _run(s):
        while True:
            if state["on"]:
                s.cb(D(), A(state["base"] + random.randint(-6, 6)))
            await asyncio.sleep(0.1)
    async def __aenter__(s): s.t = asyncio.create_task(s._run()); return s
    async def __aexit__(s, *e): s.t.cancel()
m.BleakScanner = FakeScanner

async def scenario(mon):
    await asyncio.sleep(4); mon._marker("worn")
    state["base"] = -80
    await asyncio.sleep(3); state["on"] = False
    await asyncio.sleep(4); state["on"] = True
    await asyncio.sleep(2); mon._marker("3m"); state["base"] = -88
    await asyncio.sleep(3)

async def main(path):
    a = m.argparse.Namespace(name="MY-DEVICE", address=None, window=3.0, gap=None, passive=False)
    log = m.Log(path); mon = m.RssiMonitor(a, log)
    task = asyncio.create_task(mon.run())
    await scenario(mon); task.cancel()
    try: await task
    except asyncio.CancelledError: pass
    log.close()

import tempfile
p = os.path.join(tempfile.gettempdir(), "rssi_sim.csv")
if os.path.exists(p): os.remove(p)
asyncio.run(main(p)); m.report(p)
