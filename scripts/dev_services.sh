#!/usr/bin/env bash
# 本地裸机运行两个服务（无需 docker）。docker compose 是首选启动方式。
# 用法: scripts/dev_services.sh [start|stop|restart|status] [central|store|all]
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_ROOT="${DATA_ROOT:-$ROOT/data}"
PID_DIR="$DATA_ROOT/run"
LOG_DIR="$DATA_ROOT/logs"
mkdir -p "$PID_DIR" "$LOG_DIR" "$DATA_ROOT/central" "$DATA_ROOT/store"

PORT_CENTRAL="${PORT_CENTRAL:-8000}"
PORT_STORE="${PORT_STORE:-8001}"

pid_file() { echo "$PID_DIR/$1.pid"; }

is_running() {
  local pid; pid="$(cat "$(pid_file "$1")" 2>/dev/null || true)"
  [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null
}

start_one() {
  local role="$1" port="$2"
  if is_running "$role"; then echo "$role already running (pid $(cat "$(pid_file "$role")"))"; return 0; fi
  local dir="$DATA_ROOT/$role"; mkdir -p "$dir"
  local pid
  pid="$(
    cd "$ROOT" || exit 1
    ROLE="$role" \
    DATA_DIR="$dir" \
    CENTRAL_URL="http://127.0.0.1:$PORT_CENTRAL" \
    STORE_URL="http://127.0.0.1:$PORT_STORE" \
    SELF_URL="http://127.0.0.1:$port" \
    nohup python3 -m uvicorn app.main:app --host 0.0.0.0 --port "$port" \
      >>"$LOG_DIR/$role.log" 2>&1 &
    echo $!
  )"
  echo "$pid" > "$(pid_file "$role")"
  sleep 1.5
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "$role FAILED to start on :$port — recent log:" >&2
    tail -n 20 "$LOG_DIR/$role.log" >&2 || true
    return 1
  fi
  echo "started $role on :$port (pid $pid)"
}

stop_one() {
  local role="$1"
  if is_running "$role"; then
    local pid; pid="$(cat "$(pid_file "$role")")"
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 0.25; done
    kill -KILL "$pid" 2>/dev/null || true
    echo "stopped $role"
  else
    echo "$role not running"
  fi
  rm -f "$(pid_file "$role")"
}

case "${1:-start}" in
  start)
    target="${2:-all}"
    [ "$target" = "central" ] || [ "$target" = "all" ] && start_one central "$PORT_CENTRAL"
    [ "$target" = "store" ] || [ "$target" = "all" ] && start_one store "$PORT_STORE"
    ;;
  stop)
    target="${2:-all}"
    [ "$target" = "central" ] || [ "$target" = "all" ] && stop_one central
    [ "$target" = "store" ] || [ "$target" = "all" ] && stop_one store
    ;;
  restart)
    target="${2:-all}"
    "$0" stop "$target"; "$0" start "$target"
    ;;
  status)
    for r in central store; do
      if is_running "$r"; then echo "$r RUNNING pid=$(cat "$(pid_file "$r")")"; else echo "$r STOPPED"; fi
    done
    ;;
  *)
    echo "usage: $0 [start|stop|restart|status] [central|store|all]"; exit 2 ;;
esac
