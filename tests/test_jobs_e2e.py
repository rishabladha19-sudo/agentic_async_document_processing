"""Live stack integration test: POST /jobs then poll GET /jobs/{id} until terminal.

Environment:
  RUN_E2E=1                 Required to run (otherwise skipped).
  E2E_API_BASE              API root (default: http://localhost:8000).
  E2E_TEST_DOC_URL          If set, use this PDF URL (fixed run).
  E2E_PDF_LIST_FILE         Optional path to a newline-separated URL list
                            (default: data/load_test_pdf_urls.txt under repo root).
                            Lines starting with # and blanks are ignored. If the file
                            is missing or empty, falls back to tracemonkey.pdf.

Document URL selection:
  Unless E2E_TEST_DOC_URL is set, each run picks one URL at random from the list file
  (GitHub raw pdf.js test PDFs), so you exercise varied inputs over time.

Results on disk (local, under results/ which is gitignored):
  results/e2e/last_job.json — last terminal job payload from GET /jobs/{id}.
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from pathlib import Path

import httpx
import pytest

API_BASE = os.getenv("E2E_API_BASE", "http://localhost:8000").rstrip("/")

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LIST = REPO_ROOT / "data" / "load_test_pdf_urls.txt"
FALLBACK_PDF = (
    "https://raw.githubusercontent.com/mozilla/pdf.js/master/test/pdfs/tracemonkey.pdf"
)
LAST_JOB_PATH = REPO_ROOT / "results" / "e2e" / "last_job.json"


def _e2e_logger() -> logging.Logger:
    log = logging.getLogger("document_processing.e2e")
    if not log.handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(levelname)s [e2e] %(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


def _load_pdf_urls_from_file(path: Path) -> list[str]:
    if not path.is_file():
        return []
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("https://raw.githubusercontent.com/") and line.lower().endswith(
            ".pdf"
        ):
            out.append(line)
    return out


def pick_document_url() -> str:
    """Random GitHub raw PDF from list file, unless E2E_TEST_DOC_URL is set."""
    log = _e2e_logger()
    explicit = os.getenv("E2E_TEST_DOC_URL", "").strip()
    if explicit:
        log.info("Using fixed document URL from E2E_TEST_DOC_URL")
        log.info("PDF: %s", explicit)
        return explicit

    list_path = Path(os.getenv("E2E_PDF_LIST_FILE", str(DEFAULT_LIST))).expanduser()
    urls = _load_pdf_urls_from_file(list_path)
    if not urls:
        log.warning(
            "No URLs in %s — using fallback PDF (generate list: "
            "python3 scripts/generate_load_test_urls.py)",
            list_path,
        )
        log.info("PDF: %s", FALLBACK_PDF)
        return FALLBACK_PDF

    choice = random.choice(urls)
    log.info("Picked random PDF (%d candidates from %s)", len(urls), list_path)
    log.info("PDF: %s", choice)
    return choice


@pytest.mark.integration
def test_submit_and_poll_job() -> None:
    if os.getenv("RUN_E2E") != "1":
        pytest.skip("Set RUN_E2E=1 to run integration tests")

    log = _e2e_logger()
    doc_url = pick_document_url()

    log.info("API base: %s", API_BASE)
    log.info("Submitting summary job (POST /jobs) …")

    with httpx.Client(timeout=15) as client:
        submit = client.post(
            f"{API_BASE}/jobs",
            json={"document_url": doc_url, "analysis_type": "summary"},
        )
        assert submit.status_code == 202, submit.text
        body = submit.json()
        assert set(body.keys()) == {"job_id"}, body
        job_id = body["job_id"]
        log.info("Accepted job_id=%s (HTTP 202)", job_id)

        poll_url = f"{API_BASE}/jobs/{job_id}"
        log.info("Poll for full job JSON: GET %s", poll_url)
        log.info("Optional progress file (if enabled on server): results/job_progress/%s.json", job_id)

        poll_n = 0
        deadline = time.time() + 120
        while time.time() < deadline:
            poll_n += 1
            response = client.get(poll_url)
            assert response.status_code == 200
            body = response.json()
            status = body.get("status")
            log.info("Poll #%d status=%s token_total=%s", poll_n, status, body.get("token_total"))
            if status in {"completed", "failed"}:
                break
            time.sleep(2)
        else:
            pytest.fail("Job did not reach a terminal state in time")

        assert body["status"] in {"completed", "failed"}
        if body["status"] == "completed":
            assert isinstance(body["result_json"], dict)

        LAST_JOB_PATH.parent.mkdir(parents=True, exist_ok=True)
        LAST_JOB_PATH.write_text(json.dumps(body, indent=2, default=str), encoding="utf-8")
        log.info("Saved terminal job snapshot: %s", LAST_JOB_PATH.resolve())
        log.info("Final status=%s", body["status"])
        if body["status"] == "failed":
            log.info("error_code=%s", body.get("error_code"))
            log.info("error_message=%s", (body.get("error_message") or "")[:500])
