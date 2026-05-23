from fastapi import FastAPI

from app.api.jobs import router as jobs_router
from app.api.system import router as system_router
from app.config import get_settings
from app.db import init_db
from app.observability import CorrelationIdMiddleware, configure_logging

settings = get_settings()
configure_logging(settings.log_level)

app = FastAPI(title="Robotic Async Document Agent Service", version="0.1.0")
app.add_middleware(CorrelationIdMiddleware)


@app.on_event("startup")
def startup() -> None:
    init_db()


app.include_router(jobs_router)
app.include_router(system_router)
