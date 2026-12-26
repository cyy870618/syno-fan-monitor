#!/usr/bin/env python3
"""Fan control backends and thermostat decision logic.

Backends:
  pwm         - write /sys/class/hwmon/hwmon*/pwm* (precise percentage, hardware permitting)
  dsm_mode    - map temperature to DSM fan speed mode (quiet / cool / full)
  monitor_only - read-only
"""

import re
import shlex
import time
from datetime import datetime, timezone
from pathlib import Path

import probe

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"


def curve_pct(curve, temp):
    """Linear interpolation of temperature -> duty cycle percentage."""
    if temp is None:
        return None
    pts = sorted(((float(p["temp"]), float(p["pct"])) for p in curve or []), key=lambda x: x[0])
    if not pts:
        return 50.0
    if temp <= pts[0][0]:
        return pts[0][1]
    if temp >= pts[-1][0]:
        return pts[-1][1]
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        if t0 <= temp <= t1:
            if t1 == t0:
                return p1
            return p0 + (p1 - p0) * (temp - t0) / (t1 - t0)
    return pts[-1][1]


def pct_to_mode(pct, thresholds=None):
    th = thresholds or {}
    quiet = float(th.get("quiet_max_c", 45))
    cool = float(th.get("cool_max_c", 58))
    if pct <= 40 or quiet >= cool:
        return "quiet"
    if pct <= 70:
        return "cool"
    return "full"


class BaseBackend:
    name = "monitor_only"

    def describe(self):
        return "仅监控（不修改风扇）"

    def set_pct(self, pct):
        return {"ok": True, "applied": None, "message": "仅监控模式，未下发风扇指令"}

    def current(self):
        return None


class MonitorOnly(BaseBackend):
    pass


class PWMFan(BaseBackend):
    name = "pwm"

    def __init__(self, paths, pwm_min=40, pwm_max=255, set_enable=False):
        self.paths = [str(p) for p in paths]
        self.pwm_min = int(pwm_min)
        self.pwm_max = max(int(pwm_max), self.pwm_min + 1)
        # Opt-in: DSM's scemd resets pwm*_enable to auto (5) when no other daemon
        # holds manual mode, which silently overrides pwm writes.
        self.set_enable = bool(set_enable)

    def describe(self):
        suffix = "（强制手动模式）" if self.set_enable else ""
        return "PWM 精确调速：%s%s" % (", ".join(self.paths), suffix)

    def _pwm_value(self, pct):
        return max(0, min(255, round(self.pwm_min + (self.pwm_max - self.pwm_min) * pct / 100.0)))

    @staticmethod
    def _enable_path(path):
        p = Path(path)
        idx = re.search(r"(\d+)$", p.name)
        if not idx:
            return None
        return p.with_name(p.name.rstrip("0123456789") + idx.group(1) + "_enable")

    def set_pct(self, pct):
        val = self._pwm_value(float(pct))
        errors = []
        for path in self.paths:
            try:
                p = Path(path)
                if self.set_enable:
                    enable = self._enable_path(path)
                    if enable and enable.exists() and probe.read_int(str(enable)) != 1:
                        enable.write_text("1\n", encoding="ascii")
                p.write_text("%d\n" % val, encoding="ascii")
                actual = probe.read_int(path)
                if actual is not None and actual != val:
                    errors.append("%s: 写入 %d 但读回 %d（可能被系统覆写）" % (path, val, actual))
            except OSError as e:
                errors.append("%s: %s" % (path, e))
        if errors:
            return {"ok": False, "applied": None, "message": "; ".join(errors)}
        return {"ok": True, "applied": {"pct": round(float(pct), 1), "pwm": val}, "message": "已写入 PWM=%d" % val}

    def current(self):
        if not self.paths:
            return None
        return probe.read_int(self.paths[0])


