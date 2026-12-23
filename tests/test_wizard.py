"""Drive the plan builder with scripted answers for every preset and check the plans.

Run:  python tests/test_wizard.py      (no Bluetooth needed; exit code 0 = pass)
"""
import os
import re
import subprocess
import sys
import tempfile

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, REPO)
from blelab.plan import load_plan  # noqa: E402
from blelab import wizard  # noqa: E402

TAIL = ["", "", "", ""]  # advanced? no / name default / description default / show file? no
DEVICE_FIRST = ["2", "MY-DEVICE"]        # first run: 'Type the name'
DEVICE_AGAIN = ["1"]                     # later runs: 'used last time'

CASES = [
    # (preset number, answers for the preset, expected stage types, expected repeat)
    ("1", ["", "", ""], ["continuous"], 1),
    ("2", ["", "", ""], ["continuous", "pause", "continuous", "pause"], 2),
    ("3", ["", "", "", "", "", ""], ["continuous"] * 3, 1),
    ("4", ["", "", "", "", ""], ["rssi"] * 7, 1),
    ("5", ["", "", "", "", ""], ["cycle"] * 3, 1),
    ("6", ["", "", ""], ["continuous"], 1),
    ("7", ["1", "bench", "abc", "2m", "", "supply=battery, distance_m=2", "y",   # 'abc' must be rejected
           "4", "swap supply", "Swap to mains", "y",
           "2", "cycling", "10m", "45", "8", "", "", "n",                       # labels: reuse previous
           "2"], ["continuous", "pause", "cycle"], 2),
]


def run_case(tmp, preset, answers, first):
    lines = [preset] + answers + (DEVICE_FIRST if first else DEVICE_AGAIN) + TAIL + ["n"]  # run now? no
    env = dict(os.environ, BLELAB_CONFIG=os.path.join(tmp, "cfg.json"), PYTHONPATH=REPO)
    r = subprocess.run([sys.executable, "-m", "blelab", "new-plan", "--advanced",
                        "--plans", os.path.join(tmp, "plans")],
                       input="\n".join(lines) + "\n", text=True, capture_output=True, env=env, cwd=tmp, timeout=60)
    return r


def main():
    fails = []

    def check(cond, msg):
        print(("PASS " if cond else "FAIL ") + msg)
        if not cond:
            fails.append(msg)

    # unit checks
    check(wizard.parse_duration("5")[1] == 300 and wizard.parse_duration("90s")[1] == 90
          and wizard.parse_duration("1h30m")[1] == 5400 and not wizard.parse_duration("abc")[0],
          "duration parsing (5 = minutes, 90s, 1h30m, rejects text)")
    check(wizard.parse_labels("supply=battery, distance_m=2")[1] == {"supply": "battery", "distance_m": 2},
          "label parsing keeps numbers as numbers")

    tmp = tempfile.mkdtemp(prefix="blelab_wiz_")
    for n, (preset, answers, types, reps) in enumerate(CASES):
        r = run_case(tmp, preset, answers, first=(n == 0))
        plans = sorted(os.listdir(os.path.join(tmp, "plans"))) if os.path.isdir(os.path.join(tmp, "plans")) else []
        saved = ["Saved " + m for m in re.findall(r"Saved (\S+\.toml)", r.stdout)]
        ok = r.returncode == 0 and bool(saved)
        check(ok, f"preset {preset}: builder finished and saved ({saved[-1][6:] if saved else r.stdout[-300:] + r.stderr[-300:]})")
        if not ok:
            continue
        path = saved[-1][6:].strip()
        p = load_plan(path)
        check([s.type for s in p.stages] == types * reps,
              f"preset {preset}: stage types {[s.type for s in p.stages]}")
        check(p.link.name == "MY-DEVICE", f"preset {preset}: device name")
        if preset == "7":
            check("Use a number of minutes" in r.stdout, "custom: bad duration rejected with a hint")
            cyc = [s for s in p.stages if s.type == "cycle"][0]
            check(cyc.connect_s == 45 and cyc.listen_s == 8 and cyc.duration_s == 600,
                  "custom: cycle settings saved")
            check(cyc.labels == {"supply": "battery", "distance_m": 2}, "custom: labels reused from previous stage")
        if preset == "6":
            check(p.stages[0].duration_s == 8 * 3600 and not p.stages[0].wait and not p.beep,
                  "soak: 8 h, no wait, no beep")

    # home menu: create a simple plan from the menu, decline to run, then quit
    env = dict(os.environ, BLELAB_CONFIG=os.path.join(tmp, "cfg.json"), PYTHONPATH=REPO)
    lines = ["2", "1", "", "", "", "n", "5"]
    r = subprocess.run([sys.executable, "-m", "blelab"], input="\n".join(lines) + "\n", text=True,
                       capture_output=True, env=env, cwd=tmp, timeout=60)
    check(r.returncode == 0 and any(x.startswith("connection-check-") and x.endswith(".toml")
                                   for x in os.listdir(os.path.join(tmp, "plans"))),
          "home menu: build from menu and quit")
    lines = ["1", str(len(os.listdir(os.path.join(tmp, "plans"))) + 1), "5"]   # run -> Back -> quit
    r = subprocess.run([sys.executable, "-m", "blelab"], input="\n".join(lines) + "\n", text=True,
                       capture_output=True, env=env, cwd=tmp, timeout=60)
    check(r.returncode == 0 and "Which plan?" in r.stdout and "connection-check-" in r.stdout,
          "home menu: lists saved plans")
    print("\nALL CHECKS PASSED" if not fails else f"\n{len(fails)} CHECK(S) FAILED")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
