#!/usr/bin/env python3
"""
Interactive CLI for the async document processing HTTP API.

Run from repo root (after pip install -r requirements.txt):
  python3 scripts/interactive_cli.py

Environment:
  INTERACTIVE_CLI_API_BASE        API root (default: http://127.0.0.1:8000)
  INTERACTIVE_CLI_RESULTS_DIR     Where to write job snapshots (default: results/cli)
  INTERACTIVE_CLI_METRICS_RAW     If set to 1, option 5 prints only raw Prometheus text
  INTERACTIVE_CLI_LIST_JOBS_JSON  If set to 1, option 3 prints only raw JSON (old behavior)

  Menu options 6–7 run pytest and scripts/load_test.py as subprocesses (live stdout/stderr).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx


def _parse_prometheus_exposition(text: str) -> tuple[dict[str, str], dict[str, str], list[tuple[str, str, str]]]:
    """Return (help_by_metric, type_by_metric, samples) where each sample is (name, labels, value_str)."""
    help_map: dict[str, str] = {}
    type_map: dict[str, str] = {}
    samples: list[tuple[str, str, str]] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("# HELP "):
            rest = line[7:]
            if " " in rest:
                name, desc = rest.split(" ", 1)
                help_map[name] = desc
        elif line.startswith("# TYPE "):
            parts = line[7:].split()
            if len(parts) >= 2:
                type_map[parts[0]] = parts[1]
        elif line.startswith("#"):
            continue
        else:
            parts = line.rsplit(None, 1)
            if len(parts) != 2:
                continue
            lhs, val = parts
            if "{" in lhs:
                brace = lhs.index("{")
                samples.append((lhs[:brace], lhs[brace:], val))
            else:
                samples.append((lhs, "", val))

    return help_map, type_map, samples


def _histogram_bucket_sort_key(labels: str) -> tuple[int, float | str]:
    """Sort Prometheus histogram buckets: +Inf last, else numeric le ascending."""
    if "le=" not in labels:
        return (1, labels)
    try:
        inner = labels.split("le=", 1)[1]
        inner = inner.split(",", 1)[0].strip('"')
        if inner == "+Inf":
            return (2, float("inf"))
        return (0, float(inner))
    except (ValueError, IndexError):
        return (1, labels)


def format_prometheus_human_readable(text: str) -> str:
    """Turn Prometheus scrape text into short sections with HELP text and aligned values."""
    help_map, type_map, samples = _parse_prometheus_exposition(text)
    if not samples and not help_map:
        return text

    lines: list[str] = []
    lines.append("─" * 62)
    lines.append("  Metrics (readable view — same series as GET /metrics)")
    lines.append("─" * 62)

    used: set[tuple[str, str, str]] = set()

    # --- Histograms & summaries (grouped by TYPE metric name) ---
    grouped_types = ("histogram", "summary")
    for base in sorted(n for n, t in type_map.items() if t in grouped_types):
        related = [(n, lb, v) for n, lb, v in samples if n == base or n.startswith(f"{base}_")]
        if not related:
            continue
        for s in related:
            used.add(s)
        typ = type_map[base]
        desc = help_map.get(base, "")
        lines.append(f"\n▶ {base}  ({typ})")
        if desc:
            lines.append(f"  {desc}")

        buckets = [(lb, v) for n, lb, v in related if n.endswith("_bucket")]
        sums = [v for n, _, v in related if n.endswith("_sum")]
        counts = [v for n, _, v in related if n.endswith("_count")]
        created = [(n, lb, v) for n, lb, v in related if n.endswith("_created")]

        if typ == "histogram":
            if counts:
                lines.append(f"  count : {counts[0]}")
            if sums:
                lines.append(f"  sum   : {sums[0]}")
            if buckets:
                lines.append("  buckets (cumulative observations with ≤ le):")
                for lb, v in sorted(buckets, key=lambda x: _histogram_bucket_sort_key(x[0])):
                    lines.append(f"      {lb:28}  {v}")
        elif typ == "summary":
            if counts:
                lines.append(f"  count : {counts[0]}")
            if sums:
                lines.append(f"  sum   : {sums[0]}")
            qs = [(lb, v) for n, lb, v in related if n == base and lb and "quantile=" in lb]
            if qs:
                lines.append("  quantiles:")
                for lb, v in sorted(qs, key=lambda x: x[0]):
                    lines.append(f"      {lb:28}  {v}")
        for n, lb, v in sorted(created):
            lines.append(f"  {n}{lb}  {v}")

    # --- Simple counters / gauges (one block per metric name) ---
    rest = [s for s in samples if s not in used]
    rest.sort(key=lambda x: (x[0], x[1]))

    if rest:
        lines.append("\n▶ Counters, gauges & other series")
        current: str | None = None
        for n, lb, v in rest:
            if n != current:
                current = n
                typ = type_map.get(n, "")
                desc = help_map.get(n, "")
                lines.append("")
                lines.append(f"  {n}" + (f"  ({typ})" if typ else ""))
                if desc:
                    lines.append(f"      {desc}")
            lab = lb if lb else " (no labels)"
            lines.append(f"      {lab:34}  →  {v}")

    lines.append("\n" + "─" * 62)
    lines.append("  Tip: automation still uses the raw Prometheus text format above the wire.")
    lines.append("─" * 62)
    return "\n".join(lines) + "\n"

TERMINAL_STATUSES = frozenset({"completed", "failed"})
ANALYSIS_TYPES = ("summary", "extraction", "classification")
JOB_STATUSES = ("queued", "processing", "validating", "completed", "failed")


def _env_cli(primary: str, legacy: str) -> str | None:
    """Read env var; prefer INTERACTIVE_CLI_*; fall back to legacy name if set."""
    return os.environ.get(primary) or os.environ.get(legacy)


def api_base() -> str:
    v = _env_cli("INTERACTIVE_CLI_API_BASE", "ROBOTIC_API_BASE")
    return (v or "http://127.0.0.1:8000").rstrip("/")


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def results_dir() -> Path:
    env = _env_cli("INTERACTIVE_CLI_RESULTS_DIR", "ROBOTIC_CLI_RESULTS_DIR")
    d = Path(env).expanduser() if env else repo_root() / "results" / "cli"
    d.mkdir(parents=True, exist_ok=True)
    return d.resolve()


def _human_status_hint(status: str) -> str:
    return {
        "queued": "waiting for a worker to pick up the job",
        "processing": "fetching the document and calling the model",
        "validating": "checking structured output before marking complete",
        "completed": "done — result is available",
        "failed": "finished with an error — see error_code / error_message",
    }.get(status, "")


def save_job_snapshot(job_id: str, body: dict[str, Any]) -> Path:
    path = results_dir() / f"{job_id}.json"
    path.write_text(json.dumps(body, indent=2, default=str), encoding="utf-8")
    return path


def poll_job_until_terminal(
    client: httpx.Client,
    job_id: str,
    *,
    poll_interval_s: float = 1.5,
    timeout_s: float = 600.0,
) -> dict[str, Any]:
    """Poll GET /jobs/{id}; print lines when status or token_total changes."""
    deadline = time.monotonic() + timeout_s
    last_status: str | None = None
    last_tokens: int | None = None
    body: dict[str, Any] = {}

    print()
    print("Polling until finished (Ctrl+C stops waiting here).")
    print("-" * 60)

    while time.monotonic() < deadline:
        r = client.get(f"{api_base()}/jobs/{job_id}")
        if r.status_code != 200:
            print(f"  ! GET /jobs/{job_id} -> HTTP {r.status_code}: {r.text[:500]}")
            time.sleep(poll_interval_s)
            continue

        body = r.json()
        status = body.get("status", "?")
        tokens = int(body.get("token_total") or 0)

        if status != last_status or tokens != last_tokens:
            hint = _human_status_hint(status)
            extra = f"  |  tokens so far: {tokens}" if tokens or status in TERMINAL_STATUSES else ""
            print(f"  [{status}]{extra}")
            if hint:
                print(f"      → {hint}")
            last_status = status
            last_tokens = tokens

        if status in TERMINAL_STATUSES:
            path = save_job_snapshot(job_id, body)
            print("-" * 60)
            print(f"  Final status: {status}")
            print(f"  Token usage (total): {tokens}")
            print(f"  Full job snapshot saved to:\n    {path}")
            if status == "completed" and body.get("result_json"):
                print("  result_json keys:", ", ".join(sorted(body["result_json"].keys())))
            if status == "failed":
                print(f"  error_code: {body.get('error_code')}")
                msg = body.get("error_message") or ""
                if len(msg) > 400:
                    msg = msg[:400] + "…"
                print(f"  error_message: {msg}")
            print()
            return body

        time.sleep(poll_interval_s)

    print("  ! Timed out waiting for a terminal status (job may still be running).")
    if body:
        path = save_job_snapshot(job_id + "_partial", body)
        print(f"  Last response saved to: {path}")
    return body


def menu_submit(client: httpx.Client) -> None:
    print("\n--- Submit job (POST /jobs) ---")
    default_url = (
        "https://raw.githubusercontent.com/mozilla/pdf.js/master/test/pdfs/tracemonkey.pdf"
    )
    raw_url = input(f"Document URL [{default_url}]: ").strip()
    document_url = raw_url or default_url

    print("Analysis type:")
    for i, t in enumerate(ANALYSIS_TYPES, 1):
        print(f"  {i}) {t}")
    choice = input("Choose 1–3 [1]: ").strip() or "1"
    try:
        analysis_type = ANALYSIS_TYPES[int(choice) - 1]
    except (ValueError, IndexError):
        print("Invalid choice; using 'summary'.")
        analysis_type = "summary"

    payload = {"document_url": document_url, "analysis_type": analysis_type}
    r = client.post(f"{api_base()}/jobs", json=payload)
    if r.status_code != 202:
        print(f"POST /jobs failed: HTTP {r.status_code}\n{r.text}")
        return

    data = r.json()
    job_id = str(data["job_id"])
    loc = r.headers.get("Location", "")
    reuse = (r.headers.get("X-Idempotent-Reuse") or "").lower() == "true"
    print(f"\nAccepted: HTTP 202  body: {data}")
    if reuse:
        print("(Idempotent reuse: header X-Idempotent-Reuse: true — same URL + type as an existing job.)")

    poll_path = loc if loc.startswith("/") else (f"/{loc}" if loc else f"/jobs/{job_id}")
    poll_url = f"{api_base().rstrip('/')}{poll_path}"
    progress_abs = (repo_root() / "results" / "job_progress" / f"{job_id}.json").resolve()
    print()
    print("Job accepted. The API does not wait for the worker.")
    print("When processing finishes, the full result will be available at:")
    print(f"  {poll_url}")
    print("Live queue / status updates are written to this file on the server (default layout):")
    print(f"  {progress_abs}")
    print("(Path follows JOB_PROGRESS_FILE_DIR if you changed it in the API/worker .env.)")
    print("From this CLI, use option 2 with the job id to fetch or watch and save a snapshot under results/cli/.")
    print()


def menu_get_job(client: httpx.Client) -> None:
    print("\n--- Job status & result (GET /jobs/{id}) ---")
    raw = input("Job UUID: ").strip()
    if not raw:
        print("Aborted.")
        return
    try:
        UUID(raw)
    except ValueError:
        print("That does not look like a UUID.")
        return

    r = client.get(f"{api_base()}/jobs/{raw}")
    if r.status_code != 200:
        print(f"HTTP {r.status_code}: {r.text}")
        return

    body = r.json()
    status = body.get("status")
    print(f"\nCurrent status: {status}")
    if status not in TERMINAL_STATUSES:
        watch = input("Watch until finished? [Y/n]: ").strip().lower()
        if watch in ("", "y", "yes"):
            poll_job_until_terminal(client, raw)
        else:
            path = save_job_snapshot(raw + "_snapshot", body)
            print(f"Current state saved to:\n  {path}")
    else:
        path = save_job_snapshot(raw, body)
        print(f"Terminal job. Snapshot saved to:\n  {path}")


def _truncate(s: str, max_len: int) -> str:
    s = s.replace("\n", " ").strip()
    if len(s) <= max_len:
        return s
    return s[: max_len - 1] + "…"


def _result_preview(job: dict[str, Any]) -> str:
    """One-line human summary of result_json (no full payload)."""
    rj = job.get("result_json")
    if not rj or not isinstance(rj, dict):
        return "—"
    atype = job.get("analysis_type", "")
    if atype == "summary":
        sections = rj.get("sections")
        if isinstance(sections, list) and sections:
            titles = [s.get("title", "?") for s in sections[:3] if isinstance(s, dict)]
            extra = f" (+{len(sections) - len(titles)} more)" if len(sections) > len(titles) else ""
            return f"{len(sections)} section(s): {', '.join(titles)}{extra}"
        return "summary (empty sections)"
    if atype == "extraction":
        entities = rj.get("entities")
        if isinstance(entities, list) and entities:
            names = []
            for e in entities[:4]:
                if isinstance(e, dict) and e.get("name"):
                    names.append(str(e["name"]))
            extra = f" (+{len(entities) - len(names)} more)" if len(entities) > len(names) else ""
            return f"{len(entities)} entity/entities: {', '.join(names)}{extra}"
        return "extraction (empty entities)"
    if atype == "classification":
        cat = rj.get("category")
        conf = rj.get("confidence")
        if cat:
            c = f" (confidence {conf})" if conf is not None else ""
            return _truncate(f"category: {cat}{c}", 120)
        return "classification (no category)"
    return "result present"


def format_jobs_list_readable(data: dict[str, Any]) -> str:
    """Format GET /jobs JSON into a scannable multi-job view."""
    jobs = data.get("jobs") or []
    total = data.get("total", "?")
    lines: list[str] = []
    lines.append("─" * 72)
    lines.append(f"  Total matching your filters: {total}   (showing {len(jobs)} job(s) in this response)")
    lines.append("─" * 72)

    for i, job in enumerate(jobs, 1):
        jid = job.get("id", "?")
        st = job.get("status", "?")
        at = job.get("analysis_type", "?")
        tok = job.get("token_total", 0)
        url = str(job.get("document_url", ""))
        created = str(job.get("created_at", ""))[:19].replace("T", " ")

        lines.append(f"\n  [{i}]  {jid}")
        lines.append(f"       status: {st:12}  analysis: {at:14}  tokens: {tok}")
        lines.append(f"       created: {created} UTC")
        lines.append(f"       url: {_truncate(url, 68)}")
        lines.append(f"       result: {_result_preview(job)}")
        if job.get("status") == "failed":
            ec = job.get("error_code") or "?"
            em = job.get("error_message") or ""
            lines.append(f"       error:  [{ec}] {_truncate(em, 200)}")
        elif job.get("error_code"):
            lines.append(f"       note:   error_code={job.get('error_code')}")

    lines.append("\n" + "─" * 72)
    lines.append("  Tip: use option 2 with a job id to watch progress or save a full JSON snapshot.")
    lines.append("─" * 72)
    return "\n".join(lines) + "\n"


def menu_list_jobs(client: httpx.Client) -> None:
    print("\n--- List jobs (GET /jobs) ---")
    print("Optional filters (press Enter to skip).")
    status_f = input(f"status ({'/'.join(JOB_STATUSES)}) []: ").strip() or None
    atype = input(f"analysis_type ({'/'.join(ANALYSIS_TYPES)}) []: ").strip() or None
    lim = input("limit [20]: ").strip() or "20"
    try:
        limit = max(1, min(200, int(lim)))
    except ValueError:
        limit = 20

    params: dict[str, str | int] = {"limit": limit, "offset": 0}
    if status_f:
        params["status"] = status_f
    if atype:
        params["analysis_type"] = atype

    r = client.get(f"{api_base()}/jobs", params=params)
    if r.status_code != 200:
        print(f"HTTP {r.status_code}: {r.text}")
        return

    data = r.json()

    if (_env_cli("INTERACTIVE_CLI_LIST_JOBS_JSON", "ROBOTIC_LIST_JOBS_JSON") or "") == "1":
        blob = json.dumps(data, indent=2, default=str)
        print(blob[:12000])
        if len(blob) > 12000:
            print("\n… (truncated; lower limit or unset INTERACTIVE_CLI_LIST_JOBS_JSON)")
        return

    print(format_jobs_list_readable(data))

    raw = input("\nShow full JSON for this page? [y/N]: ").strip().lower()
    if raw in ("y", "yes"):
        blob = json.dumps(data, indent=2, default=str)
        cap = 24_000
        if len(blob) > cap:
            print(blob[:cap])
            print(f"\n… truncated ({len(blob)} chars). Save with: curl -s '{api_base()}/jobs?limit={limit}&pretty=1' > jobs.json")
        else:
            print(blob)


def menu_health(client: httpx.Client) -> None:
    print("\n--- Health (GET /healthz) ---")
    r = client.get(f"{api_base()}/healthz")
    print(f"HTTP {r.status_code}")
    try:
        print(json.dumps(r.json(), indent=2))
    except Exception:
        print(r.text)


def menu_metrics(client: httpx.Client) -> None:
    print("\n--- Metrics (GET /metrics) ---")
    r = client.get(f"{api_base()}/metrics")
    print(f"HTTP {r.status_code}  content-type: {r.headers.get('content-type', '')}\n")
    text = r.text
    if (_env_cli("INTERACTIVE_CLI_METRICS_RAW", "ROBOTIC_METRICS_RAW") or "") == "1":
        if len(text) > 24_000:
            print(text[:24_000])
            print(f"\n… truncated ({len(text)} bytes total).")
        else:
            print(text)
        return

    formatted = format_prometheus_human_readable(text)
    print(formatted)

    raw = input("\nShow raw Prometheus text too? [y/N]: ").strip().lower()
    if raw in ("y", "yes"):
        cap = 16_000
        if len(text) > cap:
            print(text[:cap])
            print(f"\n… raw truncated ({len(text)} bytes total). Full: curl -s {api_base()}/metrics | less")
        else:
            print(text)


def menu_run_e2e() -> None:
    """Run pytest integration test with live output."""
    root = repo_root()
    banner = """--- Run E2E integration test (pytest) ---

