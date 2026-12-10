from __future__ import annotations

import datetime as dt
import os
import stat
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from apotheken_ai.config import get_settings
from apotheken_ai.privacy import redact_accidental_pii

HR_JOB_TYPES = frozenset({"hr_doc", "personal_inbox"})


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


def _jobs_dir() -> Path:
    d = get_settings().data_dir / "jobs"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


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


def _write_json_atomic_0600(path: Path, payload: str) -> None:
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, path)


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
    sanitize_job_record(rec)
    rec.updated_at = _now()
    path = _jobs_dir() / f"{rec.job_id}.json"
    _write_json_atomic_0600(path, rec.model_dump_json(indent=2))


def load_job(job_id: str) -> JobRecord | None:
    path = _jobs_dir() / f"{job_id}.json"
    if not path.exists():
        return None
    rec = JobRecord.model_validate_json(path.read_text(encoding="utf-8"))
    return sanitize_job_record(rec)


def list_jobs(limit: int = 30) -> list[JobRecord]:
    files = sorted(_jobs_dir().glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out: list[JobRecord] = []
    for p in files[:limit]:
        try:
            rec = JobRecord.model_validate_json(p.read_text(encoding="utf-8"))
            out.append(sanitize_job_record(rec))
        except Exception:
            continue
    return out


def append_log(rec: JobRecord, message: str) -> None:
    strict_hr = rec.job_type in HR_JOB_TYPES
    rec.logs.append(f"[{_now()}] {redact_accidental_pii(message, strict_hr=strict_hr)}")
    save_job(rec)


def cleanup_and_scrub_jobs_on_disk() -> dict[str, int]:
    """Delete expired job files and sanitize/chmod any legacy unredacted job JSONs."""
    settings = get_settings()
    jobs_dir = _jobs_dir()
    now_ts = time.time()
    deleted = 0
    scrubbed = 0

    for p in list(jobs_dir.glob("*.json")):
        try:
            raw_text = p.read_text(encoding="utf-8")
            rec = JobRecord.model_validate_json(raw_text)
        except Exception:
            continue

        try:
            file_ts = dt.datetime.fromisoformat(rec.updated_at).timestamp()
        except Exception:
            file_ts = p.stat().st_mtime

        max_age_s = (
            settings.hr_job_retention_hours * 3600
            if rec.job_type in HR_JOB_TYPES
            else settings.job_retention_hours * 3600
        )
        if now_ts - file_ts > max_age_s:
            p.unlink(missing_ok=True)
            deleted += 1
            continue

        sanitize_job_record(rec)
        clean_json = rec.model_dump_json(indent=2)
        mode = stat.S_IMODE(p.stat().st_mode)
        if clean_json != raw_text or mode != 0o600:
            _write_json_atomic_0600(p, clean_json)
            scrubbed += 1

    return {"deleted": deleted, "scrubbed": scrubbed}
