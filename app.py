#!/usr/bin/env python3
"""syno-fan-monitor: NAS-side temperature monitor & fan controller.

Run on Synology NAS as root:
    sudo python3 app.py
"""

import copy
import json
import mimetypes
import os
import signal
import threading
import time
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import collector
import fanctl
import probe

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STATIC_DIR = BASE_DIR / "static"
CONFIG_PATH = BASE_DIR / "config.json"
HISTORY_PATH = DATA_DIR / "history.json"
PROBE_PATH = DATA_DIR / "probe.json"
LOG_PATH = DATA_DIR / "app.log"
PID_PATH = DATA_DIR / "app.pid"

LOCK = threading.RLock()
STATE = {
    "latest": None,
    "history": [],
    "logs": [],
    "control": {},
    "probe": {},
    "backend": "monitor_only",
    "backend_desc": "",
    "started_at": datetime.now(timezone.utc).isoformat(),
}


def log(level, message):
    entry = {"ts": datetime.now(timezone.utc).isoformat(), "level": level, "message": str(message)}
    with LOCK:
        STATE["logs"].insert(0, entry)
        STATE["logs"] = STATE["logs"][:120]
    try:
        DATA_DIR.mkdir(exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write("[%s] %s %s\n" % (entry["ts"], level, message))
    except OSError:
        pass


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return copy.deepcopy(default)


def save_json(path, obj):
    Path(path).parent.mkdir(exist_ok=True)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def deep_merge(base, patch):
    result = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def env_flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def apply_env(cfg):
    """Allow Docker/compose to configure without editing config.json."""
    web = cfg.setdefault("web", {})
    ctrl = cfg.setdefault("control", {})
    if os.environ.get("WEB_HOST"):
        web["host"] = os.environ["WEB_HOST"]
    if os.environ.get("WEB_PORT"):
        web["port"] = int(os.environ["WEB_PORT"])
    if env_flag("WEB_NO_AUTH"):
        web["token"] = ""
    elif os.environ.get("WEB_TOKEN"):
        web["token"] = os.environ["WEB_TOKEN"]
    if os.environ.get("INTERVAL_SEC"):
        cfg["interval_sec"] = int(os.environ["INTERVAL_SEC"])
    if os.environ.get("CONTROL_BACKEND"):
        ctrl["backend"] = os.environ["CONTROL_BACKEND"]
    if os.environ.get("CONTROL_SOURCE"):
        ctrl["source"] = os.environ["CONTROL_SOURCE"]
    if os.environ.get("PWM_PATHS"):
        ctrl["pwm_paths"] = [p.strip() for p in os.environ["PWM_PATHS"].split(",") if p.strip()]
    if os.environ.get("PWM_SET_ENABLE"):
        ctrl["pwm_set_enable"] = env_flag("PWM_SET_ENABLE")
    return cfg


def save_config(cfg):
    to_save = copy.deepcopy(cfg)
    env_token = os.environ.get("WEB_TOKEN")
    if env_flag("WEB_NO_AUTH") or (env_token and to_save.get("web", {}).get("token") == env_token):
        to_save["web"]["token"] = ""
    save_json(CONFIG_PATH, to_save)


class Monitor:
    def __init__(self):
        self.config = apply_env(load_json(CONFIG_PATH, {}))
        self.disk_reader = collector.DiskReader()
        self.report = run_probe_and_save()
        self.backend = None
        self.thermostat = None
        self.rebuild_backend()
        self.stop_event = threading.Event()
        self.thread = None

    def sync_control(self):
        with LOCK:
            STATE["control"] = {
                "auto": self.thermostat.manual_pct is None,
                "manual_pct": self.thermostat.manual_pct,
                "current_pct": self.thermostat.current_pct,
                "last_result": self.thermostat.last_result,
                "pwm_raw": self.backend.current(),
            }

    def rebuild_backend(self):
        self.backend = fanctl.select_backend(self.config, self.report)
        self.thermostat = fanctl.Thermostat(self.config, self.backend)
        with LOCK:
            STATE["backend"] = self.backend.name
            STATE["backend_desc"] = self.backend.describe()
            STATE["probe"] = self.report
        self.sync_control()
        log("INFO", "后端已选择: %s (%s)" % (self.backend.name, self.backend.describe()))

    def refresh_probe(self):
        self.report = run_probe_and_save()
        self.rebuild_backend()
        return self.report

    def update_config(self, patch):
        self.config = apply_env(deep_merge(self.config, patch))
        save_config(self.config)
        self.rebuild_backend()
        return self.config

    def step(self, force=False):
        try:
            state = collector.collect(self.disk_reader)
            temp = collector.effective_temp(state, self.config.get("control", {}).get("source", "max"))
            state["control_temp"] = round(temp, 1) if temp is not None else None
            state["manual"] = self.thermostat.manual_pct is not None
            decision = self.thermostat.tick(temp)
            alerts = self.alerts_for(state)
            state["alerts"] = alerts
            for a in alerts:
                log(a["level"], a["message"])
            with LOCK:
                STATE["latest"] = state
                STATE["history"].append({
                    "epoch": state["epoch"],
                    "cpu": state["cpu"],
                    "system": state["system"],
                    "disk_max": max([d["temp"] for d in state["disks"] if d["temp"] is not None], default=None),
                    "control_temp": state["control_temp"],
                    "target_pct": self.thermostat.current_pct,
                    "fan_rpm": state["fan_rpm"][0] if state["fan_rpm"] else None,
                })
                max_points = int(self.config.get("history_max_points", 360))
                STATE["history"] = STATE["history"][-max_points:]
                STATE["control"] = {
                    "auto": self.thermostat.manual_pct is None,
                    "manual_pct": self.thermostat.manual_pct,
                    "current_pct": self.thermostat.current_pct,
                    "last_decision": decision,
                    "pwm_raw": self.backend.current(),
                }
                save_json(HISTORY_PATH, STATE["history"])
        except Exception as e:
            log("ERROR", "采集异常: %s\n%s" % (e, traceback.format_exc()))

    def alerts_for(self, state):
        cfg = self.config.get("alerts", {})
        out = []
        pairs = [("CPU", state.get("cpu"), cfg.get("cpu_warn_c", 70), cfg.get("cpu_crit_c", 85))]
        disks = [d for d in state.get("disks", []) if d.get("temp") is not None]
        if disks:
            hottest = max(disks, key=lambda d: d["temp"])
            pairs.append(("硬盘 %s" % hottest["device"], hottest["temp"], cfg.get("disk_warn_c", 45), cfg.get("disk_crit_c", 55)))
        for name, val, warn, crit in pairs:
            if val is None:
                continue
            if val >= crit:
                out.append({"level": "CRIT", "message": "%s 温度过高: %.1f℃ (阈值 %s℃)" % (name, val, crit)})
            elif val >= warn:
                out.append({"level": "WARN", "message": "%s 温度偏高: %.1f℃ (阈值 %s℃)" % (name, val, warn)})
        return out

    def loop(self):
        interval = max(2, int(self.config.get("interval_sec", 10)))
        while not self.stop_event.wait(interval):
            self.step()

    def start(self):
        self.step(force=True)
        self.thread = threading.Thread(target=self.loop, daemon=True, name="collector")
        self.thread.start()

    def stop(self):
        self.stop_event.set()


def run_probe_and_save():
    try:
        report = probe.run_probe()
        save_json(PROBE_PATH, report)
        return report
    except Exception as e:
        log("ERROR", "探测失败: %s" % e)
        return load_json(PROBE_PATH, {})


def snapshot():
    with LOCK:
        data = {
            k: copy.deepcopy(v) for k, v in STATE.items()
            if k not in ("started_at",)
        }
    data["started_at"] = STATE["started_at"]
    data["config"] = copy.deepcopy(MONITOR.config)
    return data


class Handler(BaseHTTPRequestHandler):
    server_version = "SynoFanMonitor/1.0"

    def log_message(self, fmt, *args):
        pass

    def _authorized(self):
        token = MONITOR.config.get("web", {}).get("token", "")
        if not token:
            return True
        auth = self.headers.get("Authorization", "")
        qs = parse_qs(urlparse(self.path).query)
        return auth == "Bearer " + token or qs.get("token", [""])[0] == token

    def _send(self, code, body, content_type="application/json; charset=utf-8"):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
        except (ValueError, json.JSONDecodeError):
            return {}

    def do_GET(self):
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        u = urlparse(self.path)
        path = u.path
        if path == "/api/state":
            return self._json(200, snapshot())
        if path == "/api/probe":
            if "refresh" in parse_qs(u.query):
                return self._json(200, MONITOR.refresh_probe())
            return self._json(200, STATE.get("probe", {}))
        if path == "/api/config":
            return self._json(200, MONITOR.config)
        if path == "/" or path == "/index.html":
            path = "/index.html"
        rel = STATIC_DIR / path.lstrip("/").replace("..", "")
        if rel.is_file() and STATIC_DIR in rel.resolve().parents:
            ctype = mimetypes.guess_type(str(rel))[0] or "application/octet-stream"
            return self._send(200, rel.read_bytes(), ctype + ("; charset=utf-8" if ctype.startswith("text") or "javascript" in ctype else ""))
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        path = urlparse(self.path).path
        body = self._body()
        if path == "/api/config":
            cfg = MONITOR.update_config(body)
            log("INFO", "配置已更新")
            return self._json(200, cfg)
        if path == "/api/fan":
            mode = body.get("mode")
            if mode == "manual":
                pct = body.get("pct")
                if pct is None:
                    return self._json(400, {"error": "missing pct"})
                res = MONITOR.thermostat.set_manual(pct)
                MONITOR.sync_control()
                log("INFO", "手动风扇: %s%% -> %s" % (pct, res.get("message")))
                return self._json(200, {"ok": res.get("ok", True), "message": res.get("message"), "control": STATE["control"]})
            if mode == "auto":
                res = MONITOR.thermostat.set_manual(None)
                MONITOR.sync_control()
                MONITOR.step(force=True)
                log("INFO", "恢复自动温控")
                return self._json(200, {"ok": True, "message": res.get("message"), "control": STATE["control"]})
            return self._json(400, {"error": "mode must be auto or manual"})
        if path == "/api/refresh":
            MONITOR.step(force=True)
            return self._json(200, snapshot())
        self._json(404, {"error": "not found"})


MONITOR = None
SERVER = None


def main():
    global MONITOR, SERVER
    DATA_DIR.mkdir(exist_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="ascii")
    MONITOR = Monitor()
    web = MONITOR.config.get("web", {})
    host = web.get("host", "127.0.0.1")
    port = int(web.get("port", 8788))
    no_auth = env_flag("WEB_NO_AUTH")
    if host in ("0.0.0.0", "::") and not web.get("token") and not no_auth:
        log("ERROR", "监听全部网卡时必须设置 web.token 或 WEB_NO_AUTH=1，已拒绝启动")
        raise SystemExit("Set web.token or WEB_NO_AUTH=1 before binding to 0.0.0.0")
    MONITOR.start()
    SERVER = ThreadingHTTPServer((host, port), Handler)
    log("INFO", "Web 仪表盘已启动: http://%s:%d%s" % (
        "127.0.0.1" if host in ("0.0.0.0", "::") else host, port,
        " (无鉴权模式，仅可信局域网使用)" if no_auth else ""
    ))
    print("syno-fan-monitor running at http://%s:%d" % (host, port), flush=True)

    def handle_signal(signum, frame):
        threading.Thread(target=SERVER.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    try:
        SERVER.serve_forever()
    finally:
        MONITOR.stop()
        SERVER.server_close()
        try:
            PID_PATH.unlink()
        except OSError:
            pass
        log("INFO", "服务已停止")


if __name__ == "__main__":
    main()
