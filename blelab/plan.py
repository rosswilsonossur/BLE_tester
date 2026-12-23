"""Test plans: TOML files describing the device, settings and an ordered list of stages."""
from __future__ import annotations

import dataclasses
import tomllib

from .ble import LinkConfig

STAGE_TYPES = ("continuous", "cycle", "rssi", "pause")

EXAMPLE_PLAN = '''\
# blelab test plan. Durations are in seconds.
name = "supply-ab"
description = "Mains vs battery, device clamped in a fixed position, idle"
operator = ""          # defaults to your login name
repeat = 2             # run the whole stage list this many times (A/B/A/B)

[device]
name = "MY-DEVICE"     # advertised name; or use address = "AA:BB:CC:DD:EE:FF"

[probe]
interval_s = 1.0
timeout_s = 3.0
characteristic = ""    # blank = automatic (a standard, harmless characteristic)
subscribe = true       # enable notifications (set false if it changes device behaviour)

[alerts]
stall_extra_events = 4 # beep when a read needs this many extra connection events
beep = true

[options]
scan_while_connected = false   # detects the device advertising while 'connected'

[[stage]]
name = "mains, still"
type = "continuous"            # continuous | cycle | rssi | pause
duration_s = 300               # testing time; the clock starts once connected
instructions = "Device on the mains adapter, clamped in the fixed position."
labels = { supply = "mains", condition = "still" }

[[stage]]
name = "swap to battery"
type = "pause"
instructions = "Switch to battery WITHOUT moving the device, then press Enter."

[[stage]]
name = "battery, still"
type = "continuous"
duration_s = 300
labels = { supply = "battery", condition = "still" }

[[stage]]
name = "battery, cycling"
type = "cycle"                 # connect for connect_s, disconnect, listen to adverts for listen_s, repeat
duration_s = 300
connect_s = 60
listen_s = 10
labels = { supply = "battery", condition = "still" }

[[stage]]
name = "battery, adverts only"
type = "rssi"
duration_s = 120
labels = { supply = "battery", condition = "still" }

[[stage]]
name = "swap to mains"
type = "pause"
instructions = "Switch back to mains WITHOUT moving the device, then press Enter."
'''


@dataclasses.dataclass
class Stage:
    index: int
    name: str
    type: str
    duration_s: float = 0.0
    instructions: str = ""
    wait: bool = True
    connect_s: float = 60.0
    listen_s: float = 10.0
    labels: dict = dataclasses.field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"S{self.index:02d} {self.name}"


@dataclasses.dataclass
class Plan:
    name: str
    description: str
    operator: str
    link: LinkConfig
    beep: bool
    stages: list
    source_text: str


class PlanError(ValueError):
    pass


def load_plan(path: str) -> Plan:
    with open(path, "rb") as f:
        raw = f.read()
    try:
        d = tomllib.loads(raw.decode("utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise PlanError(f"{path}: not valid TOML: {e}") from e

    dev = d.get("device", {})
    if not (dev.get("name") or dev.get("address")):
        raise PlanError("[device] needs name or address")
    probe = d.get("probe", {})
    alerts = d.get("alerts", {})
    opts = d.get("options", {})
    link = LinkConfig(
        name=dev.get("name") or None,
        address=dev.get("address") or None,
        probe_char=probe.get("characteristic") or None,
        probe_interval=float(probe.get("interval_s", 1.0)),
        probe_timeout=float(probe.get("timeout_s", 3.0)),
        subscribe=bool(probe.get("subscribe", True)),
        scan_while_connected=bool(opts.get("scan_while_connected", False)),
        alert_extra_events=int(alerts.get("stall_extra_events", 4)),
    )

    raw_stages = d.get("stage", [])
    if not raw_stages:
        raise PlanError("plan has no [[stage]] entries")
    repeat = int(d.get("repeat", 1))
    if repeat < 1:
        raise PlanError("repeat must be >= 1")

    stages = []
    for r in range(repeat):
        for j, s in enumerate(raw_stages, 1):
            typ = s.get("type", "continuous")
            if typ not in STAGE_TYPES:
                raise PlanError(f"stage {j}: type must be one of {', '.join(STAGE_TYPES)}")
            name = s.get("name") or f"stage {j}"
            if repeat > 1:
                name = f"{name} [{r + 1}]"
            dur = float(s.get("duration_s", 0))
            if typ != "pause" and dur <= 0:
                raise PlanError(f"stage '{name}': duration_s must be > 0")
            st = Stage(index=len(stages) + 1, name=name, type=typ, duration_s=dur,
                       instructions=s.get("instructions", ""), wait=bool(s.get("wait", True)),
                       connect_s=float(s.get("connect_s", 60)), listen_s=float(s.get("listen_s", 10)),
                       labels=dict(s.get("labels", {})))
            if typ == "cycle" and (st.connect_s <= 0 or st.listen_s <= 0):
                raise PlanError(f"stage '{name}': connect_s and listen_s must be > 0")
            stages.append(st)

    return Plan(name=d.get("name", "session"), description=d.get("description", ""),
                operator=d.get("operator", ""), link=link, beep=bool(alerts.get("beep", True)),
                stages=stages, source_text=raw.decode("utf-8"))
