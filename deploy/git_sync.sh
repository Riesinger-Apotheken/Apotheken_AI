#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="${APOTHEKEN_AI_DIR:-/home/ubuntu/apotheken-ai}"
BRANCH="${APOTHEKEN_GIT_BRANCH:-master}"
LOCK_FILE="/tmp/apotheken_git_sync.lock"
UV_BIN="/home/ubuntu/.local/bin/uv"
PYTEST_BIN="$REPO_DIR/.venv/bin/pytest"
PYTHON_BIN="$REPO_DIR/.venv/bin/python3"
DB_PATH="$REPO_DIR/data/orchestrator.db"

FORCE=0
if [[ "${1:-}" == "--force" ]]; then
  FORCE=1
elif [[ -n "${1:-}" ]]; then
  echo "Usage: $0 [--force]" >&2
  exit 2
fi

if [[ "${APOTHEKEN_GIT_SYNC_LOCKED:-}" != "1" ]]; then
  export APOTHEKEN_GIT_SYNC_LOCKED=1
  exec /usr/bin/flock -n -E 0 "$LOCK_FILE" "$0" "$@"
fi

run_as_ubuntu() {
  if [[ "$(id -un)" == "ubuntu" ]]; then
    "$@"
  else
    runuser -u ubuntu -- "$@"
  fi
}

run_as_ubuntu git -C "$REPO_DIR" fetch --quiet --prune origin "$BRANCH"

LOCAL="$(run_as_ubuntu git -C "$REPO_DIR" rev-parse HEAD)"
REMOTE="$(run_as_ubuntu git -C "$REPO_DIR" rev-parse "origin/$BRANCH")"

if [[ "$LOCAL" == "$REMOTE" ]]; then
  exit 0
fi

if ! run_as_ubuntu git -C "$REPO_DIR" diff --quiet || ! run_as_ubuntu git -C "$REPO_DIR" diff --cached --quiet; then
  echo "Refusing sync: uncommitted changes present in $REPO_DIR." >&2
  exit 1
fi

if ! run_as_ubuntu git -C "$REPO_DIR" merge-base --is-ancestor "$LOCAL" "$REMOTE"; then
  echo "Refusing sync: $LOCAL is not an ancestor of $REMOTE (non-fast-forward)." >&2
  exit 1
fi

if [[ "$FORCE" -ne 1 && -f "$DB_PATH" ]]; then
  ACTIVE_JOBS="$(run_as_ubuntu "$PYTHON_BIN" -c '
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=5.0)
try:
    row = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN (\x27queued\x27, \x27running\x27)").fetchone()
    print(row[0] if row else 0)
except sqlite3.OperationalError:
    print(0)
finally:
    conn.close()
' "$DB_PATH")"
  if [[ "${ACTIVE_JOBS:-0}" -gt 0 ]]; then
    echo "Deferring git sync: $ACTIVE_JOBS queued/running job(s) active in orchestrator.db."
    exit 0
  fi
fi

CHANGED_FILES="$(run_as_ubuntu git -C "$REPO_DIR" diff --name-only "$LOCAL" "$REMOTE")"

echo "Updating $REPO_DIR from ${LOCAL:0:7} to ${REMOTE:0:7}..."
run_as_ubuntu git -C "$REPO_DIR" merge --ff-only "origin/$BRANCH"

if grep -qE '^(pyproject\.toml|uv\.lock)$' <<< "$CHANGED_FILES"; then
  echo "Dependencies changed; running uv sync --frozen --extra dev..."
  if ! run_as_ubuntu "$UV_BIN" sync --frozen --extra dev --directory "$REPO_DIR"; then
    echo "uv sync failed; rolling back to ${LOCAL:0:7}..." >&2
    run_as_ubuntu git -C "$REPO_DIR" reset --hard "$LOCAL"
    exit 1
  fi
fi

if [[ ! -x "$PYTEST_BIN" ]]; then
  echo "pytest missing; restoring dev extra via uv sync --frozen --extra dev..."
  if ! run_as_ubuntu "$UV_BIN" sync --frozen --extra dev --directory "$REPO_DIR"; then
    echo "uv sync failed; rolling back to ${LOCAL:0:7}..." >&2
    run_as_ubuntu git -C "$REPO_DIR" reset --hard "$LOCAL"
    exit 1
  fi
fi

if ! run_as_ubuntu "$PYTEST_BIN" -q "$REPO_DIR/tests"; then
  echo "pytest failed after updating to ${REMOTE:0:7}; rolling back to ${LOCAL:0:7}..." >&2
  run_as_ubuntu git -C "$REPO_DIR" reset --hard "$LOCAL"
  exit 1
fi

if grep -qE '^(src/|agents/|prompts/|pyproject\.toml$|uv\.lock$)' <<< "$CHANGED_FILES"; then
  if [[ "$EUID" -eq 0 ]]; then
    systemctl restart apotheken-orchestrator.service
    echo "Restarted apotheken-orchestrator.service."
  elif sudo -n systemctl restart apotheken-orchestrator.service 2>/dev/null; then
    echo "Restarted apotheken-orchestrator.service via sudo."
  else
    echo "Runtime files updated; run manually to apply: sudo systemctl restart apotheken-orchestrator.service"
  fi
fi

echo "Git sync complete (${LOCAL:0:7} -> ${REMOTE:0:7})."
