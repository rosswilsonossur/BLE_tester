"""nRF Sniffer control and capture analysis (optional; needs Nordic's nrfutil and Wireshark).

The sniffer runs alongside a test and records what was on the air. After the test
each laptop connection attempt is matched to the capture and described as:
  no_reply      the laptop's packets were captured but nothing from the device
  replied       packets from the device were captured
  request_only  only the connection request was captured
  not_captured  the sniffer did not record that attempt
"""
from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PCAP_HEADER_BYTES = 24
BACKLOG_STEP_S = 0.5
CLOCK_SLACK_S = 1.0  # sniffer timestamps ran ~0.2 s ahead of the laptop's in bench tests


def _find(exe, *folders):
    for folder in folders:
        path = os.path.join(folder, exe)
        if os.path.exists(path):
            return path
    return shutil.which(exe)


def nrfutil_path():
    return _find("nrfutil.exe" if sys.platform == "win32" else "nrfutil",
                 os.path.join(os.path.expanduser("~"), ".nrfutil", "bin"))


def wireshark_path(exe):
    return _find(exe + (".exe" if sys.platform == "win32" else ""),
                 os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Wireshark"))


@dataclasses.dataclass
class Status:
    ready: bool
    text: str
    port: str | None = None


def parse_devices(text) -> Status:
    """Turn `nrfutil device list --json` output into a sniffer status."""
    devices = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        devices = item.get("devices") or item.get("data", {}).get("devices") or devices
    bootloader = False
    for d in devices:
        product = ((d.get("usb") or {}).get("product") or "")
        ports = sorted(d.get("serialPorts") or [], key=lambda p: p.get("vcom") or 0)
        if "sniffer" in product.lower() and ports:
            return Status(True, "Sniffer ready", ports[-1]["comName"])  # the last port carries BLE packets
        bootloader |= "bootloader" in product.lower()
    if bootloader:
        return Status(False, "Dongle needs sniffer firmware")
    return Status(False, "Sniffer not plugged in")


def status() -> Status:
    exe = nrfutil_path()
    if not exe:
        return Status(False, "Sniffer software not installed")
    if not wireshark_path("tshark"):
        return Status(False, "Wireshark not installed")
    try:
        out = subprocess.run([exe, "device", "list", "--json", "--skip-overhead"], capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=15, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return Status(False, "Sniffer check failed")
    return parse_devices(out.stdout)


class Capture:
    """One sniffer recording. start() before the test, stop() after it."""

    def __init__(self, port, address, address_type):
        self.args = [nrfutil_path(), "ble-sniffer", "sniff", "--port", port,
                     "--follow", f"{address.lower()} {address_type}"]
        fd, self.path = tempfile.mkstemp(prefix="blelab_capture_", suffix=".pcap")
        os.close(fd)
        self.proc = None

    def start(self, timeout=12.0) -> bool:
        """Start recording; True once packets are being written."""
        self.proc = subprocess.Popen(self.args + ["--output-pcap-file", self.path],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        end = time.monotonic() + timeout
        while time.monotonic() < end and self.running:
            if os.path.getsize(self.path) > PCAP_HEADER_BYTES:
                return True
            time.sleep(0.2)
        return False

    @property
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if self.running:
            if sys.platform == "win32":  # nrfutil runs the sniffer as a child process
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                               capture_output=True, creationflags=NO_WINDOW)
            else:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def move_to(self, path):
        shutil.move(self.path, path)
        self.path = path

    def discard(self):
        try:
            os.remove(self.path)
        except OSError:
            pass


# ---------------------------------------------------------------- analysis
def drop_backlog(path) -> int:
    """Remove packets left over from the dongle's previous recording; returns how many.

    The dongle sends its stored packets first, stamped as if they were new. The clock
    then steps back when live packets begin, so everything before that step is old.
    """
    with open(path, "rb") as f:
        data = f.read()
    formats = {b"\xd4\xc3\xb2\xa1": ("<", 1e6), b"\xa1\xb2\xc3\xd4": (">", 1e6),
               b"\x4d\x3c\xb2\xa1": ("<", 1e9), b"\xa1\xb2\x3c\x4d": (">", 1e9)}
    if data[:4] not in formats:
        raise ValueError("unrecognised capture file format")
    order, fraction = formats[data[:4]]
    pos, count, old, cut, last = PCAP_HEADER_BYTES, 0, 0, PCAP_HEADER_BYTES, None
    while pos + 16 <= len(data):
        sec, frac, size, _ = struct.unpack_from(order + "4I", data, pos)
        t = sec + frac / fraction
        if last is not None and t < last - BACKLOG_STEP_S:
            old, cut = count, pos
        last, count, pos = t, count + 1, pos + 16 + size
    if old:
        with open(path, "wb") as f:
            f.write(data[:PCAP_HEADER_BYTES] + data[cut:])
    return old


ADV_ACCESS_ADDRESS = "0x8e89bed6"
CONNECT_REQUEST = 5
FIELDS = ["frame.time_epoch", "btle.access_address", "btle.advertising_header.pdu_type",
          "btle.advertising_address", "btle.link_layer_data.access_address",
          "nordic_ble.direction", "nordic_ble.crcok"]


@dataclasses.dataclass
class AirConnection:
    t: float
    access_address: str
    laptop: int = 0
    device: int = 0
    unanswered_tail: int = 0  # laptop packets captured after the device's last one

    @property
    def outcome(self):
        if self.device:
            return "replied"
        return "no_reply" if self.laptop else "request_only"


def parse_packets(lines, address):
    """Tab-separated FIELDS rows -> (adverts from the device, [AirConnection])."""
    address = address.lower()
    adverts, conns = 0, {}
    for line in lines:
        f = line.rstrip("\r\n").split("\t")
        if len(f) != len(FIELDS):
            continue
        t, aa, pdu, adv_address, new_aa, direction, crc = (x.strip().lower() for x in f)
        crc_ok = crc in ("true", "1")
        if aa == ADV_ACCESS_ADDRESS:
            if adv_address != address or not crc_ok:
                continue
            if pdu and int(pdu, 0) == CONNECT_REQUEST:
                if new_aa:
                    conns[new_aa] = AirConnection(float(t), new_aa)
            else:
                adverts += 1
        elif aa in conns:
            c = conns[aa]
            if direction in ("true", "1"):  # central (laptop) to peripheral
                c.laptop += 1
                c.unanswered_tail += 1
            else:  # even a corrupted reply shows the device was transmitting
                c.device += 1
                c.unanswered_tail = 0
    return adverts, sorted(conns.values(), key=lambda c: c.t)


def read_capture(path, address):
    cmd = [wireshark_path("tshark"), "-r", path, "-T", "fields", "-E", "occurrence=f"]
    for name in FIELDS:
        cmd += ["-e", name]
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                         creationflags=NO_WINDOW)
    # tshark also returns an error when the last packet was cut short by stopping the sniffer
    if out.returncode and not out.stdout.strip():
        raise RuntimeError(out.stderr.strip() or "tshark could not read the capture")
    return parse_packets(out.stdout.splitlines(), address)


def connection_attempts(events_path):
    """The laptop's connection attempts: [{start, end, result}] from events.csv."""
    out, cur = [], None
    results = {"connect_fail": "connect failed", "disconnect": "dropped", "disconnect_planned": "ok"}
    last = None
    with open(events_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            last = dt.datetime.fromisoformat(row["timestamp"]).timestamp()
            if row["event"] == "connect_attempt":
                cur = {"start": last, "end": None, "result": "stopped"}
                out.append(cur)
            elif row["event"] in results and cur:
                cur["end"], cur["result"] = last, results[row["event"]]
                cur = None
    for a in out:
        if a["end"] is None:
            a["end"] = last
    return out


def match(attempts, conns):
    """Attach each captured connection to the nearest laptop attempt."""
    for a in attempts:
        a["air"] = []
    for c in conns:
        def gap(a):
            return max(a["start"] - c.t, c.t - a["end"], 0.0)
        best = min(attempts, key=gap, default=None)
        if best is not None and gap(best) <= CLOCK_SLACK_S:
            best["air"].append(c)
    rows = []
    for i, a in enumerate(attempts, 1):
        air = a.pop("air")
        # Windows can retry inside one attempt; the final try decides how it ended.
        final = air[-1] if air else None
        rows.append({
            "n": i,
            "time": dt.datetime.fromtimestamp(a["start"]).strftime("%H:%M:%S"),
            "result": a["result"],
            "air": final.outcome if final else "not_captured",
            "tries": len(air),
            "laptop_packets": final.laptop if final else 0,
            "device_packets": final.device if final else 0,
            "unanswered_tail": final.unanswered_tail if final else 0,
        })
    return rows


def analyse(capture_path, events_path, address):
    adverts, conns = read_capture(capture_path, address)
    return {"adverts": adverts, "attempts": match(connection_attempts(events_path), conns)}
