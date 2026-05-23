import logging
import sys
import uuid
from contextvars import ContextVar

from fastapi import Request
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pythonjsonlogger import jsonlogger
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

correlation_id_ctx: ContextVar[str] = ContextVar("correlation_id", default="")

jobs_submitted_total = Counter("jobs_submitted_total", "Total jobs submitted")
jobs_completed_total = Counter("jobs_completed_total", "Total jobs completed")
jobs_failed_total = Counter("jobs_failed_total", "Total jobs failed")
job_retries_total = Counter("job_retries_total", "Total job retries")
llm_tokens_total = Counter("llm_tokens_total", "Total LLM tokens consumed")
llm_estimated_cost_usd_total = Counter("llm_estimated_cost_usd_total", "Estimated USD cost")
job_processing_latency_seconds = Histogram(
    "job_processing_latency_seconds",
    "End-to-end job processing latency",
    buckets=(0.5, 1, 2, 5, 10, 20, 30, 60, 120),
)


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        corr_id = request.headers.get("X-Correlation-ID", str(uuid.uuid4()))
        correlation_id_ctx.set(corr_id)
        request.state.correlation_id = corr_id
        response = await call_next(request)
        response.headers["X-Correlation-ID"] = corr_id
        return response


def metrics_response() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    formatter = jsonlogger.JsonFormatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s %(correlation_id)s %(job_id)s %(event)s"
    )
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())


class ContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "correlation_id"):
            record.correlation_id = correlation_id_ctx.get("")
        if not hasattr(record, "job_id"):
            record.job_id = ""
        if not hasattr(record, "event"):
            record.event = ""
        return True


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not any(isinstance(f, ContextFilter) for f in logger.filters):
        logger.addFilter(ContextFilter())
    return logger