class DSMModeFan(BaseBackend):
    name = "dsm_mode"

    def __init__(self, thresholds=None, command="", allow_system_conf_edit=False):
        self.thresholds = thresholds or {}
        self.command = command
        self.allow_system_conf_edit = bool(allow_system_conf_edit)
        self.last_mode = None

    def describe(self):
        if self.command:
            return "DSM 风扇模式（自定义命令）"
        if self.allow_system_conf_edit:
            return "DSM 风扇模式（修改 /etc/synoinfo.conf，需 scemd 重载）"
        return "DSM 风扇模式（仅计算建议值，默认禁止改系统配置）"

    def set_pct(self, pct):
        mode = pct_to_mode(pct, self.thresholds)
        if self.command:
            cmd = shlex.split(self.command.replace("{mode}", mode))
            rc, out, err = probe.run(cmd, timeout=8)
            if rc == 0:
                self.last_mode = mode
                return {"ok": True, "applied": {"mode": mode, "pct": round(float(pct), 1)}, "message": "已切换到 %s 模式" % mode}
            return {"ok": False, "applied": None, "message": "命令失败: %s" % (err or out)}
        if not self.allow_system_conf_edit:
            return {
                "ok": False,
                "applied": {"mode": mode, "pct": round(float(pct), 1)},
                "message": "建议模式=%s；原厂 DSM 无安全命令行调速接口。可在配置中设置 dsm_mode_command，或开启 allow_system_conf_edit（改系统文件有风险）" % mode,
            }
        if not probe.SYNOINFO.exists():
            return {"ok": False, "applied": None, "message": "未找到 /etc/synoinfo.conf"}
        text = probe.read_text(probe.SYNOINFO) or ""
        values = {"quiet": "low", "cool": "middle", "full": "high"}
        new_val = values.get(mode, "low")
        if re.search(r'^fan_config_type_internal\s*=.*$', text, re.M):
            updated = re.sub(r'^fan_config_type_internal\s*=.*$', 'fan_config_type_internal="%s"' % new_val, text, count=1, flags=re.M)
        else:
            updated = text + '\nfan_config_type_internal="%s"\n' % new_val
        if updated == text:
            self.last_mode = mode
            return {"ok": True, "applied": {"mode": mode, "pct": round(float(pct), 1)}, "message": "模式已是 %s" % mode}
        DATA_DIR.mkdir(exist_ok=True)
        backup = DATA_DIR / ("synoinfo.conf.bak." + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"))
        try:
            backup.write_text(text, encoding="utf-8")
            probe.SYNOINFO.write_text(updated, encoding="utf-8")
        except OSError as e:
            return {"ok": False, "applied": None, "message": "写入失败: %s" % e}
        self.last_mode = mode
        return {
            "ok": True,
            "applied": {"mode": mode, "pct": round(float(pct), 1), "conf_value": new_val, "backup": str(backup)},
            "message": "已写入 fan_config_type_internal=%s（备份 %s）；需重启 scemd 或 DSM 重载后生效" % (new_val, backup.name),
        }

    def current(self):
        return self.last_mode


def select_backend(config, report=None):
    ctrl = config.get("control", {})
    choice = ctrl.get("backend", "auto")
    report = report or {}
    pwms = ctrl.get("pwm_paths") or report.get("capabilities", {}).get("pwm") or []
    pwms = [p for p in pwms if Path(p).exists()]
    if choice == "monitor_only":
        return MonitorOnly()
    if choice == "pwm":
        return PWMFan(pwms, ctrl.get("pwm_min", 40), ctrl.get("pwm_max", 255), ctrl.get("pwm_set_enable", False)) if pwms else MonitorOnly()
    if choice == "dsm_mode":
        return DSMModeFan(ctrl.get("mode_thresholds"), ctrl.get("dsm_mode_command", ""), ctrl.get("allow_system_conf_edit", False))
    # auto
    if pwms and all(probe.os.access(p, probe.os.W_OK) for p in pwms):
        return PWMFan(pwms, ctrl.get("pwm_min", 40), ctrl.get("pwm_max", 255), ctrl.get("pwm_set_enable", False))
    return DSMModeFan(ctrl.get("mode_thresholds"), ctrl.get("dsm_mode_command", ""), ctrl.get("allow_system_conf_edit", False))


class Thermostat:
    """Applies hysteresis and minimum hold time; raises temperature always wins."""

    def __init__(self, config, backend):
        self.config = config
        self.backend = backend
        self.current_pct = None
        self.manual_pct = None
        self.last_apply = 0.0
        self.last_temp = None
        self.last_result = None

    def set_manual(self, pct):
        self.manual_pct = None if pct is None else max(0.0, min(100.0, float(pct)))
        if self.manual_pct is not None:
            self.last_apply = 0.0
            result = self.backend.set_pct(self.manual_pct)
            if result.get("ok"):
                self.current_pct = self.manual_pct
            return result
        return {"ok": True, "message": "已恢复自动温控"}

    def tick(self, temp, now=None):
        now = time.time() if now is None else now
        ctrl = self.config.get("control", {})
        if self.manual_pct is not None:
            return {"skipped": True, "reason": "manual", "target_pct": self.manual_pct, "result": self.last_result}
        if temp is None:
            return {"skipped": True, "reason": "no_temperature"}
        target = curve_pct(ctrl.get("curve", []), temp)
        if target is None:
            return {"skipped": True, "reason": "empty_curve"}

        hold = float(ctrl.get("min_hold_sec", 30))
        hyst = float(ctrl.get("hysteresis_c", 2.0))
        max_curve_temp = max((float(p["temp"]) for p in ctrl.get("curve", [])), default=100)
        urgent = temp >= max_curve_temp and (self.current_pct is None or target > self.current_pct)
        if not urgent and now - self.last_apply < hold and self.current_pct is not None:
            return {"skipped": True, "reason": "hold", "target_pct": round(target, 1)}
        if not urgent and self.last_temp is not None and abs(temp - self.last_temp) < hyst and self.current_pct is not None and abs(target - self.current_pct) <= 10:
            return {"skipped": True, "reason": "hysteresis", "target_pct": round(target, 1)}

        result = self.backend.set_pct(target)
        self.last_temp = temp
        self.last_apply = now
        self.last_result = result
        if result.get("ok"):
            self.current_pct = target
        return {"skipped": False, "target_pct": round(target, 1), "source_temp": temp, "result": result, "backend": self.backend.name}
