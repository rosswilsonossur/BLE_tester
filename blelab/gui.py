"""Desktop app: pick a device, pick a test, press Start.

    python -m blelab app      (or double-click "Start BLE Tester.bat")

Bluetooth work runs on one background thread (Worker); the window polls its queue.
"""
from __future__ import annotations

import asyncio
import csv
import dataclasses
import glob
import json
import os
import pathlib
import queue
import subprocess
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import messagebox, ttk

from . import __version__, analysis, report, sniffer
from .plan import load_plan
from .runner import run_plan
from .verdict import Verdict, verdict
from .wizard import _stage, fmt_duration, load_cfg, parse_duration, save_cfg, to_toml

ROOT = pathlib.Path(__file__).resolve().parent.parent
SESSIONS = ROOT / "sessions"
FIND_S = 90.0       # the laptop can go over 30 s without hearing a nearby device
STALE_S = 90.0
CYCLE_CONNECT_S, CYCLE_LISTEN_S = 8.0, 4.0

KINDS = [
    ("continuous", "Connection check", "Connects and stays connected. Finds drops and slow responses."),
    ("cycle", "Repeated connections", "Connects and disconnects over and over. Finds trouble connecting."),
    ("compare", "Compare two conditions", "Alternates between two set-ups, such as mains and battery."),
    ("rssi", "Signal check", "Listens without connecting. Measures signal strength."),
]


# ------------------------------------------------------------ test set-up
@dataclasses.dataclass
class Device:
    address: str
    name: str = ""
    rssi: int = -127
    seen: float = 0.0


@dataclasses.dataclass
class Request:
    plan: dict
    title: str
    name: str | None
    address: str | None
    record: bool


def target_for(device, devices):
    """Use the name when it is unique, because some devices change address."""
    same = [d for d in devices if d.name == device.name]
    if device.name and len(same) == 1:
        return {"name": device.name}
    return {"address": device.address}


def make_plan(kind, device, duration, condition="", a="", b="", pairs=2):
    condition = condition.strip() or "not given"
    if kind == "compare":
        a, b = a.strip(), b.strip()
        if not a or not b or a.casefold() == b.casefold():
            raise ValueError("Enter two different conditions to compare.")
        stages = []
        for i in range(pairs):
            for this in (a, b):
                stages.append(_stage(f"set up {this}", "pause", 0,
                                     f"Set the device up for: {this}. Keep it in the same position, "
                                     "then press Continue."))
                stages.append(_stage(f"{this} ({i + 1})", "continuous", duration, "", {"condition": this}, wait=False))
        name, description = "compare", f"{a} vs {b}"
    elif kind == "cycle":
        name, description = "repeated-connections", f"Repeated connections: {condition}"
        stages = [_stage("repeated connections", "cycle", duration, "", {"condition": condition}, wait=False,
                         connect_s=CYCLE_CONNECT_S, listen_s=CYCLE_LISTEN_S)]
    else:
        name = "connection-check" if kind == "continuous" else "signal-check"
        label = "connection check" if kind == "continuous" else "signal check"
        description = f"{label.capitalize()}: {condition}"
        stages = [_stage(label, kind, duration, "", {"condition": condition}, wait=False)]
    return {"name": name, "description": description, "device": device, "stages": stages}


# ----------------------------------------------------------------- results
@dataclasses.dataclass
class Result:
    folder: pathlib.Path
    title: str
    verdict: Verdict
    capture: pathlib.Path | None


def build_result(folder) -> Result:
    """Write the session's report and summarise it."""
    folder = pathlib.Path(folder)
    ds = analysis.load([str(folder)])
    stages = analysis.analyse(ds)
    meta = ds.meta or {}
    (folder / "report.html").write_text(report.build(ds, stages), encoding="utf-8")
    with open(folder / "events.csv", newline="", encoding="utf-8") as f:
        silent = max((float(r["duration_s"]) for r in csv.DictReader(f) if r["event"] == "searching"), default=0.0)
    target = meta.get("target", {})
    capture = folder / "capture.pcap"
    return Result(folder, f"{target.get('name') or target.get('address') or ''} - {meta.get('description', '')}",
                  verdict(stages, meta.get("sniffer"), meta.get("completed", True), silent),
                  capture if capture.exists() else None)


def store_sniffer(folder, data):
    path = pathlib.Path(folder) / "session.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    meta["sniffer"] = data
    path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


