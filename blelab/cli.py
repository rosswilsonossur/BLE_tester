"""Command line: python -m blelab [run|report|scan|new-plan] ...  (no command = menu)"""
from __future__ import annotations

import argparse
import asyncio
import os
import pathlib
import sys
import webbrowser

from . import __version__


# The laptop can go over 30 s without hearing a nearby device.
TARGET_SCAN_S = 90.0


def _check_target(plan, interactive):
    """Confirm the target is advertising before starting a test."""
    from . import wizard

    if not any(stage.type != "pause" for stage in plan.stages):
        return True
    target = plan.link.address or plan.link.name

    def is_target(address, name):
        if plan.link.address:
            return address.upper() == plan.link.address.upper()
        return name == plan.link.name

    while True:
        print(f"\nChecking for {target!r} (up to {TARGET_SCAN_S:.0f} seconds)...")
        try:
            devices = wizard.scan_devices(TARGET_SCAN_S, match=is_target)
        except Exception as e:  # Bluetooth adapters and their backends raise different errors
            print(f"Device check failed: {e}")
        else:
            if any(is_target(address, name) for _, address, name in devices):
                print(f"Found {target!r}.")
                return True
            print(f"Device {target!r} was not found. It may be out of range, "
                  "not advertising, already connected, or the name may be incorrect.")
            if devices:
                print("Nearby devices (name and address):")
                for rssi, address, name in devices[:10]:
                    print(f"  {name or '(no name)'}  {address}  ({rssi} dBm)")
        if not interactive:
            print("Test not started. Check the target and try again.")
            return False
        print("To correct the name or address, cancel and set up a new test "
              "or edit the saved plan.")
        if wizard.choose("What next?", ["Retry scan", "Cancel test"], default=2) == 1:
            print("Test not started.")
            return False


def run_plan_path(plan_path, sessions="sessions", wait=True, plain=False, open_report=True):
    """Run one plan file, then build (and open) its report."""
    from .plan import PlanError, load_plan
    from .runner import run_plan
    try:
        plan = load_plan(plan_path)
    except (PlanError, OSError) as e:
        print(f"Plan error: {e}")
        return None
    from . import wizard
    try:
        if not _check_target(plan, interactive=wait):
            return None
    except (KeyboardInterrupt, wizard.Abort):
        print("\nDevice check cancelled; test not started.")
        return None
    holder = {}

    async def main():
        holder["sess"] = await run_plan(plan, plan_path, root=sessions, wait=wait, use_rich=not plain)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped by user.")
    sess = holder.get("sess")
    if sess is None:  # interrupted before run_plan returned: find the newest session folder
        dirs = [os.path.join(sessions, d) for d in os.listdir(sessions)] if os.path.isdir(sessions) else []
        dirs = [d for d in dirs if os.path.isdir(d)]
        if not dirs:
            return None
        path = max(dirs, key=os.path.getmtime)
    else:
        path = sess.dir
    return _make_report([path], None, os.path.join(path, "report.html"), open_it=open_report)


def cmd_run(a):
    if run_plan_path(a.plan, a.sessions, wait=not a.no_wait, plain=a.plain, open_report=not a.no_open) is None:
        sys.exit(1)


def _make_report(paths, labels, out, sets=None, open_it=False):
    from . import analysis, report
    ds = analysis.load(paths, labels, sets)
    stages = analysis.analyse(ds)
    if not stages:
        print("No data to report.")
        return None
    print(analysis.summary_text(ds, stages))
    with open(out, "w", encoding="utf-8") as f:
        f.write(report.build(ds, stages))
    print(f"\nReport: {os.path.abspath(out)}")
    if open_it:
        webbrowser.open(pathlib.Path(out).resolve().as_uri())
    return out


def _parse_sets(items, n_files):
    sets = {}
    for it in items or []:
        if "=" not in it:
            sys.exit(f"--set needs KEY=VALUE,VALUE,... (got {it!r})")
        k, v = it.split("=", 1)
        vals = [x.strip() for x in v.split(",")]
        if len(vals) == 1 and n_files > 1:
            vals = vals * n_files
        if len(vals) != n_files:
            sys.exit(f"--set {k}: {len(vals)} value(s) for {n_files} file(s)")
        sets[k.strip()] = vals
    return sets


