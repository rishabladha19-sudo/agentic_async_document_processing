import json

import google.generativeai as genai

from app.config import get_settings
from app.errors import RetryableJobError

settings = get_settings()
genai.configure(api_key=settings.gemini_api_key)


def run_gemini_prompt(prompt: str) -> tuple[dict, int, int, int]:
    try:
        model = genai.GenerativeModel(settings.gemini_model)
        response = model.generate_content(prompt, request_options={"timeout": settings.llm_timeout_seconds})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).lower()
        if "rate" in msg or "timeout" in msg or "429" in msg or "503" in msg or "504" in msg:
            raise RetryableJobError(f"Gemini transient failure: {exc}") from exc
        if "quota" in msg or "resource exhausted" in msg or "unavailable" in msg:
            raise RetryableJobError(f"Gemini transient failure: {exc}") from exc
        raise

    text = (response.text or "").strip()
    payload = _parse_json_response(text)

    usage = getattr(response, "usage_metadata", None)
    prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
    completion_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
    total_tokens = int(getattr(usage, "total_token_count", prompt_tokens + completion_tokens) or 0)
    return payload, prompt_tokens, completion_tokens, total_tokens


def _parse_json_response(text: str) -> dict:
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Gemini did not return valid JSON: {text[:200]}") from exc
    if not isinstance(data, dict):
        raise ValueError("Gemini response JSON must be an object")
    return data