# ------------------------------------------------------------------ worker
class RunUI:
    """Stands in for the console display and keyboard while a plan runs."""
    rich = False

    def __init__(self, emit):
        self.emit = emit
        self.q = asyncio.Queue()   # notes, and "" for Continue
        self.session = None

    def attach(self, sess, live):
        self.session = sess
        self.emit("live", live)

    def waiting(self, stage):
        while not self.q.empty():
            self.q.get_nowait()
        self.emit("waiting", stage.instructions)

    def start_stage(self):
        self.emit("stage", None)

    def stop_stage(self):
        self.emit("stage_end", None)

    def say(self, *_a, **_k):
        pass

    def tick(self):
        pass


def friendly_error(e):
    text = str(e)
    if "not powered on" in text or "POWERED_OFF" in text:
        return "Bluetooth is switched off. Turn it on in Windows Settings > Bluetooth & devices."
    return f"Bluetooth problem: {text or type(e).__name__}"


def address_type(device):
    """'public' or 'random': the sniffer cannot follow a device without the right one."""
    raw = getattr(device.details, "adv", None) or getattr(device.details, "scan", None)
    kind = getattr(raw, "bluetooth_address_type", None)
    return "public" if kind is not None and int(kind) == 0 else "random"


class Worker:
    def __init__(self):
        self.events = queue.Queue()
        self.devices: dict[str, Device] = {}
        self.loop = asyncio.new_event_loop()
        self.job = None
        self.ui = None
        self.capture = None
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def emit(self, kind, data=None):
        self.events.put((kind, data))

    # called from the window
    def scan(self):
        self._start(self._scan())

    def run(self, request):
        self._start(self._run(request))

    def stop(self):
        self.loop.call_soon_threadsafe(lambda: self.job and self.job.cancel())

    def send(self, line):
        self.loop.call_soon_threadsafe(lambda: self.ui and self.ui.q.put_nowait(line))

    def _start(self, coro):
        async def replace():
            if self.job and not self.job.done():
                self.job.cancel()
                await asyncio.gather(self.job, return_exceptions=True)
            self.job = asyncio.create_task(coro)
        asyncio.run_coroutine_threadsafe(replace(), self.loop)

    # Bluetooth thread
    async def _scan(self):
        from bleak import BleakScanner

        def heard(d, adv):
            dev = self.devices.setdefault(d.address, Device(d.address))
            dev.name = adv.local_name or d.name or dev.name
            dev.rssi, dev.seen = adv.rssi, time.monotonic()
        while True:
            try:
                async with BleakScanner(detection_callback=heard):
                    self.emit("bluetooth", None)
                    while True:
                        await asyncio.sleep(1)
            except Exception as e:  # noqa: BLE001 - radio off or reset: keep trying
                self.emit("bluetooth", friendly_error(e))
                await asyncio.sleep(3)

    async def _find(self, request):
        """Confirm the device is advertising now, and get its current address."""
        from bleak import BleakScanner
        found, hit = [], asyncio.Event()

        def heard(d, adv):
            ok = (d.address.upper() == request.address.upper() if request.address
                  else (adv.local_name or d.name) == request.name)
            if ok and not found:
                found.append(d)
                hit.set()
        async with BleakScanner(detection_callback=heard):
            try:
                await asyncio.wait_for(hit.wait(), FIND_S)
            except asyncio.TimeoutError:
                return None
        return found[0]

    async def _run(self, request):
        ui = self.ui = RunUI(self.emit)
        capture, sniff, address, plan_path = None, None, None, None
        try:
            try:
                self.emit("phase", f"Looking for the device (up to {FIND_S:.0f} seconds)...")
                device = await self._find(request)
                if device is None:
                    self.emit("failed", f"The device was not heard for {FIND_S:.0f} seconds, so the test did not start.\n\n"
                                        "Check that it is switched on, nearby and not connected to a phone.")
                    return
                address = device.address
                if request.record:
                    self.emit("phase", "Starting the sniffer...")
                    capture, problem = await self._start_capture(address, address_type(device))
                    if problem:
                        sniff = {"error": problem}
                fd, plan_path = tempfile.mkstemp(prefix="blelab_plan_", suffix=".toml")
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(to_toml(request.plan))
                self.emit("phase", "Preparing the test...")
                await run_plan(load_plan(plan_path), plan_path, root=str(SESSIONS), wait=True, use_rich=False, ui=ui)
            except asyncio.CancelledError:
                if ui.session is None:
                    self.emit("cancelled")
                    return
            self.emit("phase", "Working out the result...")
            folder = ui.session.dir
            if capture:
                sniff = await asyncio.to_thread(self._finish_capture, capture, folder, address)
            if sniff:
                store_sniffer(folder, sniff)
            self.emit("result", await asyncio.to_thread(build_result, folder))
        except Exception as e:  # noqa: BLE001 - always hand control back to the window
            where = f"\n\nThe recorded data is in:\n{ui.session.dir}" if ui.session else ""
            self.emit("failed", friendly_error(e) + where)
        finally:
            self.ui = None
            if capture:
                capture.stop()
                if os.path.dirname(capture.path) == tempfile.gettempdir():
                    capture.discard()
            self.capture = None
            if plan_path:
                os.remove(plan_path)

    async def _start_capture(self, address, kind):
        state = await asyncio.to_thread(sniffer.status)
        if not state.ready:
            return None, f"Not recorded: {state.text.lower()}."
        capture = self.capture = sniffer.Capture(state.port, address, kind)
        try:
            started = await asyncio.to_thread(capture.start)
        except BaseException:
            capture.stop()
            capture.discard()
            raise
        if started:
            return capture, None
        capture.stop()
        capture.discard()
        return None, "Not recorded: the sniffer did not start. Unplug it, plug it back in and try again."

    @staticmethod
    def _finish_capture(capture, folder, address):
        alive = capture.running
        capture.stop()
        try:
            capture.move_to(os.path.join(folder, "capture.pcap"))
            sniffer.drop_backlog(capture.path)
            data = sniffer.analyse(capture.path, os.path.join(folder, "events.csv"), address)
        except Exception as e:  # noqa: BLE001 - the laptop-side result is still valid
            return {"error": f"The recording could not be read: {e}"}
        if not data["adverts"] and all(r["air"] == "not_captured" for r in data["attempts"]):
            return {"error": "The recording contains nothing from this device, so it cannot explain the result."}
        if not alive:
            return {"error": "The sniffer stopped before the test ended, so the recording is incomplete."}
        return data


