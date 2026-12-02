"""Batch bank disbursement and multi-report receipt tests.

Run from the repository root:

    python3 -m unittest discover -s tests -v
"""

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

from clearing_coop.money import ConflictError  # noqa: E402
from clearing_coop.service import ClearingService  # noqa: E402


class BankTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "bank-test.db"
        self.s = self._open()

    def _open(self) -> ClearingService:
        return ClearingService(str(self.db_path))

    def tearDown(self) -> None:
        self.s.close()
        self.tmp.cleanup()

    def restart(self) -> None:
        self.s.close()
        self.s = self._open()

    # ------------------------------------------------------------------
    # Fixture helpers
    # ------------------------------------------------------------------

    def single_partner(self, piece_amounts: list[int], *, receipt_amount: int = 1_000_000,
                       currency: str = "CNY") -> None:
        self.s.register_partner({"partner_id": "P1", "name": "合作方甲"})
        self.s.create_contract({"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.s.register_receipt({"receipt_id": "R", "currency": currency, "amount_cents": receipt_amount})
        self.s.register_delivery(
            {
                "delivery_id": "D",
                "receipt_id": "R",
                "contract_id": "C",
                "delivered_at": "2026-01-01T00:00:00Z",
                "items": [
                    {"piece_no": index + 1, "amount_cents": amount}
                    for index, amount in enumerate(piece_amounts)
                ],
            }
        )

    def settle(self, voucher_id: str = "V", currency: str = "USD", piece_nos: list[int] | None = None) -> dict:
        payload = {
            "voucher_id": voucher_id,
            "target_currency": currency,
            "rates": {"CNY": "1", "USD": "1"},
        }
        if piece_nos is not None:
            payload["piece_nos"] = piece_nos
        return self.s.create_settlement(payload)

    def batch(self, batch_id: str, instructions: list[tuple[int, str, str, int]]) -> dict:
        return self.s.register_bank_batch(
            {
                "batch_id": batch_id,
                "instructions": [
                    {"line_no": line, "partner_id": partner, "currency": currency, "proposed_cents": cents}
                    for line, partner, currency, cents in instructions
                ],
            }
        )

    def receipt(self, batch_id: str, receipt_id: str, lines: list[tuple[int, int, str | None]]) -> dict:
        return self.s.submit_bank_receipt(
            batch_id,
            {
                "receipt_id": receipt_id,
                "lines": [
                    {
                        "line_no": line,
                        "final_paid_cents": paid,
                        **({"bank_ref": ref} if ref else {}),
                    }
                    for line, paid, ref in lines
                ],
            },
        )

    def remaining(self, voucher_id: str = "V") -> list[tuple[int, int]]:
        return [
            (line["piece_no"], line["remaining_cents"])
            for line in self.s.voucher_reconciliation(voucher_id)["lines"]
        ]

    def assertVoucherOk(self, voucher_id: str = "V") -> None:
        view = self.s.voucher_reconciliation(voucher_id)
        self.assertTrue(view["ok"], view["checks"])


class BatchAcceptanceTests(BankTestCase):
    def test_acceptance_occupies_pieces_in_order_and_returns_instruction_plan(self) -> None:
        self.single_partner([100, 200, 300])
        self.settle()
        batch = self.batch("B1", [(10, "P1", "USD", 350)])
        instruction = batch["instructions"][0]
        self.assertEqual(instruction["line_no"], 10)
        self.assertEqual(instruction["proposed_cents"], 350)
        self.assertEqual(
            [(a["piece_no"], a["amount_cents"], a["occupation_seq"]) for a in instruction["allocations"]],
            [(1, 100, 1), (2, 200, 2), (3, 50, 3)],
        )
        # Occupied cents are no longer payable, but are reported as in flight.
        self.assertEqual(self.remaining(), [(1, 0), (2, 0), (3, 250)])
        summary = self.s.bank_summary()
        self.assertEqual(summary["totals"]["in_flight_cents"], 350)
        self.assertEqual(summary["totals"]["payable_cents"], 250)
        self.assertEqual(summary["totals"]["paid_cents"], 0)
        self.assertVoucherOk()

    def test_insufficient_payable_rejects_whole_batch(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        with self.assertRaises(ConflictError) as ctx:
            self.batch("B_BAD", [(1, "P1", "USD", 200), (2, "P1", "USD", 101)])
        self.assertEqual(ctx.exception.code, "BANK_INSUFFICIENT_PAYABLE")
        # Line 1 occupies 200 of the 300 payable; line 2 sees only 100 left.
        self.assertEqual(ctx.exception.details["available_cents"], 100)
        self.assertEqual(ctx.exception.details["line_no"], 2)
        self.assertEqual(self.s.list_bank_batches(), [])
        self.assertEqual(self.remaining(), [(1, 100), (2, 200)])

    def test_second_instruction_cannot_reuse_occupied_cents(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        with self.assertRaises(ConflictError) as ctx:
            self.batch("B_TWO", [(1, "P1", "USD", 200), (2, "P1", "USD", 101)])
        self.assertEqual(ctx.exception.code, "BANK_INSUFFICIENT_PAYABLE")
        self.assertEqual(ctx.exception.details["line_no"], 2)
        self.assertEqual(self.s.list_bank_batches(), [])
        self.assertEqual(self.remaining(), [(1, 100), (2, 200)])

    def test_in_flight_cents_are_off_limits_for_other_writers(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 300)])
        # Nothing is left payable, so both the legacy payout and claim offset
        # cannot touch the in-flight amount.
        with self.assertRaises(ConflictError):
            self.s.register_payout({"payout_id": "PAY", "partner_id": "P1", "currency": "USD", "amount_cents": 1})
        applied = self.s.apply_claims({"partner_id": "P1", "currency": "USD"})
        self.assertEqual(applied["applied_cents"], 0)
        # A second batch also cannot reuse the held amount.
        with self.assertRaises(ConflictError):
            self.batch("B2", [(1, "P1", "USD", 101)])
        self.assertVoucherOk()

    def test_batch_resend_is_idempotent_and_changed_content_is_rejected(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        first = self.batch("B_REPLAY", [(1, "P1", "USD", 250)])
        second = self.batch("B_REPLAY", [(1, "P1", "USD", 250)])
        self.assertTrue(second["replayed"])
        self.assertEqual(first["instructions"][0]["instruction_id"],
                         second["instructions"][0]["instruction_id"])
        self.assertEqual(len(self.s.list_bank_batches()), 1)
        with self.assertRaises(ConflictError) as ctx:
            self.batch("B_REPLAY", [(1, "P1", "USD", 251)])
        self.assertEqual(ctx.exception.code, "BANK_BATCH_CONFLICT")
        self.assertEqual(self.remaining(), [(1, 0), (2, 50)])

    def test_local_withdrawal_cannot_release_a_handed_in_instruction(self) -> None:
        self.single_partner([100])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 100)])
        # Bank instructions are not payouts, so there is no payout to withdraw.
        with self.assertRaises(Exception):
            self.s.withdraw_payout("B1:1", {})
        self.assertEqual(self.remaining(), [(1, 0)])


