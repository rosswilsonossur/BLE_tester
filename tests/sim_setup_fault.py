"""Simulated hardware fault: every connection dies during setup.

The device advertises normally,
accepts the connection, then the link dies when the laptop first uses it
(here, at the notification subscribe) and the device takes ~2 s to come back.

Checks that the analysis and report make this visible instead of hiding it
under "setup drops":
  - stage flagged unusable, Link up well under 20 %
  - re-advertise gap measured after every drop, including during backoff
  - report shows the warning banner, the setup-drop tile and events row
Run:  python tests/sim_setup_fault.py
"""
import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sim_blelab as sim  # noqa: E402  (installs the fake scanner/client)
from sim_blelab import analysis, load_plan, rpt, run_plan, world  # noqa: E402

REBOOT_S = 2.0

PLAN = """
name = "sim-setup-fault"
description = "Device resets whenever the link is used"
[device]
name = "BT-SIM"
[probe]
interval_s = 0.5
[alerts]
beep = false
[[stage]]
name = "faulted bench idle"
type = "continuous"
duration_s = 40
labels = { condition = "fault" }
"""


async def faulty_start_notify(self, c, cb):
    await world.kill(reboot_s=REBOOT_S)       # silent for the supervision timeout, then gone
    raise Exception("disconnected")


def main():
    sim.FakeClient.start_notify = faulty_start_notify
    sim.ble.SETUP_LIMIT_S = 0.0               # give up after the stage's own 40 s
    tmp = tempfile.mkdtemp(prefix="blelab_fault_")
    path = os.path.join(tmp, "plan.toml")
    with open(path, "w") as f:
        f.write(PLAN)
    sess = asyncio.run(run_plan(load_plan(path), path, root=tmp, wait=False, use_rich=False))
    ds = analysis.load([sess.dir])
    stages = analysis.analyse(ds)
    print(analysis.summary_text(ds, stages))
    html = rpt.build(ds, stages)
    out = os.path.join(sess.dir, "report.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)

    fails = []

    def check(cond, msg):
        print(("PASS " if cond else "FAIL ") + msg)
        if not cond:
            fails.append(msg)

    s = stages[0]
    check(s.setup_drops >= 4 and not s.drops, f"all drops classed as setup ({s.setup_drops})")
    check(s.unusable, "stage flagged unusable")
    check(s.setup_s is None and 38 < s.duration_s < 45, f"timer never started; stage gave up ({s.duration_s:.0f} s)")
    check(s.up_pct is not None and s.up_pct < 20, f"link up < 20 % ({s.up_pct:.1f} %)")
    measured = sum(d["readvertise_s"] is not None for d in s.setup)
    check(measured >= s.setup_drops - 1, f"re-advertise gap measured after each drop ({measured}/{s.setup_drops})")
    rv = [d["readvertise_s"] for d in s.setup if d["readvertise_s"] is not None]
    check(rv and min(rv) > REBOOT_S - 0.5, f"re-advertise gaps reflect the {REBOOT_S} s reboot ({min(rv):.2f}-{max(rv):.2f} s)")
    check("Connections failing during setup" in html and "link unusable" in html, "report shows the warning banner")
    check(f"0 while in use, {s.setup_drops} during connection setup" in html, "drop tile counts setup drops")
    check("Setup drops" in html and "no read ever succeeded" in html, "events table has the grouped setup-drop row")
    check(not any(r.event == "setup_drops" and "Usually means" in r.detail for r in ds.rows),
          "live message no longer blames pairing alone")
    print("\nALL CHECKS PASSED" if not fails else f"\n{len(fails)} CHECK(S) FAILED")
    print(out)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
