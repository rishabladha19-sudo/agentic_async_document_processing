from app.errors import ValidationError
from app.models import AnalysisType


def build_prompt(analysis_type: AnalysisType, document_text: str) -> str:
    base = (
        "You are an enterprise document analysis agent. "
        "Return only valid JSON and no additional commentary. "
        "Include confidence values between 0 and 1."
    )

    if analysis_type == AnalysisType.summary:
        stripped = document_text.strip()
        word_count = len(stripped.split()) if stripped else 0
        char_count = len(stripped)
        summary_rules = (
            "Summary fidelity rules (follow strictly):\n"
            "- Ground every section only in the supplied text. Do not invent document type, audience, "
            "or implied intent (e.g. do not describe minimal text as a formal letter, memo, or "
            "'standard introductory greeting' unless the wording clearly supports that).\n"
            "- If the extract is very short (roughly a headline, a label, a famous demo phrase "
            "(Hello world), or only a few words), say so plainly: note it is minimal, paraphrase "
            "literally, and optionally quote the exact phrase. Do not upscale casual or test-like "
            "phrases into business or correspondence language.\n"
            "- Calibrate each section `confidence` to evidence density: for tiny or ambiguous extracts "
            "use low confidence (for example below 0.6); use high confidence (for example above 0.85) "
            "only when summarizing substantial, unambiguous prose with clear structure.\n"
            f"- Internal calibration only (do not paste these numbers verbatim into summaries): "
            f"about {word_count} words, {char_count} characters after trimming surrounding whitespace.\n"
        )
        instruction = (
            summary_rules
            + 'Output schema: {"schema_version":"1.0","sections":[{"title":"...","summary":"...","confidence":0.0}]}'
        )
    elif analysis_type == AnalysisType.extraction:
        instruction = (
            'Output schema: {"schema_version":"1.0","entities":[{"name":"...","value":"...","confidence":0.0}]}'
        )
    else:
        instruction = (
            'Output schema: {"schema_version":"1.0","category":"...","reasoning":"...","confidence":0.0}'
        )

    return f"{base}\n{instruction}\nDocument content:\n{document_text[:20000]}"


def validate_output(analysis_type: AnalysisType, payload: dict) -> None:
    if payload.get("schema_version") != "1.0":
        raise ValidationError("Missing or unsupported schema_version")

    if analysis_type == AnalysisType.summary:
        sections = payload.get("sections")
        if not isinstance(sections, list) or not sections:
            raise ValidationError("Summary output must include non-empty sections list")
        for section in sections:
            _validate_confidence(section.get("confidence"))
            if not section.get("title") or not section.get("summary"):
                raise ValidationError("Summary sections require title and summary")
        return

    if analysis_type == AnalysisType.extraction:
        entities = payload.get("entities")
        if not isinstance(entities, list):
            raise ValidationError("Extraction output must include entities list")
        if len(entities) == 0:
            raise ValidationError("Extraction output must include at least one entity")
        for item in entities:
            _validate_confidence(item.get("confidence"))
            if "name" not in item or "value" not in item:
                raise ValidationError("Extraction entities require name and value")
        return

    category = payload.get("category")
    reasoning = payload.get("reasoning")
    _validate_confidence(payload.get("confidence"))
    if not category or not reasoning:
        raise ValidationError("Classification output requires category and reasoning")


def _validate_confidence(value: object) -> None:
    if not isinstance(value, (int, float)) or not (0 <= float(value) <= 1):
        raise ValidationError("Confidence must be a numeric value between 0 and 1")