What it does (tests/test_jobs_e2e.py):
  1. POST /jobs with a public PDF (tracemonkey.pdf) and analysis_type=summary
  2. Expect HTTP 202 and a job_id in the JSON body
  3. Poll GET /jobs/{id} every 2s for up to 120s until status is completed or failed
  4. Assert the job reaches a terminal state; if completed, assert result_json is an object

Needs: docker compose (or equivalent) running API + worker + Redis + Postgres, and a
valid GEMINI_API_KEY for the worker. Set E2E_TEST_DOC_URL for a fixed PDF; otherwise a random
line from data/load_test_pdf_urls.txt is used. Optional: E2E_PDF_LIST_FILE for a custom URL list."""
    print(f"\n{banner}\n\nAPI base for this run: {api_base()}\n")
    go = input("Run pytest now? [Y/n]: ").strip().lower()
    if go not in ("", "y", "yes"):
        print("Skipped.\n")
        return

    env = os.environ.copy()
    env["RUN_E2E"] = "1"
    env["E2E_API_BASE"] = api_base()
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        str(root / "tests" / "test_jobs_e2e.py"),
        "-v",
        "-s",
        "--tb=short",
    ]
    print("\nRunning:", " ".join(cmd))
    print("Environment: RUN_E2E=1 E2E_API_BASE=%s\n" % env["E2E_API_BASE"])
    print("─" * 60)
    rc = subprocess.run(cmd, cwd=root, env=env)
    print("─" * 60)
    print(f"pytest finished with exit code {rc.returncode}\n")


def menu_stress_test() -> None:
    """Run scripts/load_test.py (concurrent POST /jobs) with live output."""
    root = repo_root()
    print(
        """
