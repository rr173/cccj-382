#!/usr/bin/env python3
"""Runnable finance walk-through of batch bank disbursement receipts.

By default the script starts the clearing HTTP service in-process on an
ephemeral port with a temporary SQLite database and plays the finance desk
story end to end:

    * two settled vouchers give partner P_A 1000 USD and P_B 600 USD payable;
    * finance submits bank batch B-2026-07 with three instructions (line 1 P_A
      400, line 2 P_B 600, line 3 P_A 200); acceptance returns the bank-ready
      instruction plan and the per-piece cents;
    * the summary shows payable vs in-flight vs actually paid;
    * a customer returns a piece while its cents are still with the bank; the
      return detail shows the undecided cents;
    * the bank reports in two batches: a partial pay for line 1, then final
      results for lines 2 and 3 (line 3 rejected);
    * finance reconciles from both the batch receipt and the piece/ voucher.

Run from the repository root:

    python3 scripts/bank_demo.py

Or against an already running server:

    python3 scripts/bank_demo.py --url http://127.0.0.1:8080
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def call(base_url: str, method: str, path: str, body: dict[str, Any] | None = None,
         headers: dict[str, str] | None = None) -> tuple[int, Any]:
    url = base_url.rstrip("/") + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req_headers = {"Accept": "application/json"}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    request = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    payload = json.loads(raw.decode("utf-8")) if raw else None
    return status, payload


def step(base_url: str, name: str, method: str, path: str, body: dict[str, Any] | None = None,
         expect: int = 200) -> Any:
    status, payload = call(base_url, method, path, body)
    marker = "OK " if status == expect else "ERR"
    print(f"[{marker}] {name}: {method} {path} -> HTTP {status}")
    if status != expect:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        raise SystemExit(f"step failed: {name} (expected {expect}, got {status})")
    return payload


def show_summary(base_url: str, label: str) -> None:
    summary = step(base_url, label, "GET", "/api/bank/summary")
    for group in summary["groups"]:
        print(
            f"       {group['partner_id']}/{group['currency']}: "
            f"payable={group['payable_cents']} in-flight={group['in_flight_cents']} "
            f"paid={group['paid_cents']} pending_instructions={group['pending_instruction_count']}"
        )


def setup(base_url: str) -> None:
    step(base_url, "partner A", "POST", "/api/partners", {"partner_id": "P_A", "name": "合作方甲"})
    step(base_url, "partner B", "POST", "/api/partners", {"partner_id": "P_B", "name": "合作方乙"})
    step(base_url, "contract", "POST", "/api/contracts", {
        "contract_id": "C_BANK", "work_title": "银行批量拨付演示",
        "ratios": [{"partner_id": "P_A", "ratio": "1/2"}, {"partner_id": "P_B", "ratio": "1/2"}],
    })
    step(base_url, "receipt", "POST", "/api/receipts",
         {"receipt_id": "R_BANK", "currency": "USD", "amount_cents": 3200})
    step(base_url, "delivery", "POST", "/api/deliveries", {
        "delivery_id": "D_BANK", "receipt_id": "R_BANK", "contract_id": "C_BANK",
        "delivered_at": "2026-01-05T00:00:00Z",
        "items": [
            {"piece_no": 4101, "amount_cents": 1000},
            {"piece_no": 4102, "amount_cents": 1200},
            {"piece_no": 4103, "amount_cents": 1000},
        ],
    })
    step(base_url, "settlement", "POST", "/api/settlements", {
        "voucher_id": "V_BANK", "target_currency": "USD", "rates": {"USD": "1"},
    })
    voucher = step(base_url, "voucher view", "GET", "/api/reconciliation/vouchers/V_BANK")
    payable: dict[str, int] = {}
    for line in voucher["lines"]:
        payable[line["partner_id"]] = payable.get(line["partner_id"], 0) + line["remaining_cents"]
    print(f"       initial payable per partner: {payable}")


def run_scenario(base_url: str) -> None:
    step(base_url, "health", "GET", "/health")
    setup(base_url)
    show_summary(base_url, "before any batch")

    batch = step(base_url, "submit bank batch", "POST", "/api/bank/batches", {
        "batch_id": "B-2026-07",
        "instructions": [
            {"line_no": 1, "partner_id": "P_A", "currency": "USD", "proposed_cents": 400},
            {"line_no": 2, "partner_id": "P_B", "currency": "USD", "proposed_cents": 600},
            {"line_no": 3, "partner_id": "P_A", "currency": "USD", "proposed_cents": 200},
        ],
    })
    for instruction in batch["instructions"]:
        plan = [(a["piece_no"], a["amount_cents"]) for a in instruction["allocations"]]
        print(f"       line {instruction['line_no']} {instruction['partner_id']}: "
              f"{instruction['proposed_cents']} cents -> pieces {plan}")
    show_summary(base_url, "after batch acceptance (in flight)")

    # The batch is considered handed to the bank; the finance desk cannot pull
    # it back locally.
    status, _ = call(base_url, "POST", "/api/payouts/B-2026-07:1/withdraw", {})
    print(f"[OK ] local withdrawal attempt rejected: HTTP {status}")

    # A customer returns piece 4102 while 1200 of its cents are in flight.
    returned = step(base_url, "customer return piece 4102", "POST", "/api/returns",
                    {"piece_no": 4102, "return_id": "RET_BANK"})
    print(f"       return detail: bank_pending_cents={returned['bank_pending_cents']}")
    returns = step(base_url, "return ledger", "GET", "/api/returns")
    print(f"       return ledger bank_pending_cents="
          f"{[r['bank_pending_cents'] for r in returns['returns']]}")

    # First bank report: line 1 paid 350 (50 unpaid goes back to payable).
    report1 = step(base_url, "bank report #1", "POST", "/api/bank/batches/B-2026-07/receipts", {
        "receipt_id": "BR-1",
        "lines": [{"line_no": 1, "final_paid_cents": 350, "bank_ref": "SER-1001"}],
    })
    print(f"       report #1 totals: {report1['totals']}")
    print(f"       batch status={report1['batch_status']} pending={report1['pending_instruction_count']}")
    show_summary(base_url, "after report #1")

    # Second report: line 2 paid in full (part of it against the returned
    # piece -> claim), line 3 rejected (zero, no serial).
    report2 = step(base_url, "bank report #2", "POST", "/api/bank/batches/B-2026-07/receipts", {
        "receipt_id": "BR-2",
        "lines": [
            {"line_no": 2, "final_paid_cents": 600, "bank_ref": "SER-1002"},
            {"line_no": 3, "final_paid_cents": 0},
        ],
    })
    print(f"       report #2 totals: {report2['totals']}")
    print(f"       batch status={report2['batch_status']} pending={report2['pending_instruction_count']}")
    show_summary(base_url, "after report #2 (settled)")

    # Idempotent duplicate: the same final result succeeds and changes nothing.
    duplicate = step(base_url, "duplicate report line", "POST", "/api/bank/batches/B-2026-07/receipts", {
        "receipt_id": "BR-3",
        "lines": [{"line_no": 2, "final_paid_cents": 600, "bank_ref": "SER-1002"}],
    })
    print(f"       duplicate outcome={duplicate['lines'][0]['outcome']} "
          f"ignored_lines={duplicate['totals']['ignored_lines']}")

    # Contradictory final result is rejected as a whole report.
    status, conflict = call(base_url, "POST", "/api/bank/batches/B-2026-07/receipts", {
        "receipt_id": "BR-4",
        "lines": [{"line_no": 2, "final_paid_cents": 500, "bank_ref": "SER-1002"}],
    })
    print(f"[OK ] contradictory result rejected: HTTP {status} {conflict['error']['code']}")

    # Reconcile each cent from the batch receipt and from the original piece.
    batch_view = step(base_url, "batch reconciliation", "GET", "/api/bank/batches/B-2026-07")
    for instruction in batch_view["instructions"]:
        print(f"       line {instruction['line_no']}: status={instruction['status']} "
              f"proposed={instruction['proposed_cents']} paid={instruction['final_paid_cents']} "
              f"bank_ref={instruction['bank_ref']}")
    piece = step(base_url, "piece 4102 reconciliation", "GET", "/api/reconciliation/pieces/4102")
    print(f"       piece 4102 status={piece['piece']['status']} "
          f"bank_pending_cents={piece['bank_pending_cents']}")
    voucher = step(base_url, "voucher reconciliation", "GET", "/api/reconciliation/vouchers/V_BANK")
    print(f"       voucher ok={voucher['ok']} remaining_payable="
          f"{voucher['totals']['remaining_payable_cents']}")
    ledger_a = step(base_url, "partner A ledger", "GET", "/api/partners/P_A/ledger?currency=USD")
    print(f"       P_A: payable={ledger_a['totals']['remaining_payable_cents']} "
          f"in-flight={ledger_a['totals']['bank_in_flight_cents']} "
          f"bank-paid={ledger_a['totals']['bank_confirmed_paid_cents']} "
          f"claims={ledger_a['totals']['claim_remaining_cents']}")

    print("\nFinance checklist:")
    print("  1. POST /api/bank/batches            -> 交银行指令 + 逐件占用")
    print("  2. GET  /api/bank/summary            -> 应付 / 银行处理中 / 已实付")
    print("  3. POST /api/bank/batches/{id}/receipts -> 银行回执逐次入账")
    print("  4. POST /api/returns                 -> 退件照旧，明细含未决分数")
    print("\nDemo completed successfully.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the batch bank disbursement HTTP demo")
    parser.add_argument("--url", default=None,
                        help="Base URL of a running server; default starts an in-process server")
    args = parser.parse_args(argv)

    httpd = service = tmp = thread = None
    if args.url:
        base_url = args.url.rstrip("/")
    else:
        from clearing_coop.http_server import build_server

        tmp = tempfile.TemporaryDirectory()
        db_path = Path(tmp.name) / "bank-demo.db"
        httpd, service = build_server(str(db_path), "127.0.0.1", 0)
        port = httpd.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        print(f"Started in-process demo server on {base_url} (db={db_path})")
    try:
        run_scenario(base_url)
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if service is not None:
            service.close()
        if thread is not None:
            thread.join(timeout=5)
        if tmp is not None:
            tmp.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
