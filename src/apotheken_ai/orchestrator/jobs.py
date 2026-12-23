from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Literal

from pydantic import BaseModel, Field, field_validator

from apotheken_ai.config import get_settings
from apotheken_ai.privacy import redact_accidental_pii

HR_JOB_TYPES = frozenset({"hr_doc", "personal_inbox"})
JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")
SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def validate_job_id(job_id: str) -> str:
    clean = (job_id or "").strip().lower()
    if not JOB_ID_RE.match(clean):
        raise ValueError(f"Invalid job_id '{job_id}': must match ^[0-9a-f]{{12}}$")
    return clean


def validate_session_id(session_id: str) -> str:
    clean = (session_id or "").strip()
    if not SESSION_ID_RE.match(clean):
        raise ValueError(f"Invalid session_id '{session_id}': must match ^[a-zA-Z0-9_-]{{1,64}}$")
    return clean


class JobRecord(BaseModel):
    job_id: str
    job_type: str
    status: Literal["queued", "running", "completed", "failed"] = "queued"
    created_at: str
    updated_at: str
    params: dict[str, Any] = Field(default_factory=dict)
    logs: list[str] = Field(default_factory=list)
    result: dict[str, Any] = Field(default_factory=dict)
    error: str = ""

    @field_validator("job_id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        return validate_job_id(value)


def _db_path() -> Path:
    data_dir = get_settings().data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "orchestrator.db"


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            job_id TEXT PRIMARY KEY,
            job_type TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            params_json TEXT NOT NULL,
            logs_json TEXT NOT NULL,
            result_json TEXT NOT NULL,
            error TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_updated_at ON jobs(updated_at DESC)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_sessions (
            session_id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            messages_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = _db_path()
    is_new = not path.exists()
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        _ensure_schema(conn)
        if is_new or path.exists():
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        yield conn
        conn.commit()
    finally:
        conn.close()


def _sanitize_value(val: Any, *, strict_hr: bool) -> Any:
    if isinstance(val, str):
        return redact_accidental_pii(val, strict_hr=strict_hr)
    if isinstance(val, list):
        return [_sanitize_value(x, strict_hr=strict_hr) for x in val]
    if isinstance(val, dict):
        return {k: _sanitize_value(v, strict_hr=strict_hr) for k, v in val.items()}
    return val


def sanitize_job_params(job_type: str, params: dict[str, Any]) -> dict[str, Any]:
    """Return a PII-redacted copy of job params safe for persistence and API exposure."""
    strict_hr = job_type in HR_JOB_TYPES
    clean: dict[str, Any] = {}
    for key, val in (params or {}).items():
        if key == "local_pii":
            if isinstance(val, dict):
                if val.get("redacted") is True and "provided_keys" in val:
                    clean[key] = {
                        "redacted": True,
                        "provided_keys": sorted(str(k) for k in val.get("provided_keys", [])),
                    }
                else:
                    clean[key] = {
                        "redacted": True,
                        "provided_keys": sorted(str(k) for k, v in val.items() if str(v or "").strip()),
                    }
            else:
                clean[key] = {"redacted": True, "provided_keys": []}
        elif key in ("instructions", "raw_text"):
            if isinstance(val, str):
                if val.startswith("[REDACTED_EPHEMERAL len=") or not val:
                    clean[key] = val
                else:
                    clean[key] = f"[REDACTED_EPHEMERAL len={len(val)}]"
            else:
                clean[key] = ""
        else:
            clean[key] = _sanitize_value(val, strict_hr=strict_hr)
    return clean


def sanitize_job_record(rec: JobRecord) -> JobRecord:
    """Redact any accidental PII in params, logs, and error fields before persistence/return."""
    strict_hr = rec.job_type in HR_JOB_TYPES
    rec.params = sanitize_job_params(rec.job_type, rec.params)
    rec.logs = [redact_accidental_pii(line, strict_hr=strict_hr) for line in rec.logs]
    rec.error = redact_accidental_pii(rec.error, strict_hr=strict_hr)
    return rec


def _row_to_job(row: sqlite3.Row) -> JobRecord:
    rec = JobRecord(
        job_id=row["job_id"],
        job_type=row["job_type"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        params=json.loads(row["params_json"]),
        logs=json.loads(row["logs_json"]),
        result=json.loads(row["result_json"]),
        error=row["error"],
    )
    return sanitize_job_record(rec)


def create_job(job_type: str, params: dict[str, Any]) -> JobRecord:
    job_id = uuid.uuid4().hex[:12]
    now = _now()
    rec = JobRecord(
        job_id=job_id,
        job_type=job_type,
        status="queued",
        created_at=now,
        updated_at=now,
        params=sanitize_job_params(job_type, params),
        logs=[f"[{now}] Job erstellt ({job_type})"],
    )
    save_job(rec)
    return rec


def save_job(rec: JobRecord) -> None:
    validate_job_id(rec.job_id)
    sanitize_job_record(rec)
    rec.updated_at = _now()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (job_id, job_type, status, created_at, updated_at, params_json, logs_json, result_json, error)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                job_type=excluded.job_type,
                status=excluded.status,
                updated_at=excluded.updated_at,
                params_json=excluded.params_json,
                logs_json=excluded.logs_json,
                result_json=excluded.result_json,
                error=excluded.error
            """,
            (
                rec.job_id,
                rec.job_type,
                rec.status,
                rec.created_at,
                rec.updated_at,
                json.dumps(rec.params, ensure_ascii=False),
                json.dumps(rec.logs, ensure_ascii=False),
                json.dumps(rec.result, ensure_ascii=False),
                rec.error,
            ),
        )


def load_job(job_id: str) -> JobRecord | None:
    clean_id = validate_job_id(job_id)
    with _connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (clean_id,)).fetchone()
        if row is None:
            return None
        return _row_to_job(row)


def list_jobs(limit: int = 30) -> list[JobRecord]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (max(1, int(limit)),)
        ).fetchall()
        return [_row_to_job(r) for r in rows]


def find_active_content_pack_job(slug: str) -> JobRecord | None:
    """Return an active (queued/running) content_pack job matching the normalized article slug."""
    from apotheken_ai.mcp_servers.mcp_nextcloud import slugify

    target = slugify(slug or "")
    if not target:
        return None
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE job_type = 'content_pack' AND status IN ('queued', 'running') ORDER BY created_at DESC"
        ).fetchall()
    for row in rows:
        rec = _row_to_job(row)
        candidate = slugify(str(rec.params.get("slug") or rec.params.get("title") or ""))
        if candidate == target:
            return rec
    return None


def append_log(rec: JobRecord, message: str) -> None:
    strict_hr = rec.job_type in HR_JOB_TYPES
    rec.logs.append(f"[{_now()}] {redact_accidental_pii(message, strict_hr=strict_hr)}")
    save_job(rec)


def _is_expired(rec: JobRecord, now_ts: float) -> bool:
    settings = get_settings()
    try:
        file_ts = dt.datetime.fromisoformat(rec.updated_at).timestamp()
    except Exception:
        return False
    max_age_s = (
        settings.hr_job_retention_hours * 3600
        if rec.job_type in HR_JOB_TYPES
        else settings.job_retention_hours * 3600
    )
    return (now_ts - file_ts) > max_age_s


def cleanup_expired_jobs() -> dict[str, int]:
    """Delete expired SQLite job records and stale chat sessions (> 24h)."""
    now_ts = time.time()
    deleted = 0
    scrubbed = 0
    chat_cutoff = dt.datetime.fromtimestamp(now_ts - 86400, tz=dt.timezone.utc).isoformat()

    with _connect() as conn:
        rows = conn.execute("SELECT * FROM jobs").fetchall()
        for row in rows:
            rec = _row_to_job(row)
            if _is_expired(rec, now_ts):
                conn.execute("DELETE FROM jobs WHERE job_id = ?", (rec.job_id,))
                deleted += 1
            else:
                # Rewrite if unredacted JSON existed in SQLite
                sanitized_params = json.dumps(rec.params, ensure_ascii=False)
                sanitized_logs = json.dumps(rec.logs, ensure_ascii=False)
                if (
                    sanitized_params != row["params_json"]
                    or sanitized_logs != row["logs_json"]
                    or rec.error != row["error"]
                ):
                    conn.execute(
                        "UPDATE jobs SET params_json=?, logs_json=?, error=? WHERE job_id=?",
                        (sanitized_params, sanitized_logs, rec.error, rec.job_id),
                    )
                    scrubbed += 1
        conn.execute("DELETE FROM chat_sessions WHERE updated_at < ?", (chat_cutoff,))
    return {"deleted": deleted, "scrubbed": scrubbed}


def init_job_store_and_recover() -> dict[str, int]:
    """Initialize SQLite store, migrate legacy data/jobs/*.json files, mark crashed jobs failed, and purge expired records."""
    now = _now()
    now_ts = time.time()
    migrated = 0
    deleted = 0
    recovered = 0
    legacy_dir = get_settings().data_dir / "jobs"

    with _connect() as conn:
        if legacy_dir.exists() and legacy_dir.is_dir():
            for p in list(legacy_dir.glob("*.json")):
                try:
                    raw = p.read_text(encoding="utf-8")
                    rec = JobRecord.model_validate_json(raw)
                    sanitize_job_record(rec)
                    if _is_expired(rec, now_ts):
                        p.unlink(missing_ok=True)
                        deleted += 1
                        continue
                    conn.execute(
                        """
                        INSERT INTO jobs (job_id, job_type, status, created_at, updated_at, params_json, logs_json, result_json, error)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(job_id) DO NOTHING
                        """,
                        (
                            rec.job_id,
                            rec.job_type,
                            rec.status,
                            rec.created_at,
                            rec.updated_at,
                            json.dumps(rec.params, ensure_ascii=False),
                            json.dumps(rec.logs, ensure_ascii=False),
                            json.dumps(rec.result, ensure_ascii=False),
                            rec.error,
                        ),
                    )
                    p.unlink(missing_ok=True)
                    migrated += 1
                except Exception:
                    continue

        cur = conn.execute(
            "SELECT * FROM jobs WHERE status IN ('queued', 'running')"
        ).fetchall()
        for row in cur:
            logs = json.loads(row["logs_json"])
            logs.append(f"[{now}] FEHLER: Interrupted by orchestrator restart")
            conn.execute(
                "UPDATE jobs SET status='failed', error=?, updated_at=?, logs_json=? WHERE job_id=?",
                (
                    "Interrupted by orchestrator restart",
                    now,
                    json.dumps(logs, ensure_ascii=False),
                    row["job_id"],
                ),
            )
            recovered += 1

    exp = cleanup_expired_jobs()
    return {
        "migrated": migrated,
        "recovered": recovered,
        "deleted": deleted + exp["deleted"],
        "scrubbed": migrated + exp["scrubbed"],
    }


def cleanup_and_scrub_jobs_on_disk() -> dict[str, int]:
    """Backward-compatible entry point running migration, crash recovery, scrubbing, and TTL cleanup."""
    return init_job_store_and_recover()


def load_chat_session(session_id: str, agent_id: str) -> list[dict[str, Any]]:
    if not (session_id or "").strip():
        return []
    clean_sid = validate_session_id(session_id)
    with _connect() as conn:
        row = conn.execute(
            "SELECT agent_id, messages_json FROM chat_sessions WHERE session_id = ?",
            (clean_sid,),
        ).fetchone()
        if row is None or row["agent_id"] != agent_id:
            return []
        return json.loads(row["messages_json"])


def save_chat_session(
    session_id: str, agent_id: str, messages: list[dict[str, Any]], max_messages: int = 12
) -> None:
    if not (session_id or "").strip():
        return
    clean_sid = validate_session_id(session_id)
    trimmed = messages[-max_messages:]
    now = _now()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO chat_sessions (session_id, agent_id, messages_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                agent_id=excluded.agent_id,
                messages_json=excluded.messages_json,
                updated_at=excluded.updated_at
            """,
            (clean_sid, agent_id, json.dumps(trimmed, ensure_ascii=False), now),
        )
