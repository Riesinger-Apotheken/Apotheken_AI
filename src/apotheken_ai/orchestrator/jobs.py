from __future__ import annotations

import datetime as dt
import json
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from apotheken_ai.config import get_settings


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
    return d


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def create_job(job_type: str, params: dict[str, Any]) -> JobRecord:
    job_id = uuid.uuid4().hex[:12]
    now = _now()
    rec = JobRecord(
        job_id=job_id,
        job_type=job_type,
        status="queued",
        created_at=now,
        updated_at=now,
        params=params,
        logs=[f"[{now}] Job erstellt ({job_type})"],
    )
    save_job(rec)
    return rec


def save_job(rec: JobRecord) -> None:
    rec.updated_at = _now()
    path = _jobs_dir() / f"{rec.job_id}.json"
    path.write_text(rec.model_dump_json(indent=2), encoding="utf-8")


def load_job(job_id: str) -> JobRecord | None:
    path = _jobs_dir() / f"{job_id}.json"
    if not path.exists():
        return None
    return JobRecord.model_validate_json(path.read_text(encoding="utf-8"))


def list_jobs(limit: int = 30) -> list[JobRecord]:
    files = sorted(_jobs_dir().glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out: list[JobRecord] = []
    for p in files[:limit]:
        try:
            out.append(JobRecord.model_validate_json(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def append_log(rec: JobRecord, message: str) -> None:
    rec.logs.append(f"[{_now()}] {message}")
    save_job(rec)
