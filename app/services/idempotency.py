import hashlib

from app.models import AnalysisType


def build_idempotency_key(document_url: str, analysis_type: AnalysisType) -> str:
    normalized = f"{document_url.strip().lower()}|{analysis_type.value}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
