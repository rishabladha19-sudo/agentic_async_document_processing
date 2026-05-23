from datetime import datetime, timezone
from uuid import UUID

from celery.utils.log import get_task_logger
from sqlalchemy import func

from app.config import get_settings
from app.db import SessionLocal
from app.errors import AppError, RetryableJobError, TokenBudgetExceededError
from app.models import Job, JobStatus, TokenUsage
from app.observability import (
    correlation_id_ctx,
    job_processing_latency_seconds,
    job_retries_total,
    jobs_completed_total,
    jobs_failed_total,
    llm_estimated_cost_usd_total,
    llm_tokens_total,
)
from app.services.analysis import build_prompt, validate_output
from app.services.document import fetch_document_text
from app.services.gemini_client import run_gemini_prompt
from app.services.job_progress_file import record_job_progress
from app.state import transition_job
from app.worker.celery_app import celery_app

settings = get_settings()
logger = get_task_logger(__name__)


@celery_app.task(bind=True, max_retries=settings.llm_max_retries, autoretry_for=(RetryableJobError,), retry_backoff=True)
def process_job_task(self, job_id: str) -> None:
    started = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        job = db.query(Job).filter(Job.id == UUID(job_id)).first()
        if not job:
            logger.error("Job not found", extra={"job_id": job_id, "event": "missing_job"})
            return

        correlation_id_ctx.set(job.correlation_id)

        if job.status in {JobStatus.completed, JobStatus.failed}:
            return

        # Resume: validation phase persisted a candidate payload (crash-safe redelivery).
        if job.status == JobStatus.validating and job.candidate_result_json is not None:
            _finalize_from_candidate(db, job, started)
            return

        # Legacy or inconsistent rows: re-run LLM path from processing.
        if job.status == JobStatus.validating and job.candidate_result_json is None:
            evt = transition_job(
                job,
                JobStatus.processing,
                event_type="resume_missing_candidate",
                payload={"reason": "worker_restart_without_candidate"},
            )
            db.add(evt)
            db.commit()
            db.refresh(job)
            record_job_progress(db, job.id, "processing_after_resume_validate_cleanup")

        if job.status == JobStatus.queued:
            evt = transition_job(job, JobStatus.processing, event_type="started")
            db.add(evt)
            db.commit()
            db.refresh(job)
            record_job_progress(db, job.id, "processing_started_worker")

        if job.status != JobStatus.processing:
            logger.error(
                "Unexpected job status after init",
                extra={"job_id": str(job.id), "status": job.status.value, "event": "unexpected_status"},
            )
            _fail_job(db, job_id, "inconsistent_job_state", f"Cannot process job in status {job.status.value}")
            return

        document_text = fetch_document_text(
            job.document_url,
            settings.llm_timeout_seconds,
            settings.max_document_bytes,
            block_private_hosts=settings.block_private_document_hosts,
            ssl_verify=settings.document_fetch_ssl_verify,
        )
        consumed = _get_token_total(db, job.id)
        if consumed >= settings.max_tokens_per_job:
            raise TokenBudgetExceededError("Token budget already exhausted before LLM call")

        prompt = build_prompt(job.analysis_type, document_text)
        payload, prompt_tokens, completion_tokens, total_tokens = run_gemini_prompt(prompt)
        consumed += total_tokens
        if consumed > settings.max_tokens_per_job:
            raise TokenBudgetExceededError(
                f"Token budget exceeded: {consumed} > {settings.max_tokens_per_job}"
            )

        job.candidate_result_json = payload
        db.add(
            TokenUsage(
                job_id=job.id,
                provider="gemini",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                estimated_cost_usd=None,
            )
        )
        llm_tokens_total.inc(total_tokens)
        est_cost = (total_tokens / 1_000_000.0) * settings.llm_cost_usd_per_1m_tokens
        llm_estimated_cost_usd_total.inc(est_cost)

        evt = transition_job(job, JobStatus.validating, event_type="validating")
        db.add(evt)
        db.commit()
        db.refresh(job)
        record_job_progress(db, job.id, "validating_candidate_stored")

        validate_output(job.analysis_type, payload)

        evt = transition_job(job, JobStatus.completed, event_type="completed")
        job.result_json = payload
        job.candidate_result_json = None
        job.error_code = None
        job.error_message = None
        job.completed_at = datetime.now(timezone.utc)
        db.add(evt)
        db.commit()
        db.refresh(job)
        record_job_progress(db, job.id, "completed")

        jobs_completed_total.inc()
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        job_processing_latency_seconds.observe(elapsed)
    except RetryableJobError as exc:
        job_retries_total.inc()
        try:
            self.retry(exc=exc)
        except Exception:
            _fail_job(db, job_id, "retry_exhausted", str(exc))
    except TokenBudgetExceededError as exc:
        _fail_job(db, job_id, exc.code, exc.message)
    except AppError as exc:
        _fail_job(db, job_id, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001
        _fail_job(db, job_id, "unhandled_error", str(exc))
    finally:
        db.close()


def _finalize_from_candidate(db, job: Job, started: datetime) -> None:
    payload = job.candidate_result_json
    if not isinstance(payload, dict):
        _fail_job(db, str(job.id), "invalid_candidate_payload", "Stored candidate result is not a valid object")
        return

    validate_output(job.analysis_type, payload)

    evt = transition_job(job, JobStatus.completed, event_type="completed_after_resume")
    job.result_json = payload
    job.candidate_result_json = None
    job.error_code = None
    job.error_message = None
    job.completed_at = datetime.now(timezone.utc)
    db.add(evt)
    db.commit()
    db.refresh(job)
    record_job_progress(db, job.id, "completed_from_candidate_resume")

    jobs_completed_total.inc()
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    job_processing_latency_seconds.observe(elapsed)


def _get_token_total(db, job_id: UUID) -> int:
    value = (
        db.query(func.coalesce(func.sum(TokenUsage.total_tokens), 0))
        .filter(TokenUsage.job_id == job_id)
        .scalar()
    )
    return int(value or 0)


def _fail_job(db, job_id: str, code: str, message: str) -> None:
    job = db.query(Job).filter(Job.id == UUID(job_id)).first()
    if not job or job.status in {JobStatus.completed, JobStatus.failed}:
        return

    if job.status != JobStatus.failed:
        try:
            evt = transition_job(job, JobStatus.failed, event_type="failed", payload={"code": code})
            db.add(evt)
        except ValueError:
            job.status = JobStatus.failed

    job.candidate_result_json = None
    job.error_code = code
    job.error_message = message
    job.completed_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(job)
    record_job_progress(db, job.id, "failed_terminal")
    jobs_failed_total.inc()