class BankReceiptTests(BankTestCase):
    def test_partial_result_releases_only_the_unpaid_remainder(self) -> None:
        self.single_partner([100, 200, 300])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 350)])
        receipt = self.receipt("B1", "BR1", [(1, 120, "S1")])
        self.assertEqual(receipt["totals"]["reported_paid_cents"], 120)
        self.assertEqual(receipt["totals"]["restored_payable_cents"], 230)
        self.assertEqual(receipt["batch_status"], "settled")
        self.assertEqual(self.remaining(), [(1, 0), (2, 180), (3, 300)])
        # Paid 100 + 20 is applied in piece order; unpaid stays with its piece.
        self.assertEqual(
            [(a["piece_no"], a["paid_cents"], a["unpaid_cents"]) for a in receipt["lines"][0]["allocations"]],
            [(1, 100, 0), (2, 20, 180), (3, 0, 50)],
        )
        summary = self.s.bank_summary()
        self.assertEqual(summary["totals"]["in_flight_cents"], 0)
        self.assertEqual(summary["totals"]["paid_cents"], 120)
        self.assertVoucherOk()

    def test_zero_result_is_a_rejection_and_restores_all_payable(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 250)])
        receipt = self.receipt("B1", "BR1", [(1, 0, None)])
        self.assertEqual(receipt["totals"]["rejected_cents"], 250)
        instruction = self.s.get_bank_instruction("B1:1")
        self.assertEqual(instruction["status"], "rejected")
        self.assertEqual(self.remaining(), [(1, 100), (2, 200)])
        self.assertVoucherOk()

    def test_multiple_reports_for_one_batch_apply_per_line_once(self) -> None:
        self.single_partner([100, 200, 300, 400])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 300), (2, "P1", "USD", 700)])
        self.assertEqual(self.remaining(), [(1, 0), (2, 0), (3, 0), (4, 0)])
        first = self.receipt("B1", "BR1", [(1, 100, "S1")])
        self.assertEqual(first["batch_status"], "submitted")
        self.assertEqual(first["pending_instruction_count"], 1)
        second = self.receipt("B1", "BR2", [(2, 500, "S2")])
        self.assertEqual(second["batch_status"], "settled")
        # Line 2 held piece3 300 + piece4 400 and paid 500, so its unpaid 200
        # goes back to piece4; line 1's unpaid 200 went back to piece2.
        self.assertEqual(self.remaining(), [(1, 0), (2, 200), (3, 0), (4, 200)])
        self.assertEqual(
            [(a["piece_no"], a["paid_cents"]) for a in second["lines"][0]["allocations"]],
            [(3, 300), (4, 200)],
        )
        self.assertEqual(len(self.s.get_bank_batch("B1")["receipts"]), 2)
        self.assertVoucherOk()

    def test_duplicate_identical_result_succeeds_and_changed_result_conflicts(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 200)])
        self.receipt("B1", "BR1", [(1, 150, "S1")])
        duplicate = self.receipt("B1", "BR2", [(1, 150, "S1")])
        self.assertEqual(duplicate["lines"][0]["outcome"], "ignored")
        self.assertEqual(duplicate["totals"]["ignored_lines"], 1)
        self.assertEqual(self.remaining(), [(1, 0), (2, 150)])
        with self.assertRaises(ConflictError) as ctx:
            self.receipt("B1", "BR3", [(1, 160, "S1")])
        self.assertEqual(ctx.exception.code, "CONTRADICTORY_BANK_RESULT")
        self.assertEqual(len(self.s.get_bank_batch("B1")["receipts"]), 2)
        self.assertVoucherOk()

    def test_conflicts_reject_the_whole_report_atomically(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 100), (2, "P1", "USD", 100)])
        self.receipt("B1", "BR1", [(1, 100, "SER-ONE")])
        before = (self.remaining(), len(self.s.get_bank_batch("B1")["receipts"]))
        # The first line would succeed, but the second reuses bank serial
        # SER-ONE for a different payment, so the entire report is rejected.
        with self.assertRaises(ConflictError) as ctx:
            self.receipt("B1", "BR_BAD", [(2, 100, "SER-ONE")])
        self.assertEqual(ctx.exception.code, "DUPLICATE_BANK_REF")
        self.assertEqual((self.remaining(), len(self.s.get_bank_batch("B1")["receipts"])), before)
        # Unknown instruction line rejects everything too.
        with self.assertRaises(ConflictError) as ctx2:
            self.receipt("B1", "BR_UNKNOWN", [(2, 100, "SER-TWO"), (99, 1, "SER-THREE")])
        self.assertEqual(ctx2.exception.code, "UNKNOWN_BANK_INSTRUCTION")
        self.assertEqual((self.remaining(), len(self.s.get_bank_batch("B1")["receipts"])), before)
        self.assertVoucherOk()

    def test_actual_pay_cannot_exceed_proposal_and_positive_pay_needs_serial(self) -> None:
        self.single_partner([100])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 100)])
        with self.assertRaises(ConflictError) as ctx:
            self.receipt("B1", "BR1", [(1, 101, "S1")])
        self.assertEqual(ctx.exception.code, "BANK_PAID_EXCEEDS_PROPOSED")
        with self.assertRaises(Exception) as ctx2:
            self.receipt("B1", "BR2", [(1, 50, None)])
        self.assertEqual(ctx2.exception.code, "BANK_REF_REQUIRED")
        self.assertEqual(self.remaining(), [(1, 0)])

    def test_receipt_report_resend_is_idempotent(self) -> None:
        self.single_partner([100])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 100)])
        payload = {"receipt_id": "BR_SAME", "lines": [{"line_no": 1, "final_paid_cents": 80, "bank_ref": "S1"}]}
        first = self.s.submit_bank_receipt("B1", dict(payload))
        again = self.s.submit_bank_receipt("B1", dict(payload))
        self.assertTrue(again["replayed"])
        self.assertEqual(first["receipt_id"], again["receipt_id"])
        self.assertEqual(len(self.s.get_bank_batch("B1")["receipts"]), 1)
        changed = dict(payload, lines=[{"line_no": 1, "final_paid_cents": 90, "bank_ref": "S1"}])
        with self.assertRaises(ConflictError) as ctx:
            self.s.submit_bank_receipt("B1", changed)
        self.assertEqual(ctx.exception.code, "BANK_RECEIPT_CONFLICT")
        self.assertVoucherOk()

    def test_confirmed_bank_pay_cannot_be_withdrawn(self) -> None:
        self.single_partner([100])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 100)])
        self.receipt("B1", "BR1", [(1, 100, "S1")])
        with self.assertRaises(Exception):
            self.s.withdraw_payout("B1:1", {"reason": "local reversal attempt"})
        instruction = self.s.get_bank_instruction("B1:1")
        self.assertEqual(instruction["status"], "paid")
        self.assertEqual(instruction["final_paid_cents"], 100)
        self.assertEqual(self.remaining(), [(1, 0)])
        self.assertVoucherOk()