--- Stress / load test (scripts/load_test.py) ---

What it does:
  • Builds N distinct HTTPS document URLs (from data/load_test_pdf_urls.txt by default)
  • Sends N concurrent POST /jobs (summary) and checks every response is HTTP 202 with job_id
    (nothing \"dropped\" at the API layer)
  • Optionally polls each job until completed/failed and writes reports under results/load_tests/

Presets:
  1) Standard — 50 concurrent, poll to completion (slow; matches assessment-style load)
  2) Quick smoke — 10 concurrent, no polling (fast; submit pressure only)
  3) Custom — you choose concurrency and whether to poll
""",
    )
    preset = input("Choose preset [1]: ").strip() or "1"
    env = os.environ.copy()
    env["LOAD_TEST_API_BASE"] = api_base()

    if preset == "1":
        env.setdefault("LOAD_TEST_CONCURRENCY", "50")
        env.setdefault("LOAD_TEST_POLL_JOBS", "1")
    elif preset == "2":
        env["LOAD_TEST_CONCURRENCY"] = "10"
        env["LOAD_TEST_POLL_JOBS"] = "0"
    elif preset == "3":
        c = input("Concurrency (how many parallel POST /jobs) [20]: ").strip() or "20"
        env["LOAD_TEST_CONCURRENCY"] = c
        poll = input("Poll each job until terminal (slower)? [y/N]: ").strip().lower()
        env["LOAD_TEST_POLL_JOBS"] = "1" if poll in ("y", "yes") else "0"
    else:
        print("Unknown preset.\n")
        return

    url_file = root / "data" / "load_test_pdf_urls.txt"
    use_single = (
        env.get("LOAD_TEST_USE_SINGLE_URL", os.environ.get("LOAD_TEST_USE_SINGLE_URL", "")).lower()
        in {"1", "true", "yes"}
    )
    if not use_single and not url_file.is_file():
        print(
            f"Missing URL list: {url_file}\n"
            "Generate it with:  python3 scripts/generate_load_test_urls.py\n"
            "Or export LOAD_TEST_USE_SINGLE_URL=1 for single-PDF mode (see load_test.py).\n",
        )
        return

    script = root / "scripts" / "load_test.py"
    if not script.is_file():
        print(f"Missing {script}\n")
        return

    cmd = [sys.executable, str(script)]
    print("\nRunning:", " ".join(cmd))
    print("Environment: LOAD_TEST_API_BASE=%s LOAD_TEST_CONCURRENCY=%s LOAD_TEST_POLL_JOBS=%s\n" % (
        env["LOAD_TEST_API_BASE"],
        env.get("LOAD_TEST_CONCURRENCY", os.environ.get("LOAD_TEST_CONCURRENCY", "(default)")),
        env.get("LOAD_TEST_POLL_JOBS", os.environ.get("LOAD_TEST_POLL_JOBS", "(default)")),
    ))
    print("─" * 60)
    rc = subprocess.run(cmd, cwd=root, env=env)
    print("─" * 60)
    print(f"load_test finished with exit code {rc.returncode}")
    print(f"Reports: {root / 'results' / 'load_tests'} (latest.json / latest.txt)\n")


def main() -> None:
    print(
        """
