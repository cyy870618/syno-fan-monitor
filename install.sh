#!/bin/sh
# Install syno-fan-monitor on Synology DSM (run as root).
# Usage: sudo sh install.sh [target_dir]
set -e

SRC_DIR=$(cd "$(dirname "$0")" && pwd)
DST_DIR=${1:-/volume1/docker/syno-fan-monitor}

if [ "$(id -u)" != "0" ]; then
  echo "请以 root 运行: sudo sh install.sh" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "未找到 python3，请先在套件中心安装 Python 3" >&2
  exit 1
fi

mkdir -p "$DST_DIR/data" "$DST_DIR/static"
cp "$SRC_DIR"/*.py "$SRC_DIR"/config.json "$SRC_DIR"/install.sh "$SRC_DIR"/start.sh "$DST_DIR/"
cp "$SRC_DIR"/static/index.html "$DST_DIR/static/"
chmod 755 "$DST_DIR"/*.sh

echo "已安装到: $DST_DIR"
echo "---- 硬件探测 ----"
python3 "$DST_DIR/probe.py" > "$DST_DIR/data/probe.json" || true
python3 - "$DST_DIR/data/probe.json" <<'PY'
import json,sys
try:
    d=json.load(open(sys.argv[1],encoding='utf-8'))
    c=d.get('capabilities',{})
    print("CPU 温度:", "可用" if c.get('cpu_temp') else "不可用")
    print("硬盘温度:", "可用" if c.get('disk_temp') else "不可用")
    print("风扇 RPM:", "可用" if c.get('fan_rpm') else "不可用")
    print("可写 PWM:", c.get('pwm') or "无")
    print("DSM 模式接口:", "可用" if c.get('dsm_mode') else "未检测到")
except Exception as e:
    print("探测报告解析失败:", e)
PY
echo "---- 启动 ----"
echo "手动启动: sudo sh $DST_DIR/start.sh"
echo "浏览器访问: http://<NAS_IP>:8788"
echo "---- 开机自启 ----"
echo "DSM 控制面板 -> 任务计划 -> 新增 -> 触发的任务 -> 用户定义的脚本:"
echo "  事件: 开机; 执行用户: root; 脚本: sh $DST_DIR/start.sh"
echo "---- 安全提示 ----"
echo "默认仅监听 127.0.0.1。如需局域网访问，请在 config.json 将 web.host 改为 0.0.0.0 并务必设置 web.token。"