# ------------------------------------------------------------------ window
BG, CARD, INK, DIM, LINE, ACCENT = "#f3f5f7", "#ffffff", "#1b2430", "#5a6676", "#d5dbe2", "#0b5cad"
LEVELS = {"good": ("#e3f4e8", "#17663a", "OK"), "warn": ("#fdf1d8", "#7a4d00", "CHECK"),
          "bad": ("#fbe4e2", "#a02018", "PROBLEM"), "unknown": ("#e7ebf0", "#3d4a5c", "NO RESULT")}


class App(tk.Tk):
    def __init__(self, worker=None):
        super().__init__()
        self.worker = worker or Worker()
        self.cfg = load_cfg()
        self.live = None
        self.sniffer_state = None
        self.last_request = None
        self.closing = False
        self.busy = False
        self.paused = False
        self.current = None
        self.title("BLE Tester")
        self.k = self.winfo_fpixels("1i") / 96
        w = min(self.px(1000), self.winfo_screenwidth() - 40)
        h = min(self.px(780), self.winfo_screenheight() - 100)
        self.geometry(f"{w}x{h}+20+20")
        self.minsize(min(w, self.px(860)), min(h, self.px(680)))
        self.configure(bg=BG)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._style()
        self._header()
        self.body = ttk.Frame(self, padding=(self.px(20), self.px(12)))
        self.body.pack(fill="both", expand=True)
        self.pages = {}
        for name, build in (("setup", self._setup_page), ("run", self._run_page),
                            ("result", self._result_page), ("history", self._history_page)):
            self.pages[name] = ttk.Frame(self.body)
            build(self.pages[name])
        self.show_setup()
        self.after(100, self._poll)
        self.after(200, self._refresh)
        self._watch_sniffer()

    def px(self, n):
        return round(n * self.k)

    def report_callback_exception(self, exc, val, tb):
        messagebox.showerror("BLE Tester", f"Something went wrong: {val}")

    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=INK, font=("Segoe UI", 10))
        s.configure("Card.TFrame", background=CARD, bordercolor=LINE, relief="solid", borderwidth=1)
        for name, opts in {"Card.TLabel": {}, "Dim.TLabel": {"foreground": DIM},
                           "Head.TLabel": {"font": ("Segoe UI Semibold", 12)},
                           "Big.TLabel": {"font": ("Segoe UI Semibold", 18)},
                           "Tile.TLabel": {"font": ("Segoe UI Semibold", 16)}}.items():
            s.configure(name, background=CARD, **opts)
        s.configure("Title.TLabel", font=("Segoe UI Semibold", 16))
        s.configure("Hint.TLabel", foreground=DIM)
        for name in ("Card.TRadiobutton", "Card.TCheckbutton"):
            s.configure(name, background=CARD, font=("Segoe UI Semibold", 10))
            s.map(name, background=[("active", CARD)])
        s.configure("TButton", padding=(self.px(14), self.px(7)))
        s.configure("Go.TButton", background=ACCENT, foreground="white", font=("Segoe UI Semibold", 12),
                    padding=(self.px(28), self.px(10)))
        s.map("Go.TButton", background=[("disabled", "#b9c3ce"), ("active", "#084a8c")],
              foreground=[("disabled", "#5a6676")])
        s.configure("Treeview", rowheight=self.px(28), background=CARD, fieldbackground=CARD)
        s.configure("Treeview.Heading", font=("Segoe UI Semibold", 9), padding=self.px(4))
        s.map("Treeview", background=[("selected", ACCENT)], foreground=[("selected", "white")])

    def card(self, parent, **pack):
        f = ttk.Frame(parent, style="Card.TFrame", padding=self.px(14))
        f.pack(**{"fill": "x", "pady": (0, self.px(10)), **pack})
        return f

    def _header(self):
        bar = ttk.Frame(self, padding=(self.px(20), self.px(12), self.px(20), 0))
        bar.pack(fill="x")
        ttk.Label(bar, text="BLE Tester", style="Title.TLabel").pack(side="left")
        self.history_btn = ttk.Button(bar, text="Past results", command=self.show_history)
        self.history_btn.pack(side="right")
        self.sniff_lbl = ttk.Label(bar, text="Checking sniffer...", style="Hint.TLabel")
        self.sniff_lbl.pack(side="right", padx=self.px(16))
        self.bt_lbl = ttk.Label(bar, text="Starting Bluetooth...", style="Hint.TLabel")
        self.bt_lbl.pack(side="right")

    def show(self, name):
        for p in self.pages.values():
            p.pack_forget()
        self.pages[name].pack(fill="both", expand=True)
        self.current = name
        self.history_btn.state(["disabled" if name == "run" else "!disabled"])

    # ---- set-up page
    def _setup_page(self, page):
        foot = ttk.Frame(page)
        foot.pack(side="bottom", fill="x")
        self.start_btn = ttk.Button(foot, text="Start test", style="Go.TButton", command=self.start)
        self.start_btn.pack(side="right")
        self.hint = ttk.Label(foot, style="Hint.TLabel")
        self.hint.pack(side="left")

        t = self.card(page, side="bottom")
        ttk.Label(t, text="2. Choose a test", style="Head.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
        self.kind = tk.StringVar(value=self.cfg.get("app_kind", "continuous"))
        for i, (key, label, text) in enumerate(KINDS, 1):
            ttk.Radiobutton(t, text=label, value=key, variable=self.kind, style="Card.TRadiobutton",
                            command=self._kind_changed).grid(row=i, column=0, sticky="w", pady=self.px(2))
            ttk.Label(t, text=text, style="Dim.TLabel").grid(row=i, column=1, sticky="w", padx=self.px(14))
        opts = ttk.Frame(t, style="Card.TFrame", padding=0, borderwidth=0, relief="flat")
        opts.grid(row=6, column=0, columnspan=2, sticky="w", pady=(self.px(8), 0))
        self.duration = tk.StringVar(value=self.cfg.get("app_duration", "5 min"))
        self.condition = tk.StringVar(value="on the bench")
        self.a, self.b, self.pairs = tk.StringVar(value="mains"), tk.StringVar(value="battery"), tk.StringVar(value="2")
        self.dur_lbl = ttk.Label(opts, style="Card.TLabel")
        self.dur_lbl.pack(side="left")
        ttk.Combobox(opts, textvariable=self.duration, width=8,
                     values=["1 min", "5 min", "15 min", "60 min", "8 h"]).pack(side="left", padx=(self.px(6), self.px(18)))
        self.one = ttk.Frame(opts, style="Card.TFrame", borderwidth=0, relief="flat")
        ttk.Label(self.one, text="Label for the results", style="Card.TLabel").pack(side="left")
        ttk.Entry(self.one, textvariable=self.condition, width=24).pack(side="left", padx=self.px(6))
        self.two = ttk.Frame(opts, style="Card.TFrame", borderwidth=0, relief="flat")
        for text, var, width in (("First", self.a, 12), ("Second", self.b, 12)):
            ttk.Label(self.two, text=text, style="Card.TLabel").pack(side="left")
            ttk.Entry(self.two, textvariable=var, width=width).pack(side="left", padx=(self.px(6), self.px(14)))
        ttk.Label(self.two, text="Repeats", style="Card.TLabel").pack(side="left")
        ttk.Spinbox(self.two, textvariable=self.pairs, from_=1, to=10, width=4).pack(side="left", padx=self.px(6))
        self.record = tk.BooleanVar(value=False)
        self.record_box = ttk.Checkbutton(t, text="Record with the sniffer", variable=self.record,
                                          style="Card.TCheckbutton")
        self.record_box.grid(row=7, column=0, columnspan=2, sticky="w", pady=(self.px(8), 0))

        d = self.card(page, side="top", fill="both", expand=True)
        top = ttk.Frame(d, style="Card.TFrame", borderwidth=0, relief="flat")
        top.pack(fill="x", pady=(0, self.px(6)))
        ttk.Label(top, text="1. Choose the device", style="Head.TLabel").pack(side="left")
        self.unnamed = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Show unnamed devices", variable=self.unnamed, style="Card.TCheckbutton",
                        command=self._fill_devices).pack(side="right")
        self.filter = tk.StringVar()
        ttk.Entry(top, textvariable=self.filter, width=20).pack(side="right", padx=self.px(12))
        ttk.Label(top, text="Find", style="Card.TLabel").pack(side="right")
        self.filter.trace_add("write", lambda *_: self._fill_devices())
        wrap = ttk.Frame(d, style="Card.TFrame", borderwidth=0, relief="flat")
        wrap.pack(fill="both", expand=True)
        self.tree = self._table(wrap, (("name", "Name", 300), ("address", "Address", 190),
                                       ("signal", "Signal", 150), ("seen", "Last heard", 110)), height=6)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_start())
        self.tree.bind("<Double-1>", lambda _e: self.start())
        self._kind_changed()

    def _table(self, parent, cols, height):
        tree = ttk.Treeview(parent, columns=[c[0] for c in cols], show="headings", height=height, selectmode="browse")
        for key, text, width in cols:
            tree.heading(key, text=text, anchor="w")
            tree.column(key, width=self.px(width), anchor="w")
        bar = ttk.Scrollbar(parent, command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        return tree

    def _kind_changed(self):
        compare = self.kind.get() == "compare"
        self.dur_lbl.configure(text="Time on each" if compare else "How long")
        self.one.pack_forget()
        self.two.pack_forget()
        (self.two if compare else self.one).pack(side="left")

    def show_setup(self):
        self.live = None
        self.worker.devices.clear()
        self.tree.delete(*self.tree.get_children())
        self.show("setup")
        self.worker.scan()
        self._update_start()

    def _fill_devices(self):
        now, want = time.monotonic(), self.filter.get().strip().lower()
        rows = [d for d in list(self.worker.devices.values())
                if (d.name or self.unnamed.get()) and want in f"{d.name} {d.address}".lower()]
        keep, shown = {d.address for d in rows}, set(self.tree.get_children())
        for gone in shown - keep:
            self.tree.delete(gone)
        for d in rows:  # rows stay where they first appear, so the list does not jump under the mouse
            age = now - d.seen
            strength = "strong" if d.rssi >= -65 else "medium" if d.rssi >= -80 else "weak"
            values = (d.name or "(no name)", d.address, f"{d.rssi} dBm, {strength}",
                      "now" if age < 3 else f"{age:.0f} s ago" + (" (gone?)" if age > STALE_S else ""))
            if d.address in shown:
                self.tree.item(d.address, values=values)
            else:
                self.tree.insert("", "end", iid=d.address, values=values)
                if not self.tree.selection() and d.address == self.cfg.get("app_device"):
                    self.tree.selection_set(d.address)
                    self.tree.see(d.address)
        self._update_start()

    def _update_start(self):
        picked = self.tree.selection()
        self.start_btn.state(["!disabled" if picked else "disabled"])
        if picked:
            text = f"Ready to test {self.tree.set(picked[0], 'name')}"
        elif self.tree.get_children():
            text = "Click a device in the list"
        else:
            text = "Looking for devices. Some take a minute or more to appear."
        self.hint.configure(text=text)

    def start(self):
        picked = self.tree.selection()
        if not picked or self.busy:
            return
        ok, seconds, msg = parse_duration(self.duration.get())
        if ok and seconds < 10:
            ok, msg = False, "Use at least 10 seconds"
        if not ok:
            messagebox.showwarning("BLE Tester", f"How long: {msg}.")
            return
        devices = list(self.worker.devices.values())
        device = self.worker.devices[picked[0]]
        target = target_for(device, devices)
        try:
            pairs = int(self.pairs.get())
            if not 1 <= pairs <= 10:
                raise ValueError
        except ValueError:
            messagebox.showwarning("BLE Tester", "Repeats must be a whole number from 1 to 10.")
            return
        try:
            plan = make_plan(self.kind.get(), target, seconds, self.condition.get(), self.a.get(), self.b.get(), pairs)
        except ValueError as e:
            messagebox.showwarning("BLE Tester", str(e))
            return
        self.cfg.update(app_device=device.address, app_kind=self.kind.get(), app_duration=self.duration.get())
        save_cfg(self.cfg)
        self.begin(Request(plan, f"{device.name or device.address} - {plan['description']}",
                           target.get("name"), target.get("address"), self.record.get()))

    def begin(self, request):
        self.last_request = request
        self.busy, self.live = True, None
        self.run_title.configure(text=request.title)
        self.run_status.configure(text="Looking for the device...")
        self.run_time.configure(text="")
        self.progress.configure(value=0)
        self.stop_btn.state(["!disabled"])
        self.stop_btn.configure(text="Stop test")
        self._set_pause(None)
        self._draw_live()
        self.show("run")
        self.worker.run(request)

    # ---- running page
    def _run_page(self, page):
        top = self.card(page)
        self.run_title = ttk.Label(top, style="Dim.TLabel")
        self.run_title.pack(anchor="w")
        self.run_status = ttk.Label(top, style="Big.TLabel")
        self.run_status.pack(anchor="w")
        self.run_time = ttk.Label(top, style="Card.TLabel")
        self.run_time.pack(anchor="w", pady=self.px(4))
        self.progress = ttk.Progressbar(top, maximum=100)
        self.progress.pack(fill="x")
        self.pause_box = tk.Frame(page, bg=LEVELS["warn"][0], padx=self.px(14), pady=self.px(12))
        self.pause_lbl = tk.Label(self.pause_box, bg=LEVELS["warn"][0], fg=INK, font=("Segoe UI Semibold", 12),
                                  wraplength=self.px(640), justify="left")
        self.pause_lbl.pack(side="left")
        ttk.Button(self.pause_box, text="Continue", style="Go.TButton", command=self._continue).pack(side="right")
        self.tiles_row = ttk.Frame(page)
        self.tiles_row.pack(fill="x", pady=(0, self.px(10)))
        self.tiles = {}
        for i, (key, text) in enumerate((("reads", "Test reads"), ("late", "Late responses"), ("drops", "Dropped"),
                                         ("worst", "Slowest response"), ("rssi", "Signal"))):
            f = ttk.Frame(self.tiles_row, style="Card.TFrame", padding=self.px(10))
            f.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else self.px(8), 0))
            self.tiles_row.columnconfigure(i, weight=1, uniform="tile")
            ttk.Label(f, text=text, style="Dim.TLabel").pack(anchor="w")
            self.tiles[key] = ttk.Label(f, text="-", style="Tile.TLabel")
            self.tiles[key].pack(anchor="w")
        foot = ttk.Frame(page)
        foot.pack(side="bottom", fill="x")
        self.stop_btn = ttk.Button(foot, text="Stop test", command=self.stop)
        self.stop_btn.pack(side="right")
        ttk.Label(foot, text="Add a note").pack(side="left")
        self.note = tk.StringVar()
        entry = ttk.Entry(foot, textvariable=self.note, width=44)
        entry.pack(side="left", padx=self.px(8))
        entry.bind("<Return>", lambda _e: self._add_note())
        self.note_btn = ttk.Button(foot, text="Add", command=self._add_note)
        self.note_btn.pack(side="left")
        c = self.card(page)
        ttk.Label(c, text="Response time, last 60 reads (red = no answer)", style="Dim.TLabel").pack(anchor="w")
        self.chart = tk.Canvas(c, height=self.px(110), bg=CARD, highlightthickness=0)
        self.chart.pack(fill="x")
        e = self.card(page, fill="both", expand=True)
        ttk.Label(e, text="What is happening", style="Dim.TLabel").pack(anchor="w")
        self.log = tk.Text(e, height=6, bg=CARD, fg=INK, relief="flat", font=("Segoe UI", 10), wrap="word",
                           state="disabled")
        self.log.tag_configure("important", foreground=LEVELS["bad"][1], font=("Segoe UI Semibold", 10))
        self.log.pack(fill="both", expand=True)

    def _set_pause(self, text):
        self.paused = text is not None
        self.note_btn.state(["disabled"])
        if self.paused:
            self.run_status.configure(text="Waiting for you")
            self.run_time.configure(text="")
            self.pause_lbl.configure(text=text)
            self.pause_box.pack(fill="x", pady=(0, self.px(10)), before=self.tiles_row)
        else:
            self.pause_box.pack_forget()

    def _continue(self):
        self._set_pause(None)
        self.run_status.configure(text="Continuing...")
        self.worker.send("")

    def _add_note(self):
        text = self.note.get().strip()
        if text and not self.note_btn.instate(["disabled"]):
            self.worker.send(text)
            self.note.set("")

    def stop(self):
        self.stop_btn.state(["disabled"])
        self.stop_btn.configure(text="Stopping...")
        self._set_pause(None)
        self.worker.stop()

    def _draw_live(self):
        s, events, lats = self.live, [], []
        if s:
            try:
                events, lats, rssi = list(s.events), list(s.lats), list(s.rssi)
            except RuntimeError:  # the Bluetooth thread changed one mid-copy; next refresh will do
                return
            n = s.reads
            self.tiles["reads"].configure(text=str(n))
            self.tiles["late"].configure(text=f"{100 * s.delayed / n:.0f}%" if n else "-")
            self.tiles["drops"].configure(text=str(s.drops))
            self.tiles["worst"].configure(text=f"{s.worst_ms:.0f} ms" if s.worst_ms else "-")
            self.tiles["rssi"].configure(text=f"{sorted(rssi)[len(rssi) // 2]} dBm" if rssi else "-")
        else:
            for t in self.tiles.values():
                t.configure(text="-")
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        for stamp, text, important in reversed(events):
            self.log.insert("end", f"{stamp}  {text}\n", "important" if important else "")
        self.log.configure(state="disabled")
        c = self.chart
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        top = max([v for v in lats if v] or [1])
        step = w / 60
        for i, v in enumerate(lats):
            y = 0 if v is None else h - (h - self.px(16)) * v / top
            c.create_rectangle(i * step + 1, y, (i + 1) * step - 1, h, width=0,
                               fill=LEVELS["bad"][1] if v is None else ACCENT)
        if any(lats):
            c.create_text(w - 4, 2, anchor="ne", text=f"tallest bar {top:.0f} ms", fill=DIM, font=("Segoe UI", 9))

    def _update_run(self):
        s = self.live
        if not s or not self.stage_on:
            return
        if s.timing:
            elapsed = time.perf_counter() - s.stage_start
            left = max(0.0, s.stage_duration - elapsed)
            self.progress.configure(value=min(100, 100 * elapsed / s.stage_duration))
            text = f"{s.stage_label[4:]}: {fmt_duration(left)} left" if left >= 1 else "Finishing..."
        else:
            left = s.setup_end - time.perf_counter()
            self.progress.configure(value=0)
            text = (f"The {fmt_duration(s.stage_duration)} timer starts once the device is connected"
                    + (f". Gives up in {fmt_duration(left)}." if left >= 1 and not s.connected else "."))
        self.run_time.configure(text=text)
        self.run_status.configure(text="Listening" if s.stage_type == "rssi" else
                                  "Connected" if s.connected else "Not connected, trying to connect")

    stage_on = False

    # ---- result page
    def _result_page(self, page):
        self.banner = tk.Frame(page, padx=self.px(18), pady=self.px(16))
        self.banner.pack(fill="x", pady=(0, self.px(10)))
        self.badge = tk.Label(self.banner, font=("Segoe UI Semibold", 10))
        self.badge.pack(anchor="w")
        self.headline = tk.Label(self.banner, font=("Segoe UI Semibold", 18), wraplength=self.px(880), justify="left")
        self.headline.pack(anchor="w")
        c = self.card(page)
        self.res_title = ttk.Label(c, style="Head.TLabel", wraplength=self.px(880))
        self.res_title.pack(anchor="w", pady=(0, self.px(6)))
        self.points = ttk.Label(c, style="Card.TLabel", wraplength=self.px(880), justify="left", font=("Segoe UI", 11))
        self.points.pack(anchor="w")
        row = ttk.Frame(page)
        row.pack(fill="x")
        ttk.Button(row, text="Open full report", command=lambda: self._open("report.html")).pack(side="left")
        self.cap_btn = ttk.Button(row, text="Open recording in Wireshark", command=self._wireshark)
        self.cap_btn.pack(side="left", padx=self.px(8))
        ttk.Button(row, text="Open folder", command=lambda: self._open("")).pack(side="left")
        ttk.Label(page, style="Hint.TLabel", wraplength=self.px(880), justify="left", text=(
            "This summary uses rules of thumb and covers this one test only. It is not a pass or fail against a "
            "product specification.")).pack(anchor="w", pady=self.px(14))
        foot = ttk.Frame(page)
        foot.pack(side="bottom", fill="x")
        ttk.Button(foot, text="New test", style="Go.TButton", command=self.show_setup).pack(side="right")
        self.again_btn = ttk.Button(foot, text="Run the same test again", command=lambda: self.begin(self.last_request))
        self.again_btn.pack(side="right", padx=self.px(10))

    def show_result(self, r):
        self.result = r
        bg, fg, badge = LEVELS[r.verdict.level]
        self.banner.configure(bg=bg)
        self.badge.configure(text=badge, bg=bg, fg=fg)
        self.headline.configure(text=r.verdict.headline, bg=bg, fg=fg)
        self.res_title.configure(text=r.title)
        self.points.configure(text="\n".join(f"\u2022  {p}" for p in r.verdict.points))
        self.cap_btn.state(["!disabled" if r.capture else "disabled"])
        self.again_btn.state(["!disabled" if self.last_request else "disabled"])
        self.show("result")

    def _open(self, name):
        path = self.result.folder / name
        if name:
            webbrowser.open(path.as_uri())
        else:
            os.startfile(path)

    def _wireshark(self):
        exe = sniffer.wireshark_path("Wireshark")
        if exe:
            subprocess.Popen([exe, str(self.result.capture)])
        else:
            messagebox.showinfo("BLE Tester", "Wireshark was not found.")

    # ---- history page
    def _history_page(self, page):
        foot = ttk.Frame(page)
        foot.pack(side="bottom", fill="x")
        ttk.Button(foot, text="Back", command=self.show_setup).pack(side="left")
        ttk.Button(foot, text="Open result", style="Go.TButton", command=self._open_past).pack(side="right")
        c = self.card(page, fill="both", expand=True)
        ttk.Label(c, text="Past results, newest first", style="Head.TLabel").pack(anchor="w", pady=(0, self.px(6)))
        wrap = ttk.Frame(c, style="Card.TFrame", borderwidth=0, relief="flat")
        wrap.pack(fill="both", expand=True)
        self.hist = self._table(wrap, (("when", "Date and time", 170), ("device", "Device", 220),
                                       ("test", "Test", 360), ("rec", "Recording", 90)), height=14)
        self.hist.bind("<Double-1>", lambda _e: self._open_past())

    def show_history(self):
        self.hist.delete(*self.hist.get_children())
        for path in sorted(glob.glob(str(SESSIONS / "*" / "session.json")), reverse=True):
            try:
                meta = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            target = meta.get("target", {})
            folder = os.path.dirname(path)
            self.hist.insert("", "end", iid=folder, values=(
                meta.get("started", "")[:16].replace("T", " "), target.get("name") or target.get("address") or "",
                meta.get("description") or meta.get("plan_name", ""),
                "yes" if os.path.exists(os.path.join(folder, "capture.pcap")) else ""))
        self.show("history")

    def _open_past(self):
        picked = self.hist.selection()
        if picked:
            try:
                self.show_result(build_result(picked[0]))
            except Exception as e:  # noqa: BLE001 - an interrupted session may be unreadable
                messagebox.showerror("BLE Tester", f"That result could not be read: {e}")

    # ---- background updates
    def _watch_sniffer(self):
        def check():
            while not self.closing:
                if self.current == "setup":
                    self.worker.emit("sniffer", sniffer.status())
                time.sleep(3)
        threading.Thread(target=check, daemon=True).start()

    def _on_sniffer(self, st):
        if self.sniffer_state is None or st.ready != self.sniffer_state.ready:
            self.record.set(st.ready)
            self.record_box.state(["!disabled" if st.ready else "disabled"])
        self.sniffer_state = st
        self.sniff_lbl.configure(text=st.text)

    def _poll(self):
        while True:
            try:
                kind, data = self.worker.events.get_nowait()
            except queue.Empty:
                break
            self._handle(kind, data)
            if self.closing and not self.busy:
                self.destroy()
                return
        self.after(100, self._poll)

    def _handle(self, kind, data):
        if kind == "bluetooth":
            self.bt_lbl.configure(text=data or "Bluetooth on", foreground=LEVELS["bad"][1] if data else DIM)
        elif kind == "sniffer":
            self._on_sniffer(data)
        elif kind == "phase":
            self.stage_on = False
            self.note_btn.state(["disabled"])
            self.run_status.configure(text=data)
            self.run_time.configure(text="")
        elif kind == "live":
            self.live = data
        elif kind == "waiting":
            self._set_pause(data)
        elif kind == "stage":
            self.stage_on = True
            self.note_btn.state(["!disabled"])
        elif kind == "stage_end":
            self.stage_on = False
            self.note_btn.state(["disabled"])
        elif kind in ("result", "failed", "cancelled"):
            self.busy = self.stage_on = False
            if self.closing:
                return
            if kind == "result":
                self.show_result(data)
            else:
                self.show_setup()
                if kind == "failed":
                    messagebox.showwarning("BLE Tester", data)

    def _refresh(self):
        if self.current == "setup":
            self._fill_devices()
        elif self.current == "run":
            self._update_run()
            self._draw_live()
        self.after(500, self._refresh)

    def on_close(self):
        if self.busy:
            if self.closing or not messagebox.askyesno("BLE Tester", "A test is running. Stop it and close?"):
                return
            self.closing = True
            self.stop()  # _poll closes the window once the data is saved
        else:
            self.closing = True
            self.destroy()


def main():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError, ImportError):
        pass
    app = App()
    try:
        app.mainloop()
    finally:
        if app.worker.capture:
            app.worker.capture.stop()
