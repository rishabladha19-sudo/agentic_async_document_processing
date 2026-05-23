from fastapi import APIRouter, Depends, HTTPException
from redis import Redis
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.observability import metrics_response
from app.schemas import HealthResponse

router = APIRouter(tags=["system"])
settings = get_settings()


@router.get("/healthz", response_model=HealthResponse)
def healthz(db: Session = Depends(get_db)) -> HealthResponse:
    checks = {"db": "unknown", "queue": "unknown"}
    ok = True

    try:
        db.execute(text("SELECT 1"))
        checks["db"] = "ok"
    except Exception:  # noqa: BLE001
        ok = False
        checks["db"] = "error"

    try:
        client = Redis.from_url(settings.redis_url)
        pong = client.ping()
        checks["queue"] = "ok" if pong else "error"
        ok = ok and bool(pong)
    except Exception:  # noqa: BLE001
        ok = False
        checks["queue"] = "error"

    if not ok:
        raise HTTPException(status_code=503, detail={"status": "unhealthy", "checks": checks})
    return HealthResponse(status="ok", checks=checks)


@router.get("/metrics")
def metrics():
    return metrics_response()