class ReturnDuringBankProcessingTests(BankTestCase):
    def test_return_parks_held_cents_and_receipt_splits_paid_and_unpaid(self) -> None:
        self.single_partner([100, 200, 300])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 350)])  # piece1 100, piece2 200, piece3 50
        returned = self.s.return_piece(2, {"return_id": "RET2"})
        self.assertEqual(returned["bank_pending_cents"], 200)
        line2 = next(l for l in returned["settlement_lines"] if l["piece_no"] == 2)
        # Piece 2 is fully bank-held: no payable remains to deduct, and the
        # whole 200 stays parked until the bank's final result arrives.
        self.assertEqual(line2["remaining_cents"], 0)
        self.assertEqual(line2["reversal_deducted_cents"], 0)
        self.assertEqual(
            [(e["effect_type"], e["amount_cents"]) for e in line2["reversal_effects"]],
            [("bank_pending", 200)],
        )
        self.assertVoucherOk()

        receipt = self.receipt("B1", "BR1", [(1, 150, "S1")])
        # piece1 paid 100; piece2 receives 50 paid and 150 unpaid (returned);
        # piece3's still-held 50 is confirmed unpaid and goes back to payable.
        self.assertEqual(receipt["totals"]["new_claim_cents"], 50)
        self.assertEqual(receipt["totals"]["return_deduction_cents"], 150)
        self.assertEqual(receipt["totals"]["restored_payable_cents"], 50)
        claims = self.s.list_claims("P1", "USD")
        self.assertEqual([(c["amount_cents"], c["source_type"]) for c in claims],
                         [(50, "bank_reversal")])
        # Unpaid part of piece 3 goes back to payable; returned piece does not.
        self.assertEqual(self.remaining(), [(1, 0), (2, 0), (3, 300)])
        piece2 = next(l for l in self.s.voucher_reconciliation("V")["lines"] if l["piece_no"] == 2)
        self.assertEqual(piece2["reversal_deducted_cents"], 150)
        self.assertEqual(piece2["remaining_cents"], 0)
        self.assertEqual(
            [(e["effect_type"], e["amount_cents"]) for e in piece2["reversal_effects"]],
            [("bank_hold_deduction", 150), ("claim_create", 50)],
        )
        self.assertVoucherOk()

    def test_return_detail_shows_undecided_cents_until_receipt(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 200)])
        self.s.return_piece(1, {"return_id": "RET1"})
        view = self.s.piece_reconciliation(1)
        self.assertEqual(view["bank_pending_cents"], 100)
        self.assertEqual(view["piece"]["status"], "refunded")
        # Pending bank money is neither payable nor claimable yet.
        self.assertEqual(self.remaining(), [(1, 0), (2, 100)])
        self.assertEqual(self.s.list_claims("P1", "USD"), [])

    def test_return_after_receipt_creates_bank_cash_claim(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 300)])
        self.receipt("B1", "BR1", [(1, 300, "S1")])
        refunded = self.s.return_piece(1, {"return_id": "RET1"})
        # Piece 1 was paid with real bank cash: its 100 becomes a claim, the
        # remaining payable 0 is untouched.
        claims = self.s.list_claims("P1", "USD")
        self.assertEqual([(c["amount_cents"], c["source_type"]) for c in claims], [(100, "bank_reversal")])
        piece1 = next(l for l in refunded["settlement_lines"] if l["piece_no"] == 1)
        self.assertEqual(piece1["remaining_cents"], 0)
        self.assertEqual(piece1["reversal_deducted_cents"], 0)
        self.assertVoucherOk()

    def test_returned_piece_confirmed_unpaid_never_becomes_payable_again(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 300)])
        self.s.return_piece(1, {"return_id": "RET1"})
        self.receipt("B1", "BR1", [(1, 0, None)])
        # Piece 1's rejected held cents never become payable; piece 2 gets its
        # own released hold back.
        self.assertEqual(self.remaining(), [(1, 0), (2, 200)])
        refunded_line = next(l for l in self.s.voucher_reconciliation("V")["lines"] if l["piece_no"] == 1)
        self.assertEqual(refunded_line["remaining_cents"], 0)
        self.assertEqual(refunded_line["reversal_deducted_cents"], 100)
        self.assertVoucherOk()


