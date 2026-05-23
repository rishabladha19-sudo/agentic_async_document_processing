from app.models import Job, JobEvent, JobStatus

ALLOWED_TRANSITIONS: dict[JobStatus, set[JobStatus]] = {
    JobStatus.queued: {JobStatus.processing, JobStatus.failed},
    JobStatus.processing: {JobStatus.validating, JobStatus.failed},
    # Allow returning to processing when worker restarts without a persisted candidate (legacy rows).
    JobStatus.validating: {JobStatus.completed, JobStatus.failed, JobStatus.processing},
    JobStatus.completed: set(),
    JobStatus.failed: set(),
}


def transition_job(job: Job, to_status: JobStatus, event_type: str, payload: dict | None = None) -> JobEvent:
    if to_status not in ALLOWED_TRANSITIONS.get(job.status, set()):
        raise ValueError(f"Invalid state transition {job.status} -> {to_status}")

    event = JobEvent(
        job_id=job.id,
        from_status=job.status,
        to_status=to_status,
        event_type=event_type,
        event_payload_json=payload or {},
    )
    job.status = to_status
    return event
