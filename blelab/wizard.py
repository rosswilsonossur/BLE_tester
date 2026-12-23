"""Interactive menus: the home screen and the test-plan builder (standard library only).

    python -m blelab              home menu: run / build / report / scan
    python -m blelab new-plan     go straight to the plan builder
"""
from __future__ import annotations

import asyncio
import datetime as dt
import getpass
import glob
import json
import os
import re
import sys

CFG_PATH = os.environ.get("BLELAB_CONFIG") or os.path.join(os.path.expanduser("~"), ".blelab.json")


class Abort(Exception):
    """User typed Ctrl+Z/Ctrl+D or input ended."""


# --------------------------------------------------------------------- input
def _in(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        raise Abort() from None


def say(text=""):
    print(text, flush=True)


def ask(question, default=None, check=None, help_text=None):
    """Ask until the answer passes check(answer) -> (ok, value, message)."""
    while True:
        d = f" [{default}]" if default not in (None, "") else ""
        a = _in(f"{question}{d}: ").strip()
        if a == "?" and help_text:
            say("  " + help_text)
            continue
        if a == "" and default is not None:
            a = str(default)
        if check is None:
            return a
        ok, val, msg = check(a)
        if ok:
            return val
        say(f"  {msg}")


def yes(question, default=True) -> bool:
    d = "Y/n" if default else "y/N"
    while True:
        a = _in(f"{question} [{d}]: ").strip().lower()
        if a == "":
            return default
        if a in ("y", "yes"):
            return True
        if a in ("n", "no"):
            return False
        say("  Please answer y or n.")


def choose(question, options, default=1) -> int:
    """Numbered menu; returns the 0-based index."""
    say(question)
    for i, o in enumerate(options, 1):
        say(f"  {i}. {o}")
    n = len(options)
    return ask("Choose", default, lambda a: (a.isdigit() and 1 <= int(a) <= n,
                                             int(a) if a.isdigit() else None,
                                             f"Enter a number from 1 to {n}")) - 1


# ------------------------------------------------------------ value parsing
def parse_duration(a: str, bare_unit: float = 60.0):
    """'5' (bare_unit, default minutes), '90s', '5m', '1h30m', '1.5h' -> seconds."""
    s = a.strip().lower().replace(" ", "")
    if re.fullmatch(r"\d+(\.\d+)?", s):
        v = float(s) * bare_unit
    else:
        m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?:in)?)?(?:(\d+(?:\.\d+)?)s)?", s)
        if not m or not any(m.groups()):
            return False, None, "Use a number of minutes, or e.g. 90s, 5m, 1h30m"
        h, mi, se = (float(x) if x else 0.0 for x in m.groups())
        v = h * 3600 + mi * 60 + se
    if v <= 0:
        return False, None, "Must be more than zero"
    return True, round(v), ""


def parse_seconds(a: str):
    return parse_duration(a, bare_unit=1.0)


def fmt_duration(s: float) -> str:
    s = int(round(s))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    out = (f"{h}h" if h else "") + (f"{m}m" if m else "") + (f"{sec}s" if sec else "")
    return out or "0s"


def parse_number(a: str, lo=None, hi=None, integer=False):
    try:
        v = int(a) if integer else float(a)
    except ValueError:
        return False, None, "Enter a number"
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        return False, None, f"Enter a number from {lo} to {hi}"
    return True, v, ""


def parse_labels(a: str):
    """'supply=battery, distance_m=2' -> dict. '-' or blank -> {}."""
    a = a.strip()
    if a in ("", "-", "none"):
        return True, {}, ""
    out = {}
    for part in a.split(","):
        if "=" not in part:
            return False, None, "Use key=value pairs separated by commas, e.g. supply=battery, distance_m=2"
        k, v = (x.strip() for x in part.split("=", 1))
        if not re.fullmatch(r"[A-Za-z0-9_-]+", k):
            return False, None, f"Label name '{k}' can only use letters, numbers, - and _"
        out[k] = _num_or_str(v)
    return True, out, ""


