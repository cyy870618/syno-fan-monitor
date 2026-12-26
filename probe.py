#!/usr/bin/env python3
"""Synology hardware capability probe for syno-fan-monitor.

Read-only. Run on the NAS as root:
    sudo python3 probe.py
"""

import glob
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
HWMON_ROOT = Path(os.environ.get("HWMON_ROOT", "/sys/class/hwmon"))
SYNO_COLLECTOR = Path(os.environ.get("SYNO_COLLECTOR", "/usr/syno/bin/user.data.collector/synouserdata_hw_monitor"))
SYNOINFO = Path(os.environ.get("SYNOINFO", "/etc/synoinfo.conf"))
RPM_JSON = Path(os.environ.get("RPM_JSON", "/run/hwmon/sys_fan_speed_rpm.json"))


def run(cmd, timeout=4):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return -1, "", str(e)


def read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def read_int(path):
    raw = read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def probe_environment():
    return {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "is_linux": sys.platform.startswith("linux"),
        "is_synology": SYNOINFO.exists(),
        "root": hasattr(os, "geteuid") and os.geteuid() == 0,
        "smartctl": shutil.which("smartctl") or ("/bin/smartctl" if Path("/bin/smartctl").exists() else None),
    }


def probe_syno_telemetry():
    result = {"collector_available": SYNO_COLLECTOR.exists(), "data": None, "rpm_json": None}
    if SYNO_COLLECTOR.exists():
        rc, out, err = run([str(SYNO_COLLECTOR)], timeout=5)
        if rc == 0 and out:
            try:
                result["data"] = json.loads(out)
            except json.JSONDecodeError:
                result["error"] = "collector output is not valid JSON"
        else:
            result["error"] = err or "collector failed"
    if RPM_JSON.exists():
        try:
            result["rpm_json"] = json.loads(RPM_JSON.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return result


def probe_hwmon():
    chips = []
    if not HWMON_ROOT.is_dir():
        return chips
    for path in sorted(glob.glob(str(HWMON_ROOT / "hwmon*")), key=lambda p: [int(c) if c.isdigit() else c for c in re.split(r"(\d+)", p)]):
        p = Path(path)
        if not p.is_dir():
            continue
        temps, fans, pwms = [], [], []
        for f in sorted(p.glob("temp*_input")):
            m = re.match(r"temp(\d+)_input$", f.name)
            if m:
                c = read_int(f)
                label = read_text(p / ("temp" + m.group(1) + "_label"))
                if c is not None:
                    temps.append({"index": int(m.group(1)), "celsius": round(c / 1000.0, 1), "label": label})
        for f in sorted(p.glob("fan*_input")):
            m = re.match(r"fan(\d+)_input$", f.name)
            if m:
                rpm = read_int(f)
                if rpm is not None:
                    fans.append({"index": int(m.group(1)), "rpm": rpm})
        for f in sorted(p.glob("pwm*")):
            m = re.match(r"pwm(\d+)$", f.name)
            if m:
                idx = int(m.group(1))
                enable = read_int(p / ("pwm" + str(idx) + "_enable"))
                pwms.append({
                    "index": idx,
                    "path": str(f),
                    "value": read_int(f),
                    "enable": enable,
                    "writable": os.access(f, os.W_OK),
                })
        chips.append({
            "path": str(p),
            "name": read_text(p / "name"),
            "temps": temps,
            "fans": fans,
            "pwms": pwms,
        })
    return chips


def parse_smart_temp(output):
    temp = None
    model = None
    for line in output.splitlines():
        if "Device Model:" in line or "Model Number:" in line:
            model = line.split(":", 1)[1].strip()
        if "Temperature_Celsius" in line or "Airflow_Temperature_Cel" in line:
            m = re.search(r"-\s+(\d{1,3})(?:\s|\(|$)", line)
            if m:
                temp = int(m.group(1))
            else:
                nums = re.findall(r"\b(\d{1,3})\b", line)
                for n in nums:
                    v = int(n)
                    if 5 <= v <= 95:
                        temp = v
                        break
            if temp is not None:
                break
    return model, temp


def disk_devices():
    """Whole-disk devices. Synology uses /dev/sataN, generic Linux uses /dev/sdX."""
    found = []
    for pat in ("/dev/sd[a-z]", "/dev/hd[a-z]", "/dev/sata[0-9]*"):
        for dev in glob.glob(pat):
            if re.search(r"p\d+$", dev):
                continue
            found.append(dev)
    return sorted(set(found))


def probe_disks(smartctl):
    disks = []
    if not smartctl:
        return disks
    for dev in disk_devices():
        model, temp, mode, err = None, None, None, None
        for args in (["-A", "-d", "sat", dev], ["-A", dev]):
            rc, out, e = run([smartctl] + args, timeout=4)
            if rc == 0 and out:
                _, temp = parse_smart_temp(out)
                mode = args[2] if "-d" in args else "auto"
                rc_i, out_i, _ = run([smartctl, "-i"] + (["-d", mode] if mode != "auto" else []) + [dev], timeout=3)
                if rc_i == 0 and out_i:
                    model, _ = parse_smart_temp(out_i)
                break
            err = e or "exit %s" % rc
        disks.append({"device": dev, "model": model, "temp": temp, "smart_mode": mode, "error": err if temp is None else None})
    return disks


def probe_dsm_fan():
    info = {"synoinfo_exists": SYNOINFO.exists(), "conf": {}, "commands": {}, "writable_conf": False}
    if SYNOINFO.exists():
        info["writable_conf"] = os.access(SYNOINFO, os.W_OK)
        text = read_text(SYNOINFO) or ""
        for key in ("support_fan_speed", "fan_config_type_internal", "systemp_up_threshold", "systemp_low_threshold", "systemp_normal_value"):
            m = re.search(r'^\s*%s\s*=\s*"?(.*?)"?\s*$' % key, text, re.M)
            if m:
                info["conf"][key] = m.group(1)
    for cmd in ("/usr/syno/bin/scemd", "/usr/bin/synousetfanmode", "/usr/syno/bin/synousetfanmode", "/usr/syno/bin/synowebapi", "/usr/syno/bin/syno_fantool"):
        info["commands"][cmd] = Path(cmd).exists()
    return info


def run_probe():
    env = probe_environment()
    report = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "environment": env,
        "syno_telemetry": probe_syno_telemetry(),
        "hwmon": probe_hwmon(),
        "disks": probe_disks(env["smartctl"]) if env["is_linux"] else [],
        "dsm_fan": probe_dsm_fan(),
    }
    pwms = [p for chip in report["hwmon"] for p in chip["pwms"] if p["writable"]]
    telemetry_data = report["syno_telemetry"].get("data") or {}
    report["capabilities"] = {
        "cpu_temp": bool(telemetry_data.get("cpu_temperature")) or any(
            t["celsius"] > 0 for c in report["hwmon"] for t in c["temps"]
        ),
        "disk_temp": any(d["temp"] is not None for d in report["disks"]),
        "fan_rpm": bool(telemetry_data.get("sys_fan_speed_rpm")) or any(
            f["rpm"] > 0 for c in report["hwmon"] for f in c["fans"]
        ),
        "pwm": [p["path"] for p in pwms],
        "dsm_mode": report["dsm_fan"]["writable_conf"] or any(
            v for k, v in report["dsm_fan"]["commands"].items() if "fanmode" in k
        ),
    }
    return report


def main():
    report = run_probe()
    DATA_DIR.mkdir(exist_ok=True)
    (DATA_DIR / "probe.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
