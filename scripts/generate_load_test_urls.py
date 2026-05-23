#!/usr/bin/env python3
"""Fetch mozilla/pdf.js test PDF raw URLs from GitHub API (raw.githubusercontent.com only)."""
from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT = Path(os.environ.get("OUT", str(REPO_ROOT / "data" / "load_test_pdf_urls.txt")))
WANT = int(os.environ.get("WANT", "100"))


def _is_github_raw_pdf(u: str) -> bool:
    return u.startswith("https://raw.githubusercontent.com/") and u.endswith(".pdf")


def _load_optional_extra_file() -> list[str]:
    """Only used if EXTRA_URL_FILE is set in the environment (for advanced local lists)."""
    raw = os.environ.get("EXTRA_URL_FILE", "").strip()
    if not raw:
        return []
    p = Path(raw).expanduser()
    if not p.is_file():
        raise SystemExit(f"EXTRA_URL_FILE set but not found: {p}")
    lines = []
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            if not _is_github_raw_pdf(s):
                raise SystemExit(f"EXTRA_URL_FILE must contain only raw.githubusercontent.com PDF URLs; bad line: {s!r}")
            lines.append(s)
    return lines


def _dedupe_preserve(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def main() -> None:
    url = "https://api.github.com/repos/mozilla/pdf.js/contents/test/pdfs?ref=master"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "robotic-loadtest-urlgen"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.load(r)
    pdfs = sorted(
        x["download_url"]
        for x in data
        if x.get("name", "").endswith(".pdf") and x.get("download_url") and _is_github_raw_pdf(x["download_url"])
    )
    extras = _load_optional_extra_file()
    combined = _dedupe_preserve(pdfs + extras)
    n = len(combined)
    if n < WANT:
        raise SystemExit(f"Only {n} distinct raw.githubusercontent.com PDF URLs; need {WANT}. Lower WANT.")

    step = max(1, (n - 1) // (WANT - 1)) if WANT > 1 else 1
    chosen = [combined[min(i * step, n - 1)] for i in range(WANT)]
    seen: list[str] = []
    for u in chosen:
        if u not in seen:
            seen.append(u)
    for u in combined:
        if len(seen) >= WANT:
            break
        if u not in seen:
            seen.append(u)
    seen = seen[:WANT]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    extra_note = " + EXTRA_URL_FILE" if extras else ""
    header = (
        f"# {WANT} distinct PDF URLs (mozilla/pdf.js on raw.githubusercontent.com only{extra_note}).\n"
        "# Regenerate: python3 scripts/generate_load_test_urls.py  (optional: WANT=150)\n"
    )
    OUT.write_text(header + "\n".join(seen) + "\n", encoding="utf-8")
    print(f"Wrote {len(seen)} URLs to {OUT}")


if __name__ == "__main__":
    main()
