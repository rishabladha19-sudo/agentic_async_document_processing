"""Append-only style updates: overwrite one JSON file per job with latest queue/progress hints."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Job, JobStatus, TokenUsage

logger = logging.getLogger(__name__)


def _progress_dir() -> Path | None:
    settings = get_settings()
    raw = (settings.job_progress_file_dir or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create job progress directory %s: %s", p, exc)
        return None
    return p


def record_job_progress(db: Session, job_id: UUID, phase: str) -> None:
    """Overwrite results/.../<job_id>.json with current status, poll hints, and token total."""
    root = _progress_dir()
    if root is None:
        return
    try:
        job = db.query(Job).filter(Job.id == job_id).first()
        if not job:
            return
        token_total = int(
            db.query(func.coalesce(func.sum(TokenUsage.total_tokens), 0))
            .filter(TokenUsage.job_id == job.id)
            .scalar()
            or 0
        )
        settings = get_settings()
        path = root / f"{job_id}.json"
        st = job.status.value if isinstance(job.status, JobStatus) else str(job.status)
        at = job.analysis_type.value if hasattr(job.analysis_type, "value") else str(job.analysis_type)
        poll_path = f"/jobs/{job_id}"
        base = (settings.public_api_base_url or "").strip().rstrip("/")
        poll_absolute = f"{base}{poll_path}" if base else None

        payload: dict = {
            "job_id": str(job_id),
            "phase": phase,
            "status": st,
            "analysis_type": at,
            "correlation_id": job.correlation_id,
            "document_url": (job.document_url or "")[:800],
            "tokens_total_so_far": token_total,
            "queue": {
                "broker": "Redis (Celery)",
                "task": "process_job_task",
                "celery_queue": "jobs",
                "note": "Job row is durable in Postgres; worker consumes from Redis.",
            },
            "where_to_get_full_result": {
                "http": "GET",
                "path": poll_path,
                "absolute_url": poll_absolute,
                "description": "Authoritative JSON (status, result_json, errors, tokens) from the API.",
            },
            "this_progress_file": str(path.resolve()),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if job.error_code:
            payload["error_code"] = job.error_code
            payload["error_message"] = (job.error_message or "")[:4000]
        if st == "completed" and job.result_json:
            payload["result_ready"] = True
            if isinstance(job.result_json, dict):
                payload["result_top_level_keys"] = list(job.result_json.keys())

        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    except Exception:
        logger.exception("Failed to write job progress file for job_id=%s phase=%s", job_id, phase)
