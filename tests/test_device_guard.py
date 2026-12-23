"""Verify the pre-run device check without Bluetooth hardware."""
import asyncio
import contextlib
import io
import os
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from blelab import cli, wizard  # noqa: E402
from blelab.ble import LinkConfig  # noqa: E402
from blelab.plan import Plan, Stage  # noqa: E402


class FakeScanner:
    """Sends one advert, then the target's after a delay."""
    delay = 0.05

    def __init__(self, detection_callback):
        self.cb = detection_callback

    async def __aenter__(self):
        self.task = asyncio.create_task(self.play())

    async def __aexit__(self, *exc):
        self.task.cancel()

    async def play(self):
        for address, name in (("11:22:33:44:55:66", "Other"), ("AA:BB:CC:DD:EE:FF", "Correct")):
            self.cb(SimpleNamespace(address=address, name=None),
                    SimpleNamespace(local_name=name, rssi=-60))
            await asyncio.sleep(self.delay)


def plan(name=None, address=None):
    return Plan("test", "", "", LinkConfig(name=name, address=address),
                False, [Stage(1, "signal", "rssi", duration_s=10)], "")


def main():
    rows = [(-60, "AA:BB:CC:DD:EE:FF", "Correct")]
    with patch("bleak.BleakScanner", FakeScanner):
        t0 = time.perf_counter()
        found = wizard.scan_devices(10, match=lambda address, name: name == "Correct")
        assert time.perf_counter() - t0 < 5, "scan did not stop when the target was heard"
        assert "Correct" in [name for _, _, name in found]
        found = wizard.scan_devices(0.3, match=lambda address, name: name == "Typo")
        assert len(found) == 2

    with contextlib.redirect_stdout(io.StringIO()):
        with patch.object(wizard, "scan_devices", return_value=rows):
            assert cli._check_target(plan(name="Correct"), interactive=False)
            assert cli._check_target(plan(address="aa:bb:cc:dd:ee:ff"), interactive=False)
            assert not cli._check_target(plan(name="correct"), interactive=False)
            assert not cli._check_target(plan(name="Typo"), interactive=False)

        with patch.object(wizard, "scan_devices", side_effect=[[], rows]) as scan:
            with patch.object(wizard, "choose", return_value=0):
                assert cli._check_target(plan(name="Correct"), interactive=True)
                assert scan.call_count == 2

        with patch.object(wizard, "scan_devices", side_effect=OSError("adapter unavailable")):
            with patch.object(wizard, "choose", return_value=1):
                assert not cli._check_target(plan(name="Correct"), interactive=True)

        with patch.object(wizard, "scan_devices", side_effect=OSError("adapter unavailable")):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                assert not cli._check_target(plan(name="Correct"), interactive=False)
            assert "adapter unavailable" in output.getvalue()

        with tempfile.TemporaryDirectory(prefix="blelab_guard_") as tmp:
            path = os.path.join(tmp, "plan.toml")
            with open(path, "w", encoding="utf-8") as f:
                f.write('name = "test"\n[device]\nname = "Typo"\n'
                        '[[stage]]\nname = "signal"\ntype = "rssi"\nduration_s = 10\n')
            sessions = os.path.join(tmp, "sessions")
            with patch.object(wizard, "scan_devices", return_value=rows):
                assert cli.run_plan_path(path, sessions, wait=False) is None
            assert not os.path.exists(sessions)

            with open(path, "w", encoding="utf-8") as f:
                f.write('name = "test"\n[device]\nname = "Correct"\n'
                        '[[stage]]\nname = "signal"\ntype = "rssi"\nduration_s = 10\n')
            with patch.object(wizard, "scan_devices", return_value=rows):
                with patch("blelab.runner.run_plan", new_callable=AsyncMock) as run:
                    run.return_value = SimpleNamespace(dir=sessions)
                    with patch.object(cli, "_make_report", return_value="report.html"):
                        assert cli.run_plan_path(path, sessions, wait=False) == "report.html"
                    assert run.await_count == 1

    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
