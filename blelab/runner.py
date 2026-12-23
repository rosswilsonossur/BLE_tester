"""Runs a test plan: session folder, metadata, stage sequencing, notes, report."""
from __future__ import annotations

import asyncio
import datetime as dt
import getpass
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time

from . import __version__
from . import ble as blemod
from .console import Display, LiveState
from .events import EventLog
from .plan import Plan


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", s).strip("-")[:40] or "session"


def bluetooth_adapters() -> list:
    """Best effort: Bluetooth adapter names and driver versions (Windows only)."""
    if sys.platform != "win32":
        return []
    cmd = ("Get-CimInstance Win32_PnPSignedDriver | Where-Object { $_.DeviceClass -eq 'Bluetooth' } | "
           "Select-Object DeviceName, DriverVersion, Manufacturer | ConvertTo-Json -Compress")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True,
                             text=True, timeout=15,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        data = json.loads(out) if out else []
        return data if isinstance(data, list) else [data]
    except Exception:  # noqa: BLE001
        return []


class StdinLines:
    """One background reader for stdin; lines arrive on an asyncio queue."""

    def __init__(self, loop):
        self.q: asyncio.Queue = asyncio.Queue()
        self.loop = loop
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        for line in sys.stdin:
            self.loop.call_soon_threadsafe(self.q.put_nowait, line.rstrip("\r\n"))
        self.loop.call_soon_threadsafe(self.q.put_nowait, None)  # EOF


class Session:
    def __init__(self, plan: Plan, plan_path: str, root: str):
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.dir = os.path.join(root, f"{stamp}_{_slug(plan.name)}")
        os.makedirs(self.dir, exist_ok=True)
        with open(os.path.join(self.dir, "plan.toml"), "w", encoding="utf-8") as f:
            f.write(plan.source_text)
        self.events_path = os.path.join(self.dir, "events.csv")
        self.meta_path = os.path.join(self.dir, "session.json")
        self.report_path = os.path.join(self.dir, "report.html")
        self.meta = {
            "session": os.path.basename(self.dir),
            "plan_name": plan.name,
            "plan_file": os.path.abspath(plan_path),
            "description": plan.description,
            "operator": plan.operator or getpass.getuser(),
            "started": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "ended": None,
            "completed": False,
            "target": {"name": plan.link.name, "address": plan.link.address},
            "settings": {
                "probe_interval_s": plan.link.probe_interval,
                "probe_timeout_s": plan.link.probe_timeout,
                "probe_characteristic": plan.link.probe_char or "auto",
                "subscribe": plan.link.subscribe,
                "scan_while_connected": plan.link.scan_while_connected,
                "alert_extra_events": plan.link.alert_extra_events,
            },
            "host": {
                "computer": platform.node(),
                "os": platform.platform(),
                "python": sys.version.split()[0],
                "bleak": _version("bleak"),
                "blelab": __version__,
                "bluetooth_adapters": [],
            },
            "device_info": {},
            "preferred_params": {},
            "conn_params": None,
            "stages": [],
        }
        self.save()

    def save(self):
        with open(self.meta_path, "w", encoding="utf-8") as f:
            json.dump(self.meta, f, indent=2)


def _version(pkg):
    try:
        from importlib.metadata import version
        return version(pkg)
    except Exception:  # noqa: BLE001
        return "unknown"


async def _host_watch(log, live):
    last = time.time()  # wall clock on purpose: monotonic clocks pause during sleep
    while True:
        await asyncio.sleep(1.0)
        now = time.time()
        if now - last > 5.0:
            log.log("runner", "host_stall", duration_s=now - last,
                    detail="laptop slept or process paused; ignore drops around here")
            live.event(f"Laptop paused for {now - last:.0f}s - results around here unreliable", True)
        last = now


async def _consume_notes(lines: StdinLines, log, live):
    while True:
        line = await lines.q.get()
        if line is None:
            return
        if line.strip():
            log.log("runner", "note", detail=line.strip())
            live.event(f"Note: {line.strip()}")


async def _ticker(display):
    while True:
        await asyncio.sleep(1.0)
        display.tick()