class InterleavingTests(BankTestCase):
    def test_return_then_receipt_and_receipt_then_return_converge(self) -> None:
        # Order A: bank result first, then return.
        self.single_partner([100, 200, 300])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 600)])
        self.receipt("B1", "BR1", [(1, 350, "S1")])
        self.s.return_piece(2, {"return_id": "RET2"})
        order_a = (
            self.remaining(),
            sorted(
                (c["amount_cents"], c["source_type"], c["remaining_cents"])
                for c in self.s.list_claims("P1", "USD")
            ),
            self.s.voucher_reconciliation("V")["ok"],
        )

        # Order B: identical facts in a fresh database, return first.
        other = ClearingService(":memory:")
        try:
            other.register_partner({"partner_id": "P1"})
            other.create_contract({"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
            other.register_receipt({"receipt_id": "R", "currency": "CNY", "amount_cents": 1_000_000})
            other.register_delivery(
                {"delivery_id": "D", "receipt_id": "R", "contract_id": "C",
                 "items": [{"piece_no": i + 1, "amount_cents": a} for i, a in enumerate([100, 200, 300])]}
            )
            other.create_settlement({"voucher_id": "V", "target_currency": "USD", "rates": {"CNY": "1"}})
            other.register_bank_batch(
                {"batch_id": "B1", "instructions": [
                    {"line_no": 1, "partner_id": "P1", "currency": "USD", "proposed_cents": 600}]}
            )
            other.return_piece(2, {"return_id": "RET2"})
            other.submit_bank_receipt(
                "B1", {"receipt_id": "BR1", "lines": [
                    {"line_no": 1, "final_paid_cents": 350, "bank_ref": "S1"}]}
            )
            order_b = (
                [(line["piece_no"], line["remaining_cents"])
                 for line in other.voucher_reconciliation("V")["lines"]],
                sorted((c["amount_cents"], c["source_type"], c["remaining_cents"])
                       for c in other.list_claims("P1", "USD")),
                other.voucher_reconciliation("V")["ok"],
            )
        finally:
            other.close()
        self.assertEqual(order_a, order_b)
        self.assertTrue(order_a[2])

    def test_concurrent_receipt_and_return_linearize(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 300)])
        barrier = threading.Barrier(2)

        def do_receipt():
            barrier.wait()
            try:
                self.s.submit_bank_receipt(
                    "B1", {"receipt_id": "BR1", "lines": [
                        {"line_no": 1, "final_paid_cents": 150, "bank_ref": "S1"}]}
                )
            except ConflictError:
                pass

        def do_return():
            barrier.wait()
            try:
                self.s.return_piece(1, {"return_id": "RET1"})
            except ConflictError:
                pass

        threads = [threading.Thread(target=do_receipt), threading.Thread(target=do_return)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        view = self.s.voucher_reconciliation("V")
        self.assertTrue(view["ok"], view["checks"])
        piece1 = next(l for l in view["lines"] if l["piece_no"] == 1)
        self.assertEqual(piece1["remaining_cents"], 0)
        # Whether the return saw the hold or the confirmed cash, no cents are
        # lost: 100 allocated = paid claim/application + deduction.
        active = sum(a["amount_cents"] - a["reversed_cents"] for a in piece1["applications"])
        claims = sum(c["amount_cents"] for c in self.s.list_claims("P1", "USD"))
        self.assertEqual(active + claims + piece1["reversal_deducted_cents"], 100)


class RestartTests(BankTestCase):
    def test_pending_batch_survives_restart_and_receipt_is_recognised(self) -> None:
        self.single_partner([100, 200])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 250)])
        self.receipt("B1", "BR1", [(1, 100, "S1")])
        self.restart()
        batch = self.s.get_bank_batch("B1")
        self.assertEqual(batch["pending_instruction_count"], 0)
        self.assertEqual(batch["status"], "settled")
        # Replaying the already-booked report must be recognised, not doubled.
        duplicate = self.receipt("B1", "BR9", [(1, 100, "S1")])
        self.assertEqual(duplicate["lines"][0]["outcome"], "ignored")
        self.assertEqual(self.remaining(), [(1, 0), (2, 200)])
        # The persisted result can no longer be contradicted after restart.
        with self.assertRaises(ConflictError):
            self.receipt("B1", "BR10", [(1, 120, "S1")])
        self.assertVoucherOk()

    def test_restart_mid_batch_resumes_pending_lines(self) -> None:
        self.single_partner([100, 200, 300])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 100), (2, "P1", "USD", 300)])
        self.receipt("B1", "BR1", [(1, 100, "S1")])
        self.restart()
        pending = self.s.get_bank_batch("B1")
        self.assertEqual(pending["status"], "submitted")
        self.assertEqual(pending["pending_instruction_count"], 1)
        self.assertEqual(pending["in_flight_cents"], 300)
        self.receipt("B1", "BR2", [(2, 200, "S2")])
        self.assertEqual(self.remaining(), [(1, 0), (2, 0), (3, 300)])
        self.assertVoucherOk()

    def test_restart_replays_bank_batch_submission(self) -> None:
        self.single_partner([100])
        self.settle()
        first = self.batch("B1", [(1, "P1", "USD", 100)])
        self.restart()
        replay = self.batch("B1", [(1, "P1", "USD", 100)])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["instructions"][0]["instruction_id"],
                         first["instructions"][0]["instruction_id"])
        self.assertEqual(self.remaining(), [(1, 0)])


