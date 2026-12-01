#!/usr/bin/env python3
"""Load fixtures/publishing_fixture.json into a running Clearing HTTP server.

Example:

    python3 -m clearing_coop.http_server --port 8080 --db data/demo.db &
    python3 scripts/load_fixture.py --url http://127.0.0.1:8080 \
        --fixture fixtures/publishing_fixture.json
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def call_step(base_url: str, step: dict[str, Any], timeout: float) -> tuple[int, Any]:
    method = step.get("method", "POST").upper()
    path = step["path"]
    url = base_url.rstrip("/") + path
    headers = {"Accept": "application/json"}
    data = None
    if "body" in step:
        data = json.dumps(step["body"], ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if step.get("idempotency_key"):
        headers["Idempotency-Key"] = step["idempotency_key"]

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    payload = json.loads(raw.decode("utf-8")) if raw else None
    return status, payload


def summarize(step: dict[str, Any], status: int, payload: Any) -> str:
    name = step.get("name", step.get("path"))
    if isinstance(payload, dict):
        if "ok" in payload:
            return f"{name}: HTTP {status}, reconciliation ok={payload['ok']}"
        if "totals" in payload and isinstance(payload["totals"], dict):
            totals = payload["totals"]
            return (
                f"{name}: HTTP {status}, allocated="
                f"{totals.get('allocated_total_cents')} difference="
                f"{totals.get('voucher_difference_target_cents')}"
            )
        if "error" in payload:
            err = payload["error"]
            return f"{name}: HTTP {status} {err.get('code')}: {err.get('message')}"
    return f"{name}: HTTP {status}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Load a JSON scenario into the clearing HTTP API")
    parser.add_argument("--url", default="http://127.0.0.1:8080", help="Base HTTP URL")
    parser.add_argument(
        "--fixture",
        default=str(Path(__file__).resolve().parent.parent / "fixtures" / "publishing_fixture.json"),
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--continue-on-error", action="store_true")
    args = parser.parse_args()

    fixture_path = Path(args.fixture)
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    steps = fixture.get("steps", [])
    print(f"Loading {len(steps)} steps from {fixture_path} into {args.url}")
    failures = 0
    for index, step in enumerate(steps, start=1):
        try:
            status, payload = call_step(args.url, step, args.timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            failures += 1
            print(f"[{index:02d}] {step.get('name', step.get('path'))}: transport error: {exc}")
            if not args.continue_on_error:
                return 1
            continue
        print(f"[{index:02d}] {summarize(step, status, payload)}")
        if status >= 400:
            failures += 1
            if not args.continue_on_error:
                return 1
    print(f"Finished: {len(steps) - failures} succeeded, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
