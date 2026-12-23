"""Test the desktop app against the simulated device (no Bluetooth or sniffer needed; opens a window briefly).

Run:  python tests/test_app.py
"""
import asyncio
import json
import os
import pathlib
import shutil
import struct
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..")]
TMP = tempfile.mkdtemp(prefix="blelab_app_")
os.environ["BLELAB_CONFIG"] = os.path.join(TMP, "cfg.json")

import sim_blelab as sim  # noqa: E402  (installs the fake Bluetooth in blelab.ble)
from blelab import analysis, gui, runner, sniffer  # noqa: E402
from blelab.plan import load_plan  # noqa: E402
from blelab.verdict import verdict  # noqa: E402
from blelab.wizard import to_toml  # noqa: E402

DEV, AA1, AA2 = "aa:bb:cc:00:00:01", "0x11111111", "0x22222222"
ADV = sniffer.ADV_ACCESS_ADDRESS


def row(t, aa, pdu="", addr="", new="", direction="", crc="True"):
    return "\t".join([str(t), aa, pdu, addr, new, direction, crc])


def stage(**kw):
    base = dict(type="continuous", drops=[], setup_drops=0, connect_fail=0, connects=1, attempts=1, reads=100,
                failed=0, multi=0, adv=[-60], host_stalls=0, setup_s=None)
    return SimpleNamespace(**{**base, **kw})


def test_capture():
    lines = [
        row(1, ADV, "0x00", DEV), row(1, ADV, "0x00", DEV, crc="False"), row(1, ADV, "0x00", "00:00:00:00:00:09"),
        row(10.2, ADV, "0x05", DEV, AA1), row(10.3, AA1, direction="True"), row(10.4, AA1, direction="True"),
        row(20.2, ADV, "0x05", DEV, AA2), row(20.3, AA2, direction="True"), row(20.3, AA2, direction="False", crc="False"),
        row(20.4, AA2, direction="True"), row(21, "0x99999999", direction="True"), "damaged line",
    ]
    adverts, conns = sniffer.parse_packets(lines, DEV.upper())
    assert adverts == 1
    assert [(c.outcome, c.laptop, c.device, c.unanswered_tail) for c in conns] == [
        ("no_reply", 2, 0, 2), ("replied", 2, 1, 1)]
    attempts = [{"start": 9.0, "end": 10.1, "result": "dropped"}, {"start": 15.0, "end": 16.0, "result": "ok"},
                {"start": 19.0, "end": 30.0, "result": "ok"}]
    assert [r["air"] for r in sniffer.match(attempts, conns)] == ["no_reply", "not_captured", "replied"]


def test_backlog():
    path = pathlib.Path(TMP) / "backlog.pcap"
    header = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 272)

    def packets(times):
        return b"".join(struct.pack("<4I", t, 0, 3, 3) + bytes([t % 256] * 3) for t in times)
    path.write_bytes(header + packets([100, 101, 900]) + packets([101, 102]))
    assert sniffer.drop_backlog(path) == 3
    assert path.read_bytes() == header + packets([101, 102])
    assert sniffer.drop_backlog(path) == 0
    assert path.read_bytes() == header + packets([101, 102])


def test_sniffer_status():
    def listing(product, ports):
        return json.dumps({"devices": [{"usb": {"product": product}, "serialPorts": ports}]})
    two = [{"comName": "COM18", "vcom": 1}, {"comName": "COM17", "vcom": 0}]
    assert sniffer.parse_devices(listing("nRF Sniffer for Bluetooth LE", two)).port == "COM18"
    assert "firmware" in sniffer.parse_devices(listing("Open DFU Bootloader", two[:1])).text
    assert not sniffer.parse_devices("").ready


def test_verdicts():
    assert verdict([stage()]).level == "good"
    assert verdict([stage(setup_drops=1)]).level == "bad"
    assert verdict([stage(connect_fail=1)]).level == "bad"
    assert verdict([stage(multi=5)]).level == "warn"
    assert verdict([stage(reads=5)]).level == "unknown"
    assert verdict([stage(connects=0, reads=0)]).level == "unknown"
    assert verdict([stage(type="rssi", adv=[])]).level == "bad"
    assert verdict([stage(type="rssi", adv=[-95])]).level == "warn"
    assert any("150 seconds" in p for p in verdict([stage(connect_fail=1)], silent_s=150.0).points)
    sniff = {"adverts": 3, "attempts": [{"air": "no_reply", "result": "dropped"}, {"air": "no_reply", "result": "ok"}]}
    assert any("In 1 of the failures" in p for p in verdict([stage(setup_drops=1)], sniff).points)