class MultipleBatchTests(BankTestCase):
    def test_two_batches_can_hold_different_pieces_and_settle_independently(self) -> None:
        self.single_partner([100, 100])
        self.settle()
        first = self.batch("B1", [(1, "P1", "USD", 150)])
        second = self.batch("B2", [(1, "P1", "USD", 50)])
        # B1 holds piece1 100 + piece2 50; B2 holds the remaining piece2 50.
        self.assertEqual(
            [(a["piece_no"], a["amount_cents"], a["batch_id"])
             for i in first["instructions"] for a in i["allocations"]],
            [(1, 100, "B1"), (2, 50, "B1")],
        )
        self.assertEqual(
            [(a["piece_no"], a["amount_cents"], a["batch_id"])
             for i in second["instructions"] for a in i["allocations"]],
            [(2, 50, "B2")],
        )
        self.s.return_piece(2, {"return_id": "RET2"})
        self.receipt("B2", "BR2", [(1, 50, "S2")])
        self.receipt("B1", "BR1", [(1, 0, None)])
        view = self.s.voucher_reconciliation("V")
        self.assertTrue(view["ok"], view["checks"])
        piece2 = next(l for l in view["lines"] if l["piece_no"] == 2)
        self.assertEqual(piece2["reversal_deducted_cents"], 50)
        self.assertEqual(piece2["remaining_cents"], 0)
        # B2 paid against a returned piece -> a bank_reversal claim.
        self.assertEqual(
            [(c["amount_cents"], c["source_type"]) for c in self.s.list_claims("P1", "USD")],
            [(50, "bank_reversal")],
        )

    def test_bank_pay_and_claim_offset_combine_on_one_line(self) -> None:
        self.single_partner([100])
        self.settle()
        self.batch("B1", [(1, "P1", "USD", 50)])
        self.s.register_claim({"partner_id": "P1", "currency": "USD", "amount_cents": 20})
        self.assertEqual(self.s.apply_claims({"partner_id": "P1", "currency": "USD"})["applied_cents"], 20)
        self.receipt("B1", "BR1", [(1, 50, "S1")])
        self.assertEqual(self.remaining(), [(1, 30)])
        refunded = self.s.return_piece(1, {"return_id": "RET"})
        # The old manual claim is restored in place; the bank cash becomes a
        # new bank_reversal claim.
        self.assertEqual(
            [(c["amount_cents"], c["source_type"], c["remaining_cents"])
             for c in self.s.list_claims("P1", "USD")],
            [(20, "manual", 20), (50, "bank_reversal", 50)],
        )
        self.assertTrue(refunded["ok"], refunded["checks"])


