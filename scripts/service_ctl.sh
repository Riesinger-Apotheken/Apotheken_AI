#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="/home/ubuntu/apotheken-ai"
cd "$BASE_DIR"
mkdir -p "$BASE_DIR/data/qdrant/storage" "$BASE_DIR/data/qdrant/snapshots" "$BASE_DIR/logs"

QDRANT_BIN="$BASE_DIR/bin/qdrant"
QDRANT_CFG="$BASE_DIR/qdrant_config.yaml"
QDRANT_PID="$BASE_DIR/data/qdrant.pid"

UVICORN_BIN="$BASE_DIR/.venv/bin/uvicorn"
ORCH_PID="$BASE_DIR/data/orchestrator.pid"

is_alive() {
  local pid_file="$1"
  if [[ -f "$pid_file" ]]; then
    local pid
    pid=$(cat "$pid_file" 2>/dev/null || true)
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
  fi
  return 1
}

start_qdrant() {
  if is_alive "$QDRANT_PID"; then
    return 0
  fi
  nohup "$QDRANT_BIN" --config-path "$QDRANT_CFG" >>"$BASE_DIR/logs/qdrant.log" 2>&1 </dev/null &
  echo $! >"$QDRANT_PID"
  for _ in $(seq 1 20); do
    if curl -sf http://127.0.0.1:6333/healthz >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.5
  done
  echo "Warning: Qdrant did not respond on :6333/healthz within 10s" >&2
}

start_orchestrator() {
  if is_alive "$ORCH_PID"; then
    return 0
  fi
  nohup "$UVICORN_BIN" apotheken_ai.server:app --host 0.0.0.0 --port 8088 >>"$BASE_DIR/logs/orchestrator.log" 2>&1 </dev/null &
  echo $! >"$ORCH_PID"
  for _ in $(seq 1 20); do
    if curl -sf http://127.0.0.1:8088/health >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.5
  done
  echo "Warning: Orchestrator did not respond on :8088/health within 10s" >&2
}

stop_proc() {
  local pid_file="$1"
  local name="$2"
  if is_alive "$pid_file"; then
    local pid
    pid=$(cat "$pid_file")
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 15); do
      if ! kill -0 "$pid" 2>/dev/null; then
        break
      fi
      sleep 0.3
    done
    kill -9 "$pid" 2>/dev/null || true
    echo "Stopped $name (PID $pid)"
  fi
  rm -f "$pid_file"
}

cmd="${1:-status}"
case "$cmd" in
  start|ensure)
    start_qdrant
    start_orchestrator
    ;;
  stop)
    stop_proc "$ORCH_PID" "apotheken-ai"
    stop_proc "$QDRANT_PID" "qdrant"
    ;;
  restart)
    stop_proc "$ORCH_PID" "apotheken-ai"
    stop_proc "$QDRANT_PID" "qdrant"
    start_qdrant
    start_orchestrator
    ;;
  status)
    echo -n "qdrant: "
    if is_alive "$QDRANT_PID"; then echo "running (PID $(cat "$QDRANT_PID"))"; else echo "stopped"; fi
    echo -n "apotheken-ai: "
    if is_alive "$ORCH_PID"; then echo "running (PID $(cat "$ORCH_PID"))"; else echo "stopped"; fi
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|status|ensure}" >&2
    exit 2
    ;;
esac