def _num_or_str(v: str):
    try:
        f = float(v)
        return int(f) if f.is_integer() else f
    except ValueError:
        return v


def labels_text(d: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in d.items()) if d else "-"


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", s.strip().lower()).strip("-")[:40] or "plan"


# --------------------------------------------------------------------- config
def load_cfg() -> dict:
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_cfg(cfg: dict):
    try:
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


# --------------------------------------------------------------------- device
def scan_devices(seconds=8.0, match=None):
    """List nearby devices; stop early once match(address, name) is true."""
    from bleak import BleakScanner

    async def go():
        if match is None:
            return await BleakScanner.discover(timeout=seconds, return_adv=True)
        found, hit = {}, asyncio.Event()

        def on_adv(d, adv):
            found[d.address] = (d, adv)
            if match(d.address, adv.local_name or d.name or ""):
                hit.set()
        async with BleakScanner(detection_callback=on_adv):
            try:
                await asyncio.wait_for(hit.wait(), seconds)
            except asyncio.TimeoutError:
                pass
        return found
    found = asyncio.run(go())
    rows = []
    for d, adv in found.values():
        rows.append((adv.rssi, d.address, adv.local_name or d.name or ""))
    rows.sort(reverse=True)
    return rows


def pick_device(cfg) -> dict:
    last = cfg.get("device")
    opts, keys = [], []
    if last:
        opts.append(f"{last.get('name') or last.get('address')} (used last time)")
        keys.append("last")
    opts += ["Scan and pick from a list", "Type the name"]
    keys += ["scan", "type"]
    say("\nWhich device? (or just type its name)")
    for i, o in enumerate(opts, 1):
        say(f"  {i}. {o}")

    def pick(a):
        if a.isdigit():
            ok = 1 <= int(a) <= len(opts)
            return ok, int(a), f"Enter a number from 1 to {len(opts)}, or the device name"
        return bool(a), a, "Enter a number or the device name"
    ans = ask("Choose", 1, pick)
    if isinstance(ans, str):
        dev = {"name": ans}
        cfg["device"] = dev
        return dev
    k = keys[ans - 1]
    if k == "last":
        return dict(last)
    if k == "scan":
        say("Scanning for 8 seconds...")
        try:
            rows = scan_devices()
        except Exception as e:  # noqa: BLE001 - Bluetooth off, no adapter...
            say(f"  Scan failed ({e}).")
            rows = []
        named = [r for r in rows if r[2]]
        if named:
            i = choose("Devices found (strongest signal first):",
                       [f"{n}   ({rssi} dBm)" for rssi, _, n in named[:15]] + ["None of these - type it"])
            if i < len(named[:15]):
                dev = {"name": named[i][2]}
                cfg["device"] = dev
                return dev
        else:
            say("  No named devices found. Is it switched on, and not connected to anything else?")
    name = ask("Device name, exactly as advertised (e.g. MY-DEVICE)",
               check=lambda a: (bool(a), a, "Enter a name"))
    dev = {"name": name}
    cfg["device"] = dev
    return dev


# -------------------------------------------------------------------- presets
def _stage(name, typ, dur, instructions="", labels=None, **kw):
    st = {"name": name, "type": typ}
    if typ != "pause":
        st["duration_s"] = dur
    if instructions:
        st["instructions"] = instructions
    st.update(kw)
    if labels:
        st["labels"] = labels
    return st


def _supply(default="battery"):
    i = choose("Power supply?", ["Battery", "Mains adapter"], 1 if default == "battery" else 2)
    return "battery" if i == 0 else "mains"


def preset_quick():
    dur = ask("How long (minutes, or e.g. 90s, 1h)", "5m", parse_duration)
    dist = ask("Distance from the laptop (m)", 1, lambda a: parse_number(a, 0.1, 50))
    supply = _supply()
    lab = {"supply": supply, "condition": "bench", "distance_m": _num_or_str(str(dist))}
    return ("quick-check", "Idle check on the bench",
            [_stage("bench idle", "continuous", dur,
                    f"Device on the bench {dist:g} m from the laptop. Don't touch it.", lab)], 1, {})


