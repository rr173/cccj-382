"""Local HTTP transport for the clearing service.

Run with::

    python -m clearing_coop.http_server --host 127.0.0.1 --port 8080 \
        --db data/clearing.db

The server is stdlib-only and threaded.  All ledger mutations are serialized
inside :class:`ClearingService`; SQLite's ``BEGIN IMMEDIATE`` provides a
second atomicity boundary.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .money import ApiError
from .service import ClearingService

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = PROJECT_ROOT / "data" / "clearing.db"


class ClearingHTTPHandler(BaseHTTPRequestHandler):
    service: ClearingService = None  # type: ignore[assignment]

    server_version = "ClearingCoop/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep test/console output concise but still visible.
        sys.stderr.write(f"[http] {self.address_string()} - {fmt % args}\n")

    # ------------------------------------------------------------------
    # Response/request helpers
    # ------------------------------------------------------------------

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Idempotency-Key")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, exc: ApiError) -> None:
        self._send_json(
            exc.status,
            {"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            payload: dict[str, Any] = {}
        else:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ApiError(f"invalid JSON body: {exc}", status=400, code="INVALID_JSON") from exc
            if not isinstance(parsed, dict):
                raise ApiError("JSON request body must be an object", code="INVALID_BODY")
            payload = parsed
        idem = self.headers.get("Idempotency-Key")
        if idem and not payload.get("idempotency_key"):
            payload["idempotency_key"] = idem
        return payload

    def _query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        return {k: v[-1] for k, v in parse_qs(parsed.query).items()}

    def _route_match(self, pattern: str, path: str) -> dict[str, str] | None:
        regex = "^" + re.sub(r"\{([a-zA-Z_]+)\}", r"(?P<\1>[^/]+)", pattern) + "$"
        match = re.match(regex, path)
        return match.groupdict() if match else None

    def _dispatch_get(self, path: str, query: dict[str, str]) -> Any:
        s = self.service
        if path in ("/health", "/api/health"):
            return s.health()
        if path in ("/", "/api"):
            return {
                "service": "clearing-coop",
                "status": "ok",
                "primary_routes": [
                    "POST /api/partners",
                    "POST /api/contracts",
                    "POST /api/receipts (alias POST /api/transactions)",
                    "POST /api/deliveries",
                    "POST /api/settlements (alias POST /api/settle)",
                    "POST /api/payouts (alias POST /api/disbursements)",
                    "POST /api/refunds (alias POST /api/returns)",
                    "POST /api/payouts/{id}/withdraw",
                    "GET /api/reconciliation/vouchers/{id}",
                    "GET /api/reconciliation/pieces/{piece_no}",
                    "GET /api/receipts/{id}/reconciliation",
                    "POST /api/warehouses",
                    "POST /api/editions",
                    "POST /api/stock/arrivals",
                    "POST /api/stock/transfers",
                    "POST /api/stock/transfers/{id}/arrive",
                    "GET /api/stock",
                    "POST /api/presales",
                    "GET /api/presales",
                    "GET /api/presales/{presale_id}",
                    "GET /api/fulfillment/plan",
                    "GET /api/warehouses/{warehouse_id}/fulfillment",
                    "POST /api/presales/{presale_id}/boxes",
                    "POST /api/boxes/{box_id}/unpack",
                    "POST /api/boxes/{box_id}/ship (alias POST /api/shipments)",
                    "POST /api/presales/{presale_id}/cancel",
                    "GET /api/boxes/{box_id}",
                    "POST /api/bank/batches",
                    "GET /api/bank/batches",
                    "GET /api/bank/batches/{batch_id}",
                    "POST /api/bank/batches/{batch_id}/receipts",
                    "GET /api/bank/batches/{batch_id}/receipts",
                    "GET /api/bank/instructions/{instruction_id}",
                    "GET /api/bank/summary",
                ],
            }
        if path == "/api/partners":
            return {"partners": s.list_partners()}
        if path == "/api/contracts":
            return {"contracts": s.list_contracts()}
        if path in ("/api/receipts", "/api/transactions"):
            receipts = s.list_receipts()
            return {"receipts": receipts, "transactions": receipts}
        if path == "/api/deliveries":
            return {"deliveries": s.list_deliveries()}
        if path == "/api/vouchers":
            return {"vouchers": s.list_vouchers()}
        if path in ("/api/payouts", "/api/disbursements"):
            payouts = s.list_payouts()
            return {"payouts": payouts, "disbursements": payouts}
        if path == "/api/returns":
            return {"returns": s.list_returns()}
        if path == "/api/claims":
            return {"claims": s.list_claims(query.get("partner_id"), query.get("currency"))}
        if path == "/api/operation-log":
            return {"operations": s.operation_log(int(query.get("limit", "100")))}

        # Bank batch disbursement reads.
        if path == "/api/bank/batches":
            return {"batches": s.list_bank_batches()}
        if path == "/api/bank/receipts":
            return {"receipts": s.list_bank_receipts(query.get("batch_id"))}
        if path == "/api/bank/summary":
            return s.bank_summary(query.get("partner_id"), query.get("currency"))

        # Pre-sale fulfillment read endpoints.
        if path == "/api/warehouses":
            return {"warehouses": s.list_warehouses()}
        if path == "/api/editions":
            return {"editions": s.list_editions()}
        if path == "/api/stock":
            return s.list_stock()
        if path in ("/api/stock/arrivals",):
            return {"arrivals": s.list_stock()["arrivals"]}
        if path in ("/api/stock/transfers", "/api/transfers"):
            return {"transfers": s.list_stock()["transfers"]}
        if path == "/api/presales":
            return {"presales": s.list_presales()}
        if path in ("/api/fulfillment/plan", "/api/fulfillment"):
            return s.fulfillment_plan(query.get("edition_id"))

        routes = [
            ("/api/partners/{partner_id}/ledger", lambda p: s.partner_ledger(p["partner_id"], query.get("currency"))),
            ("/api/partners/{partner_id}", lambda p: s.get_partner(p["partner_id"])),
            ("/api/contracts/{contract_id}", lambda p: s.get_contract(p["contract_id"])),
            ("/api/receipts/{receipt_id}/reconciliation", lambda p: s.receipt_reconciliation(p["receipt_id"])),
            ("/api/reconcile/receipt/{receipt_id}", lambda p: s.receipt_reconciliation(p["receipt_id"])),
            ("/api/receipts/{receipt_id}", lambda p: s.get_receipt(p["receipt_id"])),
            ("/api/transactions/{receipt_id}", lambda p: s.get_receipt(p["receipt_id"])),
            ("/api/deliveries/{delivery_id}", lambda p: s.get_delivery(p["delivery_id"])),
            ("/api/reconciliation/vouchers/{voucher_id}", lambda p: s.voucher_reconciliation(p["voucher_id"])),
            ("/api/reconcile/voucher/{voucher_id}", lambda p: s.voucher_reconciliation(p["voucher_id"])),
            ("/api/vouchers/{voucher_id}/reconciliation", lambda p: s.voucher_reconciliation(p["voucher_id"])),
            ("/api/vouchers/{voucher_id}", lambda p: s.voucher_reconciliation(p["voucher_id"])),
            ("/api/reconciliation/pieces/{piece_no}", lambda p: s.piece_reconciliation(int(p["piece_no"]))),
            ("/api/reconcile/piece/{piece_no}", lambda p: s.piece_reconciliation(int(p["piece_no"]))),
            ("/api/pieces/{piece_no}/reconciliation", lambda p: s.piece_reconciliation(int(p["piece_no"]))),
            ("/api/pieces/{piece_no}", lambda p: s.piece_reconciliation(int(p["piece_no"]))),
            ("/api/piece/{piece_no}", lambda p: s.piece_reconciliation(int(p["piece_no"]))),
            ("/api/payouts/{payout_id}", lambda p: s.get_payout(p["payout_id"])),
            ("/api/disbursements/{payout_id}", lambda p: s.get_payout(p["payout_id"])),
            # Pre-sale fulfillment parametrized reads (longer patterns first).
            ("/api/warehouses/{warehouse_id}/fulfillment",
             lambda p: s.warehouse_fulfillment(p["warehouse_id"])),
            ("/api/warehouses/{warehouse_id}", lambda p: s.get_warehouse(p["warehouse_id"])),
            ("/api/editions/{edition_id}", lambda p: s.get_edition(p["edition_id"])),
            ("/api/presales/{presale_id}", lambda p: s.get_presale(p["presale_id"])),
            ("/api/boxes/{box_id}", lambda p: s.get_box(p["box_id"])),
            ("/api/bank/batches/{batch_id}/receipts", lambda p: {"receipts": s.list_bank_receipts(p["batch_id"])}),
            ("/api/bank/batches/{batch_id}", lambda p: s.get_bank_batch(p["batch_id"])),
            ("/api/bank/instructions/{instruction_id}", lambda p: s.get_bank_instruction(p["instruction_id"])),
        ]
        for pattern, handler in routes:
            params = self._route_match(pattern, path)
            if params is not None:
                return handler(params)
        raise ApiError(f"not found: {path}", status=404, code="ROUTE_NOT_FOUND")

    def _dispatch_post(self, path: str, payload: dict[str, Any]) -> Any:
        s = self.service
        if path in ("/api/partners",):
            return s.register_partner(payload)
        if path == "/api/contracts":
            return s.create_contract(payload)
        if path in ("/api/receipts", "/api/transactions"):
            return s.register_receipt(payload)
        if path == "/api/deliveries":
            return s.register_delivery(payload)
        if path in ("/api/settlements", "/api/settle"):
            return s.create_settlement(payload)
        if path in ("/api/refunds", "/api/returns"):
            if payload.get("piece_no") is not None:
                return s.return_piece(int(payload["piece_no"]), payload)
            receipt_id = str(payload.get("receipt_id") or "").strip()
            if not receipt_id:
                raise ApiError("receipt_id or piece_no is required", code="RETURN_TARGET_REQUIRED")
            return s.return_latest_for_receipt(receipt_id, payload)
        if path == "/api/claims":
            return s.register_claim(payload)
        if path in ("/api/claims/apply", "/api/offset", "/api/debt-offsets"):
            return s.apply_claims(payload)
        if path in ("/api/payouts", "/api/disbursements"):
            return s.register_payout(payload)

        # Pre-sale fulfillment write endpoints.
        if path == "/api/warehouses":
            return s.register_warehouse(payload)
        if path == "/api/editions":
            return s.register_edition(payload)
        if path in ("/api/stock/arrivals", "/api/arrivals"):
            return s.register_arrival(payload)
        if path in ("/api/stock/transfers", "/api/transfers"):
            return s.create_transfer(payload)
        if path == "/api/presales":
            return s.create_presale(payload)
        if path == "/api/boxes":
            return s.create_box(None, payload)
        if path in ("/api/shipments", "/api/ship"):
            return s.ship_box(None, payload)

        # Bank batch disbursement writes.  The bank is simulated locally: the
        # caller posts its results to the receipt endpoint.
        if path in ("/api/bank/batches", "/api/bank/batches/submit"):
            return s.register_bank_batch(payload)

        routes = [
            ("/api/contracts/{contract_id}/ratios", lambda p: s.update_contract_ratios(p["contract_id"], payload)),
            ("/api/receipts/{receipt_id}/refunds", lambda p: s.return_latest_for_receipt(p["receipt_id"], payload)),
            ("/api/receipts/{receipt_id}/returns", lambda p: s.return_latest_for_receipt(p["receipt_id"], payload)),
            ("/api/pieces/{piece_no}/refund", lambda p: s.return_piece(int(p["piece_no"]), payload)),
            ("/api/pieces/{piece_no}/return", lambda p: s.return_piece(int(p["piece_no"]), payload)),
            ("/api/pieces/{piece_no}/cancel", lambda p: s.return_piece(int(p["piece_no"]), payload)),
            ("/api/payouts/{payout_id}/withdraw", lambda p: s.withdraw_payout(p["payout_id"], payload)),
            ("/api/payouts/{payout_id}/reverse", lambda p: s.withdraw_payout(p["payout_id"], payload)),
            ("/api/payouts/{payout_id}/cancel", lambda p: s.withdraw_payout(p["payout_id"], payload)),
            ("/api/disbursements/{payout_id}/withdraw", lambda p: s.withdraw_payout(p["payout_id"], payload)),
            ("/api/disbursements/{payout_id}/reverse", lambda p: s.withdraw_payout(p["payout_id"], payload)),
            # Pre-sale fulfillment parametrized writes.
            ("/api/warehouses/{warehouse_id}/arrivals",
             lambda p: s.register_arrival(payload, p["warehouse_id"])),
            ("/api/stock/transfers/{transfer_id}/arrive",
             lambda p: s.arrive_transfer(p["transfer_id"], payload)),
            ("/api/stock/transfers/{transfer_id}/arrival-confirm",
             lambda p: s.arrive_transfer(p["transfer_id"], payload)),
            ("/api/transfers/{transfer_id}/arrive",
             lambda p: s.arrive_transfer(p["transfer_id"], payload)),
            ("/api/transfers/{transfer_id}/arrival-confirm",
             lambda p: s.arrive_transfer(p["transfer_id"], payload)),
            ("/api/presales/{presale_id}/cancel",
             lambda p: s.cancel_presale(p["presale_id"], payload)),
            ("/api/presales/{presale_id}/boxes",
             lambda p: s.create_box(p["presale_id"], payload)),
            ("/api/presales/{presale_id}/pack",
             lambda p: s.create_box(p["presale_id"], payload)),
            ("/api/boxes/{box_id}/unpack", lambda p: s.unpack_box(p["box_id"], payload)),
            ("/api/boxes/{box_id}/ship", lambda p: s.ship_box(p["box_id"], payload)),
            ("/api/boxes/{box_id}/confirm-shipment", lambda p: s.ship_box(p["box_id"], payload)),
            # Bank batch disbursements + multi-report receipts.
            ("/api/bank/batches/{batch_id}/receipts",
             lambda p: s.submit_bank_receipt(p["batch_id"], payload)),
            ("/api/bank/batches/{batch_id}/results",
             lambda p: s.submit_bank_receipt(p["batch_id"], payload)),
            ("/api/bank/batches/{batch_id}/confirm",
             lambda p: s.submit_bank_receipt(p["batch_id"], payload)),
        ]
        for pattern, handler in routes:
            params = self._route_match(pattern, path)
            if params is not None:
                return handler(params)
        raise ApiError(f"not found: {path}", status=404, code="ROUTE_NOT_FOUND")

    def _dispatch_put(self, path: str, payload: dict[str, Any]) -> Any:
        match = self._route_match("/api/contracts/{contract_id}", path)
        if match is not None:
            return self.service.update_contract_ratios(match["contract_id"], payload)
        raise ApiError(f"method not allowed for path: {path}", status=405, code="METHOD_NOT_ALLOWED")

    # ------------------------------------------------------------------
    # HTTP methods
    # ------------------------------------------------------------------

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Idempotency-Key")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            result = self._dispatch_get(parsed.path, self._query())
            self._send_json(200, result)
        except ApiError as exc:
            self._error(exc)
        except (ValueError, TypeError) as exc:
            self._error(ApiError(str(exc), status=400, code="BAD_REQUEST"))
        except sqlite3.IntegrityError as exc:
            self._error(ApiError(f"database integrity error: {exc}", status=409, code="INTEGRITY_CONFLICT"))
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._error(ApiError(f"internal error: {exc}", status=500, code="INTERNAL_ERROR"))

    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            payload = self._read_json()
            result = self._dispatch_post(parsed.path, payload)
            self._send_json(200, result)
        except ApiError as exc:
            self._error(exc)
        except (ValueError, TypeError) as exc:
            self._error(ApiError(str(exc), status=400, code="BAD_REQUEST"))
        except sqlite3.IntegrityError as exc:
            self._error(ApiError(f"database integrity error: {exc}", status=409, code="INTEGRITY_CONFLICT"))
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._error(ApiError(f"internal error: {exc}", status=500, code="INTERNAL_ERROR"))

    def do_PUT(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            payload = self._read_json()
            result = self._dispatch_put(parsed.path, payload)
            self._send_json(200, result)
        except ApiError as exc:
            self._error(exc)
        except (ValueError, TypeError) as exc:
            self._error(ApiError(str(exc), status=400, code="BAD_REQUEST"))
        except sqlite3.IntegrityError as exc:
            self._error(ApiError(f"database integrity error: {exc}", status=409, code="INTEGRITY_CONFLICT"))
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._error(ApiError(f"internal error: {exc}", status=500, code="INTERNAL_ERROR"))


def build_server(db_path: str | Path = ":memory:", host: str = "127.0.0.1", port: int = 0):
    service = ClearingService(db_path)

    class Handler(ClearingHTTPHandler):
        pass

    Handler.service = service

    class ReusableThreadingServer(ThreadingHTTPServer):
        # Bursty concurrency tests can open many connections at once.
        request_queue_size = 256
        daemon_threads = True
        allow_reuse_address = True

    httpd = ReusableThreadingServer((host, int(port)), Handler)
    return httpd, service


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Illustration publishing clearing HTTP backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite path; use :memory: for ephemeral storage")
    args = parser.parse_args(argv)

    httpd, service = build_server(args.db, args.host, args.port)
    actual_host, actual_port = httpd.server_address[:2]
    print(f"Clearing Coop HTTP API listening on http://{actual_host}:{actual_port}")
    print(f"SQLite database: {args.db}")
    print("Routes: /health, /api/receipts, /api/deliveries, /api/settlements, /api/payouts, /api/refunds,")
    print("        /api/reconciliation/vouchers/{id}, /api/reconciliation/pieces/{no}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        httpd.shutdown()
        httpd.server_close()
        service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