def cmd_report(a):
    labels = [x.strip() for x in a.labels.split(",")] if a.labels else None
    sets = _parse_sets(a.set, len(a.paths))
    if len(a.paths) == 1 and os.path.isdir(a.paths[0]):
        out = a.output or os.path.join(a.paths[0], "report.html")
    else:
        out = a.output or (os.path.splitext(a.paths[0])[0] + "_report.html")
    _make_report(a.paths, labels, out, sets, open_it=a.open)


def cmd_scan(a):
    from bleak import BleakScanner

    async def go():
        print(f"Scanning for {a.seconds:.0f}s...")
        found = await BleakScanner.discover(timeout=a.seconds, return_adv=True)
        for d, adv in sorted(found.values(), key=lambda x: x[1].rssi, reverse=True):
            print(f"{adv.rssi:>4} dBm  {d.address:<38} {adv.local_name or d.name or '-'}")
    asyncio.run(go())


def cmd_new_plan(a):
    from . import wizard
    if not a.example:
        try:
            builder = wizard.build_advanced_plan if a.advanced else wizard.build_plan
            path = builder(a.plans)
            if path and wizard.yes("Run it now?", True):
                run_plan_path(path)
        except (KeyboardInterrupt, wizard.Abort):
            print("\nCancelled - nothing saved.")
        return
    from .plan import EXAMPLE_PLAN
    if os.path.exists(a.file) and not a.force:
        sys.exit(f"{a.file} exists (use --force to overwrite)")
    with open(a.file, "w", encoding="utf-8") as f:
        f.write(EXAMPLE_PLAN)
    print(f"Wrote {a.file}. Edit the device name and stages, then:  python -m blelab run {a.file}")


def cmd_app(_a):
    from .gui import main as app_main
    app_main()


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m blelab", description=f"blelab {__version__}: BLE link test toolkit")
    sub = p.add_subparsers(dest="cmd")

    r = sub.add_parser("run", help="run a test plan (creates a session folder and report)")
    r.add_argument("plan")
    r.add_argument("--sessions", default="sessions", help="folder for session folders (default ./sessions)")
    r.add_argument("--no-wait", action="store_true", help="do not wait for Enter between stages")
    r.add_argument("--plain", action="store_true", help="plain text output instead of the live panel")
    r.add_argument("--no-open", action="store_true", help="do not open the report when finished")
    r.set_defaults(func=cmd_run)

    rp = sub.add_parser("report", help="build a report from a session folder or CSV logs (old tools too)")
    rp.add_argument("paths", nargs="+")
    rp.add_argument("--labels", help="comma-separated stage names for CSV files, in order")
    rp.add_argument("--set", action="append", metavar="KEY=V1,V2,...",
                    help="label each CSV file for the 'Compare by label' section, e.g. "
                         "--set supply=mains,mains,battery (repeatable; one value applies to all files)")
    rp.add_argument("-o", "--output")
    rp.add_argument("--open", action="store_true", help="open the report in the browser")
    rp.set_defaults(func=cmd_report)

    s = sub.add_parser("scan", help="list nearby BLE devices")
    s.add_argument("--seconds", type=float, default=8.0)
    s.set_defaults(func=cmd_scan)

    n = sub.add_parser("new-plan", help="set up a test with a short guided flow")
    n.add_argument("--plans", default="plans", help="folder to save plans in (default ./plans)")
    n.add_argument("--advanced", action="store_true", help="use the full stage-by-stage builder")
    n.add_argument("--example", action="store_true", help="just write a commented example file instead")
    n.add_argument("file", nargs="?", default="plan.toml", help="with --example: file to write")
    n.add_argument("--force", action="store_true")
    n.set_defaults(func=cmd_new_plan)

    g = sub.add_parser("app", help="open the desktop app")
    g.set_defaults(func=cmd_app)

    a = p.parse_args(argv)
    if a.cmd is None:  # no command: interactive menu
        from . import wizard
        try:
            wizard.home(run_plan_path, _make_report)
        except (KeyboardInterrupt, wizard.Abort):
            print("\nBye.")
        return
    a.func(a)
