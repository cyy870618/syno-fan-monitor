#!/usr/bin/env python3
"""Temperature / RPM collector for Synology DSM (stdlib only)."""

import glob
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import probe

DATA_DIR = Path(__file__).resolve().parent / "data"


class DiskReader:
    """Cache SMART device list and transport mode; re-probe on repeated failure."""

    def __init__(self, smartctl=None):
        self.smartctl = smartctl or probe.shutil.which("smartctl")
        self.devices = []
        self.failures = {}

    def refresh(self):
        base = probe.probe_disks(self.smartctl)
        self.devices = [
            {"device": d["device"], "model": d["model"], "smart_mode": d["smart_mode"]}
            for d in base if d["smart_mode"]
        ]
        return base

    def read(self):
        if not self.devices:
            base = self.refresh()
            disks = [{"device": d["device"], "model": d["model"], "temp": d["temp"]} for d in base]
            for d in disks:
                if d["temp"] is None:
                    self.failures[d["device"]] = self.failures.get(d["device"], 0) + 1
            return disks

        out = []
        for item in list(self.devices):
            dev, mode = item["device"], item["smart_mode"]
            args = [self.smartctl, "-A"] + (["-d", mode] if mode and mode != "auto" else []) + [dev]
            rc, text, _ = probe.run(args, timeout=4)
            model, temp = (item["model"], None)
            if rc == 0 and text:
                model, temp = probe.parse_smart_temp(text)
            if temp is None:
                self.failures[dev] = self.failures.get(dev, 0) + 1
                if self.failures[dev] >= 3:
                    self.devices.remove(item)
                    self.failures.pop(dev, None)
            else:
                self.failures.pop(dev, None)
                item["model"] = model or item["model"]
            out.append({"device": dev, "model": item["model"], "temp": temp})
        if not self.devices:
            time.sleep(0.2)
            self.refresh()
        return out


def _syno_telemetry():
    if not probe.SYNO_COLLECTOR.exists():
        return {}
    rc, out, _ = probe.run([str(probe.SYNO_COLLECTOR)], timeout=5)
    if rc != 0 or not out:
        return {}
    try:
        data = json.loads(out)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _hwmon_temps(chips):
    """Pick real CPU/system sensors; ignore unused AUXTIN pins reporting bogus values."""
    cpu, system, fallback = [], [], []
    for chip in chips:
        name = (chip.get("name") or "").lower()
        for t in chip.get("temps", []):
            val = t["celsius"]
            label = (t.get("label") or "").upper()
            if not (0 < val < 95):
                continue
            if "AUXTIN" in label:
                continue
            if any(k in name for k in ("coretemp", "k10temp")) or label.startswith(("CORE", "PACKAGE", "TCTL", "TDIE", "CPUTIN")):
                cpu.append(val)
            elif label.startswith(("SYSTIN", "SYSTEM", "BOARD", "PCH_CHIP")):
                system.append(val)
            else:
                fallback.append(val)
    if not system and fallback:
        system = [min(fallback)]
    return (max(cpu) if cpu else None, max(system) if system else None)


def _thermal_zone_temps():
    vals = []
    for p in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        v = probe.read_int(p)
        if v is not None and 0 < v < 120000:
            vals.append(round(v / 1000.0, 1))
    return max(vals) if vals else None


def _fan_rpm(telemetry, chips):
    rpms = telemetry.get("sys_fan_speed_rpm") or []
    if isinstance(rpms, list):
        rpms = [int(x) for x in rpms if isinstance(x, (int, float)) and x > 0]
    if not rpms:
        rpms = [f["rpm"] for c in chips for f in c.get("fans", []) if f["rpm"] > 0]
    return rpms


def collect(disk_reader=None):
    telemetry = _syno_telemetry()
    chips = probe.probe_hwmon()
    cpu_raw = telemetry.get("cpu_temperature")
    if isinstance(cpu_raw, (list, tuple)):
        cpu_vals = [float(v) for v in cpu_raw if isinstance(v, (int, float)) and 0 < v < 120]
        cpu = round(max(cpu_vals), 1) if cpu_vals else None
    elif isinstance(cpu_raw, (int, float)) and 0 < cpu_raw < 120:
        cpu = round(float(cpu_raw), 1)
    else:
        cpu = None
    hw_cpu, hw_sys = _hwmon_temps(chips)
    cpu = cpu if cpu is not None else hw_cpu
    if cpu is None:
        cpu = _thermal_zone_temps()

    sys_vals = []
    sensors = telemetry.get("sys_thermal_sensor") or {}
    if isinstance(sensors, dict):
        sys_vals = [float(v) for v in sensors.values() if isinstance(v, (int, float)) and 0 < v < 120]
    system = round(max(sys_vals), 1) if sys_vals else hw_sys

    disks = (disk_reader or DiskReader()).read()
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "epoch": int(time.time()),
        "cpu": cpu,
        "system": system,
        "disks": disks,
        "fan_rpm": _fan_rpm(telemetry, chips),
        "sources": {
            "cpu": "synouserdata_hw_monitor" if telemetry.get("cpu_temperature") else "hwmon/thermal_zone",
            "system": "synouserdata_hw_monitor" if sys_vals else "hwmon",
            "disks": "smartctl",
            "fan_rpm": "synouserdata_hw_monitor" if telemetry.get("sys_fan_speed_rpm") else "hwmon",
        },
    }


def effective_temp(state, source="max"):
    vals = []
    if state.get("cpu") is not None:
        vals.append(float(state["cpu"]))
    if source == "cpu":
        return max(vals) if vals else None
    if source == "disk":
        vals = [float(d["temp"]) for d in state.get("disks", []) if d.get("temp") is not None]
        return max(vals) if vals else None
    if state.get("system") is not None:
        vals.append(float(state["system"]))
    vals += [float(d["temp"]) for d in state.get("disks", []) if d.get("temp") is not None]
    return max(vals) if vals else None


def main():
    state = collect()
    print(json.dumps(state, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
