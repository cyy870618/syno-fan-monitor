#!/bin/sh
# Start/stop/restart syno-fan-monitor on DSM.
# Usage: sh start.sh [start|stop|restart|status]
set -e
DIR=$(cd "$(dirname "$0")" && pwd)
PID_FILE="$DIR/data/app.pid"
LOG_FILE="$DIR/data/stdout.log"
mkdir -p "$DIR/data"

is_running() {
  [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null
}

start() {
  if is_running; then echo "已在运行 (PID $(cat "$PID_FILE"))"; return 0; fi
  cd "$DIR"
  nohup python3 "$DIR/app.py" >> "$LOG_FILE" 2>&1 &
  echo $! > "$PID_FILE"
  echo "已启动 (PID $!)"
}

stop() {
  if is_running; then kill "$(cat "$PID_FILE")" 2>/dev/null || true; fi
  rm -f "$PID_FILE"
  echo "已停止"
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) if is_running; then echo "运行中 (PID $(cat "$PID_FILE"))"; else echo "未运行"; fi ;;
  *) echo "用法: sh $0 [start|stop|restart|status]" >&2; exit 1 ;;
esac
