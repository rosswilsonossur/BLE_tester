"""Load event logs (blelab sessions or legacy tool CSVs) and compute per-stage metrics."""
from __future__ import annotations

import collections
import csv
import dataclasses
import datetime as dt
import json
import math
import os
import re
import statistics

SETTLE_READS = 2          # first reads after each connect are excluded from delay stats
DEDUPE_ADV_S = 0.010      # advert + scan response arrive ~1-3 ms apart
LADDER_MAX = 8            # ladder columns 1..7 and 8+


@dataclasses.dataclass(eq=False)
class Row:
    ts: dt.datetime
    t: float
    source: str
    stage: str
    event: str
    rssi: float | None
    lat: float | None
    dur: float | None
    value: str
    detail: str
    k: int = 0            # extra connection events (probes), filled by analysis


def _f(x):
    try:
        return float(x) if x not in ("", None) else None
    except ValueError:
        return None


def pct(v, p):
    v = sorted(v)
    if not v:
        return None
    k = (len(v) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


# ----------------------------------------------------------------- loading
@dataclasses.dataclass
class Dataset:
    title: str
    rows: list
    meta: dict
    sources: list
    stage_meta: dict      # label -> {"type":..., "labels":...}
    coarse_t: bool        # t_s too coarse for timing (legacy 1.0 on Windows)


def load(paths, labels=None, sets=None) -> Dataset:
    """paths: a session folder, or one or more CSV files (new or legacy format).

    labels: stage names for CSV files, in order. sets: {key: [value per file]} to
    attach labels (e.g. supply=mains) to the stages from each CSV file.
    """
    if len(paths) == 1 and os.path.isdir(paths[0]):
        d = paths[0]
        meta = {}
        mp = os.path.join(d, "session.json")
        if os.path.exists(mp):
            with open(mp, encoding="utf-8") as f:
                meta = json.load(f)
        rows, smeta, coarse = _load_csv(os.path.join(d, "events.csv"), None)
        return Dataset(meta.get("session", os.path.basename(os.path.abspath(d))), rows, meta,
                       [os.path.join(d, "events.csv")], smeta, coarse)
    rows, smeta, coarse_any = [], {}, False
    for i, p in enumerate(paths):
        lab = labels[i] if labels and i < len(labels) else os.path.splitext(os.path.basename(p))[0]
        r, sm, coarse = _load_csv(p, lab)
        for key, vals in (sets or {}).items():
            if i < len(vals) and vals[i] != "":
                for st in sm.values():
                    st.setdefault("labels", {})[key] = vals[i]
        rows += r
        smeta.update(sm)
        coarse_any |= coarse
    title = os.path.basename(paths[0]) if len(paths) == 1 else f"{len(paths)} logs"
    return Dataset(title, rows, {}, list(paths), smeta, coarse_any)


def _load_csv(path, label):
    with open(path, newline="", encoding="utf-8") as f:
        raw = list(csv.DictReader(f))
    if not raw:
        return [], {}, False
    cols = raw[0].keys()
    rows, smeta = [], {}
    coarse = False
    if "source" in cols and "stage" in cols:          # blelab session
        for r in raw:
            rows.append(Row(dt.datetime.fromisoformat(r["timestamp"]), float(r["t_s"]), r["source"],
                            r["stage"], r["event"], _f(r["rssi_dbm"]), _f(r["latency_ms"]),
                            _f(r["duration_s"]), r["value"], r["detail"]))
            if r["event"] == "stage_start":
                try:
                    smeta[r["stage"]] = json.loads(r["detail"])
                except ValueError:
                    smeta[r["stage"]] = {}
    elif "interval_ms" in cols:                        # legacy ble_rssi_monitor
        stage = label
        smeta[stage] = {"type": "rssi", "labels": {}}
        for r in raw:
            if r["event"] == "marker":
                stage = f"{label}: {r['detail']}"
                smeta[stage] = {"type": "rssi", "labels": {}}
                continue
            src = "adv" if r["event"] == "adv" else "runner"
            rows.append(Row(dt.datetime.fromisoformat(r["timestamp"]), float(r["t_s"]), src, stage,
                            r["event"], _f(r["rssi_dbm"]), None, None, "", r["detail"]))
    else:                                              # legacy ble_link_monitor
        smeta[label] = {"type": "continuous", "labels": {}}
        for r in raw:
            if r["event"] == "monitor_start" and "tool=1.0" in r["detail"] and "win32" in r["detail"]:
                coarse = True
            src = "adv" if r["event"] == "adv" else "link"
            rows.append(Row(dt.datetime.fromisoformat(r["timestamp"]), float(r["t_s"]), src, label,
                            r["event"], _f(r["rssi_dbm"]), _f(r["latency_ms"]), _f(r["duration_s"]),
                            "", r["detail"]))
    # drop scan-response duplicates
    out, last = [], None
    for r in rows:
        if r.event == "adv":
            if last is not None and r.t - last < DEDUPE_ADV_S:
                continue
            last = r.t
        out.append(r)
    return out, smeta, coarse


# ----------------------------------------------------------------- metrics
_CP = re.compile(r"interval=([\d.]+)ms peripheral_latency=(\d+) supervision_timeout=([\d.]+)ms")


def conn_params_from(rows):
    for r in reversed(rows):
        if r.event == "conn_params":
            m = _CP.search(r.detail)
            if m:
                return float(m.group(1)), int(m.group(2)), float(m.group(3))
    return None


def preferred_from(rows):
    for r in rows:
        if r.event == "preferred_params":
            return r.detail.replace(" (what the device asks for)", "")
    return None


def connection_runs(rows):
    runs, cur = [], None
    for r in rows:
        if r.event == "connected":
            cur = []
            runs.append(cur)
        elif r.event in ("disconnect", "disconnect_planned"):
            cur = None
        elif r.event in ("probe", "probe_timeout", "probe_error"):
            if cur is None:
                cur = []
                runs.append(cur)
            cur.append(r)
    return runs


def estimate_grid(runs, use_wall):
    devs = []
    for run in runs:
        ok = [r for r in run if r.event == "probe"]
        tt = [(r.ts.timestamp() if use_wall else r.t) for r in ok]
        iv = [b - a for a, b in zip(tt, tt[1:])]
        if len(iv) < 10:
            continue
        med = statistics.median(iv)
        devs += [abs(x - med) * 1000 for x in iv if abs(x - med) * 1000 > 5]
    if len(devs) < 5:
        return None
    g0 = statistics.median(devs)
    per = [d / round(d / g0) for d in devs if round(d / g0) >= 1]
    if len(per) < 2:
        return None
    g = statistics.mean(per)
    if g < 7.5 or statistics.pstdev(per) / g > 0.25:
        return None
    return g


def classify_reads(runs, grid, coarse=False):
    """Set r.k (extra connection events) on every evaluated read; return evaluated reads.

    Preferred method (grid known, high-resolution timing): read responses arrive on a
    fixed time grid, so each completion time sits on a "slot". For each read, the
    on-time slot is the first slot at least L0 after the read started, where L0 is
    the shortest latency seen on that connection. k = slots between that and the
    actual completion. The slot phase is re-estimated locally (+/-10 reads) to
    follow clock drift between the computer and the Bluetooth controller.
    Fallback (no grid or coarse timing): compare each read with the rolling median
    of the 7 around it.
    """
    evaluated = []
    for run in runs:
        ok = [r for r in run if r.event == "probe"]
        use = ok[SETTLE_READS:]
        if not use:
            continue
        for r in ok:
            r.k = 0
        if grid and not coarse and len(ok) >= 8:
            _phase_classify(ok, grid)
        else:
            _median_classify(use, grid)
        evaluated += use
    return evaluated


def _phase_classify(ok, grid):
    G = grid / 1000.0
    comp = [r.t for r in ok]
    lats = [r.lat / 1000.0 for r in ok]
    l0 = pct(lats, 1)
    ang = [2 * math.pi * ((c % G) / G) for c in comp]
    n = len(ok)
    for i, r in enumerate(ok):
        lo, hi = max(0, i - 10), min(n, i + 11)
        sx = sum(math.cos(a) for a in ang[lo:hi])
        sy = sum(math.sin(a) for a in ang[lo:hi])
        phi = ((math.atan2(sy, sx) / (2 * math.pi)) % 1.0) * G
        target = (comp[i] - lats[i]) + l0
        expected = phi + math.ceil((target - phi) / G - 1e-9) * G
        r.k = max(0, round((comp[i] - expected) / G))


def _median_classify(use, grid):
    thr = 0.6 * grid if grid else 30.0
    lats = [r.lat for r in use]
    for i, r in enumerate(use):
        base = statistics.median(lats[max(0, i - 3):i + 4])
        exc = r.lat - base
        r.k = (max(1, round(exc / grid)) if grid else 1) if exc >= thr else 0


def classify_drop(rows, i, timeout_s):
    """Re-classify a drop from the reads before the link went silent.

    degraded: a failed read that started before the last successful read; or among
    the last 10 reads, 3+ needed 2+ extra events or 6+ were delayed (at an 18% idle
    delayed rate these happen by chance well under 1% of the time). abrupt: none.
    """
    run = []
    for r in rows[:i]:
        if r.event == "connected":
            run = []
        elif r.event in ("probe", "probe_timeout", "probe_error"):
            run.append(r)
    ok = [r for r in run if r.event == "probe"]
    if not ok:
        return None
    t_last = ok[-1].t
    failed_before = [r for r in run if r.event != "probe" and (r.t - timeout_s) < t_last]
    last = ok[-10:]
    k1 = sum(1 for r in last if r.k >= 1)
    k2 = sum(1 for r in last if r.k >= 2)
    if failed_before or k2 >= 3 or (len(last) >= 5 and k1 / len(last) >= 0.6):
        return "degraded"
    return "abrupt"


@dataclasses.dataclass
class StageResult:
    label: str
    type: str
    labels: dict
    start: dt.datetime
    end: dt.datetime
    duration_s: float
    rows: list
    reads: int = 0
    failed: int = 0
    delayed: int = 0
    multi: int = 0
    worst: Row | None = None
    median_lat: float | None = None
    ladder: dict = dataclasses.field(default_factory=dict)
    drops: list = dataclasses.field(default_factory=list)       # unplanned, non-setup
    setup_drops: int = 0
    setup: list = dataclasses.field(default_factory=list)       # setup-drop details
    planned: int = 0
    up_s: float = 0.0                                             # time connected
    readv: list = dataclasses.field(default_factory=list)       # re-advertise gaps after drops (s)
    attempts: int = 0
    connects: int = 0
    connect_fail: int = 0
    connect_time: float | None = None
    adv: list = dataclasses.field(default_factory=list)          # rssi values
    notes: list = dataclasses.field(default_factory=list)
    battery: tuple | None = None
    grid_ms: float | None = None
    grid_source: str = ""
    limit_events: float | None = None
    cycles: list = dataclasses.field(default_factory=list)
    host_stalls: int = 0
    data_stalls: int = 0
    adv_while_connected: int = 0
    setup_s: float | None = None                                  # wait before the stage timer started

    @property
    def test_s(self):
        """Timed part of the stage. Without a timer start (older logs, never connected) this is all of it."""
        return self.duration_s - (self.setup_s or 0.0)

    @property
    def delayed_pct(self):
        return 100.0 * self.delayed / self.reads if self.reads else None

    @property
    def multi_pct(self):
        return 100.0 * self.multi / self.reads if self.reads else None

    @property
    def up_pct(self):
        """Share of the timed part the link was up (continuous stages only)."""
        if self.type != "continuous" or not self.test_s:
            return None
        return min(100.0, 100.0 * self.up_s / self.test_s)

    @property
    def unusable(self):
        """Connections keep dying before any read succeeds."""
        return self.setup_drops >= 3 and self.reads == 0

    @property
    def total_drops(self):
        return len(self.drops) + self.setup_drops


def _drop_info(rows, i):
    r = rows[i]
    det = r.detail
    kind = det.split("pre_drop=")[1].split(" ")[0] if "pre_drop=" in det else "?"
    silent = None
    m = re.search(r"silent_before_drop=([\d.]+)s", det)
    if m:
        silent = float(m.group(1))
    readv = down = rssi = None
    for x in rows[i + 1:]:
        if x.event == "disconnect":
            break
        if x.event == "readvertise" and readv is None:
            readv, rssi = x.dur, x.rssi
        if x.event == "link_restored" and down is None:
            down = x.dur
    return {"row": r, "kind": kind, "session_s": r.dur, "silent_s": silent,
            "readvertise_s": readv, "down_s": down, "rssi": rssi,
            "adv_while_connected": "adv_while_connected=0" not in det and "adv_while_connected=" in det}


def analyse_stage(label, rows, smeta, ds_conn, use_wall, timeout_s=3.0):
    meta = smeta.get(label, {})
    r0, r1 = rows[0], rows[-1]
    starts = [r for r in rows if r.event == "stage_start"]
    ends = [r for r in rows if r.event == "stage_end"]
    t_start = starts[0].t if starts else r0.t
    t_end = ends[-1].t if ends else r1.t
    sr = StageResult(label, meta.get("type", "continuous"), meta.get("labels", {}),
                     starts[0].ts if starts else r0.ts, ends[-1].ts if ends else r1.ts,
                     max(0.0, t_end - t_start), rows)

    cp = conn_params_from(rows) or ds_conn
    runs = connection_runs(rows)
    if cp:
        sr.grid_ms = cp[0] * (cp[1] + 1)
        sr.grid_source = "link parameters"
        sr.limit_events = cp[2] / sr.grid_ms
    else:
        g = estimate_grid(runs, use_wall)
        if g:
            sr.grid_ms, sr.grid_source = g, "estimated from read timing"
    ev = classify_reads(runs, sr.grid_ms, use_wall)
    sr.reads = len(ev)
    sr.failed = sum(1 for r in rows if r.event in ("probe_timeout", "probe_error"))
    sr.delayed = sum(1 for r in ev if r.k >= 1)
    sr.multi = sum(1 for r in ev if r.k >= 2)
    sr.ladder = collections.Counter(min(r.k, LADDER_MAX) for r in ev if r.k >= 1)
    if ev:
        sr.median_lat = statistics.median(r.lat for r in ev)
        worst = max(ev, key=lambda r: (r.k, r.lat))
        sr.worst = worst if worst.k >= 1 else None

    for i, r in enumerate(rows):
        if r.event == "disconnect":
            d = _drop_info(rows, i)
            d["kind_live"] = d["kind"]
            if d["kind"] != "setup":
                d["kind"] = classify_drop(rows, i, timeout_s) or d["kind"]
            if d["readvertise_s"] is not None:
                sr.readv.append(d["readvertise_s"])
            if d["kind"] == "setup":
                sr.setup_drops += 1
                sr.setup.append(d)
            else:
                sr.drops.append(d)
        elif r.event == "disconnect_planned":
            sr.planned += 1
        elif r.event == "connect_attempt":
            sr.attempts += 1
        elif r.event == "connect_fail":
            sr.connect_fail += 1
        elif r.event == "adv" and r.rssi is not None:
            sr.adv.append(r.rssi)
        elif r.event == "note":
            sr.notes.append(r)
        elif r.event == "host_stall":
            sr.host_stalls += 1
        elif r.event == "data_stall":
            sr.data_stalls += 1
        elif r.event == "adv_while_connected":
            sr.adv_while_connected += 1
    timer = next((r.t for r in rows if r.event == "timer_start"), None)
    if timer is not None:
        sr.setup_s = max(0.0, timer - t_start)
    t_up = None
    for r in rows:
        if r.event == "connected":
            t_up = r.t
        elif r.event in ("disconnect", "disconnect_planned") and t_up is not None:
            sr.up_s += max(0.0, r.t - max(t_up, timer or t_up))
            t_up = None
    if t_up is not None:                     # still connected when the stage/log ended
        sr.up_s += max(0.0, t_end - max(t_up, timer or t_up))
    cons = [r for r in rows if r.event == "connected"]
    sr.connects = len(cons)
    if not sr.attempts:
        sr.attempts = sr.connects + sr.connect_fail
    ct = [r.dur for r in cons if r.dur is not None]
    sr.connect_time = statistics.median(ct) if ct else None
    batt = [r for r in rows if r.event == "battery" and r.value]
    if batt:
        sr.battery = (batt[0].value, batt[-1].value)
    if sr.type == "cycle":
        sr.cycles = _cycles(rows, sr.grid_ms)
    return sr


def _cycles(rows, grid):
    out, cur = [], None
    for r in rows:
        if r.event == "cycle_start":
            cur = {"n": int(float(r.value or 0)), "rows": []}
            out.append(cur)
        elif cur is not None:
            cur["rows"].append(r)
    res = []
    for c in out:
        rs = c["rows"]
        pre, seen_connect = [], False
        for r in rs:
            if r.event in ("connect_attempt", "connected"):
                seen_connect = True
            if r.event == "adv" and not seen_connect and r.rssi is not None:
                pre.append(r.rssi)
        ev = [x for run in connection_runs(rs) for x in [y for y in run if y.event == "probe"][SETTLE_READS:]]
        conn = [r for r in rs if r.event == "connected"]
        end = [r for r in rs if r.event == "cycle_end"]
        res.append({
            "n": c["n"],
            "rssi_median": statistics.median(pre) if pre else None,
            "adverts": len(pre),
            "connected": bool(conn),
            "connect_s": conn[0].dur if conn else None,
            "reads": len(ev),
            "delayed": sum(1 for r in ev if r.k >= 1),
            "worst_k": max((r.k for r in ev), default=0),
            "dropped": any(r.event == "disconnect" for r in rs),
            "result": end[0].detail if end else "",
            "ts": rs[0].ts if rs else None,
        })
    return res


def analyse(ds: Dataset):
    order, groups = [], collections.OrderedDict()
    for r in ds.rows:
        if not r.stage:
            continue
        if r.stage not in groups:
            groups[r.stage] = []
            order.append(r.stage)
        groups[r.stage].append(r)
    ds_conn = conn_params_from(ds.rows)
    timeout_s = (ds.meta or {}).get("settings", {}).get("probe_timeout_s")
    if timeout_s is None:
        for r in ds.rows:
            m = re.search(r"probe_timeout=([\d.]+)s", r.detail) if r.event == "monitor_start" else None
            if m:
                timeout_s = float(m.group(1))
                break
    stages = [analyse_stage(lab, groups[lab], ds.stage_meta, ds_conn, ds.coarse_t, timeout_s or 3.0)
              for lab in order if groups[lab]]
    # Pause stages carry no data; drop them from results
    stages = [s for s in stages if s.type != "pause"]
    return stages


def summary_text(ds, stages) -> str:
    lines = [f"Report: {ds.title}", "=" * 78,
             f"{'stage':<30}{'reads':>7}{'delayed':>9}{'2+ ev':>8}{'worst':>9}{'drops':>7}{'setup':>7}{'link up':>9}{'RSSI med':>10}"]
    for s in stages:
        dp = f"{s.delayed_pct:.1f}%" if s.delayed_pct is not None else "-"
        mp = f"{s.multi_pct:.1f}%" if s.multi_pct is not None else "-"
        w = f"{s.worst.k} ev" if s.worst else "-"
        rm = f"{statistics.median(s.adv):.0f}" if s.adv else "-"
        up = f"{s.up_pct:.1f}%" if s.up_pct is not None else "-"
        lines.append(f"{s.label[:29]:<30}{s.reads:>7}{dp:>9}{mp:>8}{w:>9}{len(s.drops):>7}{s.setup_drops:>7}{up:>9}{rm:>10}")
    for s in stages:
        if s.unusable:
            lines.append(f"!! {s.label}: link unusable - {s.setup_drops} connection(s) dropped during setup, no reads")
    return "\n".join(lines)
