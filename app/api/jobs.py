from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AnalysisType, Job, JobEvent, JobStatus, TokenUsage
from app.observability import jobs_submitted_total
from app.schemas import JobCreatedMinimal, JobCreateRequest, JobListResponse, JobResponse
from app.services.idempotency import build_idempotency_key
from app.services.job_progress_file import record_job_progress
from app.worker.tasks import process_job_task

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _maybe_pretty_json(model: BaseModel, pretty: bool) -> BaseModel | Response:
    """Return compact JSON by default; indent when ?pretty=1 for terminal use."""
    if pretty:
        return Response(
            content=model.model_dump_json(indent=2),
            media_type="application/json",
        )
    return model


def _accepted_json_response(
    job_id: UUID,
    *,
    idempotent_reuse: bool,
) -> JSONResponse:
    body = JobCreatedMinimal(job_id=job_id).model_dump(mode="json")
    headers: dict[str, str] = {"Location": f"/jobs/{job_id}"}
    if idempotent_reuse:
        headers["X-Idempotent-Reuse"] = "true"
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=body, headers=headers)


@router.post("", response_model=JobCreatedMinimal, status_code=status.HTTP_202_ACCEPTED)
def create_job(payload: JobCreateRequest, request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    idempotency_key = build_idempotency_key(str(payload.document_url), payload.analysis_type)

    existing = db.query(Job).filter(Job.idempotency_key == idempotency_key).first()
    if existing:
        db.refresh(existing)
        record_job_progress(db, existing.id, "post_accepted_idempotent_existing")
        return _accepted_json_response(existing.id, idempotent_reuse=True)

    corr_id = request.headers.get("X-Correlation-ID") or request.state.correlation_id
    job = Job(
        idempotency_key=idempotency_key,
        document_url=str(payload.document_url),
        analysis_type=payload.analysis_type,
        status=JobStatus.queued,
        correlation_id=corr_id,
    )
    db.add(job)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.query(Job).filter(Job.idempotency_key == idempotency_key).first()
        if existing:
            db.refresh(existing)
            record_job_progress(db, existing.id, "post_accepted_idempotent_race")
            return _accepted_json_response(existing.id, idempotent_reuse=True)
        raise

    db.add(
        JobEvent(
            job_id=job.id,
            from_status=None,
            to_status=JobStatus.queued,
            event_type="created",
            event_payload_json={},
        )
    )
    db.commit()
    db.refresh(job)
    record_job_progress(db, job.id, "post_accepted_enqueued_celery")

    process_job_task.delay(str(job.id))
    jobs_submitted_total.inc()
    return _accepted_json_response(job.id, idempotent_reuse=False)


@router.get("/{job_id}", response_model=JobResponse)
def get_job(
    job_id: UUID,
    pretty: bool = Query(False, description="Indent JSON for humans."),
    db: Session = Depends(get_db),
) -> JobResponse | Response:
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    token_total = db.query(func.coalesce(func.sum(TokenUsage.total_tokens), 0)).filter(TokenUsage.job_id == job.id).scalar() or 0
    body = JobResponse(
        id=job.id,
        document_url=job.document_url,
        analysis_type=job.analysis_type,
        status=job.status,
        correlation_id=job.correlation_id,
        result_json=job.result_json,
        error_code=job.error_code,
        error_message=job.error_message,
        created_at=job.created_at,
        updated_at=job.updated_at,
        completed_at=job.completed_at,
        token_total=int(token_total),
    )
    return _maybe_pretty_json(body, pretty)


@router.get("", response_model=JobListResponse)
@router.get("/", response_model=JobListResponse, include_in_schema=False)
def list_jobs(
    status_filter: JobStatus | None = Query(default=None, alias="status"),
    analysis_type: AnalysisType | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    pretty: bool = Query(False, description="Indent JSON for humans (e.g. curl)."),
    db: Session = Depends(get_db),
) -> JobListResponse | Response:
    query = db.query(Job)
    if status_filter:
        query = query.filter(Job.status == status_filter)
    if analysis_type:
        query = query.filter(Job.analysis_type == analysis_type)
    if date_from:
        query = query.filter(Job.created_at >= date_from)
    if date_to:
        query = query.filter(Job.created_at <= date_to)

    total = query.count()
    jobs = query.order_by(Job.created_at.desc()).offset(offset).limit(limit).all()

    token_totals = {
        row[0]: int(row[1] or 0)
        for row in (
            db.query(TokenUsage.job_id, func.coalesce(func.sum(TokenUsage.total_tokens), 0))
            .group_by(TokenUsage.job_id)
            .all()
        )
    }

    items = [
        JobResponse(
            id=job.id,
            document_url=job.document_url,
            analysis_type=job.analysis_type,
            status=job.status,
            correlation_id=job.correlation_id,
            result_json=job.result_json,
            error_code=job.error_code,
            error_message=job.error_message,
            created_at=job.created_at,
            updated_at=job.updated_at,
            completed_at=job.completed_at,
            token_total=token_totals.get(job.id, 0),
        )
        for job in jobs
    ]

    return _maybe_pretty_json(JobListResponse(jobs=items, total=total), pretty)