async def run_plan(plan: Plan, plan_path: str, *, root: str, wait: bool, use_rich: bool, ui=None) -> Session:
    """Run every stage. `ui` replaces the console: see gui.RunUI for the methods it needs."""
    sess = Session(plan, plan_path, root)
    log = EventLog(sess.events_path)
    live = LiveState(beep=plan.beep)
    display = ui if ui else Display(live, sess.meta["session"], use_rich=use_rich)
    if ui:
        ui.attach(sess, live)
    loop = asyncio.get_running_loop()
    engine = blemod.Engine(plan.link, log, live)
    engine.loop = loop
    lines = ui if ui else StdinLines(loop)
    bg = [asyncio.create_task(_host_watch(log, live)), asyncio.create_task(_ticker(display))]

    display.say(f"\n[bold]blelab {__version__}[/] - session [bold]{sess.meta['session']}[/]"
                if display.rich else f"\nblelab {__version__} - session {sess.meta['session']}")
    display.say(f"Folder: {os.path.abspath(sess.dir)}")
    if plan.description:
        display.say(plan.description)
    log.stage = ""
    log.log("runner", "session_start", detail=json.dumps({
        "plan": plan.name, "operator": sess.meta["operator"], "blelab": __version__}))
    sess.meta["host"]["bluetooth_adapters"] = await asyncio.to_thread(bluetooth_adapters)
    sess.save()

    total = len(plan.stages)
    try:
        for st in plan.stages:
            log.stage = st.label
            display.say("")
            head = f"Stage {st.index}/{total}: {st.name}  ({st.type}" + (
                f", {st.duration_s:g}s)" if st.type != "pause" else ")")
            display.say(f"[bold blue]{head}[/]" if display.rich else head)
            if st.instructions:
                display.say(st.instructions)
            if st.labels:
                display.say("Labels: " + ", ".join(f"{k}={v}" for k, v in st.labels.items()))
            if wait and (st.wait or st.type == "pause"):
                if ui:
                    ui.waiting(st)
                display.say("Press Enter to start" + (" (type a note first if you like)." if st.type != "pause" else "."))
                line = await lines.q.get()
                if line:
                    log.log("runner", "note", detail=line.strip())
            elif st.type == "pause" and not wait:
                await asyncio.sleep(st.duration_s or 0)

            log.log("runner", "stage_start", value=st.duration_s, detail=json.dumps(
                {"type": st.type, "labels": st.labels, "connect_s": st.connect_s, "listen_s": st.listen_s}))
            t0 = dt.datetime.now().astimezone().isoformat(timespec="seconds")
            if st.type != "pause":
                live.new_stage(st.label, st.type, st.duration_s)
                display.start_stage()
                notes = asyncio.create_task(_consume_notes(lines, log, live))
                try:
                    if st.type == "continuous":
                        job = engine.run_continuous(st.duration_s)
                    elif st.type == "cycle":
                        job = engine.run_cycles(st.duration_s, st.connect_s, st.listen_s)
                    else:
                        job = engine.run_rssi(st.duration_s)
                    try:
                        # generous guard: connecting comes before the timed part and can overrun its limit
                        guard = blemod.setup_limit(st.duration_s) + st.duration_s + plan.link.connect_timeout + 60
                        await asyncio.wait_for(job, timeout=guard)
                    except asyncio.TimeoutError:
                        log.log("runner", "stage_overrun", detail="stage stopped by guard timeout")
                finally:
                    notes.cancel()
                    await asyncio.gather(notes, return_exceptions=True)
                    display.stop_stage()
            log.log("runner", "stage_end")
            sess.meta["stages"].append({"label": st.label, "type": st.type, "duration_s": st.duration_s,
                                        "labels": st.labels, "started": t0})
            _sync_meta(sess, engine)
            sess.save()
        sess.meta["completed"] = True
    finally:
        log.stage = ""
        log.log("runner", "session_end", detail="completed" if sess.meta["completed"] else "stopped early")
        for t in bg:
            t.cancel()
        await asyncio.gather(*bg, return_exceptions=True)
        _sync_meta(sess, engine)
        sess.meta["ended"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        sess.save()
        log.close()
    return sess


def _sync_meta(sess: Session, engine):
    sess.meta["device_info"] = engine.device_info
    sess.meta["preferred_params"] = engine.preferred_params
    if engine.conn_params:
        ci, lat, to = engine.conn_params
        sess.meta["conn_params"] = {"interval_ms": ci, "peripheral_latency": lat,
                                    "supervision_timeout_ms": to}