def test_plans():
    device = gui.Device("A", "Same")
    assert gui.target_for(device, [device]) == {"name": "Same"}
    assert gui.target_for(device, [device, gui.Device("B", "Same")]) == {"address": "A"}
    path = os.path.join(TMP, "plan.toml")
    for kind, types in (("continuous", ["continuous"]), ("cycle", ["cycle"]), ("rssi", ["rssi"]),
                        ("compare", ["pause", "continuous"] * 4)):
        pathlib.Path(path).write_text(to_toml(gui.make_plan(kind, {"name": 'Odd "name"'}, 60, "x", "mains", "battery")),
                                      encoding="utf-8")
        plan = load_plan(path)
        assert [s.type for s in plan.stages] == types
        assert plan.link.name == 'Odd "name"'
        assert all(s.wait == (s.type == "pause") for s in plan.stages)
    try:
        gui.make_plan("compare", {}, 60, a="same", b="Same")
    except ValueError:
        pass
    else:
        raise AssertionError("identical conditions accepted")


def run_stage(kind, silent_s, seconds):
    """Run one stage against a device that stays silent for the first silent_s seconds."""
    path = os.path.join(TMP, "timer.toml")
    plan = gui.make_plan(kind, {"name": sim.Dev.name}, seconds)
    plan["stages"][0].update({"connect_s": 1.0, "listen_s": 0.3} if kind == "cycle" else {})
    pathlib.Path(path).write_text(to_toml(plan), encoding="utf-8")
    sim.world.connections = 1  # the simulated device drops its first connection
    sim.world.reboot_until = time.perf_counter() + silent_s
    with patch.object(runner, "bluetooth_adapters", return_value=[]):
        sess = asyncio.run(runner.run_plan(load_plan(path), path, root=os.path.join(TMP, "timer"), wait=False,
                                           use_rich=False))
    sim.world.reboot_until, sim.world.connections, sim.world.connected = 0.0, 0, False
    shutil.rmtree(sess.dir + "_done", ignore_errors=True)
    os.rename(sess.dir, sess.dir + "_done")
    return analysis.analyse(analysis.load([sess.dir + "_done"]))[0]


def test_timer():
    for kind in ("continuous", "cycle"):
        s = run_stage(kind, silent_s=5, seconds=4)
        assert s.setup_s >= 5, f"{kind}: setup {s.setup_s}"
        assert 3.8 < s.test_s < 5, f"{kind}: tested for {s.test_s}"
        assert s.connects >= (2 if kind == "cycle" else 1), kind
        assert kind == "cycle" or s.up_pct > 95
    with patch.object(sim.ble, "SETUP_LIMIT_S", 3.0):
        s = run_stage("continuous", silent_s=60, seconds=1)
    assert s.setup_s is None and 2.8 < s.duration_s < 4, "a silent device must not run for ever"


def pump(app, until, timeout):
    end = time.monotonic() + timeout
    while not until():
        assert time.monotonic() < end, f"timed out on page {app.current!r}: {app.run_status.cget('text')}"
        app.update()
        time.sleep(0.02)


def test_window():
    gui.SESSIONS = pathlib.Path(TMP) / "sessions"
    sim.Dev.details = None
    warnings = []
    with patch("bleak.BleakScanner", sim.FakeScanner), \
            patch.object(sniffer, "status", return_value=sniffer.Status(False, "Sniffer not plugged in")), \
            patch.object(gui.messagebox, "showwarning", side_effect=lambda _t, m: warnings.append(m)):
        app = gui.App()
        assert app.start_btn.instate(["disabled"]), "Start must wait for a device"
        pump(app, lambda: app.tree.get_children(), 10)
        app.tree.selection_set(sim.Dev.address)
        app.kind.set("compare")
        app.duration.set("10s")
        app.pairs.set("1")
        app.start()
        pump(app, lambda: app.paused, 40)
        app._continue()
        pump(app, lambda: app.live and app.live.reads > 2, 20)
        app.note.set("moved it")
        app._add_note()
        pump(app, lambda: app.paused, 40)
        app.stop()
        pump(app, lambda: app.current == "result", 20)
        assert (app.result.folder / "report.html").exists()
        assert "moved it" in (app.result.folder / "events.csv").read_text(encoding="utf-8")
        assert any("stopped early" in p for p in app.result.verdict.points)
        app.show_history()
        assert len(app.hist.get_children()) == 1

        # a device that disappears must not start a test
        gui.FIND_S = 1.0
        request = app.last_request
        request.name = "Gone"
        app.begin(request)
        pump(app, lambda: app.current == "setup", 10)
        assert warnings and "not heard" in warnings[-1]
        assert len(list(gui.SESSIONS.iterdir())) == 1
        app.on_close()
    asyncio.run_coroutine_threadsafe(asyncio.sleep(0), app.worker.loop).result(5)


if __name__ == "__main__":
    try:
        for test in (test_capture, test_backlog, test_sniffer_status, test_verdicts, test_plans, test_timer, test_window):
            test()
            print("PASS", test.__name__, flush=True)
        print("\nALL CHECKS PASSED")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
