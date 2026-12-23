"""Live state and console display (uses `rich` when installed, plain text otherwise)."""
from __future__ import annotations

import collections
import datetime as dt
import statistics
import sys
import threading
import time

try:  # optional
    from rich.console import Console as _RichConsole
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
    HAVE_RICH = True
except ImportError:  # pragma: no cover
    HAVE_RICH = False

SPARK = " ▁▂▃▄▅▆▇█"


class LiveState:
    """Counters the engine updates and the console displays. Engine-facing API only."""

    def __init__(self, beep: bool = True):
        self.beep_enabled = beep
        self.stage_label = ""
        self.stage_type = ""
        self.stage_start = time.perf_counter()
        self.stage_duration = 0.0
        self.timing = True      # False while waiting for the first working connection
        self.setup_end = 0.0
        self.connected = False
        self.cycle = 0
        self.reads = 0
        self.failed = 0
        self.delayed = 0
        self.delayed2 = 0
        self.worst_extra = 0.0
        self.worst_ms = 0.0
        self.drops = 0
        self.notifications = 0
        self.battery = None
        self.grid_ms = 50.0
        self.conn_params = None
        self.lats = collections.deque(maxlen=60)
        self.rssi = collections.deque(maxlen=30)
        self.events = collections.deque(maxlen=8)
        self._printer = None  # plain-mode callback

    def new_stage(self, label, typ, duration):
        self.stage_label, self.stage_type, self.stage_duration = label, typ, duration
        self.stage_start = self.setup_end = time.perf_counter()
        self.timing = typ == "rssi"
        self.reads = self.failed = self.delayed = self.delayed2 = 0
        self.worst_extra = self.worst_ms = 0.0
        self.cycle = 0
        self.lats.clear()
        self.rssi.clear()

    # engine callbacks
    def begin_setup(self, limit):
        self.setup_end = time.perf_counter() + limit

    def start_timer(self):
        self.stage_start = time.perf_counter()
        self.timing = True
        self.event("Connection ready, timer started")

    def set_connected(self, c):
        self.connected = c

    def on_adv(self, rssi):
        self.rssi.append(rssi)

    def on_probe(self, lat, extra):
        if lat is None:
            self.failed += 1
            self.lats.append(None)
            return
        self.reads += 1
        self.lats.append(lat)
        if extra is not None and extra >= 0.6:
            self.delayed += 1
            if extra >= 1.6:
                self.delayed2 += 1
        if extra is not None and extra > self.worst_extra:
            self.worst_extra, self.worst_ms = extra, lat

    def event(self, text, important=False):
        self.events.append((dt.datetime.now().strftime("%H:%M:%S"), text, important))
        if self._printer:
            self._printer(text, important)

    def alert(self, text):
        self.event(text, True)
        if self.beep_enabled:
            threading.Thread(target=_beep, daemon=True).start()


def _beep():
    try:
        if sys.platform == "win32":
            import winsound
            winsound.Beep(1200, 180)
        else:
            sys.stdout.write("\a")
            sys.stdout.flush()
    except Exception:  # noqa: BLE001
        pass


def sparkline(vals):
    nums = [v for v in vals if v is not None]
    if not nums:
        return ""
    lo, hi = min(nums), max(nums)
    span = (hi - lo) or 1.0
    out = []
    for v in vals:
        out.append("×" if v is None else SPARK[1 + int((v - lo) / span * 7.999)])
    return "".join(out)


class Display:
    """Live panel while a stage runs; plain prints between stages."""

    def __init__(self, live: LiveState, session_name: str, use_rich: bool = True):
        self.s = live
        self.session_name = session_name
        self.rich = HAVE_RICH and use_rich
        self.console = _RichConsole() if self.rich else None
        self._live = None
        self._last_plain = 0.0
        if not self.rich:
            live._printer = self._plain_event

    # ------------------------------------------------------------- output
    def say(self, text="", style=None):
        if self.rich:
            self.console.print(text, style=style, highlight=False)
        else:
            print(text, flush=True)

    def _plain_event(self, text, important):
        if important or not self.rich:
            print(f"[{dt.datetime.now():%H:%M:%S}] {text}", flush=True)

    def _render(self):
        s = self.s
        el = time.perf_counter() - s.stage_start
        rem = max(0.0, s.stage_duration - el)
        t = Table.grid(padding=(0, 2))
        t.add_column(style="dim", no_wrap=True)
        t.add_column()
        link = "[green]connected[/]" if s.connected else "[yellow]not connected[/]"
        if s.stage_type == "rssi":
            link = "listening to adverts"
        t.add_row("Stage", f"[bold]{s.stage_label}[/]  ({s.stage_type})")
        clock = (f"{el:5.0f}s elapsed, {rem:4.0f}s left" if s.timing else
                 f"starts once connected (gives up in {max(0.0, s.setup_end - time.perf_counter()):.0f}s)")
        t.add_row("Time", clock + (f"   cycle {s.cycle}" if s.cycle else ""))
        t.add_row("Link", link + (f"   battery {s.battery}%" if s.battery is not None else ""))
        if s.stage_type != "rssi":
            n = s.reads
            pct = f"{100 * s.delayed / n:.1f}%" if n else "-"
            pct2 = f"{100 * s.delayed2 / n:.1f}%" if n else "-"
            t.add_row("Reads", f"{n} ok, {s.failed} failed   delayed {pct}   2+ events {pct2}")
            worst = (f"~{s.worst_extra:.0f} extra events ({s.worst_ms:.0f} ms)" if s.worst_ms else "-")
            t.add_row("Worst stall", worst + f"   link drops this session: {s.drops}")
            if s.conn_params:
                ci, lat, to = s.conn_params
                t.add_row("Link params", f"interval {ci:g} ms, latency {lat}, timeout {to:g} ms "
                                          f"(= {to / (ci * (lat + 1)):.0f} events)")
            t.add_row("Latency", Text(sparkline(list(s.lats)), style="cyan"))
        if s.rssi:
            r = list(s.rssi)
            t.add_row("RSSI", f"median {statistics.median(r):.0f} dBm, min {min(r)}, max {max(r)} "
                              f"(last {len(r)} adverts)")
        if s.events:
            ev = Text()
            for ts, txt, imp in list(s.events)[-6:]:
                ev.append(f"{ts} ", style="dim")
                ev.append(txt + "\n", style="bold red" if imp else "")
            t.add_row("Events", ev)
        t.add_row("", Text("Type a note and press Enter to add it to the log. Ctrl+C stops the session.",
                           style="dim"))
        return Panel(t, title=f"blelab - {self.session_name}", border_style="blue")

    def start_stage(self):
        if self.rich:
            self._live = Live(self._render(), console=self.console, refresh_per_second=4,
                              get_renderable=self._render, transient=False)
            self._live.start()

    def tick(self):
        if not self.rich and time.perf_counter() - self._last_plain >= 15:
            s = self.s
            self._last_plain = time.perf_counter()
            n = s.reads
            pct = f"{100 * s.delayed / n:.1f}%" if n else "-"
            print(f"[{dt.datetime.now():%H:%M:%S}] {s.stage_label}: "
                  f"{'up' if s.connected else 'down'}, reads {n}, delayed {pct}, "
                  f"worst {s.worst_ms:.0f} ms, drops {s.drops}", flush=True)

    def stop_stage(self):
        if self._live is not None:
            self._live.stop()
            self._live = None