def preset_supply_ab():
    say("Alternates mains and battery with the device clamped, pausing for you to swap.")
    dur = ask("Time on each supply (minutes)", "5m", parse_duration)
    reps = ask("How many mains/battery pairs", 2, lambda a: parse_number(a, 1, 10, integer=True))
    first = choose("Start with?", ["Mains", "Battery"])
    a, b = ("mains", "battery") if first == 0 else ("battery", "mains")
    stages = [
        _stage(f"{a}, still", "continuous", dur, "Device clamped in its fixed position. Don't touch it or the cables.",
               {"supply": a}),
        _stage(f"swap to {b}", "pause", 0, f"Switch to {b} WITHOUT moving the device, then press Enter."),
        _stage(f"{b}, still", "continuous", dur, "", {"supply": b}),
        _stage(f"swap to {a}", "pause", 0, f"Switch back to {a} WITHOUT moving the device, then press Enter."),
    ]
    return "supply-ab", f"{a.capitalize()} vs {b}, device clamped, idle", stages, reps, {}


def preset_arm_hunt():
    say("Worn on the arm: resting, then normal activity close, then further away.")
    supply = _supply()
    rest = ask("Resting time (minutes)", "5m", parse_duration)
    near_d = ask("Near distance (m)", 2, lambda a: parse_number(a, 0.1, 50))
    near = ask("Time moving at the near distance (minutes)", "10m", parse_duration)
    far_d = ask("Far distance (m)", 4, lambda a: parse_number(a, 0.1, 50))
    far = ask("Time moving at the far distance (minutes)", "15m", parse_duration)
    n = lambda v: _num_or_str(str(v))  # noqa: E731
    stages = [
        _stage("fitted, arm resting", "continuous", rest,
               "Fit the device. Sit about 1 m from the laptop with the arm resting.",
               {"supply": supply, "condition": "arm resting", "distance_m": 1}),
        _stage(f"moving, {near_d:g} m", "continuous", near,
               f"Move normally within {near_d:g} m: reach, grip, cross the arm over the body. "
               "Type a note when it beeps.",
               {"supply": supply, "condition": "arm moving", "distance_m": n(near_d)}),
        _stage(f"moving, {far_d:g} m", "continuous", far,
               f"Move to about {far_d:g} m from the laptop. Keep moving normally; turn away sometimes.",
               {"supply": supply, "condition": "arm moving", "distance_m": n(far_d)}),
    ]
    return "arm-drop-hunt", "Worn on the arm, normal activity at two distances", stages, 1, {}


POSES = [("arm at side", "Fitted. Stand facing the laptop, arm hanging at your side."),
         ("arm raised forward", "Arm raised in front, device towards the laptop."),
         ("arm across body", "Forearm across your chest."),
         ("arm behind back", "Arm behind your back."),
         ("turned away", "Same spot, turn your back to the laptop, arm at your side."),
         ("hand over device", "Other hand covering the device.")]


def preset_positions():
    say("Adverts only (no connection): signal level for each arm pose.")
    per = ask("Time per pose (minutes, or e.g. 45s)", "1m", parse_duration)
    dist = ask("Distance from the laptop (m)", 1.5, lambda a: parse_number(a, 0.1, 50))
    say("Poses:")
    for i, (p, _) in enumerate(POSES, 1):
        say(f"  {i}. {p}")

    def pick(a):
        if a.strip().lower() in ("", "all"):
            return True, list(range(len(POSES))), ""
        try:
            idx = [int(x) - 1 for x in a.replace(" ", "").split(",") if x]
        except ValueError:
            return False, None, "Enter numbers separated by commas, e.g. 1,3,5, or 'all'"
        if not idx or any(i < 0 or i >= len(POSES) for i in idx):
            return False, None, f"Numbers must be from 1 to {len(POSES)}"
        return True, idx, ""
    idx = ask("Which poses (e.g. 1,3,5 or all)", "all", pick)
    extra = ask("Any other poses? (comma separated, blank for none)", "")
    stages = []
    if yes("Start with a reference reading with the device on the table?", True):
        stages.append(_stage("reference: on table", "rssi", per,
                             f"Device off the arm, on the table {dist:g} m from the laptop.", {"pose": "table"}))
    for i in idx:
        p, ins = POSES[i]
        stages.append(_stage(p, "rssi", per, f"{ins} Hold it still. ({dist:g} m)", {"pose": p}))
    for p in [x.strip() for x in extra.split(",") if x.strip()]:
        stages.append(_stage(p, "rssi", per, f"Hold this pose still. ({dist:g} m)", {"pose": p}))
    return "arm-positions", f"Advert RSSI per arm pose at {dist:g} m", stages, 1, {}