╔══════════════════════════════════════════════════════════════╗
║  Async document processing — interactive CLI               ║
╚══════════════════════════════════════════════════════════════╝
"""
    )
    print(f"API base: {api_base()}")
    print(f"Job snapshots directory: {results_dir()}")
    print("(Override with INTERACTIVE_CLI_API_BASE and INTERACTIVE_CLI_RESULTS_DIR)\n")

    with httpx.Client(timeout=60.0) as client:
        while True:
            print(
                """What do you want to do?
  1) POST /jobs     — Submit URL + type (shows where to get result; does not wait)
  2) GET /jobs/:id  — Check status / watch progress / save result
  3) GET /jobs      — List jobs (readable summary; optional full JSON)
  4) GET /healthz   — Liveness + DB + Redis checks
  5) GET /metrics   — Prometheus metrics (readable + optional raw)
  6) Run E2E test   — pytest integration test (live output; needs RUN_E2E stack)
  7) Stress test    — concurrent POST /jobs load script (live output)
  0) Exit
"""
            )
            choice = input("Enter choice [0–7]: ").strip()

            try:
                if choice == "0":
                    print("Goodbye.")
                    break
                if choice == "1":
                    menu_submit(client)
                elif choice == "2":
                    menu_get_job(client)
                elif choice == "3":
                    menu_list_jobs(client)
                elif choice == "4":
                    menu_health(client)
                elif choice == "5":
                    menu_metrics(client)
                elif choice == "6":
                    menu_run_e2e()
                elif choice == "7":
                    menu_stress_test()
                else:
                    print("Unknown choice.\n")
            except KeyboardInterrupt:
                print("\n(Interrupted — returning to menu.)\n")


if __name__ == "__main__":
    main()
