"""Batch bank disbursement and multi-report bank receipts.

This module is a :class:`BankMixin` combined with
:class:`~clearing_coop.service.ClearingService`.  It adds the workflow the
coop finance desk actually uses:

1. Finance submits a *batch* of payment instructions (unique batch id, each
   instruction carries a line number, partner, currency and proposed integer
   cents).  Accepting the batch immediately occupies payable on the same
   partner/currency, following the existing payout rule: pieces are consumed
   in ascending piece-number order.  Any shortfall rejects the whole batch.
   Accepted batches are considered handed to the bank: the occupied amount is
   *in flight* and is no longer usable by other batches, the original
   simulated payout endpoint or claim offsets.
2. The bank reports final results later, possibly split across several
   reports for the same batch.  Every reported line carries the instruction
   line number, the final actual-paid cents and a bank serial.  Zero means
   rejection and needs no serial.  Actual pay may not exceed the proposal and
   is applied to that instruction's piece allocations in the original
   occupation order; a piece returned in between never hands its paid share
   to another piece.  Unpaid cents become payable again only for pieces that
   are still valid.
3. A return still goes through the existing endpoint.  Held (in-flight) cents
   for the returned piece stay parked until the bank's final result arrives;
   the return detail shows the pending cents.  When that result is booked, the
   confirmed paid part becomes a same-partner/same-currency claim and the
   confirmed unpaid part is a return deduction, never payable again.

The bank is simulated locally: the caller submits bank results over HTTP.
Everything is persisted in SQLite, so a restarted service resumes pending
instructions and recognises already-booked receipt lines.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from .money import ApiError, ConflictError, NotFoundError, as_cents


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def normalize_currency(value: Any, field: str = "currency") -> str:
    if not isinstance(value, str) or not value.strip():
        raise ApiError(f"{field} is required", code="INVALID_CURRENCY")
    code = value.strip().upper()
    if not all(ch.isalnum() for ch in code) or len(code) > 12:
        raise ApiError(f"{field} must be a short alphanumeric currency code", code="INVALID_CURRENCY")
    return code


def canonical_hash(value: Any) -> str:
    body = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class BankMixin:
    # ------------------------------------------------------------------
    # Batch acceptance
    # ------------------------------------------------------------------

    def _bank_instruction_dict_conn(self, conn: Any, instruction_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM bank_instructions WHERE instruction_id = ?", (instruction_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"bank instruction not found: {instruction_id}", code="BANK_INSTRUCTION_NOT_FOUND")
        instruction = dict(row)
        instruction["allocations"] = self._bank_allocations_conn(conn, instruction_id=instruction_id)
        instruction["receipt_lines"] = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM bank_receipt_lines WHERE instruction_id = ? ORDER BY created_seq",
                (instruction_id,),
            )
        ]
        return instruction

    @staticmethod
    def _bank_allocation_view(row: Any) -> dict[str, Any]:
        item = dict(row)
        item["undecided_cents"] = int(item["amount_cents"]) if item["resolution"] == "awaiting" else 0
        item["unpaid_cents"] = int(item["amount_cents"]) - int(item["paid_cents"])
        return item

    def _bank_allocations_partner_conn(self, conn: Any, partner_id: str,
                                       currency: str | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT a.*, i.line_no AS line_no, i.instruction_id AS instruction_id, "
            "i.status AS instruction_status FROM bank_allocations a "
            "JOIN bank_instructions i ON i.instruction_id = a.instruction_id "
            "WHERE a.partner_id = ?"
        )
        args: list[Any] = [partner_id]
        if currency:
            sql += " AND a.currency = ?"
            args.append(currency)
        sql += " ORDER BY a.created_seq, a.occupation_seq"
        return [self._bank_allocation_view(r) for r in conn.execute(sql, args)]

    def _bank_allocations_by_line_conn(self, conn: Any, line_id: str) -> list[dict[str, Any]]:
        return [
            self._bank_allocation_view(r)
            for r in conn.execute(
                "SELECT a.*, i.line_no AS line_no, i.instruction_id AS instruction_id, "
                "i.status AS instruction_status FROM bank_allocations a "
                "JOIN bank_instructions i ON i.instruction_id = a.instruction_id "
                "WHERE a.line_id = ? ORDER BY a.created_seq, a.occupation_seq",
                (line_id,),
            )
        ]

    def _bank_allocations_conn(self, conn: Any, *, instruction_id: str | None = None,
                               piece_no: int | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT a.*, l.voucher_id AS voucher_id, i.batch_id AS batch_id, "
            "i.line_no AS line_no, i.status AS instruction_status "
            "FROM bank_allocations a "
            "JOIN settlement_lines l ON l.line_id = a.line_id "
            "JOIN bank_instructions i ON i.instruction_id = a.instruction_id "
            "WHERE 1=1"
        )
        args: list[Any] = []
        if instruction_id is not None:
            sql += " AND a.instruction_id = ?"
            args.append(instruction_id)
        if piece_no is not None:
            sql += " AND a.piece_no = ?"
            args.append(piece_no)
        sql += " ORDER BY a.created_seq, a.occupation_seq"
        return [self._bank_allocation_view(r) for r in conn.execute(sql, args)]

    def _bank_batch_dict_conn(self, conn: Any, batch_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM bank_batches WHERE batch_id = ?", (batch_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"bank batch not found: {batch_id}", code="BANK_BATCH_NOT_FOUND")
        batch = dict(row)
        batch.pop("result_json", None)
        batch.pop("request_json", None)
        instructions = [
            self._bank_instruction_dict_conn(conn, r["instruction_id"])
            for r in conn.execute(
                "SELECT instruction_id FROM bank_instructions WHERE batch_id = ? ORDER BY created_seq, line_no",
                (batch_id,),
            )
        ]
        batch["instructions"] = instructions
        batch["receipts"] = [
            {
                **dict(r),
                "lines": [
                    dict(l)
                    for l in conn.execute(
                        "SELECT * FROM bank_receipt_lines WHERE receipt_report_id = ? ORDER BY line_no",
                        (r["receipt_report_id"],),
                    )
                ],
            }
            for r in conn.execute(
                "SELECT * FROM bank_receipts WHERE batch_id = ? ORDER BY created_seq",
                (batch_id,),
            )
        ]
        pending = [i for i in instructions if i["status"] == "accepted"]
        batch["pending_instruction_count"] = len(pending)
        batch["in_flight_cents"] = sum(
            int(a["amount_cents"])
            for i in pending
            for a in i["allocations"]
            if a["resolution"] == "awaiting"
        )
        batch["confirmed_paid_cents"] = sum(
            int(i["final_paid_cents"] or 0) for i in instructions if i["status"] != "accepted"
        )
        return batch

    def register_bank_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "bank.batch.register", payload)
            if cached is not None:
                return cached
            batch_id = str(payload.get("batch_id") or "").strip()
            if not batch_id:
                raise ApiError("batch_id is required", code="BANK_BATCH_ID_REQUIRED")
            raw_instructions = payload.get("instructions")
            if not isinstance(raw_instructions, list) or not raw_instructions:
                raise ApiError("instructions must be a non-empty list", code="BANK_INSTRUCTIONS_REQUIRED")

            canonical = {k: v for k, v in payload.items() if k != "idempotency_key"}
            content_hash = canonical_hash(canonical)

            existing = conn.execute(
                "SELECT * FROM bank_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if existing is None:
                # Same idempotency key used for a *different* batch id.
                other = conn.execute(
                    "SELECT batch_id FROM bank_batches WHERE idempotency_key = ? AND idempotency_key IS NOT NULL",
                    (key,),
                ).fetchone() if key else None
                if other is not None:
                    raise ConflictError(
                        "Idempotency key was already used with a different bank batch",
                        code="IDEMPOTENCY_KEY_CONFLICT",
                        details={"idempotency_key": key, "other_batch_id": other["batch_id"]},
                    )
            if existing is not None:
                if existing["request_hash"] != content_hash:
                    raise ConflictError(
                        "bank batch id was already used with a different request",
                        code="BANK_BATCH_CONFLICT",
                        details={"batch_id": batch_id},
                    )
                result = json.loads(existing["result_json"])
                result["replayed"] = True
                self._idem_save(conn, key, request_hash, result, int(existing["created_seq"]))
                return result

            parsed: list[dict[str, Any]] = []
            seen_lines: set[int] = set()
            for index, item in enumerate(raw_instructions):
                if not isinstance(item, dict):
                    raise ApiError(f"instructions[{index}] must be an object", code="INVALID_BANK_INSTRUCTION")
                line_no = item.get("line_no")
                if isinstance(line_no, bool) or not isinstance(line_no, int) or line_no <= 0:
                    raise ApiError(f"instructions[{index}].line_no must be a positive integer",
                                   code="INVALID_BANK_LINE_NO")
                if line_no in seen_lines:
                    raise ConflictError(f"duplicate instruction line number: {line_no}",
                                        code="DUPLICATE_BANK_LINE_NO")
                seen_lines.add(line_no)
                partner_id = str(item.get("partner_id") or "").strip()
                self._partner_dict(conn, partner_id)
                currency = normalize_currency(item.get("currency"), f"instructions[{index}].currency")
                proposed_value = item.get("proposed_cents", item.get("amount_cents"))
                if proposed_value is None:
                    raise ApiError(
                        f"instructions[{index}].proposed_cents is required",
                        code="BANK_PROPOSED_REQUIRED",
                    )
                proposed = as_cents(proposed_value, f"instructions[{index}].proposed_cents")
                parsed.append(
                    {
                        "line_no": line_no,
                        "partner_id": partner_id,
                        "currency": currency,
                        "proposed_cents": proposed,
                    }
                )

            seq = self._next_seq(conn)
            now = now_iso()
            total_proposed = sum(i["proposed_cents"] for i in parsed)
            conn.execute(
                "INSERT INTO bank_batches(batch_id, request_hash, request_json, result_json, "
                "instruction_count, total_proposed_cents, status, created_at, created_seq, idempotency_key) "
                "VALUES (?, ?, ?, '{}', ?, ?, 'submitted', ?, ?, ?)",
                (
                    batch_id,
                    content_hash,
                    json.dumps(canonical, ensure_ascii=False, sort_keys=True, default=str),
                    len(parsed),
                    total_proposed,
                    now,
                    seq,
                    key,
                ),
            )

            # Allocate every instruction in request order.  A shortfall raises
            # inside the single transaction, so the batch is rejected whole.
            for instruction in parsed:
                instruction_id = f"{batch_id}:{instruction['line_no']}"
                conn.execute(
                    "INSERT INTO bank_instructions(instruction_id, batch_id, line_no, partner_id, currency, "
                    "proposed_cents, status, created_at, created_seq) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'accepted', ?, ?)",
                    (
                        instruction_id,
                        batch_id,
                        instruction["line_no"],
                        instruction["partner_id"],
                        instruction["currency"],
                        instruction["proposed_cents"],
                        now,
                        self._next_seq(conn),
                    ),
                )
                lines = conn.execute(
                    "SELECT * FROM settlement_lines WHERE partner_id = ? AND target_currency = ? "
                    "AND remaining_cents > 0 ORDER BY piece_no ASC, position ASC, line_id ASC",
                    (instruction["partner_id"], instruction["currency"]),
                ).fetchall()
                available = sum(int(l["remaining_cents"]) for l in lines)
                if available < instruction["proposed_cents"]:
                    raise ConflictError(
                        "bank instruction exceeds the remaining payable; batch rejected atomically",
                        code="BANK_INSUFFICIENT_PAYABLE",
                        details={
                            "batch_id": batch_id,
                            "line_no": instruction["line_no"],
                            "partner_id": instruction["partner_id"],
                            "currency": instruction["currency"],
                            "proposed_cents": instruction["proposed_cents"],
                            "available_cents": available,
                        },
                    )
                left = instruction["proposed_cents"]
                occupation = 0
                for line in lines:
                    if left <= 0:
                        break
                    take = min(left, int(line["remaining_cents"]))
                    if take <= 0:
                        continue
                    occupation += 1
                    application_id = new_id("APP")
                    app_seq = self._next_seq(conn)
                    conn.execute(
                        "INSERT INTO settlement_applications(application_id, line_id, payout_id, claim_id, method, "
                        "amount_cents, bank_instruction_id, created_at, created_seq, reversed_cents) "
                        "VALUES (?, ?, NULL, NULL, 'bank', ?, ?, ?, ?, 0)",
                        (application_id, line["line_id"], take, instruction_id, now, app_seq),
                    )
                    conn.execute(
                        "UPDATE settlement_lines SET remaining_cents = remaining_cents - ? WHERE line_id = ?",
                        (take, line["line_id"]),
                    )
                    conn.execute(
                        "INSERT INTO bank_allocations(allocation_id, instruction_id, batch_id, line_id, "
                        "application_id, reversal_effect_id, return_id, piece_no, partner_id, currency, "
                        "occupation_seq, amount_cents, resolution, paid_cents, created_seq) "
                        "VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, 'awaiting', 0, ?)",
                        (
                            new_id("BAL"),
                            instruction_id,
                            batch_id,
                            line["line_id"],
                            application_id,
                            int(line["piece_no"]),
                            instruction["partner_id"],
                            instruction["currency"],
                            occupation,
                            take,
                            self._next_seq(conn),
                        ),
                    )
                    left -= take

            result = self._bank_batch_dict_conn(conn, batch_id)
            result["replayed"] = False
            conn.execute(
                "UPDATE bank_batches SET result_json = ? WHERE batch_id = ?",
                (json.dumps(result, ensure_ascii=False, default=str), batch_id),
            )
            self._log_op(conn, "bank.batch.register", batch_id, key,
                         {"instructions": len(parsed), "total_proposed_cents": total_proposed})
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def get_bank_batch(self, batch_id: str) -> dict[str, Any]:
        with self.lock:
            return self._bank_batch_dict_conn(self.conn, batch_id)

    def list_bank_batches(self) -> list[dict[str, Any]]:
        with self.lock:
            ids = [
                r["batch_id"]
                for r in self.conn.execute("SELECT batch_id FROM bank_batches ORDER BY created_seq, batch_id")
            ]
            return [self._bank_batch_dict_conn(self.conn, bid) for bid in ids]

    def get_bank_instruction(self, instruction_id: str) -> dict[str, Any]:
        with self.lock:
            return self._bank_instruction_dict_conn(self.conn, instruction_id)

    def list_bank_receipts(self, batch_id: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            sql = "SELECT * FROM bank_receipts"
            args: list[Any] = []
            if batch_id:
                sql += " WHERE batch_id = ?"
                args.append(batch_id)
            sql += " ORDER BY created_seq, receipt_report_id"
            return [
                {
                    **dict(r),
                    "lines": [
                        dict(l)
                        for l in self.conn.execute(
                            "SELECT * FROM bank_receipt_lines WHERE receipt_report_id = ? ORDER BY line_no",
                            (r["receipt_report_id"],),
                        )
                    ],
                }
                for r in self.conn.execute(sql, args)
            ]

    def bank_summary(self, partner_id: str | None = None, currency: str | None = None) -> dict[str, Any]:
        """Finance view: payable vs in-flight (bank processing) vs actually paid."""
        with self.lock:
            conn = self.conn
            line_sql = "SELECT partner_id, target_currency AS currency, SUM(remaining_cents) AS payable FROM settlement_lines WHERE 1=1"
            args: list[Any] = []
            if partner_id:
                line_sql += " AND partner_id = ?"
                args.append(partner_id)
            if currency:
                line_sql += " AND target_currency = ?"
                args.append(normalize_currency(currency))
            line_sql += " GROUP BY partner_id, target_currency"
            groups: dict[tuple[str, str], dict[str, Any]] = {}
            for row in conn.execute(line_sql, args):
                groups[(row["partner_id"], row["currency"])] = {
                    "partner_id": row["partner_id"],
                    "currency": row["currency"],
                    "payable_cents": int(row["payable"] or 0),
                    "in_flight_cents": 0,
                    "paid_cents": 0,
                    "pending_instruction_count": 0,
                    "unpaid_confirmed_cents": 0,
                }
            bank_sql = (
                "SELECT i.partner_id, i.currency, i.status, i.proposed_cents, i.final_paid_cents, a.amount_cents, "
                "a.resolution FROM bank_instructions i "
                "LEFT JOIN bank_allocations a ON a.instruction_id = i.instruction_id WHERE 1=1"
            )
            bargs: list[Any] = []
            if partner_id:
                bank_sql += " AND i.partner_id = ?"
                bargs.append(partner_id)
            if currency:
                bank_sql += " AND i.currency = ?"
                bargs.append(normalize_currency(currency))
            for row in conn.execute(bank_sql, bargs):
                group = groups.setdefault(
                    (row["partner_id"], row["currency"]),
                    {
                        "partner_id": row["partner_id"],
                        "currency": row["currency"],
                        "payable_cents": 0,
                        "in_flight_cents": 0,
                        "paid_cents": 0,
                        "pending_instruction_count": 0,
                        "unpaid_confirmed_cents": 0,
                    },
                )
                if row["resolution"] == "awaiting" and row["status"] == "accepted":
                    group["in_flight_cents"] += int(row["amount_cents"])
            pending_sql = (
                "SELECT partner_id, currency, COUNT(*) AS c FROM bank_instructions WHERE status = 'accepted'"
            )
            pargs: list[Any] = []
            if partner_id:
                pending_sql += " AND partner_id = ?"
                pargs.append(partner_id)
            if currency:
                pending_sql += " AND currency = ?"
                pargs.append(normalize_currency(currency))
            pending_sql += " GROUP BY partner_id, currency"
            for row in conn.execute(pending_sql, pargs):
                group = groups.get((row["partner_id"], row["currency"]))
                if group is not None:
                    group["pending_instruction_count"] = int(row["c"])
            paid_sql = (
                "SELECT i.partner_id, i.currency, "
                "COALESCE(SUM(i.final_paid_cents), 0) AS paid, "
                "COALESCE(SUM(i.proposed_cents - i.final_paid_cents), 0) AS short "
                "FROM bank_instructions i WHERE i.status != 'accepted'"
            )
            qargs: list[Any] = []
            if partner_id:
                paid_sql += " AND i.partner_id = ?"
                qargs.append(partner_id)
            if currency:
                paid_sql += " AND i.currency = ?"
                qargs.append(normalize_currency(currency))
            paid_sql += " GROUP BY i.partner_id, i.currency"
            for row in conn.execute(paid_sql, qargs):
                group = groups.get((row["partner_id"], row["currency"]))
                if group is not None:
                    group["paid_cents"] = int(row["paid"] or 0)
                    group["unpaid_confirmed_cents"] = int(row["short"] or 0)
            summary = sorted(groups.values(), key=lambda g: (g["currency"], g["partner_id"]))
            return {
                "groups": summary,
                "totals": {
                    "payable_cents": sum(g["payable_cents"] for g in summary),
                    "in_flight_cents": sum(g["in_flight_cents"] for g in summary),
                    "paid_cents": sum(g["paid_cents"] for g in summary),
                    "pending_instruction_count": sum(g["pending_instruction_count"] for g in summary),
                },
            }

    # ------------------------------------------------------------------
    # Bank receipts
    # ------------------------------------------------------------------

    def submit_bank_receipt(self, batch_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        payload["batch_id"] = batch_id
        with self._tx() as conn:
            key, request_hash, cached = self._idem_check(conn, "bank.receipt.submit", payload)
            if cached is not None:
                return cached
            batch = conn.execute("SELECT * FROM bank_batches WHERE batch_id = ?", (batch_id,)).fetchone()
            if batch is None:
                raise NotFoundError(f"bank batch not found: {batch_id}", code="BANK_BATCH_NOT_FOUND")
            raw_lines = payload.get("lines")
            if not isinstance(raw_lines, list) or not raw_lines:
                raise ApiError("lines must be a non-empty list of bank results", code="BANK_RECEIPT_LINES_REQUIRED")
            report_id = str(payload.get("receipt_id") or new_id("BRC")).strip()
            canonical = {k: v for k, v in payload.items() if k != "idempotency_key"}
            content_hash = canonical_hash(canonical)
            existing = conn.execute(
                "SELECT * FROM bank_receipts WHERE receipt_report_id = ?", (report_id,)
            ).fetchone()
            if existing is None:
                other = conn.execute(
                    "SELECT receipt_report_id FROM bank_receipts "
                    "WHERE idempotency_key = ? AND idempotency_key IS NOT NULL",
                    (key,),
                ).fetchone() if key else None
                if other is not None:
                    raise ConflictError(
                        "Idempotency key was already used with a different bank receipt",
                        code="IDEMPOTENCY_KEY_CONFLICT",
                        details={"idempotency_key": key,
                                 "other_receipt_id": other["receipt_report_id"]},
                    )
            if existing is not None:
                if existing["batch_id"] != batch_id or existing["request_hash"] != content_hash:
                    raise ConflictError(
                        "bank receipt id was already used with a different report",
                        code="BANK_RECEIPT_CONFLICT",
                        details={"receipt_id": report_id},
                    )
                result = json.loads(existing["result_json"])
                result["replayed"] = True
                self._idem_save(conn, key, request_hash, result, int(existing["created_seq"]))
                return result

            # ---- validate the whole report before touching the ledger ----
            parsed: list[dict[str, Any]] = []
            seen_lines: set[int] = set()
            seen_refs: dict[str, int] = {}
            for index, item in enumerate(raw_lines):
                if not isinstance(item, dict):
                    raise ApiError(f"lines[{index}] must be an object", code="INVALID_BANK_RESULT")
                line_no = item.get("line_no")
                if isinstance(line_no, bool) or not isinstance(line_no, int) or line_no <= 0:
                    raise ApiError(f"lines[{index}].line_no must be a positive integer", code="INVALID_BANK_LINE_NO")
                if line_no in seen_lines:
                    raise ConflictError(f"duplicate instruction line in one report: {line_no}",
                                        code="DUPLICATE_BANK_RECEIPT_LINE")
                seen_lines.add(line_no)
                value = item.get("final_paid_cents", item.get("paid_cents"))
                if value is None:
                    raise ApiError(f"lines[{index}].final_paid_cents is required", code="BANK_RESULT_REQUIRED")
                final_paid = as_cents(value, f"lines[{index}].final_paid_cents", positive=False)
                bank_ref = item.get("bank_ref", item.get("bank_serial"))
                if bank_ref is not None:
                    bank_ref = str(bank_ref).strip() or None
                instruction = conn.execute(
                    "SELECT * FROM bank_instructions WHERE batch_id = ? AND line_no = ?",
                    (batch_id, line_no),
                ).fetchone()
                if instruction is None:
                    raise ConflictError(
                        f"unknown bank instruction line {line_no} in batch {batch_id}",
                        code="UNKNOWN_BANK_INSTRUCTION",
                        details={"batch_id": batch_id, "line_no": line_no},
                    )
                if final_paid > int(instruction["proposed_cents"]):
                    raise ConflictError(
                        "bank actual pay exceeds the proposed instruction amount",
                        code="BANK_PAID_EXCEEDS_PROPOSED",
                        details={
                            "line_no": line_no,
                            "proposed_cents": int(instruction["proposed_cents"]),
                            "final_paid_cents": final_paid,
                        },
                    )
                if final_paid > 0 and not bank_ref:
                    raise ApiError(
                        f"lines[{index}].bank_ref is required for a positive bank payment",
                        code="BANK_REF_REQUIRED",
                    )
                if final_paid == 0:
                    bank_ref = None
                already_final = instruction["status"] != "accepted"
                if already_final:
                    same = (
                        int(instruction["final_paid_cents"] or 0) == final_paid
                        and (instruction["bank_ref"] or None) == bank_ref
                    )
                    if not same:
                        raise ConflictError(
                            "conflicting final bank result for instruction line",
                            code="CONTRADICTORY_BANK_RESULT",
                            details={
                                "line_no": line_no,
                                "booked_paid_cents": int(instruction["final_paid_cents"] or 0),
                                "booked_bank_ref": instruction["bank_ref"],
                                "reported_paid_cents": final_paid,
                                "reported_bank_ref": bank_ref,
                            },
                        )
                if bank_ref:
                    if bank_ref in seen_refs:
                        raise ConflictError(
                            "the same bank serial is used by two different payments in one report",
                            code="DUPLICATE_BANK_REF",
                            details={"bank_ref": bank_ref},
                        )
                    seen_refs[bank_ref] = line_no
                    reused = conn.execute(
                        "SELECT instruction_id FROM bank_receipt_lines "
                        "WHERE bank_ref = ? AND instruction_id != ? LIMIT 1",
                        (bank_ref, instruction["instruction_id"]),
                    ).fetchone()
                    if reused is not None:
                        raise ConflictError(
                            "bank serial was already used by a different payment",
                            code="DUPLICATE_BANK_REF",
                            details={"bank_ref": bank_ref, "other_instruction_id": reused["instruction_id"]},
                        )
                parsed.append(
                    {
                        "line_no": line_no,
                        "instruction": dict(instruction),
                        "final_paid_cents": final_paid,
                        "bank_ref": bank_ref,
                        "already_final": already_final,
                    }
                )

            # ---- apply ----
            seq = self._next_seq(conn)
            now = now_iso()
            conn.execute(
                "INSERT INTO bank_receipts(receipt_report_id, batch_id, line_count, request_hash, request_json, "
                "result_json, created_at, created_seq, idempotency_key) VALUES (?, ?, ?, ?, ?, '{}', ?, ?, ?)",
                (
                    report_id,
                    batch_id,
                    len(parsed),
                    content_hash,
                    json.dumps(canonical, ensure_ascii=False, sort_keys=True, default=str),
                    now,
                    seq,
                    key,
                ),
            )
            applied_lines: list[dict[str, Any]] = []
            totals = {
                "reported_paid_cents": 0,
                "rejected_cents": 0,
                "restored_payable_cents": 0,
                "return_deduction_cents": 0,
                "new_claim_cents": 0,
                "ignored_lines": 0,
            }
            for item in parsed:
                instruction = item["instruction"]
                outcome = "ignored" if item["already_final"] else "applied"
                if outcome == "ignored":
                    totals["ignored_lines"] += 1
                    # Persist the duplicate report line for audit, but apply
                    # nothing and count no delta.
                    conn.execute(
                        "INSERT INTO bank_receipt_lines(receipt_line_id, receipt_report_id, batch_id, "
                        "instruction_id, line_no, final_paid_cents, applied_delta_cents, bank_ref, outcome, "
                        "created_at, created_seq) VALUES (?, ?, ?, ?, ?, ?, 0, ?, 'ignored', ?, ?)",
                        (
                            new_id("BRL"),
                            report_id,
                            batch_id,
                            instruction["instruction_id"],
                            item["line_no"],
                            item["final_paid_cents"],
                            item["bank_ref"],
                            now,
                            self._next_seq(conn),
                        ),
                    )
                    applied_lines.append(
                        {
                            "line_no": item["line_no"],
                            "instruction_id": instruction["instruction_id"],
                            "final_paid_cents": item["final_paid_cents"],
                            "bank_ref": item["bank_ref"],
                            "outcome": "ignored",
                            "allocations": [],
                        }
                    )
                    continue
                receipt_line_id = new_id("BRL")
                line_result = self._apply_bank_result_conn(
                    conn,
                    instruction=instruction,
                    final_paid=item["final_paid_cents"],
                    bank_ref=item["bank_ref"],
                    receipt_line_id=receipt_line_id,
                    report_id=report_id,
                    now=now,
                )
                applied_lines.append(
                    {
                        "line_no": item["line_no"],
                        "instruction_id": instruction["instruction_id"],
                        "final_paid_cents": item["final_paid_cents"],
                        "bank_ref": item["bank_ref"],
                        "outcome": "applied",
                        "allocations": line_result["allocations"],
                    }
                )
                totals["reported_paid_cents"] += item["final_paid_cents"]
                totals["restored_payable_cents"] += line_result["restored_payable_cents"]
                totals["return_deduction_cents"] += line_result["return_deduction_cents"]
                totals["new_claim_cents"] += line_result["new_claim_cents"]

            pending = conn.execute(
                "SELECT COUNT(*) AS c FROM bank_instructions WHERE batch_id = ? AND status = 'accepted'",
                (batch_id,),
            ).fetchone()["c"]
            batch_status = "settled" if int(pending) == 0 else "submitted"
            conn.execute("UPDATE bank_batches SET status = ? WHERE batch_id = ?", (batch_status, batch_id))
            totals["rejected_cents"] = sum(
                int(i["instruction"]["proposed_cents"])
                for i in parsed
                if not i["already_final"] and i["final_paid_cents"] == 0
            )
            result = {
                "batch_id": batch_id,
                "receipt_id": report_id,
                "received_at": now,
                "lines": applied_lines,
                "totals": totals,
                "batch_status": batch_status,
                "pending_instruction_count": int(pending),
                "replayed": False,
            }
            conn.execute(
                "UPDATE bank_receipts SET result_json = ? WHERE receipt_report_id = ?",
                (json.dumps(result, ensure_ascii=False, default=str), report_id),
            )
            self._log_op(conn, "bank.receipt.submit", batch_id, key,
                         {"receipt_id": report_id, "lines": len(parsed), "totals": totals})
            self._idem_save(conn, key, request_hash, result, seq)
            return result

    def _apply_bank_result_conn(self, conn: Any, *, instruction: dict[str, Any], final_paid: int,
                                bank_ref: str | None, receipt_line_id: str, report_id: str,
                                now: str) -> dict[str, Any]:
        """Book one instruction's final bank result.

        Actual pay is laid onto the instruction's allocations in their
        original occupation order.  Each allocation has three valid outcomes:
        paid, paid + unpaid restored to payable (piece still valid), or
        paid/unpaid booked against an earlier return (paid -> new claim,
        unpaid -> return deduction, never payable again).
        """
        instruction_id = instruction["instruction_id"]
        allocations = conn.execute(
            "SELECT * FROM bank_allocations WHERE instruction_id = ? ORDER BY occupation_seq, allocation_id",
            (instruction_id,),
        ).fetchall()
        left = final_paid
        allocation_results: list[dict[str, Any]] = []
        restored = 0
        deductions = 0
        new_claims = 0
        for allocation in allocations:
            amount = int(allocation["amount_cents"])
            paid = min(left, amount)
            left -= paid
            unpaid = amount - paid
            line = conn.execute(
                "SELECT * FROM settlement_lines WHERE line_id = ?", (allocation["line_id"],)
            ).fetchone()
            piece = conn.execute(
                "SELECT piece_no, status, return_id FROM pieces WHERE piece_no = ?", (allocation["piece_no"],)
            ).fetchone()
            returned = (
                piece is not None
                and piece["status"] == "refunded"
                and piece["return_id"] is not None
            )

            # 1) The confirmed-paid part replaces the hold application.  With
            #    zero confirmed pay the hold disappears entirely.
            if paid > 0 and not returned:
                conn.execute(
                    "UPDATE settlement_applications SET amount_cents = ?, method = 'bank_paid' "
                    "WHERE application_id = ?",
                    (paid, allocation["application_id"]),
                )
                remaining_application = allocation["application_id"]
            elif paid > 0:
                # The piece was returned while the money was still with the
                # bank.  The confirmed cash is unwound immediately (exactly
                # like a cash application a return had already unwound) and
                # re-issued as a claim; leaving it active would double count.
                conn.execute(
                    "UPDATE settlement_applications SET amount_cents = ?, method = 'bank_paid', "
                    "reversed_cents = ?, unwind_kind = 'refund', unwind_ref = ? WHERE application_id = ?",
                    (paid, paid, piece["return_id"], allocation["application_id"]),
                )
                remaining_application = allocation["application_id"]
            else:
                conn.execute(
                    "DELETE FROM settlement_applications WHERE application_id = ?",
                    (allocation["application_id"],),
                )
                remaining_application = None

            held_unpaid = (
                int(allocation["amount_cents"]) - int(allocation["paid_cents"])
                if allocation["resolution"] == "awaiting"
                else 0
            )
            booked_unpaid = 0
            if returned:
                return_id = piece["return_id"]
                claim_id = None
                if paid > 0:
                    claim_id = self._create_bank_claim_conn(
                        conn,
                        allocation=allocation,
                        paid=paid,
                        receipt_line_id=receipt_line_id,
                        return_id=return_id,
                        application_id=remaining_application,
                        now=now,
                    )
                    new_claims += paid
                if unpaid > 0:
                    conn.execute(
                        "UPDATE settlement_lines SET reversal_deducted_cents = reversal_deducted_cents + ? "
                        "WHERE line_id = ?",
                        (unpaid, line["line_id"]),
                    )
                    deductions += unpaid
                    booked_unpaid = unpaid
                if paid == amount:
                    resolution = "paid"
                elif paid > 0:
                    resolution = "partial_returned"
                else:
                    resolution = "unpaid_returned"
                effect_seq_row = conn.execute(
                    "SELECT COALESCE(MAX(effect_order), 0) AS m FROM reversal_effects "
                    "WHERE line_id = ? AND return_id = ?",
                    (allocation["line_id"], return_id),
                ).fetchone()
                self._finalize_bank_return_effect_conn(
                    conn,
                    allocation=allocation,
                    held_unpaid=held_unpaid,
                    booked_unpaid=booked_unpaid,
                    paid=paid,
                    claim_id=claim_id,
                    application_id=remaining_application,
                    now=now,
                    effect_order=int(effect_seq_row["m"]) + 1,
                )
            else:
                return_id = None
                if unpaid > 0:
                    conn.execute(
                        "UPDATE settlement_lines SET remaining_cents = remaining_cents + ? WHERE line_id = ?",
                        (unpaid, line["line_id"]),
                    )
                    restored += unpaid
                if paid == amount:
                    resolution = "paid"
                elif paid > 0:
                    resolution = "partial_released"
                else:
                    resolution = "unpaid_released"

            conn.execute(
                "UPDATE bank_allocations SET application_id = ?, resolution = ?, paid_cents = ?, return_id = ? "
                "WHERE allocation_id = ?",
                (remaining_application, resolution, paid, return_id, allocation["allocation_id"]),
            )
            allocation_results.append(
                {
                    "allocation_id": allocation["allocation_id"],
                    "line_id": allocation["line_id"],
                    "piece_no": allocation["piece_no"],
                    "occupied_cents": amount,
                    "paid_cents": paid,
                    "unpaid_cents": unpaid,
                    "resolution": resolution,
                    "piece_returned": returned,
                }
            )

        conn.execute(
            "INSERT INTO bank_receipt_lines(receipt_line_id, receipt_report_id, batch_id, instruction_id, "
            "line_no, final_paid_cents, applied_delta_cents, bank_ref, outcome, created_at, created_seq) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'applied', ?, ?)",
            (
                receipt_line_id,
                report_id,
                instruction["batch_id"],
                instruction_id,
                int(instruction["line_no"]),
                final_paid,
                final_paid,
                bank_ref,
                now,
                self._next_seq(conn),
            ),
        )
        conn.execute(
            "UPDATE bank_instructions SET status = ?, final_paid_cents = ?, bank_ref = ?, "
            "result_receipt_line_id = ?, finalized_at = ? WHERE instruction_id = ?",
            ("paid" if final_paid > 0 else "rejected", final_paid, bank_ref, receipt_line_id, now, instruction_id),
        )
        return {
            "allocations": allocation_results,
            "restored_payable_cents": restored,
            "return_deduction_cents": deductions,
            "new_claim_cents": new_claims,
        }

    def _create_bank_claim_conn(self, conn: Any, *, allocation: Any, paid: int,
                                receipt_line_id: str, return_id: str,
                                application_id: str | None, now: str) -> str:
        """Confirmed bank cash for a returned piece becomes a claim."""
        claim_id = new_id("CLM")
        claim_seq = self._next_seq(conn)
        conn.execute(
            "INSERT INTO claims(claim_id, partner_id, currency, amount_cents, remaining_cents, "
            "source_type, source_receipt_line_id, source_ref, created_at, created_seq) "
            "VALUES (?, ?, ?, ?, ?, 'bank_reversal', ?, ?, ?, ?)",
            (
                claim_id,
                allocation["partner_id"],
                allocation["currency"],
                paid,
                paid,
                receipt_line_id,
                return_id,
                now,
                claim_seq,
            ),
        )
        conn.execute(
            "INSERT INTO claim_events(event_id, claim_id, event_type, amount_cents, application_id, "
            "return_id, created_at, created_seq) VALUES (?, ?, 'create', ?, ?, ?, ?, ?)",
            (new_id("CEV"), claim_id, paid, application_id, return_id, now, self._next_seq(conn)),
        )
        return claim_id

    def _finalize_bank_return_effect_conn(self, conn: Any, *, allocation: Any, held_unpaid: int,
                                          booked_unpaid: int, paid: int, claim_id: str | None,
                                          application_id: str | None, now: str,
                                          effect_order: int) -> None:
        """Split the return's parked bank hold into paid and unpaid parts.

        ``held_unpaid`` is how many of the held cents had not been booked as a
        deduction at return time; only a fresh deduction is recorded here so
        the return's effect total keeps matching its reversal record.
        """
        effect_id = allocation["reversal_effect_id"]
        if not effect_id:
            return
        effect = conn.execute(
            "SELECT * FROM reversal_effects WHERE effect_id = ?", (effect_id,)
        ).fetchone()
        if effect is None:
            return
        next_order = effect_order
        if booked_unpaid > 0:
            conn.execute(
                "UPDATE reversal_effects SET effect_type = 'bank_hold_deduction', amount_cents = ? "
                "WHERE effect_id = ?",
                (booked_unpaid, effect_id),
            )
        elif held_unpaid > 0:
            # The return already deducted these cents; the parked marker just
            # disappears.
            conn.execute("DELETE FROM reversal_effects WHERE effect_id = ?", (effect_id,))
        else:
            conn.execute("DELETE FROM reversal_effects WHERE effect_id = ?", (effect_id,))
        if paid > 0:
            conn.execute(
                "INSERT INTO reversal_effects(effect_id, reversal_id, return_id, line_id, effect_order, "
                "effect_type, amount_cents, claim_id, application_id, original_claim_seq, created_at, created_seq) "
                "VALUES (?, ?, ?, ?, ?, 'claim_create', ?, ?, ?, NULL, ?, ?)",
                (
                    new_id("EFF"),
                    effect["reversal_id"],
                    effect["return_id"],
                    effect["line_id"],
                    next_order,
                    paid,
                    claim_id,
                    application_id,
                    now,
                    self._next_seq(conn),
                ),
            )