def preset_distance():
    say("Connect/disconnect cycles at several distances: one RSSI vs link-quality point per cycle.")
    supply = _supply()

    def dists(a):
        try:
            v = [float(x) for x in a.replace(" ", "").split(",") if x]
        except ValueError:
            return False, None, "Enter distances in metres separated by commas, e.g. 1,3,5"
        return (bool(v) and all(x > 0 for x in v)), v, "Enter at least one distance above 0"
    ds = ask("Distances (m, comma separated)", "1,3,5", dists)
    per = ask("Time at each distance (minutes)", "6m", parse_duration)
    con = ask("Connected time per cycle (seconds)", 60, parse_seconds)
    lis = ask("Advert-listening time per cycle (seconds)", 10, parse_seconds)
    stages = [_stage(f"{d:g} m", "cycle", per,
                     f"Device on a stand {d:g} m from the laptop, same height and orientation each time.",
                     {"supply": supply, "distance_m": _num_or_str(str(d))}, connect_s=con, listen_s=lis)
              for d in ds]
    return "distance-cycles", f"Cycles at {', '.join(f'{d:g}' for d in ds)} m", stages, 1, {}


def preset_soak():
    say("Long unattended run to count rare drops. Plug the laptop in and stop it sleeping.")
    dur = ask("How long (hours, or e.g. 30m)", "8h", lambda a: parse_duration(a, bare_unit=3600))
    supply = _supply("mains")
    dist = ask("Distance from the laptop (m)", 2, lambda a: parse_number(a, 0.1, 50))
    st = _stage(f"soak {fmt_duration(dur)}", "continuous", dur, "",
                {"supply": supply, "condition": "bench", "distance_m": _num_or_str(str(dist))}, wait=False)
    return ("overnight-soak", f"{fmt_duration(dur)} unattended, {supply}, {dist:g} m", [st], 1,
            {"alerts": {"beep": False}, "options": {"scan_while_connected": True}})


STAGE_TYPES = [
    ("continuous", "Continuous - connect and hold the link (drop hunting)"),
    ("cycle", "Cycle - connect, disconnect, listen to adverts, repeat (RSSI vs link quality)"),
    ("rssi", "Adverts only - listen without connecting (signal level)"),
    ("pause", "Pause - wait for you to press Enter (e.g. swap supply)"),
]


def preset_custom():
    say("Build your own plan one stage at a time.")
    stages, last_labels = [], {}
    while True:
        say(f"\n-- Stage {len(stages) + 1} --")
        t = STAGE_TYPES[choose("Stage type:", [d for _, d in STAGE_TYPES])][0]
        name = ask("Stage name (shown on screen and in the report)", f"stage {len(stages) + 1}")
        kw = {}
        dur = 0
        if t != "pause":
            dur = ask("Duration (minutes, or e.g. 90s, 1h)", "5m", parse_duration)
        if t == "cycle":
            kw["connect_s"] = ask("Connected time per cycle (seconds)", 60, parse_seconds)
            kw["listen_s"] = ask("Advert-listening time per cycle (seconds)", 10, parse_seconds)
        ins = ask("Instructions to show before it starts (blank for none)", "")
        labels = {}
        if t != "pause":
            labels = ask("Labels, e.g. supply=battery, distance_m=2 ('-' for none)",
                         labels_text(last_labels) if last_labels else "-", parse_labels,
                         help_text="Labels let the report compare stages, e.g. all supply=battery stages "
                                   "against supply=mains. Use the same names across stages.")
            last_labels = labels
        stages.append(_stage(name, t, dur, ins, labels, **kw))
        if not yes("Add another stage?", True):
            break
    reps = ask("Run the whole list how many times", 1, lambda a: parse_number(a, 1, 20, integer=True))
    return "my-test", "", stages, reps, {}


