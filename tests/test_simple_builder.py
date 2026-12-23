"""Exercise the short test setup flow without Bluetooth hardware.

Run: python tests/test_simple_builder.py
"""
import os
import re
import subprocess
import sys
import tempfile

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, REPO)
from blelab.plan import load_plan  # noqa: E402


def build(tmp, answers):
    plans = os.path.join(tmp, "plans")
    env = dict(os.environ, BLELAB_CONFIG=os.path.join(tmp, "cfg.json"), PYTHONPATH=REPO)
    result = subprocess.run(
        [sys.executable, "-m", "blelab", "new-plan", "--plans", plans],
        input="\n".join(answers) + "\n", text=True, capture_output=True,
        env=env, cwd=tmp, timeout=30)
    saved = re.findall(r"Saved (.+\.toml)", result.stdout)
    if result.returncode or not saved:
        raise AssertionError(f"builder failed:\n{result.stdout}\n{result.stderr}")
    return load_plan(saved[-1]), result.stdout


def check_builder(tmp):
    plan, output = build(tmp, ["1", "", "", "", "n"])
    assert len(plan.stages) == 1
    assert plan.stages[0].type == "continuous" and plan.stages[0].duration_s == 300
    assert plan.stages[0].labels == {"condition": "bench idle"}
    assert plan.link.name == "MY-DEVICE"
    assert "Advanced - use the full stage-by-stage builder" in output

    plan, _ = build(tmp, ["2", "mains", "battery", "1m", "2", "MY-DEVICE", "n"])
    assert len(plan.stages) == 7
    assert [stage.type for stage in plan.stages[:4]] == ["continuous", "pause", "continuous", "pause"]
    assert [stage.type for stage in plan.stages[4:]] == ["continuous", "pause", "continuous"]
    assert plan.stages[0].labels == {"condition": "mains"}
    assert plan.stages[2].labels == {"condition": "battery"}
    assert plan.stages[4].labels == {"condition": "mains"}

    plan, _ = build(tmp, ["3", "", "", "", "n"])
    assert len(plan.stages) == 1
    assert plan.stages[0].type == "rssi" and plan.stages[0].duration_s == 120
    assert plan.stages[0].labels == {"position": "bench"}


def main():
    with tempfile.TemporaryDirectory(prefix="blelab_simple_") as tmp:
        check_builder(tmp)
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
