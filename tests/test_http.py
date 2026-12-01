"""HTTP transport and concurrency tests using the standard-library server."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clearing_coop.http_server import build_server  # noqa: E402


class HttpTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "http-clearing.db"
        self.httpd, self.service = build_server(str(self.db_path), "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.service.close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def request(self, method: str, path: str, body=None, headers=None, expected=200):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = None
        request_headers = dict(headers or {})
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        payload = json.loads(raw.decode("utf-8")) if raw else None
        if expected is not None:
            self.assertEqual(status, expected, payload)
        return status, payload


class HttpApiTests(HttpTestCase):
    def test_health_and_end_to_end_reconciliation(self) -> None:
        status, health = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

        self.request("POST", "/api/partners", {"partner_id": "P1", "name": "甲"})
        self.request(
            "POST", "/api/contracts",
            {"contract_id": "C1", "work_title": "HTTP 画册",
             "ratios": [{"partner_id": "P1", "ratio": "1/2"}, {"partner_id": "P2", "ratio": "1/2"}]},
        )
        # P2 is auto-created by contract ratio normalization.
        self.request(
            "POST", "/api/receipts",
            {"receipt_id": "R1", "order_id": "O1", "currency": "CNY", "amount_cents": 10000},
        )
        self.request(
            "POST", "/api/deliveries",
            {"delivery_id": "D1", "receipt_id": "R1", "contract_id": "C1",
             "delivered_at": "2026-01-01T00:00:00Z",
             "items": [{"piece_no": 1, "amount_cents": 10000}]},
        )
        _, voucher = self.request(
            "POST", "/api/settlements",
            {"voucher_id": "V1", "target_currency": "USD",
             "rates": {"CNY": {"numerator": 7, "denominator": 50}}},
        )
        self.assertTrue(voucher["ok"])
        self.assertEqual(voucher["totals"]["allocated_total_cents"], 1400)

        _, voucher_view = self.request("GET", "/api/reconciliation/vouchers/V1")
        self.assertTrue(voucher_view["ok"])
        _, piece_view = self.request("GET", "/api/reconciliation/pieces/1")
        self.assertTrue(piece_view["ok"])
        self.assertEqual(piece_view["piece"]["piece_no"], 1)
        _, receipt_view = self.request("GET", "/api/receipts/R1/reconciliation")
        self.assertEqual(receipt_view["receipt"]["registered_consumed_cents"], 10000)

        _, payout = self.request(
            "POST", "/api/payouts",
            {"payout_id": "PAY1", "partner_id": "P1", "currency": "USD", "amount_cents": 700},
        )
        self.assertEqual(payout["allocations"][0]["piece_no"], 1)

        _, refund = self.request("POST", "/api/refunds",
                                 {"receipt_id": "R1", "return_id": "RET1", "reason": "HTTP late refund"})
        self.assertEqual(refund["piece"]["piece_no"], 1)
        self.assertTrue(refund["ok"])

        status, missing = self.request("GET", "/api/reconciliation/pieces/999", expected=404)
        self.assertEqual(missing["error"]["code"], "PIECE_NOT_FOUND")

    def test_idempotency_header_replays_transaction(self) -> None:
        self.request("POST", "/api/partners", {"partner_id": "P1"})
        self.request("POST", "/api/contracts",
                     {"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        body = {"receipt_id": "R_IDEM", "currency": "CNY", "amount_cents": 500}
        headers = {"Idempotency-Key": "HTTP-IDEM-RECEIPT-1"}
        status1, first = self.request("POST", "/api/receipts", body, headers=headers)
        status2, second = self.request("POST", "/api/receipts", body, headers=headers)
        self.assertEqual((status1, status2), (200, 200))
        self.assertEqual(first["receipt_id"], second["receipt_id"])
        _, receipts = self.request("GET", "/api/receipts")
        self.assertEqual(len(receipts["receipts"]), 1)

        conflict_body = dict(body, amount_cents=501)
        status, conflict = self.request("POST", "/api/receipts", conflict_body, headers=headers, expected=409)
        self.assertEqual(conflict["error"]["code"], "IDEMPOTENCY_KEY_CONFLICT")

    def test_compatible_route_aliases(self) -> None:
        _, root = self.request("GET", "/", expected=200)
        self.assertIn("primary_routes", root)

        self.request("POST", "/api/partners", {"partner_id": "P1"})
        self.request("POST", "/api/contracts",
                     {"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.request("POST", "/api/transactions",
                     {"receipt_id": "R", "currency": "CNY", "amount_cents": 1000})
        self.request("POST", "/api/deliveries",
                     {"delivery_id": "D", "receipt_id": "R", "contract_id": "C",
                      "items": [{"piece_no": 1, "amount_cents": 100}]})
        _, voucher = self.request("POST", "/api/settle",
                                  {"voucher_id": "V", "target_currency": "USD",
                                   "rates": {"CNY": "1"}})
        self.assertTrue(voucher["ok"])
        _, voucher_view = self.request("GET", "/api/reconcile/voucher/V")
        self.assertTrue(voucher_view["ok"])
        _, piece_view = self.request("GET", "/api/reconcile/piece/1")
        self.assertTrue(piece_view["ok"])
        _, receipt_view = self.request("GET", "/api/reconcile/receipt/R")
        self.assertTrue(receipt_view["ok"])

        _, returned = self.request("POST", "/api/returns",
                                   {"receipt_id": "R", "return_id": "RET-ALIAS"})
        self.assertEqual(returned["piece"]["piece_no"], 1)
        _, returns = self.request("GET", "/api/returns")
        self.assertEqual(len(returns["returns"]), 1)
        _, transaction = self.request("GET", "/api/transactions/R")
        self.assertEqual(transaction["receipt_id"], "R")


class HttpConcurrencyTests(HttpTestCase):
    def _setup_capacity_scenario(self) -> None:
        self.service.register_partner({"partner_id": "P_CAP"})
        self.service.create_contract(
            {"contract_id": "C_CAP", "ratios": [{"partner_id": "P_CAP", "ratio": "1"}]})
        self.service.register_receipt(
            {"receipt_id": "R_CAP", "currency": "CNY", "amount_cents": 1000})

    def test_concurrent_deliveries_accept_ten_and_reject_overconsumption(self) -> None:
        self._setup_capacity_scenario()
        barrier = threading.Barrier(20)

        def register_one(i: int):
            barrier.wait()
            body = {
                "delivery_id": f"D_CAP_{i}",
                "receipt_id": "R_CAP",
                "contract_id": "C_CAP",
                "delivered_at": "2026-01-01T00:00:00Z",
                "items": [{"piece_no": 5000 + i, "amount_cents": 100}],
            }
            return self.request("POST", "/api/deliveries", body, expected=None)

        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(register_one, range(20)))

        statuses = [status for status, _ in results]
        self.assertEqual(statuses.count(200), 10)
        self.assertEqual(statuses.count(409), 10)
        for _, payload in results:
            if payload.get("error"):
                self.assertEqual(payload["error"]["code"], "RECEIPT_OVERACCEPT")
        receipt = self.service.get_receipt("R_CAP")
        self.assertEqual(receipt["registered_consumed_cents"], 1000)
        self.assertEqual(receipt["available_cents"], 0)
        reconciliation = self.service.receipt_reconciliation("R_CAP")
        self.assertEqual(len(reconciliation["pieces"]), 10)
        self.assertEqual(len({p["piece_no"] for p in reconciliation["pieces"]}), 10)

    def _setup_payout_scenario(self, piece_count: int = 100, piece_amount: int = 100) -> None:
        self.service.register_partner({"partner_id": "P_RACE"})
        self.service.create_contract(
            {"contract_id": "C_RACE", "ratios": [{"partner_id": "P_RACE", "ratio": "1"}]})
        self.service.register_receipt(
            {"receipt_id": "R_RACE", "currency": "USD",
             "amount_cents": piece_count * piece_amount * 10})
        self.service.register_delivery(
            {
                "delivery_id": "D_RACE",
                "receipt_id": "R_RACE",
                "contract_id": "C_RACE",
                "delivered_at": "2026-01-01T00:00:00Z",
                "items": [{"piece_no": 7000 + i, "amount_cents": piece_amount}
                          for i in range(1, piece_count + 1)],
            }
        )
        self.service.create_settlement(
            {"voucher_id": "V_RACE", "target_currency": "USD", "rates": {"USD": "1"}})

    def test_concurrent_payout_and_withdrawal_have_one_linearized_ledger(self) -> None:
        self._setup_payout_scenario()
        pair_count = 30
        barrier = threading.Barrier(pair_count * 2)

        def payout_task(i: int):
            barrier.wait()
            body = {
                "payout_id": f"RACE_PAY_{i}",
                "partner_id": "P_RACE",
                "currency": "USD",
                "amount_cents": 100,
            }
            return ("payout", i, *self.request("POST", "/api/payouts", body, expected=None))

        def withdrawal_task(i: int):
            barrier.wait()
            return ("withdraw", i, *self.request(
                "POST", f"/api/payouts/RACE_PAY_{i}/withdraw", {}, expected=None))

        with ThreadPoolExecutor(max_workers=pair_count * 2) as pool:
            futures = []
            for i in range(pair_count):
                futures.append(pool.submit(payout_task, i))
                futures.append(pool.submit(withdrawal_task, i))
            outcomes = [f.result() for f in futures]

        payout_outcomes = [o for o in outcomes if o[0] == "payout"]
        withdraw_outcomes = [o for o in outcomes if o[0] == "withdraw"]
        self.assertTrue(all(status == 200 for _, _, status, _ in payout_outcomes))
        # A withdrawal may be accepted after its payout or arrive before it.
        self.assertTrue(all(status in (200, 404) for _, _, status, _ in withdraw_outcomes))
        self.assertEqual(sum(1 for o in withdraw_outcomes if o[2] == 200),
                         self.service.conn.execute(
                             "SELECT COUNT(*) AS c FROM payout_withdrawals").fetchone()["c"])

        # Independent ledger invariant: current remaining equals original
        # allocation minus cash applications that are still active.
        rows = self.service.conn.execute(
            """
            SELECT l.line_id, l.allocated_cents, l.remaining_cents,
                   COALESCE(SUM(a.amount_cents - a.reversed_cents), 0) AS active_cash
            FROM settlement_lines l
            LEFT JOIN settlement_applications a ON a.line_id = l.line_id AND a.method = 'cash'
            WHERE l.voucher_id = 'V_RACE'
            GROUP BY l.line_id
            """
        ).fetchall()
        self.assertEqual(len(rows), 100)
        for row in rows:
            self.assertGreaterEqual(row["remaining_cents"], 0)
            self.assertEqual(row["remaining_cents"], row["allocated_cents"] - int(row["active_cash"]))
        bad_reversals = self.service.conn.execute(
            "SELECT COUNT(*) AS c FROM settlement_applications WHERE reversed_cents > amount_cents"
        ).fetchone()["c"]
        self.assertEqual(bad_reversals, 0)

        # Every raced payout is individually consistent with its withdrawal.
        for i in range(pair_count):
            payout = self.service.get_payout(f"RACE_PAY_{i}")
            if payout["withdrawal"] is not None:
                self.assertEqual(payout["status"], "withdrawn")
                self.assertEqual(payout["withdrawn_cents"], 100)
                self.assertEqual(payout["withdrawal"]["amount_cents"], 100)
                self.assertTrue(all(a["reversed_cents"] == a["amount_cents"] for a in payout["allocations"]))
            else:
                self.assertEqual(payout["status"], "accepted")
                self.assertTrue(all(a["reversed_cents"] == 0 for a in payout["allocations"]))

    def test_duplicate_concurrent_withdrawals_create_one_reversal(self) -> None:
        self._setup_payout_scenario(piece_count=20, piece_amount=100)
        payout = self.service.register_payout(
            {"payout_id": "PAY_DUP_WITHDRAW", "partner_id": "P_RACE", "currency": "USD", "amount_cents": 100}
        )
        self.assertEqual(payout["allocated_cents"], 100)
        barrier = threading.Barrier(12)

        def withdraw_once(_: int):
            barrier.wait()
            return self.request("POST", "/api/payouts/PAY_DUP_WITHDRAW/withdraw",
                                {"reason": "duplicate concurrent call"}, expected=None)

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(withdraw_once, range(12)))
        self.assertTrue(all(status == 200 for status, _ in results))
        with self.service.lock:
            count = self.service.conn.execute(
                "SELECT COUNT(*) AS c FROM payout_withdrawals WHERE payout_id = 'PAY_DUP_WITHDRAW'"
            ).fetchone()["c"]
            app = self.service.conn.execute(
                "SELECT amount_cents, reversed_cents FROM settlement_applications "
                "WHERE payout_id = 'PAY_DUP_WITHDRAW'"
            ).fetchone()
        self.assertEqual(count, 1)
        self.assertEqual(app["amount_cents"], 100)
        self.assertEqual(app["reversed_cents"], 100)
        payout_after = self.service.get_payout("PAY_DUP_WITHDRAW")
        self.assertEqual(payout_after["status"], "withdrawn")
        self.assertEqual(payout_after["withdrawn_cents"], 100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