PRESETS = [
    ("Quick check - idle on the bench", preset_quick),
    ("Mains vs battery - device clamped, alternating supplies", preset_supply_ab),
    ("On-arm drop hunt - worn, resting then moving at two distances", preset_arm_hunt),
    ("Arm positions - signal level per pose (adverts only)", preset_positions),
    ("Distance map - connect/disconnect cycles at several distances", preset_distance),
    ("Overnight soak - long unattended run", preset_soak),
    ("Build my own, stage by stage", preset_custom),
]


# ------------------------------------------------------------------ TOML out
def _tv(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(int(v)) if float(v).is_integer() else repr(float(v))
    return json.dumps(str(v), ensure_ascii=False)


def _tk(k):
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)


def to_toml(plan: dict) -> str:
    out = [f"# blelab test plan, made with the plan builder on {dt.date.today():%d %b %Y}.",
           "# Durations are in seconds. Edit freely; lines starting with # are comments.", ""]
    for k in ("name", "description", "operator", "repeat"):
        if plan.get(k) not in (None, ""):
            out.append(f"{k} = {_tv(plan[k])}")
    for sec in ("device", "probe", "alerts", "options"):
        d = plan.get(sec)
        if d:
            out += ["", f"[{sec}]"] + [f"{_tk(k)} = {_tv(v)}" for k, v in d.items()]
    for st in plan["stages"]:
        out += ["", "[[stage]]"]
        for k in ("name", "type", "duration_s", "connect_s", "listen_s", "wait", "instructions"):
            if k in st:
                c = f"   # {fmt_duration(st[k])}" if k in ("duration_s", "connect_s", "listen_s") else ""
                out.append(f"{k} = {_tv(st[k])}{c}")
        if st.get("labels"):
            out.append("labels = { " + ", ".join(f"{_tk(k)} = {_tv(v)}" for k, v in st["labels"].items()) + " }")
    return "\n".join(out) + "\n"


def summarise(plan: dict):
    reps = plan.get("repeat") or 1
    meas = sum(s.get("duration_s", 0) for s in plan["stages"] if s["type"] != "pause") * reps
    say(f"\nPlan '{plan['name']}': {len(plan['stages'])} stage(s)" + (f", repeated {reps}x" if reps > 1 else "")
        + f", about {fmt_duration(meas)} of measuring")
    for i, s in enumerate(plan["stages"], 1):
        dur = "" if s["type"] == "pause" else f" {fmt_duration(s['duration_s'])}"
        lab = f"  [{labels_text(s['labels'])}]" if s.get("labels") else ""
        say(f"  {i}. {s['name']}  ({s['type']}{dur}){lab}")


# --------------------------------------------------------------- the builder
def _save_plan(plan, plans_dir):
    from .plan import PlanError, load_plan

    text = to_toml(plan)
    os.makedirs(plans_dir, exist_ok=True)
    stem = f"{plan['name']}-{dt.datetime.now():%Y%m%d-%H%M%S}"
    path = os.path.join(plans_dir, f"{stem}.toml")
    suffix = 2
    while os.path.exists(path):
        path = os.path.join(plans_dir, f"{stem}-{suffix}.toml")
        suffix += 1
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        load_plan(path)
    except PlanError as e:
        say(f"Saved {path}, but it did not validate: {e}")
        return None
    say(f"Saved {os.path.abspath(path)}")
    return path


