"""
Load test: N concurrent POST /jobs submissions.

Assessment: demonstrate 50 concurrent submissions without dropping any.
We interpret "without dropping" as: every request receives HTTP 202 and a JSON body with job_id.

Default: `data/load_test_pdf_urls.txt` — many distinct HTTPS PDFs (pdf.js corpus + optional extras; regenerate with WANT=...).
Regenerate: `python3 scripts/generate_load_test_urls.py`

After successful submits, optionally polls each job until terminal state and records
token totals + summary previews (see `LOAD_TEST_POLL_JOBS`).

Legacy single-PDF mode: `LOAD_TEST_USE_SINGLE_URL=1` (unique query string per request).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from time import perf_counter
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
API_BASE = os.getenv("LOAD_TEST_API_BASE", "http://localhost:8000").rstrip("/")
CONCURRENCY = int(os.getenv("LOAD_TEST_CONCURRENCY", "50"))
TIMEOUT_S = float(os.getenv("LOAD_TEST_TIMEOUT_S", "120"))
USE_SINGLE_URL = os.getenv("LOAD_TEST_USE_SINGLE_URL", "").lower() in {"1", "true", "yes"}
DOC_URL_BASE = os.getenv(
    "LOAD_TEST_DOC_URL_BASE",
    "https://raw.githubusercontent.com/mozilla/pdf.js/master/test/pdfs/tracemonkey.pdf",
)
URL_LIST_FILE = Path(os.getenv("LOAD_TEST_URL_FILE", str(REPO_ROOT / "data" / "load_test_pdf_urls.txt")))
RESULTS_DIR = Path(os.getenv("LOAD_TEST_RESULTS_DIR", str(REPO_ROOT / "results" / "load_tests")))

POLL_JOBS = os.getenv("LOAD_TEST_POLL_JOBS", "1").lower() not in {"0", "false", "no"}
POLL_INTERVAL_S = float(os.getenv("LOAD_TEST_POLL_INTERVAL_S", "3"))
JOB_TERMINAL_TIMEOUT_S = float(os.getenv("LOAD_TEST_JOB_TERMINAL_TIMEOUT_S", "600"))
POLL_HTTP_TIMEOUT_S = float(os.getenv("LOAD_TEST_POLL_HTTP_TIMEOUT_S", "30"))
POLL_CONCURRENCY = int(os.getenv("LOAD_TEST_POLL_CONCURRENCY", "10"))
INCLUDE_FULL_RESULT_JSON = os.getenv("LOAD_TEST_INCLUDE_FULL_RESULT_JSON", "").lower() in {"1", "true", "yes"}


def _load_pdf_urls() -> list[str]:
    if not URL_LIST_FILE.is_file():
        raise FileNotFoundError(f"Missing URL list: {URL_LIST_FILE}")
    lines = []
    for line in URL_LIST_FILE.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            lines.append(s)
    return lines


def _with_query(url: str, key: str, val: int) -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{key}={val}"


def _build_document_urls() -> list[str]:
    if USE_SINGLE_URL:
        base_ns = time.time_ns()
        return [f"{DOC_URL_BASE}?load_test={i}&t={base_ns + i}" for i in range(CONCURRENCY)]
    urls = _load_pdf_urls()
    if len(urls) < CONCURRENCY:
        raise ValueError(f"URL list has {len(urls)} entries; need >= CONCURRENCY ({CONCURRENCY})")
    return [_with_query(urls[i], "load_idx", i) for i in range(CONCURRENCY)]


def _preview_result(result_json: Any) -> dict[str, Any]:
    if not isinstance(result_json, dict):
        return {"section_count": 0, "first_title": None, "first_summary_excerpt": None}
    sections = result_json.get("sections")
    if not isinstance(sections, list) or not sections:
        return {"section_count": 0, "first_title": None, "first_summary_excerpt": None}
    first = sections[0] if isinstance(sections[0], dict) else {}
    summ = first.get("summary") or ""
    return {
        "section_count": len(sections),
        "first_title": first.get("title"),
        "first_summary_excerpt": summ[:600] if isinstance(summ, str) else None,
    }


async def submit_one(client: httpx.AsyncClient, idx: int, document_url: str) -> dict[str, Any]:
    start = perf_counter()
    try:
        response = await client.post(
            f"{API_BASE}/jobs",
            json={"document_url": document_url, "analysis_type": "summary"},
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "idx": idx,
            "ok": False,
            "latency_s": round(perf_counter() - start, 6),
            "error": str(exc),
            "status_code": None,
            "document_url": document_url[:140],
        }
    elapsed = perf_counter() - start
    ok = response.status_code == 202
    body: dict[str, Any] = {}
    try:
        body = response.json()
    except Exception:
        body = {"raw": response.text[:500]}
    job_id = body.get("job_id") if isinstance(body, dict) else None
    return {
        "idx": idx,
        "ok": ok and job_id is not None,
        "latency_s": round(elapsed, 6),
        "status_code": response.status_code,
        "job_id": str(job_id) if job_id else None,
        "idempotent_reuse": body.get("idempotent_reuse") if isinstance(body, dict) else None,
        "error": None if ok else f"HTTP {response.status_code}: {response.text[:300]}",
        "document_url": document_url[:200],
    }


async def _poll_one_job(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    idx: int,
    job_id: str,
) -> dict[str, Any]:
    async with semaphore:
        start = time.monotonic()
        deadline = start + JOB_TERMINAL_TIMEOUT_S
        last_body: dict[str, Any] = {}
        while time.monotonic() < deadline:
            try:
                r = await client.get(
                    f"{API_BASE}/jobs/{job_id}",
                    timeout=POLL_HTTP_TIMEOUT_S,
                )
            except Exception as exc:  # noqa: BLE001
                await asyncio.sleep(POLL_INTERVAL_S)
                last_body = {"poll_error": str(exc)}
                continue
            if r.status_code != 200:
                await asyncio.sleep(POLL_INTERVAL_S)
                last_body = {"http_status": r.status_code, "text": r.text[:200]}
                continue
            try:
                last_body = r.json()
            except Exception:
                await asyncio.sleep(POLL_INTERVAL_S)
                continue
            status = last_body.get("status")
            if status in ("completed", "failed"):
                result_json = last_body.get("result_json")
                preview = _preview_result(result_json)
                out: dict[str, Any] = {
                    "idx": idx,
                    "job_id": job_id,
                    "terminal_status": status,
                    "token_total": int(last_body.get("token_total") or 0),
                    "error_code": last_body.get("error_code"),
                    "error_message": (last_body.get("error_message") or "")[:500] or None,
                    "poll_wait_s": round(time.monotonic() - start, 3),
                    "result_preview": preview,
                }
                if INCLUDE_FULL_RESULT_JSON and status == "completed":
                    out["result_json"] = result_json
                return out
            await asyncio.sleep(POLL_INTERVAL_S)

        return {
            "idx": idx,
            "job_id": job_id,
            "terminal_status": "poll_timeout",
            "token_total": int(last_body.get("token_total") or 0) if isinstance(last_body, dict) else 0,
            "error_code": "poll_timeout",
            "error_message": f"No terminal state within {JOB_TERMINAL_TIMEOUT_S}s; last_status={last_body.get('status') if isinstance(last_body, dict) else None}",
            "poll_wait_s": round(time.monotonic() - start, 3),
            "result_preview": _preview_result(last_body.get("result_json")) if isinstance(last_body, dict) else {},
        }


def _aggregate_processing(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    by_status: dict[str, int] = {}
    total_tokens = 0
    for o in outcomes:
        st = str(o.get("terminal_status") or "unknown")
        by_status[st] = by_status.get(st, 0) + 1
        total_tokens += int(o.get("token_total") or 0)
    completed = by_status.get("completed", 0)
    return {
        "counts_by_terminal_status": by_status,
        "total_tokens_across_jobs": total_tokens,
        "avg_tokens_per_job_polled": round(total_tokens / len(outcomes), 2) if outcomes else None,
        "avg_tokens_per_completed": round(total_tokens / completed, 2) if completed else None,
    }


def _write_results(
    *,
    health_status: int,
    results: tuple[dict[str, Any], ...],
    processing_outcomes: list[dict[str, Any]] | None,
) -> tuple[Path, Path]:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    mode = "single_pdf_unique_query" if USE_SINGLE_URL else "distinct_pdf_urls_file"
    oks = [r for r in results if r.get("ok")]
    fails = [r for r in results if not r.get("ok")]
    latencies = [float(r["latency_s"]) for r in oks]
    summary = {
        "accepted_202_with_job_id": f"{len(oks)}/{CONCURRENCY}",
        "dropped_or_failed": len(fails),
        "avg_submit_latency_s": round(mean(latencies), 6) if latencies else None,
        "max_submit_latency_s": round(max(latencies), 6) if latencies else None,
        "min_submit_latency_s": round(min(latencies), 6) if latencies else None,
    }
    payload: dict[str, Any] = {
        "started_at": stamp,
        "api_base": API_BASE,
        "concurrency": CONCURRENCY,
        "mode": mode,
        "url_list_file": str(URL_LIST_FILE) if not USE_SINGLE_URL else None,
        "doc_url_base": DOC_URL_BASE if USE_SINGLE_URL else None,
        "preflight_healthz_status": health_status,
        "submit_phase": summary,
        "per_submit": list(results),
    }
    if processing_outcomes is not None:
        payload["processing_phase"] = {
            "poll_jobs_enabled": True,
            "poll_interval_s": POLL_INTERVAL_S,
            "job_terminal_timeout_s": JOB_TERMINAL_TIMEOUT_S,
            "aggregate": _aggregate_processing(processing_outcomes),
            "per_job": processing_outcomes,
        }
    else:
        payload["processing_phase"] = {"poll_jobs_enabled": False, "note": "Set LOAD_TEST_POLL_JOBS=1 to wait for completions and token totals."}

    json_path = RESULTS_DIR / f"run_{stamp}.json"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    (RESULTS_DIR / "latest.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    txt_lines = [
        f"load_test {stamp}",
        f"API_BASE={API_BASE}",
        f"CONCURRENCY={CONCURRENCY}",
        f"mode={mode}",
        f"preflight_healthz={health_status}",
        "--- submit phase ---",
        f"accepted_202_with_job_id={summary['accepted_202_with_job_id']}",
        f"dropped_or_failed={summary['dropped_or_failed']}",
        f"avg_submit_latency_s={summary['avg_submit_latency_s']}",
        f"max_submit_latency_s={summary['max_submit_latency_s']}",
        f"min_submit_latency_s={summary['min_submit_latency_s']}",
        "",
        "job_id per index (submit):",
    ]
    for r in sorted(results, key=lambda x: x["idx"]):
        txt_lines.append(f"  {r['idx']:3d}  {r.get('job_id')}  ok={r.get('ok')}  latency_s={r.get('latency_s')}")

    if processing_outcomes is not None:
        agg = _aggregate_processing(processing_outcomes)
        txt_lines.extend(
            [
                "",
                "--- processing phase (worker + LLM) ---",
                f"counts_by_terminal_status={agg['counts_by_terminal_status']}",
                f"total_tokens_across_jobs={agg['total_tokens_across_jobs']}",
                f"avg_tokens_per_job_polled={agg['avg_tokens_per_job_polled']}",
                f"avg_tokens_per_completed={agg['avg_tokens_per_completed']}",
                "",
                "per job (terminal): idx  status  tokens  first_section_title",
            ]
        )
        for o in sorted(processing_outcomes, key=lambda x: x["idx"]):
            pv = o.get("result_preview") or {}
            title = (pv.get("first_title") or "")[:60]
            ts = str(o.get("terminal_status") or "")
            txt_lines.append(
                f"  {o['idx']:3d}  {ts:<14s}  {int(o.get('token_total') or 0):6d}  {title!r}"
            )
            if o.get("error_message") and o.get("terminal_status") != "completed":
                txt_lines.append(f"         err: {(o.get('error_message') or '')[:200]}")

    txt_path = RESULTS_DIR / f"run_{stamp}.txt"
    txt_path.write_text("\n".join(txt_lines) + "\n", encoding="utf-8")
    (RESULTS_DIR / "latest.txt").write_text("\n".join(txt_lines) + "\n", encoding="utf-8")
    return json_path, txt_path


async def main() -> int:
    print(f"API_BASE={API_BASE}")
    print(f"CONCURRENCY={CONCURRENCY}")
    print(f"LOAD_TEST_POLL_JOBS={POLL_JOBS}")
    if USE_SINGLE_URL:
        print("mode=single_pdf_unique_query")
        print(f"DOC_URL_BASE={DOC_URL_BASE}")
    else:
        print("mode=distinct_pdf_urls_file")
        print(f"LOAD_TEST_URL_FILE={URL_LIST_FILE}")
    print("---")

    try:
        doc_urls = _build_document_urls()
    except (FileNotFoundError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2

    health_status = 0
    processing_outcomes: list[dict[str, Any]] | None = None

    async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
        try:
            h = await client.get(f"{API_BASE}/healthz")
            health_status = h.status_code
            print(f"preflight healthz: {health_status}")
        except Exception as exc:  # noqa: BLE001
            print(f"preflight healthz failed: {exc}", file=sys.stderr)
            return 2

        results = await asyncio.gather(
            *(submit_one(client, i, doc_urls[i]) for i in range(CONCURRENCY)),
        )

    oks = [r for r in results if r.get("ok")]
    fails = [r for r in results if not r.get("ok")]
    latencies = [float(r["latency_s"]) for r in oks]

    print(f"accepted_202_with_job_id={len(oks)}/{CONCURRENCY}")
    print(f"dropped_or_failed={len(fails)}")
    if latencies:
        print(f"avg_submit_latency_s={mean(latencies):.4f}")
        print(f"max_submit_latency_s={max(latencies):.4f}")
        print(f"min_submit_latency_s={min(latencies):.4f}")

    if POLL_JOBS:
        job_ids = [(r["idx"], r["job_id"]) for r in oks if r.get("job_id")]
        if not job_ids:
            print("--- poll skipped: no successful job_ids ---", file=sys.stderr)
        else:
            sem = asyncio.Semaphore(POLL_CONCURRENCY)
            print(
                f"--- polling {len(job_ids)} jobs (timeout {JOB_TERMINAL_TIMEOUT_S}s each, interval {POLL_INTERVAL_S}s) ---"
            )
            async with httpx.AsyncClient(timeout=POLL_HTTP_TIMEOUT_S) as poll_client:
                processing_outcomes = list(
                    await asyncio.gather(
                        *(_poll_one_job(poll_client, sem, idx, jid) for idx, jid in job_ids),
                    )
                )
            agg = _aggregate_processing(processing_outcomes)
            print(f"terminal_status_counts={agg['counts_by_terminal_status']}")
            print(f"total_tokens_across_jobs={agg['total_tokens_across_jobs']}")
            print(f"avg_tokens_per_completed={agg['avg_tokens_per_completed']}")

    json_path, txt_path = _write_results(
        health_status=health_status,
        results=results,
        processing_outcomes=processing_outcomes,
    )
    print("---")
    print(f"Wrote JSON: {json_path}")
    print(f"Wrote TXT:  {txt_path}")
    print(f"Also:       {RESULTS_DIR / 'latest.json'} and {RESULTS_DIR / 'latest.txt'}")

    if fails:
        print("\n--- submit failures (first 10) ---", file=sys.stderr)
        for r in fails[:10]:
            print(r, file=sys.stderr)

    return 0 if len(fails) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
