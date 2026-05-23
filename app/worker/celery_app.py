from celery import Celery

from app.config import get_settings

settings = get_settings()

celery_app = Celery(
    "robotic_agent",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)

celery_app.conf.update(
    task_default_queue="jobs",
    task_track_started=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    broker_connection_retry_on_startup=True,
    worker_prefetch_multiplier=1,
    imports=("app.worker.tasks",),
)

# Ensure task module is loaded when worker starts.
import app.worker.tasks  # noqa: E402, F401

from celery.signals import worker_process_init

from app.config import get_settings as _get_settings_for_worker
from app.observability import configure_logging as _configure_logging


@worker_process_init.connect
def _configure_worker_process(**_kwargs) -> None:
    _configure_logging(_get_settings_for_worker().log_level)