def _simple_device(cfg):
    last = cfg.get("device") or {}
    default = last.get("name") or last.get("address") or "MY-DEVICE"
    value = ask("Device name or Bluetooth address", default,
                check=lambda a: (bool(a.strip()), a.strip(), "Enter the name shown in Bluetooth settings"))
    if re.fullmatch(r"[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}", value):
        device = {"address": value}
    else:
        device = {"name": value}
    cfg["device"] = device
    return device


def _simple_test():
    options = [
        "Connection check - keep the link open and measure stalls or drops",
        "Compare two conditions - alternate between A and B",
        "Signal check - listen to advertisements without connecting",
        "Advanced - use the full stage-by-stage builder",
    ]
    return choose("Choose a test type. Advanced setup is available below.", options)


def build_plan(plans_dir="plans"):
    """Build a common test plan with a short, guided setup."""
    cfg = load_cfg()
    say("\n=== Set up a test ===")
    choice = _simple_test()
    if choice == 3:
        return build_advanced_plan(plans_dir)

    stages = []
    if choice == 0:
        duration = ask("How long should the test run?", "5m", parse_duration)
        condition = ask("What is the device doing? (used to label the results)", "bench idle",
                        check=lambda a: (bool(a.strip()), a.strip(), "Enter a short condition"))
        name, description = "connection-check", "Continuous BLE connection check"
        stages.append(_stage("connection check", "continuous", duration,
                             "Keep the device and laptop in the planned test position.",
                             {"condition": condition}))
    elif choice == 1:
        first = ask("Condition A", "mains",
                    check=lambda a: (bool(a.strip()), a.strip(), "Enter a condition name"))
        second = ask("Condition B", "battery",
                     check=lambda a: (bool(a.strip()) and a.strip().casefold() != first.casefold(),
                                      a.strip(), "Enter a different condition name"))
        duration = ask("Time on each condition", "5m", parse_duration)
        pairs = ask("How many A/B pairs? (runs A, B, A, B...)", 2,
                    lambda a: parse_number(a, 1, 10, integer=True))
        name, description = "condition-comparison", f"Alternating comparison: {first} vs {second}"
        for pair in range(pairs):
            if pair:
                stages.append(_stage(f"switch to {first}", "pause", 0,
                                     f"Change to {first} without moving the device, then press Enter."))
            stages.extend([
                _stage(first, "continuous", duration,
                       f"Keep the device fixed. Test condition: {first}.",
                       {"condition": first}),
                _stage(f"switch to {second}", "pause", 0,
                       f"Change to {second} without moving the device, then press Enter."),
                _stage(second, "continuous", duration,
                       f"Keep the device fixed. Test condition: {second}.",
                       {"condition": second}),
            ])
    else:
        duration = ask("How long should the signal check run?", "2m", parse_duration)
        condition = ask("Where is the device? (used to label the results)", "bench",
                        check=lambda a: (bool(a.strip()), a.strip(), "Enter a short position"))
        name, description = "signal-check", "Advertisement-only signal check"
        stages.append(_stage("signal check", "rssi", duration,
                             "Do not connect to the device during this stage.",
                             {"position": condition}))

    device = _simple_device(cfg)
    plan = {"name": name, "description": description, "device": device, "stages": stages}
    summarise(plan)
    say(f"Device: {device.get('name') or device.get('address')}")
    path = _save_plan(plan, plans_dir)
    if path:
        save_cfg(cfg)
    return path