class LegacyDatabaseUpgradeTests(unittest.TestCase):
    def test_original_schema_database_is_upgraded_and_keeps_data(self) -> None:
        import sqlite3

        from clearing_coop.database import SCHEMA

        # Reconstruct the original (pre-bank) schema by stripping the bank
        # tables and reverting the widened CHECKs.
        original = SCHEMA
        start = original.index("-- ------------------------------------------------------------------\n"
                               "-- Bank batch disbursements")
        end = original.index("-- ------------------------------------------------------------------\n"
                             "-- Pre-sale fulfillment")
        original = original[:start] + original[end:]
        original = original.replace(
            "CHECK(method IN ('cash', 'claim_offset', 'bank', 'bank_paid'))",
            "CHECK(method IN ('cash', 'claim_offset'))",
        )
        original = original.replace(
            "CHECK(source_type IN ('cash_reversal', 'manual', 'bank_reversal'))",
            "CHECK(source_type IN ('cash_reversal', 'manual'))",
        )
        original = original.replace(
            "CHECK(effect_type IN ('payable_deduction', 'claim_restore', 'claim_create',\n"
            "                              'bank_pending', 'bank_hold_deduction'))",
            "CHECK(effect_type IN ('payable_deduction', 'claim_restore', 'claim_create'))",
        )
        original = original.replace(
            "    -- Bank allocation this application was carved from (bank methods only).\n"
            "    bank_instruction_id TEXT,\n", "")
        original = original.replace(
            "    -- The bank receipt line that created a bank_reversal claim, if any.\n"
            "    source_receipt_line_id TEXT,\n", "")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "legacy.db"
        conn = sqlite3.connect(path)
        conn.executescript(original)
        conn.execute("INSERT INTO partners VALUES ('P1','P1','2026-01-01',1)")
        conn.execute(
            "INSERT INTO claims VALUES ('OLD_CLM','P1','USD',10,10,'manual',NULL,'2026-01-01',2)"
        )
        conn.commit()
        conn.close()

        service = ClearingService(str(path))
        try:
            self.assertEqual([c["claim_id"] for c in service.list_claims("P1", "USD")], ["OLD_CLM"])
            # The widened CHECK now accepts bank-sourced claims.
            service.conn.execute(
                "INSERT INTO claims(claim_id,partner_id,currency,amount_cents,remaining_cents,"
                "source_type,created_at,created_seq) "
                "VALUES ('NEW','P1','USD',5,5,'bank_reversal','2026-02-01',3)"
            )
            # Bank tables exist and are usable.
            self.assertEqual(service.list_bank_batches(), [])
            self.assertEqual(service.bank_summary()["totals"]["in_flight_cents"], 0)
        finally:
            service.close()


class BankHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        from clearing_coop.http_server import build_server

        self.tmp = tempfile.TemporaryDirectory()
        self.httpd, self.service = build_server(str(Path(self.tmp.name) / "bank-http.db"), "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.service.close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def request(self, method: str, path: str, body=None, expected: int | None = 200):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        payload = json.loads(raw.decode("utf-8")) if raw else None
        if expected is not None:
            self.assertEqual(status, expected, payload)
        return status, payload

    def test_http_batch_receipt_return_and_summary(self) -> None:
        self.request("POST", "/api/partners", {"partner_id": "P1"})
        self.request("POST", "/api/contracts",
                     {"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.request("POST", "/api/receipts",
                     {"receipt_id": "R", "currency": "CNY", "amount_cents": 100_000})
        self.request("POST", "/api/deliveries",
                     {"delivery_id": "D", "receipt_id": "R", "contract_id": "C",
                      "items": [{"piece_no": 1, "amount_cents": 100}, {"piece_no": 2, "amount_cents": 200}]})
        self.request("POST", "/api/settlements",
                     {"voucher_id": "V", "target_currency": "USD", "rates": {"CNY": "1"}})

        _, batch = self.request("POST", "/api/bank/batches", {
            "batch_id": "B_HTTP",
            "instructions": [{"line_no": 1, "partner_id": "P1", "currency": "USD", "proposed_cents": 250}],
        })
        self.assertEqual(batch["instructions"][0]["allocations"][0]["piece_no"], 1)

        _, summary = self.request("GET", "/api/bank/summary?partner_id=P1&currency=USD")
        self.assertEqual(summary["totals"]["in_flight_cents"], 250)
        self.assertEqual(summary["totals"]["payable_cents"], 50)

        # A return while in flight shows pending cents in the detail.
        _, returned = self.request("POST", "/api/returns", {"piece_no": 2, "return_id": "RET_HTTP"})
        self.assertEqual(returned["bank_pending_cents"], 150)
        _, piece_view = self.request("GET", "/api/reconciliation/pieces/2")
        self.assertEqual(piece_view["bank_pending_cents"], 150)

        _, receipt = self.request("POST", "/api/bank/batches/B_HTTP/receipts", {
            "receipt_id": "BR_HTTP",
            "lines": [{"line_no": 1, "final_paid_cents": 150, "bank_ref": "SER-HTTP"}],
        })
        self.assertEqual(receipt["totals"]["new_claim_cents"], 50)
        self.assertEqual(receipt["batch_status"], "settled")

        _, batch_view = self.request("GET", "/api/bank/batches/B_HTTP")
        self.assertEqual(batch_view["status"], "settled")
        _, instruction = self.request("GET", "/api/bank/instructions/B_HTTP:1")
        self.assertEqual(instruction["status"], "paid")
        _, batches = self.request("GET", "/api/bank/batches")
        self.assertEqual(len(batches["batches"]), 1)

        _, voucher = self.request("GET", "/api/reconciliation/vouchers/V")
        self.assertTrue(voucher["ok"], voucher["checks"])

    def test_http_conflicts_have_expected_status_codes(self) -> None:
        self.request("POST", "/api/partners", {"partner_id": "P1"})
        self.request("POST", "/api/contracts",
                     {"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.request("POST", "/api/receipts",
                     {"receipt_id": "R", "currency": "CNY", "amount_cents": 1000})
        self.request("POST", "/api/deliveries",
                     {"delivery_id": "D", "receipt_id": "R", "contract_id": "C",
                      "items": [{"piece_no": 1, "amount_cents": 100}]})
        self.request("POST", "/api/settlements",
                     {"voucher_id": "V", "target_currency": "USD", "rates": {"CNY": "1"}})
        _, conflict = self.request("POST", "/api/bank/batches", {
            "batch_id": "B_BAD",
            "instructions": [{"line_no": 1, "partner_id": "P1", "currency": "USD", "proposed_cents": 101}],
        }, expected=409)
        self.assertEqual(conflict["error"]["code"], "BANK_INSUFFICIENT_PAYABLE")
        self.request("POST", "/api/bank/batches", {
            "batch_id": "B_OK",
            "instructions": [{"line_no": 1, "partner_id": "P1", "currency": "USD", "proposed_cents": 100}],
        })
        _, unknown = self.request("POST", "/api/bank/batches/B_OK/receipts", {
            "receipt_id": "BR_BAD",
            "lines": [{"line_no": 9, "final_paid_cents": 1, "bank_ref": "X"}],
        }, expected=409)
        self.assertEqual(unknown["error"]["code"], "UNKNOWN_BANK_INSTRUCTION")
        _, missing = self.request("GET", "/api/bank/batches/NO_SUCH", expected=404)
        self.assertEqual(missing["error"]["code"], "BANK_BATCH_NOT_FOUND")


if __name__ == "__main__":
    unittest.main(verbosity=2)
