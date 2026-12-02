"""Core clearing domain service and SQLite-backed ledger.

The service is intentionally framework-free.  Every mutating operation takes a
process-wide re-entrant lock and a ``BEGIN IMMEDIATE`` SQLite transaction, so
HTTP threads and direct test callers are serialized in service-acceptance
order.  All exact division is performed with :class:`fractions.Fraction`;
integer cents are used only for stored rounding results and cash amounts.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from fractions import Fraction
from typing import Any, Iterator

from .database import connect_db
from .money import ApiError, ConflictError, NotFoundError, as_cents, fraction_dict, parse_fraction
from .presale import PresaleMixin
from .bank import BankMixin


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_time(value: Any, field: str) -> tuple[str, float]:
    """Parse an ISO-8601 timestamp (or epoch seconds) to UTC text/epoch."""
    if value is None:
        dt = datetime.now(timezone.utc)
        return dt.isoformat(timespec="microseconds").replace("+00:00", "Z"), dt.timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        return dt.isoformat(timespec="microseconds").replace("+00:00", "Z"), dt.timestamp()
    if not isinstance(value, str):
        raise ApiError(f"{field} must be an ISO-8601 string", code="INVALID_TIME")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ApiError(f"{field} is not a valid ISO-8601 timestamp: {value!r}", code="INVALID_TIME") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z"), dt.timestamp()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def normalize_currency(value: Any, field: str = "currency") -> str:
    if not isinstance(value, str) or not value.strip():
        raise ApiError(f"{field} is required", code="INVALID_CURRENCY")
    code = value.strip().upper()
    if not all(ch.isalnum() for ch in code) or len(code) > 12:
        raise ApiError(f"{field} must be a short alphanumeric currency code", code="INVALID_CURRENCY")
    return code


class ClearingService(BankMixin, PresaleMixin):
    def __init__(self, db_path: str = ":memory:"):
        self.db_path = db_path
        self.conn = connect_db(db_path)
        self.lock = threading.RLock()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    # ------------------------------------------------------------------
    # Transaction and serialization helpers
    # ------------------------------------------------------------------

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        self.lock.acquire()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
        finally:
            self.lock.release()

    def _next_seq(self, conn: Any) -> int:
        row = conn.execute(
            "INSERT INTO counters(name, next_value) VALUES ('global', 1) "
            "ON CONFLICT(name) DO UPDATE SET next_value = next_value + 1 "
            "RETURNING next_value"
        ).fetchone()
        return int(row[0])

    def _log_op(self, conn: Any, op_type: str, entity_id: str | None, key: str | None, detail: dict[str, Any] | None = None) -> None:
        conn.execute(
            "INSERT INTO operation_log(op_type, entity_id, idempotency_key, created_at, detail_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (op_type, entity_id, key, now_iso(), json.dumps(detail or {}, ensure_ascii=False, default=str)),
        )

    def _idem_check(self, conn: Any, endpoint: str, payload: dict[str, Any]) -> tuple[str | None, str | None, Any]:
        key = payload.get("idempotency_key") if isinstance(payload, dict) else None
        if not key:
            return None, None, None
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        request_hash = hashlib.sha256(f"{endpoint}\n{body}".encode("utf-8")).hexdigest()
        row = conn.execute(
            "SELECT request_hash, response_status, response_json FROM idempotency_keys WHERE key = ?",
            (key,),
        ).fetchone()
        if row is not None:
            if row["request_hash"] != request_hash:
                raise ConflictError(
                    "Idempotency key was already used with a different request",
                    code="IDEMPOTENCY_KEY_CONFLICT",
                    details={"idempotency_key": key},
                )
            return key, request_hash, json.loads(row["response_json"])
        return key, request_hash, None

    def _idem_save(self, conn: Any, key: str | None, request_hash: str | None, result: Any, seq: int) -> None:
        if not key:
            return
        conn.execute(
            "INSERT INTO idempotency_keys(key, endpoint, request_hash, response_status, response_json, created_at, created_seq) "
            "VALUES (?, ?, ?, 200, ?, ?, ?)",
            (key, "mutation", request_hash, json.dumps(result, ensure_ascii=False, default=str), now_iso(), seq),
        )

    @staticmethod
    def _row(row: Any) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def _partner_dict(self, conn: Any, partner_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM partners WHERE partner_id = ?", (partner_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"partner not found: {partner_id}", code="PARTNER_NOT_FOUND")
        return dict(row)

    def get_partner(self, partner_id: str) -> dict[str, Any]:
        with self.lock:
            return self._partner_dict(self.conn, partner_id)

    def list_partners(self) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.conn.execute("SELECT * FROM partners ORDER BY partner_id")]

    def _contract_dict(self, conn: Any, contract_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM contracts WHERE contract_id = ?", (contract_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"contract not found: {contract_id}", code="CONTRACT_NOT_FOUND")
        contract = dict(row)
        ratios = []
        for r in conn.execute(
            "SELECT partner_id, position, ratio_num, ratio_den FROM contract_ratios "
            "WHERE contract_id = ? ORDER BY position, partner_id",
            (contract_id,),
        ):
            item = dict(r)
            item["ratio"] = fraction_dict(Fraction(r["ratio_num"], r["ratio_den"]))
            ratios.append(item)
        contract["ratios"] = ratios
        return contract

    def get_contract(self, contract_id: str) -> dict[str, Any]:
        with self.lock:
            return self._contract_dict(self.conn, contract_id)

    def list_contracts(self) -> list[dict[str, Any]]:
        with self.lock:
            ids = [r["contract_id"] for r in self.conn.execute("SELECT contract_id FROM contracts ORDER BY contract_id")]
            return [self._contract_dict(self.conn, cid) for cid in ids]

    def _receipt_dict(self, conn: Any, receipt_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"receipt not found: {receipt_id}", code="RECEIPT_NOT_FOUND")
        receipt = dict(row)
        used = conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS consumed, COUNT(*) AS piece_count "
            "FROM pieces WHERE receipt_id = ?",
            (receipt_id,),
        ).fetchone()
        active = conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS consumed FROM pieces "
            "WHERE receipt_id = ? AND status != 'cancelled_pre'",
            (receipt_id,),
        ).fetchone()
        presale_reserved = conn.execute(
            "SELECT COALESCE(SUM(reserved_cents), 0) AS reserved FROM presale_orders "
            "WHERE receipt_id = ? AND status = 'active'",
            (receipt_id,),
        ).fetchone()
        receipt["registered_consumed_cents"] = int(used["consumed"])
        receipt["piece_count"] = int(used["piece_count"])
        receipt["non_pre_cancelled_consumed_cents"] = int(active["consumed"])
        receipt["available_cents"] = receipt["amount_cents"] - receipt["registered_consumed_cents"]
        receipt["presale_reserved_cents"] = int(presale_reserved["reserved"])
        receipt["available_to_reserve_cents"] = (
            receipt["amount_cents"]
            - receipt["registered_consumed_cents"]
            - receipt["presale_reserved_cents"]
        )
        receipt["pieces"] = [
            dict(r)
            for r in conn.execute(
                "SELECT piece_no, delivery_id, contract_id, amount_cents, delivered_at, status, "
                "voucher_id, return_id, cancelled_at, cancel_reason "
                "FROM pieces WHERE receipt_id = ? ORDER BY delivered_epoch DESC, piece_no DESC",
                (receipt_id,),
            )
        ]
        return receipt

    def get_receipt(self, receipt_id: str) -> dict[str, Any]:
        with self.lock:
            return self._receipt_dict(self.conn, receipt_id)

    def list_receipts(self) -> list[dict[str, Any]]:
        with self.lock:
            ids = [r["receipt_id"] for r in self.conn.execute("SELECT receipt_id FROM receipts ORDER BY created_seq")]
            return [self._receipt_dict(self.conn, rid) for rid in ids]

    def list_vouchers(self) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM settlement_vouchers ORDER BY created_seq ASC, voucher_id ASC"
            )]

    def _delivery_dict(self, conn: Any, delivery_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"delivery not found: {delivery_id}", code="DELIVERY_NOT_FOUND")
        delivery = dict(row)
        delivery["ratio_snapshot"] = [
            {
                "partner_id": r["partner_id"],
                "position": r["position"],
                "ratio": fraction_dict(Fraction(r["ratio_num"], r["ratio_den"])),
            }
            for r in conn.execute(
                "SELECT partner_id, position, ratio_num, ratio_den FROM delivery_ratios "
                "WHERE delivery_id = ? ORDER BY position, partner_id",
                (delivery_id,),
            )
        ]
        delivery["items"] = [
            dict(r)
            for r in conn.execute(
                "SELECT piece_no, receipt_id, amount_cents, status, voucher_id, return_id "
                "FROM pieces WHERE delivery_id = ? ORDER BY piece_no ASC",
                (delivery_id,),
            )
        ]
        return delivery

    def get_delivery(self, delivery_id: str) -> dict[str, Any]:
        with self.lock:
            return self._delivery_dict(self.conn, delivery_id)

    def list_deliveries(self) -> list[dict[str, Any]]:
        with self.lock:
            ids = [r["delivery_id"] for r in self.conn.execute("SELECT delivery_id FROM deliveries ORDER BY created_seq")]
            return [self._delivery_dict(self.conn, did) for did in ids]

    # ------------------------------------------------------------------
    # Partners, contracts and transaction entry
    # ------------------------------------------------------------------

    def register_partner(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "partner.register", payload)
            if cached is not None:
                return cached
            partner_id = str(payload.get("partner_id") or "").strip()
            if not partner_id:
                raise ApiError("partner_id is required", code="PARTNER_ID_REQUIRED")
            name = str(payload.get("name") or partner_id).strip()
            seq = self._next_seq(conn)
            conn.execute(
                "INSERT INTO partners(partner_id, name, created_at, created_seq) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(partner_id) DO UPDATE SET name = excluded.name",
                (partner_id, name, now_iso(), seq),
            )
            self._log_op(conn, "partner.register", partner_id, payload.get("idempotency_key"), {"name": name})
            result = self._partner_dict(conn, partner_id)
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    @staticmethod
    def _parse_ratio_list(payload: dict[str, Any]) -> list[tuple[str, str | None, int, int, Fraction]]:
        raw_ratios = payload.get("ratios")
        if not isinstance(raw_ratios, list) or not raw_ratios:
            raise ApiError("ratios must be a non-empty list", code="RATIOS_REQUIRED")
        parsed: list[tuple[str, str | None, int, int, Fraction]] = []
        seen: set[str] = set()
        total = Fraction(0, 1)
        for index, item in enumerate(raw_ratios):
            if not isinstance(item, dict):
                raise ApiError(f"ratios[{index}] must be an object", code="INVALID_RATIO")
            partner_id = str(item.get("partner_id") or "").strip()
            if not partner_id:
                raise ApiError(f"ratios[{index}].partner_id is required", code="PARTNER_ID_REQUIRED")
            if partner_id in seen:
                raise ApiError(f"duplicate partner in contract ratios: {partner_id}", code="DUPLICATE_PARTNER_RATIO")
            seen.add(partner_id)
            ratio = parse_fraction(item.get("ratio"), f"ratios[{index}].ratio")
            if ratio <= 0:
                raise ApiError(f"ratio for {partner_id} must be strictly positive", code="RATIO_NOT_POSITIVE")
            total += ratio
            parsed.append((partner_id, item.get("name"), index, ratio.numerator, ratio.denominator))
        if total != 1:
            raise ApiError(
                "contract partner ratios must be positive rational numbers summing to exactly 1",
                code="RATIO_SUM_NOT_ONE",
                details={"sum": fraction_dict(total)},
            )
        return parsed

    def _ensure_partner(self, conn: Any, partner_id: str, name: str | None, seq: int) -> None:
        existing = conn.execute("SELECT partner_id FROM partners WHERE partner_id = ?", (partner_id,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO partners(partner_id, name, created_at, created_seq) VALUES (?, ?, ?, ?)",
                (partner_id, name or partner_id, now_iso(), seq),
            )
        elif name:
            conn.execute("UPDATE partners SET name = ? WHERE partner_id = ?", (name, partner_id))

    def create_contract(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "contract.create", payload)
            if cached is not None:
                return cached
            contract_id = str(payload.get("contract_id") or "").strip()
            if not contract_id:
                raise ApiError("contract_id is required", code="CONTRACT_ID_REQUIRED")
            if conn.execute("SELECT 1 FROM contracts WHERE contract_id = ?", (contract_id,)).fetchone():
                raise ConflictError(f"contract already exists: {contract_id}", code="CONTRACT_EXISTS")
            ratios = self._parse_ratio_list(payload)
            seq = self._next_seq(conn)
            now = now_iso()
            conn.execute(
                "INSERT INTO contracts(contract_id, work_title, version, created_at, updated_at, created_seq) "
                "VALUES (?, ?, 1, ?, ?, ?)",
                (contract_id, str(payload.get("work_title") or ""), now, now, seq),
            )
            for partner_id, name, position, num, den in ratios:
                self._ensure_partner(conn, partner_id, name, self._next_seq(conn))
                conn.execute(
                    "INSERT INTO contract_ratios(contract_id, partner_id, position, ratio_num, ratio_den) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (contract_id, partner_id, position, num, den),
                )
            self._log_op(conn, "contract.create", contract_id, key, {"ratio_count": len(ratios)})
            result = self._contract_dict(conn, contract_id)
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    def update_contract_ratios(self, contract_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload = dict(payload or {})
        payload["contract_id"] = contract_id
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "contract.update", payload)
            if cached is not None:
                return cached
            contract = conn.execute("SELECT * FROM contracts WHERE contract_id = ?", (contract_id,)).fetchone()
            if contract is None:
                raise NotFoundError(f"contract not found: {contract_id}", code="CONTRACT_NOT_FOUND")
            ratios = self._parse_ratio_list(payload)
            seq = self._next_seq(conn)
            conn.execute("DELETE FROM contract_ratios WHERE contract_id = ?", (contract_id,))
            for partner_id, name, position, num, den in ratios:
                self._ensure_partner(conn, partner_id, name, self._next_seq(conn))
                conn.execute(
                    "INSERT INTO contract_ratios(contract_id, partner_id, position, ratio_num, ratio_den) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (contract_id, partner_id, position, num, den),
                )
            conn.execute(
                "UPDATE contracts SET version = version + 1, updated_at = ? WHERE contract_id = ?",
                (now_iso(), contract_id),
            )
            self._log_op(conn, "contract.update_ratios", contract_id, key, {"ratio_count": len(ratios)})
            result = self._contract_dict(conn, contract_id)
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    def register_receipt(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "receipt.register", payload)
            if cached is not None:
                return cached
            receipt_id = str(payload.get("receipt_id") or "").strip()
            if not receipt_id:
                raise ApiError("receipt_id is required", code="RECEIPT_ID_REQUIRED")
            if conn.execute("SELECT 1 FROM receipts WHERE receipt_id = ?", (receipt_id,)).fetchone():
                raise ConflictError(f"receipt already exists: {receipt_id}", code="RECEIPT_EXISTS")
            currency = normalize_currency(payload.get("currency"), "currency")
            amount = as_cents(payload.get("amount_cents"), "amount_cents")
            received_at = parse_time(payload.get("received_at"), "received_at")[0]
            seq = self._next_seq(conn)
            conn.execute(
                "INSERT INTO receipts(receipt_id, order_id, payer, currency, amount_cents, received_at, "
                "created_at, created_seq, idempotency_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    receipt_id,
                    payload.get("order_id"),
                    payload.get("payer"),
                    currency,
                    amount,
                    received_at,
                    now_iso(),
                    seq,
                    key,
                ),
            )
            self._log_op(conn, "receipt.register", receipt_id, key, {"currency": currency, "amount_cents": amount})
            result = self._receipt_dict(conn, receipt_id)
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    def register_delivery(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "delivery.register", payload)
            if cached is not None:
                return cached
            delivery_id = str(payload.get("delivery_id") or "").strip()
            if not delivery_id:
                raise ApiError("delivery_id is required", code="DELIVERY_ID_REQUIRED")
            default_receipt_id = str(payload.get("receipt_id") or "").strip()
            if not default_receipt_id:
                raise ApiError("receipt_id is required", code="RECEIPT_ID_REQUIRED")
            contract_id = str(payload.get("contract_id") or "").strip()
            if not contract_id:
                raise ApiError("contract_id is required", code="CONTRACT_ID_REQUIRED")
            raw_items = payload.get("items")
            if not isinstance(raw_items, list) or not raw_items:
                raise ApiError("items must be a non-empty list of numbered pieces", code="ITEMS_REQUIRED")
            if conn.execute("SELECT 1 FROM deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone():
                raise ConflictError(f"delivery already exists: {delivery_id}", code="DELIVERY_EXISTS")
            default_receipt = conn.execute("SELECT * FROM receipts WHERE receipt_id = ?", (default_receipt_id,)).fetchone()
            if default_receipt is None:
                raise NotFoundError(f"receipt not found: {default_receipt_id}", code="RECEIPT_NOT_FOUND")
            contract = conn.execute("SELECT * FROM contracts WHERE contract_id = ?", (contract_id,)).fetchone()
            if contract is None:
                raise NotFoundError(f"contract not found: {contract_id}", code="CONTRACT_NOT_FOUND")
            ratio_rows = conn.execute(
                "SELECT partner_id, position, ratio_num, ratio_den FROM contract_ratios "
                "WHERE contract_id = ? ORDER BY position, partner_id",
                (contract_id,),
            ).fetchall()
            if not ratio_rows:
                raise ApiError(f"contract {contract_id} has no partner ratios", code="CONTRACT_RATIOS_EMPTY")
            ratio_snapshot = [dict(r) for r in ratio_rows]
            delivered_at, delivered_epoch = parse_time(payload.get("delivered_at"), "delivered_at")
            seq = self._next_seq(conn)

            parsed_items: list[dict[str, Any]] = []
            seen_pieces: set[int] = set()
            requested_by_receipt: dict[str, int] = {}
            for index, item in enumerate(raw_items):
                if not isinstance(item, dict):
                    raise ApiError(f"items[{index}] must be an object", code="INVALID_ITEM")
                piece_no = item.get("piece_no")
                if isinstance(piece_no, bool) or not isinstance(piece_no, int) or piece_no <= 0:
                    raise ApiError(f"items[{index}].piece_no must be a positive integer", code="INVALID_PIECE_NO")
                if piece_no in seen_pieces:
                    raise ConflictError(f"duplicate piece number in batch: {piece_no}", code="DUPLICATE_PIECE_NO")
                seen_pieces.add(piece_no)
                if conn.execute("SELECT 1 FROM pieces WHERE piece_no = ?", (piece_no,)).fetchone():
                    raise ConflictError(
                        f"piece number {piece_no} has already been claimed",
                        code="PIECE_ALREADY_CLAIMED",
                        details={"piece_no": piece_no},
                    )
                amount = as_cents(item.get("amount_cents"), f"items[{index}].amount_cents")
                receipt_id = str(item.get("receipt_id") or default_receipt_id).strip()
                receipt = conn.execute("SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
                if receipt is None:
                    raise NotFoundError(f"receipt not found: {receipt_id}", code="RECEIPT_NOT_FOUND")
                requested_by_receipt[receipt_id] = requested_by_receipt.get(receipt_id, 0) + amount
                parsed_items.append(
                    {
                        "piece_no": piece_no,
                        "amount_cents": amount,
                        "receipt_id": receipt_id,
                    }
                )

            # Atomic whole-batch capacity check.  The transaction rolls back
            # every item if any receipt would be over-consumed.  The quota
            # available to a direct delivery is the receipt amount minus
            # historical piece consumption and the unshipped presale
            # reservations that already hold quota on the same receipt.
            capacity_details = []
            for receipt_id, requested in requested_by_receipt.items():
                receipt = conn.execute("SELECT amount_cents, currency FROM receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
                used_row = conn.execute(
                    "SELECT COALESCE(SUM(amount_cents), 0) AS used FROM pieces WHERE receipt_id = ?",
                    (receipt_id,),
                ).fetchone()
                used = int(used_row["used"])
                presale_reserved = self._presale_reserved_cents(conn, receipt_id)
                if used + presale_reserved + requested > int(receipt["amount_cents"]):
                    capacity_details.append(
                        {
                            "receipt_id": receipt_id,
                            "currency": receipt["currency"],
                            "receipt_amount_cents": int(receipt["amount_cents"]),
                            "already_consumed_cents": used,
                            "presale_reserved_cents": presale_reserved,
                            "requested_consumption_cents": requested,
                            "available_cents": int(receipt["amount_cents"]) - used - presale_reserved,
                            "overage_cents": used + presale_reserved + requested - int(receipt["amount_cents"]),
                        }
                    )
            if capacity_details:
                raise ConflictError(
                    "delivery consumption would exceed a receipt amount; batch rejected atomically",
                    code="RECEIPT_OVERACCEPT",
                    details={"receipts": capacity_details},
                )

            conn.execute(
                "INSERT INTO deliveries(delivery_id, receipt_id, contract_id, delivered_at, delivered_epoch, "
                "created_at, created_seq, idempotency_key, ratio_snapshot_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    delivery_id,
                    default_receipt_id,
                    contract_id,
                    delivered_at,
                    delivered_epoch,
                    now_iso(),
                    seq,
                    key,
                    json.dumps(ratio_snapshot, ensure_ascii=False),
                ),
            )
            for ratio in ratio_snapshot:
                conn.execute(
                    "INSERT INTO delivery_ratios(delivery_id, partner_id, position, ratio_num, ratio_den) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (delivery_id, ratio["partner_id"], ratio["position"], ratio["ratio_num"], ratio["ratio_den"]),
                )
            for item in parsed_items:
                conn.execute(
                    "INSERT INTO pieces(piece_no, delivery_id, receipt_id, contract_id, amount_cents, "
                    "delivered_at, delivered_epoch, created_at, created_seq, status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'delivered')",
                    (
                        item["piece_no"],
                        delivery_id,
                        item["receipt_id"],
                        contract_id,
                        item["amount_cents"],
                        delivered_at,
                        delivered_epoch,
                        self._next_seq(conn),
                        seq,
                    ),
                )
            self._log_op(
                conn,
                "delivery.register",
                delivery_id,
                key,
                {"pieces": [i["piece_no"] for i in parsed_items], "consumption": requested_by_receipt},
            )
            result = self._delivery_dict(conn, delivery_id)
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    # ------------------------------------------------------------------
    # Settlement and exact rounding
    # ------------------------------------------------------------------

    def _build_settlement_plan(self, conn: Any, payload: dict[str, Any]) -> dict[str, Any]:
        target_currency = normalize_currency(payload.get("target_currency"), "target_currency")
        raw_rates = payload.get("rates") or {}
        if not isinstance(raw_rates, dict):
            raise ApiError("rates must be an object keyed by original currency", code="INVALID_RATES")
        frozen_at, frozen_epoch = parse_time(payload.get("frozen_at"), "frozen_at")

        requested_nos = payload.get("piece_nos")
        if requested_nos is not None:
            if not isinstance(requested_nos, list) or not requested_nos:
                raise ApiError("piece_nos must be a non-empty list", code="INVALID_PIECE_NOS")
            nos: list[int] = []
            for value in requested_nos:
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise ApiError("piece_nos must contain positive integers", code="INVALID_PIECE_NO")
                nos.append(value)
            placeholders = ",".join("?" for _ in nos)
            piece_rows = conn.execute(
                f"SELECT * FROM pieces WHERE piece_no IN ({placeholders}) ORDER BY piece_no ASC",
                nos,
            ).fetchall()
            found = {int(r["piece_no"]) for r in piece_rows}
            missing = [n for n in nos if n not in found]
            if missing:
                raise NotFoundError(f"pieces not found: {missing}", code="PIECE_NOT_FOUND")
            for row in piece_rows:
                if row["status"] != "delivered":
                    raise ConflictError(
                        f"piece {row['piece_no']} is not eligible for settlement (status={row['status']})",
                        code="PIECE_NOT_ELIGIBLE",
                    )
        else:
            where = ["status = 'delivered'"]
            args: list[Any] = []
            until = payload.get("until")
            if until is not None:
                _, until_epoch = parse_time(until, "until")
                where.append("delivered_epoch <= ?")
                args.append(until_epoch)
            piece_rows = conn.execute(
                f"SELECT * FROM pieces WHERE {' AND '.join(where)} ORDER BY piece_no ASC",
                args,
            ).fetchall()
        if not piece_rows:
            raise ApiError("no delivered, uncancelled pieces are eligible for settlement", code="NO_ELIGIBLE_PIECES")

        rates: dict[str, Fraction] = {}
        rate_rows: dict[str, tuple[int, int]] = {}
        for piece in piece_rows:
            currency = piece["receipt_id"] and conn.execute(
                "SELECT currency FROM receipts WHERE receipt_id = ?", (piece["receipt_id"],)
            ).fetchone()["currency"]
            # pieces.receipt_id is the consuming receipt; its currency is the
            # piece's original order currency.
            if currency not in rates:
                if currency not in raw_rates:
                    raise ApiError(
                        f"missing frozen rate from {currency} to {target_currency}",
                        code="MISSING_FROZEN_RATE",
                        details={"original_currency": currency, "target_currency": target_currency},
                    )
                rate = parse_fraction(raw_rates[currency], f"rates.{currency}")
                if rate <= 0:
                    raise ApiError(f"rate for {currency} must be positive", code="INVALID_RATE")
                rates[currency] = rate
                rate_rows[currency] = (rate.numerator, rate.denominator)

        candidates: list[dict[str, Any]] = []
        total_exact = Fraction(0, 1)
        for piece in piece_rows:
            ratios = conn.execute(
                "SELECT partner_id, position, ratio_num, ratio_den FROM delivery_ratios "
                "WHERE delivery_id = ? ORDER BY position, partner_id",
                (piece["delivery_id"],),
            ).fetchall()
            if not ratios:
                raise ApiError(f"piece {piece['piece_no']} has no frozen partner ratios", code="RATIO_SNAPSHOT_MISSING")
            currency = conn.execute(
                "SELECT currency FROM receipts WHERE receipt_id = ?", (piece["receipt_id"],)
            ).fetchone()["currency"]
            rate = rates[currency]
            for ratio_row in ratios:
                ratio = Fraction(ratio_row["ratio_num"], ratio_row["ratio_den"])
                original_share = Fraction(piece["amount_cents"] * ratio.numerator, ratio.denominator)
                target_exact = original_share * rate
                floor_cents = target_exact.numerator // target_exact.denominator
                remainder = target_exact - Fraction(floor_cents, 1)
                total_exact += target_exact
                candidates.append(
                    {
                        "piece_no": int(piece["piece_no"]),
                        "partner_id": ratio_row["partner_id"],
                        "position": int(ratio_row["position"]),
                        "original_currency": currency,
                        "piece_amount_cents": int(piece["amount_cents"]),
                        "ratio": ratio,
                        "orig_share": original_share,
                        "rate": rate,
                        "target_exact": target_exact,
                        "floor_cents": int(floor_cents),
                        "remainder": remainder,
                        "line_id": None,
                    }
                )

        floor_total = total_exact.numerator // total_exact.denominator
        floor_sum = sum(c["floor_cents"] for c in candidates)
        distributed = floor_total - floor_sum
        if distributed < 0:  # mathematically impossible, but keep the invariant explicit
            raise ApiError("rounding floor invariant failed", code="ROUNDING_INVARIANT")
        ordered = sorted(
            candidates,
            key=lambda c: (-c["remainder"], c["piece_no"], c["position"], c["partner_id"]),
        )
        for rank, candidate in enumerate(ordered, start=1):
            candidate["rounding_rank"] = rank
            candidate["rounding_award"] = 1 if rank <= distributed else 0
            candidate["allocated_cents"] = candidate["floor_cents"] + candidate["rounding_award"]
        allocated_total = sum(c["allocated_cents"] for c in candidates)
        difference = total_exact - Fraction(floor_total, 1)
        if allocated_total != floor_total:
            raise ApiError("rounding allocation total does not equal floored exact total", code="ROUNDING_INVARIANT")

        return {
            "target_currency": target_currency,
            "frozen_at": frozen_at,
            "frozen_epoch": frozen_epoch,
            "piece_rows": [dict(r) for r in piece_rows],
            "rates": rate_rows,
            "rates_exact": {cur: fraction_dict(fr) for cur, fr in rates.items()},
            "candidates": candidates,
            "total_exact": total_exact,
            "floor_total": floor_total,
            "floor_sum": floor_sum,
            "distributed": distributed,
            "allocated_total": allocated_total,
            "difference": difference,
        }

    def create_settlement(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "settlement.create", payload)
            if cached is not None:
                return cached
            voucher_id = str(payload.get("voucher_id") or "").strip()
            seq = self._next_seq(conn)
            if not voucher_id:
                voucher_id = f"VCH_{seq:010d}"
            if conn.execute("SELECT 1 FROM settlement_vouchers WHERE voucher_id = ?", (voucher_id,)).fetchone():
                raise ConflictError(f"settlement voucher already exists: {voucher_id}", code="VOUCHER_EXISTS")
            plan = self._build_settlement_plan(conn, payload)
            now = now_iso()
            conn.execute(
                "INSERT INTO settlement_vouchers(voucher_id, period_id, target_currency, frozen_at, frozen_epoch, "
                "created_at, created_seq, status, piece_count, line_count, total_exact_num, total_exact_den, "
                "floor_total_cents, distributed_cents, allocated_total_cents, difference_num, difference_den, request_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'signed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    voucher_id,
                    payload.get("period_id"),
                    plan["target_currency"],
                    plan["frozen_at"],
                    plan["frozen_epoch"],
                    now,
                    seq,
                    len(plan["piece_rows"]),
                    len(plan["candidates"]),
                    plan["total_exact"].numerator,
                    plan["total_exact"].denominator,
                    plan["floor_total"],
                    plan["distributed"],
                    plan["allocated_total"],
                    plan["difference"].numerator,
                    plan["difference"].denominator,
                    json.dumps(payload, ensure_ascii=False, default=str),
                ),
            )
            for currency, (num, den) in plan["rates"].items():
                conn.execute(
                    "INSERT INTO voucher_rates(voucher_id, original_currency, rate_num, rate_den) VALUES (?, ?, ?, ?)",
                    (voucher_id, currency, num, den),
                )
            for candidate in plan["candidates"]:
                line_id = new_id("SL")
                candidate["line_id"] = line_id
                line_seq = self._next_seq(conn)
                conn.execute(
                    "INSERT INTO settlement_lines(line_id, voucher_id, piece_no, partner_id, position, "
                    "original_currency, piece_amount_cents, ratio_num, ratio_den, orig_share_num, orig_share_den, "
                    "target_currency, rate_num, rate_den, target_exact_num, target_exact_den, floor_cents, "
                    "remainder_num, remainder_den, rounding_rank, rounding_award_cents, allocated_cents, "
                    "remaining_cents, reversal_deducted_cents, created_seq) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                    (
                        line_id,
                        voucher_id,
                        candidate["piece_no"],
                        candidate["partner_id"],
                        candidate["position"],
                        candidate["original_currency"],
                        candidate["piece_amount_cents"],
                        candidate["ratio"].numerator,
                        candidate["ratio"].denominator,
                        candidate["orig_share"].numerator,
                        candidate["orig_share"].denominator,
                        plan["target_currency"],
                        candidate["rate"].numerator,
                        candidate["rate"].denominator,
                        candidate["target_exact"].numerator,
                        candidate["target_exact"].denominator,
                        candidate["floor_cents"],
                        candidate["remainder"].numerator,
                        candidate["remainder"].denominator,
                        candidate["rounding_rank"],
                        candidate["rounding_award"],
                        candidate["allocated_cents"],
                        candidate["allocated_cents"],
                        line_seq,
                    ),
                )
            for piece in plan["piece_rows"]:
                conn.execute(
                    "UPDATE pieces SET status = 'settled', voucher_id = ?, settled_at = ? WHERE piece_no = ?",
                    (voucher_id, now, piece["piece_no"]),
                )
            self._log_op(
                conn,
                "settlement.create",
                voucher_id,
                key,
                {"target_currency": plan["target_currency"], "lines": len(plan["candidates"])},
            )
            result = self.voucher_reconciliation(voucher_id)
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    # ------------------------------------------------------------------
    # Reconciliation views
    # ------------------------------------------------------------------

    def _application_dict(self, row: Any) -> dict[str, Any]:
        item = dict(row)
        # A 'bank' application is an in-flight hold: it is neither payable nor
        # paid cash.  Only confirmed bank_paid applications count as active.
        item["active_cents"] = (
            0 if item.get("method") == "bank"
            else int(row["amount_cents"]) - int(row["reversed_cents"])
        )
        return item

    def voucher_reconciliation(self, voucher_id: str) -> dict[str, Any]:
        with self.lock:
            voucher = self.conn.execute(
                "SELECT * FROM settlement_vouchers WHERE voucher_id = ?", (voucher_id,)
            ).fetchone()
            if voucher is None:
                raise NotFoundError(f"voucher not found: {voucher_id}", code="VOUCHER_NOT_FOUND")
            voucher_dict = dict(voucher)
            voucher_dict["total_exact_target_cents"] = fraction_dict(
                Fraction(voucher["total_exact_num"], voucher["total_exact_den"])
            )
            voucher_dict["voucher_difference_target_cents"] = fraction_dict(
                Fraction(voucher["difference_num"], voucher["difference_den"])
            )
            voucher_dict["frozen_rates"] = [
                {
                    "original_currency": r["original_currency"],
                    "rate_per_minor_unit": fraction_dict(Fraction(r["rate_num"], r["rate_den"])),
                }
                for r in self.conn.execute(
                    "SELECT * FROM voucher_rates WHERE voucher_id = ? ORDER BY original_currency",
                    (voucher_id,),
                )
            ]
            lines = []
            for row in self.conn.execute(
                "SELECT * FROM settlement_lines WHERE voucher_id = ? ORDER BY piece_no ASC, position ASC, partner_id ASC",
                (voucher_id,),
            ):
                line = dict(row)
                line["ratio"] = fraction_dict(Fraction(row["ratio_num"], row["ratio_den"]))
                line["original_share_cents_exact"] = fraction_dict(
                    Fraction(row["orig_share_num"], row["orig_share_den"])
                )
                line["frozen_rate_per_minor_unit"] = fraction_dict(Fraction(row["rate_num"], row["rate_den"]))
                line["target_value_cents_exact"] = fraction_dict(
                    Fraction(row["target_exact_num"], row["target_exact_den"])
                )
                line["fractional_remainder"] = fraction_dict(Fraction(row["remainder_num"], row["remainder_den"]))
                line["applications"] = [
                    self._application_dict(r)
                    for r in self.conn.execute(
                        "SELECT * FROM settlement_applications WHERE line_id = ? ORDER BY created_seq, application_id",
                        (row["line_id"],),
                    )
                ]
                line["reversal_records"] = [
                    dict(r)
                    for r in self.conn.execute(
                        "SELECT * FROM reversal_records WHERE line_id = ? ORDER BY created_seq, reversal_id",
                        (row["line_id"],),
                    )
                ]
                line["reversal_effects"] = [
                    dict(r)
                    for r in self.conn.execute(
                        "SELECT * FROM reversal_effects WHERE line_id = ? ORDER BY effect_order, effect_id",
                        (row["line_id"],),
                    )
                ]
                line["bank_allocations"] = self._bank_allocations_by_line_conn(self.conn, row["line_id"])
                lines.append(line)
            checks = self._voucher_checks(voucher_dict, lines)
            partner_groups: dict[tuple[str, str], dict[str, Any]] = {}
            for line in lines:
                key = (line["partner_id"], line["target_currency"])
                group = partner_groups.setdefault(
                    key,
                    {
                        "partner_id": line["partner_id"],
                        "target_currency": line["target_currency"],
                        "line_count": 0,
                        "piece_numbers": set(),
                        "exact_target_total": Fraction(0, 1),
                        "floor_sum_cents": 0,
                        "allocated_total_cents": 0,
                        "remaining_payable_cents": 0,
                        "reversal_deducted_cents": 0,
                    },
                )
                group["line_count"] += 1
                group["piece_numbers"].add(line["piece_no"])
                group["exact_target_total"] += Fraction(line["target_exact_num"], line["target_exact_den"])
                group["floor_sum_cents"] += line["floor_cents"]
                group["allocated_total_cents"] += line["allocated_cents"]
                group["remaining_payable_cents"] += line["remaining_cents"]
                group["reversal_deducted_cents"] += line["reversal_deducted_cents"]
            partner_target_groups = []
            for group in partner_groups.values():
                group["piece_numbers"] = sorted(group["piece_numbers"])
                group["exact_target_total_cents"] = fraction_dict(group.pop("exact_target_total"))
                partner_target_groups.append(group)
            partner_target_groups.sort(key=lambda g: (g["target_currency"], g["partner_id"]))
            return {
                "voucher": voucher_dict,
                "partner_target_groups": partner_target_groups,
                "lines": lines,
                "totals": {
                    "exact_target_cents": voucher_dict["total_exact_target_cents"],
                    "floor_total_cents": voucher["floor_total_cents"],
                    "sum_of_floors_cents": sum(l["floor_cents"] for l in lines),
                    "rounding_cents_distributed": voucher["distributed_cents"],
                    "allocated_total_cents": voucher["allocated_total_cents"],
                    "voucher_difference_target_cents": voucher_dict["voucher_difference_target_cents"],
                    "remaining_payable_cents": sum(l["remaining_cents"] for l in lines),
                    "reversal_deducted_cents": sum(l["reversal_deducted_cents"] for l in lines),
                },
                "checks": checks,
                "ok": all(c["ok"] for c in checks),
            }

    def _voucher_checks(self, voucher: dict[str, Any], lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []

        def add(code: str, ok: bool, message: str, details: Any = None) -> None:
            checks.append({"code": code, "ok": bool(ok), "message": message, "details": details or {}})

        total_exact = Fraction(voucher["total_exact_num"], voucher["total_exact_den"])
        recomputed_total = sum(
            Fraction(l["target_exact_num"], l["target_exact_den"]) for l in lines
        )
        add("TOTAL_EXACT_MATCH", recomputed_total == total_exact, "sum(line exact target values) equals voucher total")

        floor_sum = sum(l["floor_cents"] for l in lines)
        expected_distributed = voucher["floor_total_cents"] - floor_sum
        add(
            "ROUNDING_SEAT_COUNT",
            expected_distributed == voucher["distributed_cents"]
            and sum(l["rounding_award_cents"] for l in lines) == voucher["distributed_cents"],
            "distributed rounding cents equals floor(total) minus sum(floors)",
            {"expected": expected_distributed, "stored": voucher["distributed_cents"]},
        )

        ordered = sorted(
            lines,
            key=lambda l: (
                -Fraction(l["remainder_num"], l["remainder_den"]),
                l["piece_no"],
                l["position"],
                l["partner_id"],
            ),
        )
        expected_award = {
            l["line_id"]: 1 if rank < voucher["distributed_cents"] else 0
            for rank, l in enumerate(ordered)
        }
        award_ok = all(l["rounding_award_cents"] == expected_award[l["line_id"]] for l in lines)
        add("LARGEST_REMAINDER_ORDER", award_ok, "rounding awards follow remainder desc and piece number asc")

        allocated_sum = sum(l["allocated_cents"] for l in lines)
        add(
            "ALLOCATED_EQUALS_FLOOR_TOTAL",
            allocated_sum == voucher["allocated_total_cents"] == voucher["floor_total_cents"],
            "integer allocated total equals floored exact total",
            {"allocated_sum": allocated_sum},
        )
        difference = total_exact - Fraction(voucher["floor_total_cents"], 1)
        stored_diff = Fraction(voucher["difference_num"], voucher["difference_den"])
        add("VOUCHER_DIFFERENCE", difference == stored_diff, "unallocated fractional residual is recorded as voucher difference")

        ledger_balances = []
        for line in lines:
            active_applications = sum(int(a.get("active_cents", a["amount_cents"] - a["reversed_cents"]))
                                     for a in line.get("applications", []))
            refund_reversed_applications = sum(
                int(a["reversed_cents"]) for a in line.get("applications", [])
                if a.get("unwind_kind") == "refund"
            )
            bank_in_flight_cents = sum(
                int(a["amount_cents"]) for a in line.get("bank_allocations", [])
                if a.get("resolution") == "awaiting"
            )
            right_side = (
                int(line["remaining_cents"])
                + active_applications
                + int(line["reversal_deducted_cents"])
                + refund_reversed_applications
                + bank_in_flight_cents
            )
            ledger_balances.append(
                {
                    "line_id": line["line_id"],
                    "piece_no": line["piece_no"],
                    "partner_id": line["partner_id"],
                    "allocated_cents": line["allocated_cents"],
                    "remaining_cents": line["remaining_cents"],
                    "active_applications_cents": active_applications,
                    "reversal_deducted_cents": line["reversal_deducted_cents"],
                    "refund_reversed_applications_cents": refund_reversed_applications,
                    "bank_in_flight_cents": bank_in_flight_cents,
                    "balanced": right_side == line["allocated_cents"],
                }
            )
        add("LINE_LEDGER_BALANCE", all(item["balanced"] for item in ledger_balances),
            "each settlement line balances remaining, active applications, deductions, refund unwind and bank holds",
            {"lines": ledger_balances})

        by_piece: dict[int, list[dict[str, Any]]] = {}
        for line in lines:
            by_piece.setdefault(line["piece_no"], []).append(line)
        piece_checks = []
        for piece_no, piece_lines in by_piece.items():
            original_sum = sum(Fraction(l["orig_share_num"], l["orig_share_den"]) for l in piece_lines)
            piece_amount = piece_lines[0]["piece_amount_cents"]
            ratio_sum = sum(Fraction(l["ratio_num"], l["ratio_den"]) for l in piece_lines)
            piece_checks.append(
                {
                    "piece_no": piece_no,
                    "original_share_sum_exact": fraction_dict(original_sum),
                    "piece_amount_cents": piece_amount,
                    "original_shares_equal_piece_amount": original_sum == Fraction(piece_amount, 1),
                    "ratio_sum": fraction_dict(ratio_sum),
                    "ratios_sum_to_one": ratio_sum == 1,
                }
            )
        add("PIECE_SHARE_PARTITION", all(c["original_shares_equal_piece_amount"] and c["ratios_sum_to_one"] for c in piece_checks),
            "each piece's exact partner shares partition its original cent amount", {"pieces": piece_checks})
        return checks

    def piece_reconciliation(self, piece_no: int) -> dict[str, Any]:
        if isinstance(piece_no, bool) or not isinstance(piece_no, int):
            raise ApiError("piece_no must be an integer", code="INVALID_PIECE_NO")
        with self.lock:
            piece = self.conn.execute("SELECT * FROM pieces WHERE piece_no = ?", (piece_no,)).fetchone()
            if piece is None:
                raise NotFoundError(f"piece not found: {piece_no}", code="PIECE_NOT_FOUND")
            piece_dict = dict(piece)
            receipt = self._receipt_dict(self.conn, piece["receipt_id"])
            delivery = self._delivery_dict(self.conn, piece["delivery_id"])
            contract = self._contract_dict(self.conn, piece["contract_id"])
            line_rows = self.conn.execute(
                "SELECT * FROM settlement_lines WHERE piece_no = ? ORDER BY position, partner_id",
                (piece_no,),
            ).fetchall()
            line_views = []
            for row in line_rows:
                view = dict(row)
                view["ratio"] = fraction_dict(Fraction(row["ratio_num"], row["ratio_den"]))
                view["original_share_cents_exact"] = fraction_dict(Fraction(row["orig_share_num"], row["orig_share_den"]))
                view["target_value_cents_exact"] = fraction_dict(Fraction(row["target_exact_num"], row["target_exact_den"]))
                view["applications"] = [self._application_dict(r) for r in self.conn.execute(
                    "SELECT * FROM settlement_applications WHERE line_id = ? ORDER BY created_seq", (row["line_id"],))]
                view["reversals"] = [dict(r) for r in self.conn.execute(
                    "SELECT * FROM reversal_records WHERE line_id = ? ORDER BY created_seq", (row["line_id"],))]
                view["reversal_effects"] = [dict(r) for r in self.conn.execute(
                    "SELECT * FROM reversal_effects WHERE line_id = ? ORDER BY effect_order", (row["line_id"],))]
                line_views.append(view)
            returns = [dict(r) for r in self.conn.execute(
                "SELECT * FROM piece_returns WHERE piece_no = ? ORDER BY created_seq", (piece_no,))]
            bank_allocations = [self._bank_allocation_view(r) for r in self.conn.execute(
                "SELECT a.*, i.line_no AS line_no, i.instruction_id AS instruction_id, "
                "i.status AS instruction_status, i.batch_id AS batch_id "
                "FROM bank_allocations a JOIN bank_instructions i ON i.instruction_id = a.instruction_id "
                "WHERE a.piece_no = ? ORDER BY a.created_seq, a.occupation_seq",
                (piece_no,),
            )]
            bank_pending_cents = sum(
                int(a["amount_cents"]) for a in bank_allocations if a["resolution"] == "awaiting"
            )
            timeline = [
                {"event": "delivered", "at": piece["delivered_at"], "seq": piece["created_seq"],
                 "delivery_id": piece["delivery_id"], "receipt_id": piece["receipt_id"]},
            ]
            if piece["voucher_id"]:
                timeline.append({"event": "settled", "at": piece["settled_at"], "voucher_id": piece["voucher_id"]})
            for ret in returns:
                timeline.append({"event": f"return_{ret['stage']}", "at": ret["created_at"], "return_id": ret["return_id"], "reason": ret["reason"]})
            checks = self._piece_checks(piece_dict, receipt, delivery, line_views, returns)
            return {
                "piece": piece_dict,
                "receipt": receipt,
                "delivery": delivery,
                "contract_current": contract,
                "frozen_ratio_snapshot": delivery["ratio_snapshot"],
                "settlement_lines": line_views,
                "returns": returns,
                "bank_allocations": bank_allocations,
                "bank_pending_cents": bank_pending_cents,
                "timeline": timeline,
                "checks": checks,
                "ok": all(c["ok"] for c in checks),
            }

    def _piece_checks(self, piece: dict[str, Any], receipt: dict[str, Any], delivery: dict[str, Any],
                      lines: list[dict[str, Any]], returns: list[dict[str, Any]]) -> list[dict[str, Any]]:
        checks = []

        def add(code: str, ok: bool, message: str, details: Any = None) -> None:
            checks.append({"code": code, "ok": bool(ok), "message": message, "details": details or {}})

        add("RECEIPT_CURRENCY_TRACE", receipt["currency"] is not None and piece["receipt_id"] == receipt["receipt_id"],
            "piece is traceable to its consuming receipt")
        # Direct trace check against the frozen delivery item record.
        in_delivery = any(item["piece_no"] == piece["piece_no"] and item["amount_cents"] == piece["amount_cents"]
                          for item in delivery["items"])
        add("PIECE_IN_DELIVERY_TRACE", in_delivery, "piece number and original-cent amount appear in delivery")
        ratio_sum = sum(Fraction(r["ratio"]["numerator"], r["ratio"]["denominator"]) for r in delivery["ratio_snapshot"])
        add("FROZEN_RATIO_SUM_ONE", ratio_sum == 1 and all(
            Fraction(r["ratio"]["numerator"], r["ratio"]["denominator"]) > 0 for r in delivery["ratio_snapshot"]),
            "frozen batch ratios are positive rationals summing to one", {"sum": fraction_dict(ratio_sum)})
        if lines:
            original_sum = sum(Fraction(l["orig_share_num"], l["orig_share_den"]) for l in lines)
            add("EXACT_ORIGINAL_PARTITION", original_sum == Fraction(piece["amount_cents"], 1),
                "partner exact original shares sum to the piece original-cent amount",
                {"sum": fraction_dict(original_sum)})
            has_post_return = any(r.get("stage") == "post_settlement" for r in returns)
            reverse_sum = sum(r["amount_cents"] for l in lines for r in l["reversals"])
            allocated_sum = sum(l["allocated_cents"] for l in lines)
            if has_post_return or reverse_sum:
                add("REVERSAL_MATCHES_SETTLED_INTEGER_SHARES",
                    reverse_sum == allocated_sum and len(returns) <= 1,
                    "post-settlement reversal records equal the integer target shares originally allocated",
                    {"reverse_sum": reverse_sum, "allocated_sum": allocated_sum})
                effect_sum = sum(e["amount_cents"] for l in lines for e in l["reversal_effects"])
                bank_pending = sum(e["amount_cents"] for l in lines for e in l["reversal_effects"]
                                   if e["effect_type"] == "bank_pending")
                add("REVERSAL_EFFECTS_BALANCE", effect_sum == reverse_sum,
                    "payable deductions, bank deductions and restored/new claims equal reversal records",
                    {"effect_sum": effect_sum, "reverse_sum": reverse_sum,
                     "bank_pending_cents": bank_pending})
        if returns and returns[0]["stage"] == "post_settlement":
            add("VOUCHER_IMMUTABLE", piece["voucher_id"] is not None,
                "the signed voucher remains referenced after refund")
        return checks

    def receipt_reconciliation(self, receipt_id: str) -> dict[str, Any]:
        with self.lock:
            receipt = self._receipt_dict(self.conn, receipt_id)
            pieces = [dict(r) for r in self.conn.execute(
                "SELECT * FROM pieces WHERE receipt_id = ? ORDER BY delivered_epoch DESC, piece_no DESC",
                (receipt_id,),
            )]
            returns = [dict(r) for r in self.conn.execute(
                "SELECT * FROM piece_returns WHERE receipt_id = ? ORDER BY created_seq", (receipt_id,))]
            checks = [
                {"code": "CURRENCY_SINGLE_ORDER_CURRENCY", "ok": True,
                 "message": "a receipt has one order currency; all consuming pieces use that receipt"},
                {"code": "NO_OVERCONSUMPTION", "ok": receipt["registered_consumed_cents"] <= receipt["amount_cents"],
                 "message": "registered piece consumption does not exceed receipt amount",
                 "details": {"consumed": receipt["registered_consumed_cents"], "amount": receipt["amount_cents"]}},
            ]
            return {"receipt": receipt, "pieces": pieces, "returns": returns, "checks": checks,
                    "ok": all(c["ok"] for c in checks)}

    # ------------------------------------------------------------------
    # Claims, payout and withdrawal
    # ------------------------------------------------------------------

    def register_claim(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "claim.register", payload)
            if cached is not None:
                return cached
            partner_id = str(payload.get("partner_id") or "").strip()
            self._partner_dict(conn, partner_id)
            currency = normalize_currency(payload.get("currency"), "currency")
            amount = as_cents(payload.get("amount_cents"), "amount_cents")
            claim_id = str(payload.get("claim_id") or new_id("CLM"))
            if conn.execute("SELECT 1 FROM claims WHERE claim_id = ?", (claim_id,)).fetchone():
                raise ConflictError(f"claim already exists: {claim_id}", code="CLAIM_EXISTS")
            seq = self._next_seq(conn)
            conn.execute(
                "INSERT INTO claims(claim_id, partner_id, currency, amount_cents, remaining_cents, "
                "source_type, source_ref, created_at, created_seq) VALUES (?, ?, ?, ?, ?, 'manual', ?, ?, ?)",
                (claim_id, partner_id, currency, amount, amount, payload.get("source_ref"), now_iso(), seq),
            )
            conn.execute(
                "INSERT INTO claim_events(event_id, claim_id, event_type, amount_cents, application_id, return_id, "
                "created_at, created_seq) VALUES (?, ?, 'create', ?, NULL, NULL, ?, ?)",
                (new_id("CEV"), claim_id, amount, now_iso(), self._next_seq(conn)),
            )
            self._log_op(conn, "claim.register", claim_id, key, {"amount_cents": amount, "currency": currency})
            result = self._claim_dict(conn, claim_id)
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    def _claim_dict(self, conn: Any, claim_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"claim not found: {claim_id}", code="CLAIM_NOT_FOUND")
        return dict(row)

    def list_claims(self, partner_id: str | None = None, currency: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            sql = "SELECT * FROM claims WHERE 1=1"
            args: list[Any] = []
            if partner_id:
                sql += " AND partner_id = ?"
                args.append(partner_id)
            if currency:
                sql += " AND currency = ?"
                args.append(normalize_currency(currency))
            sql += " ORDER BY created_seq ASC, claim_id ASC"
            return [dict(r) for r in self.conn.execute(sql, args)]

    def _apply_claims_conn(self, conn: Any, partner_id: str, currency: str,
                           max_amount: int | None = None) -> dict[str, Any]:
        applications: list[dict[str, Any]] = []
        budget = max_amount
        lines = conn.execute(
            "SELECT * FROM settlement_lines WHERE partner_id = ? AND target_currency = ? AND remaining_cents > 0 "
            "ORDER BY piece_no ASC, position ASC, line_id ASC",
            (partner_id, currency),
        ).fetchall()
        for line in lines:
            line_left = int(line["remaining_cents"])
            while line_left > 0:
                claim = conn.execute(
                    "SELECT * FROM claims WHERE partner_id = ? AND currency = ? AND remaining_cents > 0 "
                    "ORDER BY created_seq ASC, claim_id ASC LIMIT 1",
                    (partner_id, currency),
                ).fetchone()
                if claim is None:
                    break
                use = min(line_left, int(claim["remaining_cents"]))
                if budget is not None:
                    use = min(use, budget)
                if use <= 0:
                    break
                application_id = new_id("APP")
                seq = self._next_seq(conn)
                conn.execute(
                    "INSERT INTO settlement_applications(application_id, line_id, payout_id, claim_id, method, "
                    "amount_cents, created_at, created_seq, reversed_cents) VALUES (?, ?, NULL, ?, 'claim_offset', ?, ?, ?, 0)",
                    (application_id, line["line_id"], claim["claim_id"], use, now_iso(), seq),
                )
                conn.execute("UPDATE claims SET remaining_cents = remaining_cents - ? WHERE claim_id = ?",
                             (use, claim["claim_id"]))
                conn.execute(
                    "INSERT INTO claim_events(event_id, claim_id, event_type, amount_cents, application_id, return_id, "
                    "created_at, created_seq) VALUES (?, ?, 'use', ?, ?, NULL, ?, ?)",
                    (new_id("CEV"), claim["claim_id"], use, application_id, now_iso(), self._next_seq(conn)),
                )
                conn.execute("UPDATE settlement_lines SET remaining_cents = remaining_cents - ? WHERE line_id = ?",
                             (use, line["line_id"]))
                applications.append(
                    {"application_id": application_id, "line_id": line["line_id"], "piece_no": line["piece_no"],
                     "claim_id": claim["claim_id"], "method": "claim_offset", "amount_cents": use}
                )
                line_left -= use
                if budget is not None:
                    budget -= use
                    if budget == 0:
                        break
            if budget is not None and budget == 0:
                break
        return {"applications": applications, "applied_cents": sum(a["amount_cents"] for a in applications)}

    def apply_claims(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "claims.apply", payload)
            if cached is not None:
                return cached
            partner_id = str(payload.get("partner_id") or "").strip()
            self._partner_dict(conn, partner_id)
            currency = normalize_currency(payload.get("currency"), "currency")
            max_amount = None
            if payload.get("amount_cents") is not None:
                max_amount = as_cents(payload.get("amount_cents"), "amount_cents")
            seq = self._next_seq(conn)
            result = self._apply_claims_conn(conn, partner_id, currency, max_amount)
            self._log_op(conn, "claims.apply", partner_id, key, result)
            ledger = self._partner_ledger_conn(conn, partner_id, currency)
            result["ledger"] = ledger
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    def register_payout(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "payout.register", payload)
            if cached is not None:
                return cached
            payout_id = str(payload.get("payout_id") or new_id("PAY"))
            if conn.execute("SELECT 1 FROM payouts WHERE payout_id = ?", (payout_id,)).fetchone():
                raise ConflictError(f"payout already exists: {payout_id}", code="PAYOUT_EXISTS")
            partner_id = str(payload.get("partner_id") or "").strip()
            self._partner_dict(conn, partner_id)
            currency = normalize_currency(payload.get("currency"), "currency")
            amount = as_cents(payload.get("amount_cents"), "amount_cents")
            voucher_id = payload.get("voucher_id")
            if voucher_id:
                voucher = conn.execute("SELECT * FROM settlement_vouchers WHERE voucher_id = ?", (voucher_id,)).fetchone()
                if voucher is None:
                    raise NotFoundError(f"voucher not found: {voucher_id}", code="VOUCHER_NOT_FOUND")
                if voucher["target_currency"] != currency:
                    raise ApiError("payout currency must match voucher target currency", code="CURRENCY_MISMATCH")
            seq = self._next_seq(conn)
            conn.execute(
                "INSERT INTO payouts(payout_id, partner_id, currency, voucher_id, amount_cents, allocated_cents, "
                "status, withdrawn_cents, reason, created_at, created_seq, idempotency_key) "
                "VALUES (?, ?, ?, ?, ?, 0, 'accepted', 0, ?, ?, ?, ?)",
                (payout_id, partner_id, currency, voucher_id, amount, payload.get("reason"), now_iso(), seq, key),
            )
            claims_result = None
            if bool(payload.get("apply_claims_first")):
                claims_result = self._apply_claims_conn(conn, partner_id, currency, None)
            lines = conn.execute(
                "SELECT * FROM settlement_lines WHERE partner_id = ? AND target_currency = ? AND remaining_cents > 0 "
                + ("AND voucher_id = ? " if voucher_id else "")
                + "ORDER BY piece_no ASC, position ASC, line_id ASC",
                (partner_id, currency, voucher_id) if voucher_id else (partner_id, currency),
            ).fetchall()
            total_remaining = sum(int(l["remaining_cents"]) for l in lines)
            if total_remaining <= 0:
                raise ConflictError("no remaining payable for this partner/currency", code="NO_PAYABLE")
            if amount > total_remaining:
                raise ConflictError(
                    "payout amount exceeds remaining payable; no payout registered",
                    code="PAYOUT_EXCEEDS_PAYABLE",
                    details={"amount_cents": amount, "remaining_payable_cents": total_remaining},
                )
            allocations = []
            left = amount
            for line in lines:
                if left <= 0:
                    break
                use = min(left, int(line["remaining_cents"]))
                if use <= 0:
                    continue
                application_id = new_id("APP")
                app_seq = self._next_seq(conn)
                conn.execute(
                    "INSERT INTO settlement_applications(application_id, line_id, payout_id, claim_id, method, "
                    "amount_cents, created_at, created_seq, reversed_cents) VALUES (?, ?, ?, NULL, 'cash', ?, ?, ?, 0)",
                    (application_id, line["line_id"], payout_id, use, now_iso(), app_seq),
                )
                conn.execute("UPDATE settlement_lines SET remaining_cents = remaining_cents - ? WHERE line_id = ?",
                             (use, line["line_id"]))
                allocations.append(
                    {
                        "application_id": application_id,
                        "line_id": line["line_id"],
                        "voucher_id": line["voucher_id"],
                        "piece_no": line["piece_no"],
                        "partner_id": line["partner_id"],
                        "method": "cash",
                        "amount_cents": use,
                    }
                )
                left -= use
            conn.execute("UPDATE payouts SET allocated_cents = ? WHERE payout_id = ?", (amount - left, payout_id))
            self._log_op(conn, "payout.register", payout_id, key,
                         {"amount_cents": amount, "allocations": allocations, "claims": claims_result})
            result = self._payout_dict(conn, payout_id)
            result["claim_offset_before_cash"] = claims_result
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    def _payout_dict(self, conn: Any, payout_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM payouts WHERE payout_id = ?", (payout_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"payout not found: {payout_id}", code="PAYOUT_NOT_FOUND")
        payout = dict(row)
        payout["allocations"] = [
            self._application_dict(r)
            for r in conn.execute(
                "SELECT a.*, l.piece_no AS piece_no, l.partner_id AS partner_id, "
                "l.voucher_id AS voucher_id "
                "FROM settlement_applications a JOIN settlement_lines l ON l.line_id = a.line_id "
                "WHERE a.payout_id = ? AND a.method = 'cash' "
                "ORDER BY a.created_seq, a.application_id",
                (payout_id,),
            )
        ]
        withdrawal = conn.execute("SELECT * FROM payout_withdrawals WHERE payout_id = ?", (payout_id,)).fetchone()
        payout["withdrawal"] = dict(withdrawal) if withdrawal else None
        return payout

    def get_payout(self, payout_id: str) -> dict[str, Any]:
        with self.lock:
            return self._payout_dict(self.conn, payout_id)

    def list_payouts(self) -> list[dict[str, Any]]:
        with self.lock:
            ids = [r["payout_id"] for r in self.conn.execute("SELECT payout_id FROM payouts ORDER BY created_seq")]
            return [self._payout_dict(self.conn, pid) for pid in ids]

    def list_returns(self) -> list[dict[str, Any]]:
        with self.lock:
            returns = []
            for row in self.conn.execute(
                "SELECT * FROM piece_returns ORDER BY created_seq ASC, return_id ASC"
            ):
                item = dict(row)
                # Finance sees, per return, how many cents are still with the
                # bank and undecided for that returned piece.
                item["bank_pending_cents"] = int(
                    self.conn.execute(
                        "SELECT COALESCE(SUM(amount_cents), 0) AS c FROM bank_allocations "
                        "WHERE piece_no = ? AND resolution = 'awaiting'",
                        (row["piece_no"],),
                    ).fetchone()["c"]
                )
                returns.append(item)
            return returns

    def withdraw_payout(self, payout_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        payload["payout_id"] = payout_id
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "payout.withdraw", payload)
            if cached is not None:
                return cached
            payout = conn.execute("SELECT * FROM payouts WHERE payout_id = ?", (payout_id,)).fetchone()
            if payout is None:
                raise NotFoundError(f"payout not found: {payout_id}", code="PAYOUT_NOT_FOUND")
            existing_withdrawal = conn.execute(
                "SELECT * FROM payout_withdrawals WHERE payout_id = ?", (payout_id,)
            ).fetchone()
            if existing_withdrawal is not None:
                result = self._payout_dict(conn, payout_id)
                result["replayed_withdrawal"] = True
                self._idem_save(conn, key, request_hash, result, int(payout["created_seq"]))
                return result
            refund_touched = conn.execute(
                "SELECT COUNT(*) AS c FROM settlement_applications WHERE payout_id = ? AND unwind_kind = 'refund'",
                (payout_id,),
            ).fetchone()["c"]
            if int(refund_touched) > 0:
                raise ConflictError(
                    "payout allocations were already unwound by a post-settlement refund; use the refund claim ledger",
                    code="PAYOUT_UNWOUND_BY_REFUND",
                )
            withdrawal_id = str(payload.get("withdrawal_id") or new_id("WDR"))
            if conn.execute("SELECT 1 FROM payout_withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone():
                raise ConflictError(f"withdrawal already exists: {withdrawal_id}", code="WITHDRAWAL_EXISTS")
            seq = self._next_seq(conn)
            apps = conn.execute(
                "SELECT * FROM settlement_applications WHERE payout_id = ? AND method = 'cash' "
                "ORDER BY created_seq, application_id",
                (payout_id,),
            ).fetchall()
            reversed_total = 0
            for app in apps:
                active = int(app["amount_cents"]) - int(app["reversed_cents"])
                if active <= 0:
                    continue
                conn.execute(
                    "UPDATE settlement_applications SET reversed_cents = amount_cents, "
                    "unwind_kind = 'payout_withdrawal', unwind_ref = ? WHERE application_id = ?",
                    (withdrawal_id, app["application_id"]),
                )
                conn.execute(
                    "UPDATE settlement_lines SET remaining_cents = remaining_cents + ? WHERE line_id = ?",
                    (active, app["line_id"]),
                )
                reversed_total += active
            conn.execute(
                "INSERT INTO payout_withdrawals(withdrawal_id, payout_id, amount_cents, reason, created_at, "
                "created_seq, idempotency_key) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (withdrawal_id, payout_id, reversed_total, payload.get("reason"), now_iso(), seq, key),
            )
            conn.execute(
                "UPDATE payouts SET status = 'withdrawn', withdrawn_cents = ?, reason = COALESCE(reason, ?) WHERE payout_id = ?",
                (reversed_total, payload.get("reason"), payout_id),
            )
            self._log_op(conn, "payout.withdraw", payout_id, key,
                         {"withdrawal_id": withdrawal_id, "reversed_cents": reversed_total})
            result = self._payout_dict(conn, payout_id)
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    def _partner_ledger_conn(self, conn: Any, partner_id: str, currency: str | None = None) -> dict[str, Any]:
        partner = self._partner_dict(conn, partner_id)
        currency_filter = " AND target_currency = ?" if currency else ""
        args: list[Any] = [partner_id]
        if currency:
            args.append(currency)
        lines = [dict(r) for r in conn.execute(
            f"SELECT * FROM settlement_lines WHERE partner_id = ?{currency_filter} "
            "ORDER BY target_currency, piece_no ASC, position ASC", args)]
        claim_sql = "SELECT * FROM claims WHERE partner_id = ?"
        claim_args: list[Any] = [partner_id]
        if currency:
            claim_sql += " AND currency = ?"
            claim_args.append(currency)
        claim_sql += " ORDER BY created_seq ASC, claim_id ASC"
        claims = [dict(r) for r in conn.execute(claim_sql, claim_args)]
        payout_sql = "SELECT * FROM payouts WHERE partner_id = ?"
        payout_args: list[Any] = [partner_id]
        if currency:
            payout_sql += " AND currency = ?"
            payout_args.append(currency)
        payout_sql += " ORDER BY created_seq"
        payouts = [self._payout_dict(conn, r["payout_id"]) for r in conn.execute(payout_sql, payout_args)]
        return {
            "partner": partner,
            "currency": currency,
            "payable_lines": lines,
            "claims": claims,
            "payouts": payouts,
            "totals": {
                "allocated_cents": sum(l["allocated_cents"] for l in lines),
                "remaining_payable_cents": sum(l["remaining_cents"] for l in lines),
                "reversal_deducted_cents": sum(l["reversal_deducted_cents"] for l in lines),
                "claim_remaining_cents": sum(c["remaining_cents"] for c in claims),
                "cash_paid_cents": sum(p["allocated_cents"] - p["withdrawn_cents"] for p in payouts),
                "bank_in_flight_cents": sum(
                    int(a["amount_cents"]) - int(a["paid_cents"])
                    for a in self._bank_allocations_partner_conn(conn, partner_id, currency)
                    if a["resolution"] == "awaiting"
                ),
                "bank_confirmed_paid_cents": sum(
                    int(a["paid_cents"])
                    for a in self._bank_allocations_partner_conn(conn, partner_id, currency)
                ),
            },
        }

    def partner_ledger(self, partner_id: str, currency: str | None = None) -> dict[str, Any]:
        with self.lock:
            if currency:
                currency = normalize_currency(currency, "currency")
            return self._partner_ledger_conn(self.conn, partner_id, currency)

    # ------------------------------------------------------------------
    # Returns / late refunds and claim restoration
    # ------------------------------------------------------------------

    def _return_piece_conn(self, conn: Any, piece_no: int, payload: dict[str, Any]) -> dict[str, Any]:
        piece = conn.execute("SELECT * FROM pieces WHERE piece_no = ?", (piece_no,)).fetchone()
        if piece is None:
            raise NotFoundError(f"piece not found: {piece_no}", code="PIECE_NOT_FOUND")
        if piece["status"] in ("cancelled_pre", "refunded") or piece["return_id"]:
            raise ConflictError(
                f"piece {piece_no} has already been returned/cancelled",
                code="PIECE_ALREADY_RETURNED",
                details={"piece_no": piece_no, "status": piece["status"], "return_id": piece["return_id"]},
            )
        return_id = str(payload.get("return_id") or new_id("RET"))
        if conn.execute("SELECT 1 FROM piece_returns WHERE return_id = ?", (return_id,)).fetchone():
            raise ConflictError(f"return already exists: {return_id}", code="RETURN_EXISTS")
        reason = payload.get("reason")
        now = now_iso()
        seq = self._next_seq(conn)
        stage = "pre_settlement" if piece["status"] == "delivered" else "post_settlement"
        conn.execute(
            "INSERT INTO piece_returns(return_id, receipt_id, piece_no, stage, reason, amount_cents, "
            "created_at, created_seq, idempotency_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (return_id, piece["receipt_id"], piece_no, stage, reason, piece["amount_cents"],
             now, seq, payload.get("idempotency_key")),
        )
        if stage == "pre_settlement":
            conn.execute(
                "UPDATE pieces SET status = 'cancelled_pre', return_id = ?, cancelled_at = ?, cancel_reason = ? "
                "WHERE piece_no = ?",
                (return_id, now, reason, piece_no),
            )
            self._log_op(conn, "piece.cancel_pre_settlement", return_id, payload.get("idempotency_key"),
                         {"piece_no": piece_no})
            return self.piece_reconciliation(piece_no)

        conn.execute(
            "UPDATE pieces SET status = 'refunded', return_id = ?, cancelled_at = ?, cancel_reason = ? "
            "WHERE piece_no = ?",
            (return_id, now, reason, piece_no),
        )
        lines = conn.execute(
            "SELECT * FROM settlement_lines WHERE piece_no = ? ORDER BY position ASC, partner_id ASC",
            (piece_no,),
        ).fetchall()
        effect_order = 0
        for line in lines:
            reversal_id = new_id("REV")
            rev_seq = self._next_seq(conn)
            conn.execute(
                "INSERT INTO reversal_records(reversal_id, return_id, piece_no, line_id, partner_id, currency, "
                "amount_cents, created_at, created_seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (reversal_id, return_id, piece_no, line["line_id"], line["partner_id"], line["target_currency"],
                 int(line["allocated_cents"]), now, rev_seq),
            )
            # First offset the reversal against whatever payable for this exact
            # piece/partner line is still uncleared.
            deduction = int(line["remaining_cents"])
            if deduction > 0:
                effect_order += 1
                effect_id = new_id("EFF")
                conn.execute(
                    "INSERT INTO reversal_effects(effect_id, reversal_id, return_id, line_id, effect_order, "
                    "effect_type, amount_cents, claim_id, application_id, original_claim_seq, created_at, created_seq) "
                    "VALUES (?, ?, ?, ?, ?, 'payable_deduction', ?, NULL, NULL, NULL, ?, ?)",
                    (effect_id, reversal_id, return_id, line["line_id"], effect_order, deduction, now,
                     self._next_seq(conn)),
                )
                conn.execute(
                    "UPDATE settlement_lines SET remaining_cents = 0, "
                    "reversal_deducted_cents = reversal_deducted_cents + ? WHERE line_id = ?",
                    (deduction, line["line_id"]),
                )

            # In-flight bank money for this piece stays parked: it is neither
            # payable nor claimable until the bank's final result is booked.
            # Record the hold as a zero-money pending effect so the return
            # detail can show exactly how many cents are still undecided.
            bank_holds = conn.execute(
                "SELECT * FROM bank_allocations WHERE line_id = ? AND resolution = 'awaiting' "
                "ORDER BY occupation_seq, allocation_id",
                (line["line_id"],),
            ).fetchall()
            for hold in bank_holds:
                effect_order += 1
                effect_id = new_id("EFF")
                conn.execute(
                    "INSERT INTO reversal_effects(effect_id, reversal_id, return_id, line_id, effect_order, "
                    "effect_type, amount_cents, claim_id, application_id, original_claim_seq, created_at, created_seq) "
                    "VALUES (?, ?, ?, ?, ?, 'bank_pending', ?, NULL, ?, NULL, ?, ?)",
                    (effect_id, reversal_id, return_id, line["line_id"], effect_order,
                     int(hold["amount_cents"]), hold["allocation_id"], now, self._next_seq(conn)),
                )
                conn.execute(
                    "UPDATE bank_allocations SET return_id = ?, reversal_effect_id = ? WHERE allocation_id = ?",
                    (return_id, effect_id, hold["allocation_id"]),
                )

            # Unwind the settlements that had cleared the already-settled part.
            applications = conn.execute(
                "SELECT * FROM settlement_applications WHERE line_id = ? AND reversed_cents < amount_cents "
                "AND method IN ('cash', 'claim_offset', 'bank_paid') "
                "ORDER BY created_seq ASC, application_id ASC",
                (line["line_id"],),
            ).fetchall()
            for app in applications:
                active = int(app["amount_cents"]) - int(app["reversed_cents"])
                if active <= 0:
                    continue
                effect_order += 1
                effect_id = new_id("EFF")
                if app["method"] == "claim_offset":
                    claim = conn.execute("SELECT * FROM claims WHERE claim_id = ?", (app["claim_id"],)).fetchone()
                    if claim is None:
                        raise ApiError("claim referenced by settlement application is missing", code="LEDGER_CORRUPTION")
                    # Restore the same claim at its original FIFO position.
                    conn.execute("UPDATE claims SET remaining_cents = remaining_cents + ? WHERE claim_id = ?",
                                 (active, claim["claim_id"]))
                    conn.execute(
                        "INSERT INTO claim_events(event_id, claim_id, event_type, amount_cents, application_id, "
                        "return_id, created_at, created_seq) VALUES (?, ?, 'restore', ?, ?, ?, ?, ?)",
                        (new_id("CEV"), claim["claim_id"], active, app["application_id"], return_id, now,
                         self._next_seq(conn)),
                    )
                    conn.execute(
                        "INSERT INTO reversal_effects(effect_id, reversal_id, return_id, line_id, effect_order, "
                        "effect_type, amount_cents, claim_id, application_id, original_claim_seq, created_at, created_seq) "
                        "VALUES (?, ?, ?, ?, ?, 'claim_restore', ?, ?, ?, ?, ?, ?)",
                        (effect_id, reversal_id, return_id, line["line_id"], effect_order, active,
                         claim["claim_id"], app["application_id"], int(claim["created_seq"]), now,
                         self._next_seq(conn)),
                    )
                else:
                    # The cash actually disbursed for this application becomes a
                    # new same-partner/same-currency claim usable against later
                    # payables.  It is appended after older remaining claims.
                    claim_id = new_id("CLM")
                    claim_seq = self._next_seq(conn)
                    conn.execute(
                        "INSERT INTO claims(claim_id, partner_id, currency, amount_cents, remaining_cents, "
                        "source_type, source_ref, created_at, created_seq) VALUES (?, ?, ?, ?, ?, "
                        "'bank_reversal', ?, ?, ?)",
                        (claim_id, line["partner_id"], line["target_currency"], active, active, return_id, now, claim_seq),
                    ) if app["method"] == "bank_paid" else conn.execute(
                        "INSERT INTO claims(claim_id, partner_id, currency, amount_cents, remaining_cents, "
                        "source_type, source_ref, created_at, created_seq) VALUES (?, ?, ?, ?, ?, "
                        "'cash_reversal', ?, ?, ?)",
                        (claim_id, line["partner_id"], line["target_currency"], active, active, return_id, now, claim_seq),
                    )
                    conn.execute(
                        "INSERT INTO claim_events(event_id, claim_id, event_type, amount_cents, application_id, "
                        "return_id, created_at, created_seq) VALUES (?, ?, 'create', ?, ?, ?, ?, ?)",
                        (new_id("CEV"), claim_id, active, app["application_id"], return_id, now,
                         self._next_seq(conn)),
                    )
                    conn.execute(
                        "INSERT INTO reversal_effects(effect_id, reversal_id, return_id, line_id, effect_order, "
                        "effect_type, amount_cents, claim_id, application_id, original_claim_seq, created_at, created_seq) "
                        "VALUES (?, ?, ?, ?, ?, 'claim_create', ?, ?, ?, NULL, ?, ?)",
                        (effect_id, reversal_id, return_id, line["line_id"], effect_order, active,
                         claim_id, app["application_id"], now, self._next_seq(conn)),
                    )
                conn.execute(
                    "UPDATE settlement_applications SET reversed_cents = amount_cents, "
                    "unwind_kind = 'refund', unwind_ref = ? WHERE application_id = ?",
                    (return_id, app["application_id"]),
                )
        self._log_op(conn, "piece.return_post_settlement", return_id, payload.get("idempotency_key"),
                     {"piece_no": piece_no, "lines": len(lines)})
        return self.piece_reconciliation(piece_no)

    def return_piece(self, piece_no: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "piece.return", payload)
            if cached is not None:
                return cached
            result = self._return_piece_conn(conn, piece_no, payload)
            self._idem_save(conn, key, request_hash, result, self._next_seq(conn))
            return result

    def return_latest_for_receipt(self, receipt_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        payload["receipt_id"] = receipt_id
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "receipt.return_latest", payload)
            if cached is not None:
                return cached
            receipt = conn.execute("SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
            if receipt is None:
                raise NotFoundError(f"receipt not found: {receipt_id}", code="RECEIPT_NOT_FOUND")
            latest = conn.execute(
                "SELECT * FROM pieces WHERE receipt_id = ? AND status IN ('delivered', 'settled') "
                "ORDER BY delivered_epoch DESC, piece_no DESC LIMIT 1",
                (receipt_id,),
            ).fetchone()
            if latest is None:
                raise ConflictError(
                    f"receipt {receipt_id} has no latest uncancelled deliverable piece",
                    code="NO_CANCELLABLE_PIECE",
                )
            payload["piece_no"] = int(latest["piece_no"])
            payload["auto_selected_latest"] = True
            result = self._return_piece_conn(conn, int(latest["piece_no"]), payload)
            self._idem_save(conn, key, request_hash, result, self._next_seq(conn))
            return result

    # ------------------------------------------------------------------
    # Operational views
    # ------------------------------------------------------------------

    def operation_log(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM operation_log ORDER BY seq DESC LIMIT ?", (max(1, min(limit, 1000)),)
            ).fetchall()
            return [dict(r) for r in rows]

    def health(self) -> dict[str, Any]:
        with self.lock:
            counts = {
                table: int(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in ["receipts", "deliveries", "pieces", "settlement_vouchers", "settlement_lines",
                              "payouts", "claims", "piece_returns", "warehouses", "editions",
                              "stock_arrivals", "stock_transfers", "presale_orders", "presale_boxes",
                              "presale_shipments", "bank_batches", "bank_instructions", "bank_receipts"]
            }
            return {"status": "ok", "service": "clearing-coop", "time": now_iso(), "counts": counts}
