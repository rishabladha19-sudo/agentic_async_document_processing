import pytest

from app.errors import ValidationError
from app.models import AnalysisType
from app.services.analysis import validate_output


def test_extraction_rejects_empty_entities() -> None:
    with pytest.raises(ValidationError, match="at least one entity"):
        validate_output(
            AnalysisType.extraction,
            {"schema_version": "1.0", "entities": []},
        )


def test_extraction_accepts_one_entity() -> None:
    validate_output(
        AnalysisType.extraction,
        {"schema_version": "1.0", "entities": [{"name": "x", "value": "y", "confidence": 0.5}]},
    )