def build_advanced_plan(plans_dir="plans"):
    """Build a plan using the original stage-by-stage questionnaire."""
    from .plan import PlanError, load_plan
    cfg = load_cfg()
    say("\n=== New test plan ===  (press Enter to accept the [default]; Ctrl+C to cancel)")
    i = choose("\nWhat do you want to test?", [p for p, _ in PRESETS])
    base, desc, stages, reps, extra = PRESETS[i][1]()
    dev = pick_device(cfg)

    plan = {"name": base, "description": desc, "repeat": reps if reps > 1 else None,
            "device": dev, "stages": stages}
    plan.update({k: v for k, v in extra.items()})
    if yes("\nChange advanced settings (read interval, alert threshold, beep)?", False):
        probe = {}
        iv = ask("Seconds between test reads", 1.0, lambda a: parse_number(a, 0.2, 10))
        if iv != 1.0:
            probe["interval_s"] = iv
        if not yes("Enable notifications from the device (normally yes)?", True):
            probe["subscribe"] = False
        if probe:
            plan["probe"] = probe
        al = dict(plan.get("alerts", {}))
        al["stall_extra_events"] = ask("Beep when a read misses this many connection events", 4,
                                       lambda a: parse_number(a, 1, 8, integer=True))
        al["beep"] = yes("Beep at all?", al.get("beep", True))
        plan["alerts"] = al

    plan["name"] = slug(ask("\nPlan name", base))
    if desc or plan["description"] == "":
        plan["description"] = ask("One-line description", desc)
    summarise(plan)
    text = to_toml(plan)
    if yes("Show the plan file?", False):
        say("\n" + text)
    os.makedirs(plans_dir, exist_ok=True)
    path = os.path.join(plans_dir, f"{plan['name']}.toml")
    while os.path.exists(path) and not yes(f"{path} already exists. Overwrite it?", False):
        path = os.path.join(plans_dir, slug(ask("New file name (without .toml)", plan["name"] + "-2")) + ".toml")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        load_plan(path)
    except PlanError as e:  # should not happen; keep the file so it can be fixed
        say(f"Saved {path}, but it did not validate: {e}")
        return None
    save_cfg(cfg)
    say(f"Saved {os.path.abspath(path)}")
    return path


# ------------------------------------------------------------------ home menu
def _plan_files(plans_dir):
    files = sorted(glob.glob(os.path.join(plans_dir, "*.toml"))) + sorted(glob.glob("*.toml"))
    return [f for f in files if not os.path.basename(f).startswith("00_TEMPLATE")]


def home(run_plan_path, make_report, plans_dir="plans", sessions_dir="sessions"):
    from .plan import PlanError, load_plan
    from . import __version__
    say(f"\nblelab {__version__} - BLE link tests")
    while True:
        i = choose("\nWhat do you want to do?",
                   ["Run a test plan", "Set up a test (simple)", "Make a report from a past session",
                    "Scan for nearby Bluetooth devices", "Quit"])
        if i == 0:
            files = _plan_files(plans_dir)
            if not files:
                say("No plans yet - build one first.")
                continue
            labels = []
            for f in files:
                try:
                    p = load_plan(f)
                    meas = sum(s.duration_s for s in p.stages if s.type != "pause")
                    labels.append(f"{os.path.basename(f)} - {p.description or p.name} (~{fmt_duration(meas)})")
                except (PlanError, OSError) as e:
                    labels.append(f"{os.path.basename(f)} - (has an error: {e})")
            j = choose("\nWhich plan?", labels + ["Back"])
            if j < len(files):
                run_plan_path(files[j])
        elif i == 1:
            path = build_plan(plans_dir)
            if path and yes("Run it now?", True):
                run_plan_path(path)
        elif i == 2:
            ds = sorted((d for d in glob.glob(os.path.join(sessions_dir, "*")) if os.path.isdir(d)),
                        key=os.path.getmtime, reverse=True)[:15]
            if not ds:
                say("No sessions yet.")
                continue
            j = choose("\nWhich session (newest first)?", [os.path.basename(d) for d in ds] + ["Back"])
            if j < len(ds):
                make_report([ds[j]], None, os.path.join(ds[j], "report.html"), open_it=True)
        elif i == 3:
            say("Scanning for 8 seconds...")
            try:
                for rssi, addr, name in scan_devices():
                    say(f"  {rssi:>4} dBm  {name or '-':<24} {addr}")
            except Exception as e:  # noqa: BLE001
                say(f"  Scan failed: {e}")
        else:
            return
