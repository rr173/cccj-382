"""Integer-cent and exact-rational tests for the clearing domain service.

Run from the repository root:

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clearing_coop.money import ApiError, ConflictError  # noqa: E402
from clearing_coop.service import ClearingService  # noqa: E402


class ServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "clearing-test.db"
        self.s = ClearingService(str(self.db_path))

    def tearDown(self) -> None:
        self.s.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------------
    # Fixture builders
    # ------------------------------------------------------------------

    def add_partners_half(self) -> None:
        self.s.register_partner({"partner_id": "P1", "name": "合作方甲"})
        self.s.register_partner({"partner_id": "P2", "name": "合作方乙"})
        self.s.create_contract(
            {
                "contract_id": "C_HALF",
                "work_title": "双合作方画册",
                "ratios": [
                    {"partner_id": "P1", "ratio": "1/2"},
                    {"partner_id": "P2", "ratio": "1/2"},
                ],
            }
        )

    def add_half_receipt_and_pieces(self, pieces: list[tuple[int, int]], *, receipt_id="R1",
                                    delivered_at="2026-01-01T00:00:00Z", delivery_id="D1",
                                    receipt_amount=100000) -> None:
        self.add_partners_half()
        self.s.register_receipt(
            {"receipt_id": receipt_id, "currency": "CNY", "amount_cents": receipt_amount}
        )
        self.s.register_delivery(
            {
                "delivery_id": delivery_id,
                "receipt_id": receipt_id,
                "contract_id": "C_HALF",
                "delivered_at": delivered_at,
                "items": [{"piece_no": no, "amount_cents": amount} for no, amount in pieces],
            }
        )

    def settle_half_usd(self, voucher_id="V1", rate=({"numerator": 7, "denominator": 50}),
                        frozen_at="2026-02-01T00:00:00Z", payload_extra=None):
        payload = {
            "voucher_id": voucher_id,
            "period_id": "2026-01",
            "target_currency": "USD",
            "frozen_at": frozen_at,
            "rates": {"CNY": rate},
        }
        if payload_extra:
            payload.update(payload_extra)
        return self.s.create_settlement(payload)


class RoundingTests(ServiceTestCase):
    def test_largest_remainder_tie_uses_piece_number_and_keeps_difference(self) -> None:
        self.s.register_partner({"partner_id": "P_SOLO", "name": "唯一合作方"})
        self.s.create_contract(
            {
                "contract_id": "C_SOLO",
                "ratios": [{"partner_id": "P_SOLO", "ratio": "1"}],
            }
        )
        self.s.register_receipt({"receipt_id": "R", "currency": "CNY", "amount_cents": 1000})
        self.s.register_delivery(
            {
                "delivery_id": "D",
                "receipt_id": "R",
                "contract_id": "C_SOLO",
                "delivered_at": "2026-01-01T00:00:00Z",
                # Under rate 1/10 cent-per-cent these exact values produce
                # remainders 9/10, 9/10, 8/10 and 1/10.
                "items": [
                    {"piece_no": 2001, "amount_cents": 9},
                    {"piece_no": 2002, "amount_cents": 9},
                    {"piece_no": 2003, "amount_cents": 8},
                    {"piece_no": 2004, "amount_cents": 1},
                ],
            }
        )
        voucher = self.s.create_settlement(
            {
                "voucher_id": "V_ROUND",
                "target_currency": "USD",
                "rates": {"CNY": {"numerator": 1, "denominator": 10}},
            }
        )

        self.assertTrue(voucher["ok"], voucher["checks"])
        by_piece = {line["piece_no"]: line for line in voucher["lines"]}
        self.assertEqual(by_piece[2001]["floor_cents"], 0)
        self.assertEqual(by_piece[2001]["rounding_award_cents"], 1)
        self.assertEqual(by_piece[2001]["allocated_cents"], 1)
        self.assertEqual(by_piece[2001]["rounding_rank"], 1)
        # Equal 9/10 remainder: globally smaller piece number wins.
        self.assertEqual(by_piece[2002]["rounding_award_cents"], 1)
        self.assertEqual(by_piece[2002]["allocated_cents"], 1)
        self.assertEqual(by_piece[2002]["rounding_rank"], 2)
        self.assertEqual(by_piece[2003]["rounding_award_cents"], 0)
        self.assertEqual(by_piece[2004]["rounding_award_cents"], 0)

        totals = voucher["totals"]
        self.assertEqual(totals["sum_of_floors_cents"], 0)
        self.assertEqual(totals["rounding_cents_distributed"], 2)
        self.assertEqual(totals["allocated_total_cents"], 2)
        self.assertEqual(
            totals["voucher_difference_target_cents"],
            {"numerator": 7, "denominator": 10, "exact": "7/10"},
        )
        self.assertEqual(voucher["voucher"]["difference_num"], 7)
        self.assertEqual(voucher["voucher"]["difference_den"], 10)

    def test_three_partner_exact_original_shares_and_fractional_voucher_residual(self) -> None:
        for pid in ("P1", "P2", "P3"):
            self.s.register_partner({"partner_id": pid})
        self.s.create_contract(
            {
                "contract_id": "C_THIRD",
                "ratios": [
                    {"partner_id": "P1", "ratio": "1/3"},
                    {"partner_id": "P2", "ratio": "1/3"},
                    {"partner_id": "P3", "ratio": "1/3"},
                ],
            }
        )
        self.s.register_receipt({"receipt_id": "R", "currency": "CNY", "amount_cents": 100000})
        self.s.register_delivery(
            {
                "delivery_id": "D",
                "receipt_id": "R",
                "contract_id": "C_THIRD",
                "items": [{"piece_no": 1, "amount_cents": 10000}],
            }
        )
        voucher = self.s.create_settlement(
            {
                "voucher_id": "V_THIRD",
                "target_currency": "USD",
                # target exact share = 10000 * 1/3 * 1/3 = 10000/9
                "rates": {"CNY": {"numerator": 1, "denominator": 3}},
            }
        )
        self.assertTrue(voucher["ok"], voucher["checks"])
        self.assertEqual(len(voucher["lines"]), 3)
        for line in voucher["lines"]:
            self.assertEqual(line["original_share_cents_exact"], {"numerator": 10000, "denominator": 3, "exact": "10000/3"})
            self.assertEqual(line["target_value_cents_exact"], {"numerator": 10000, "denominator": 9, "exact": "10000/9"})
            self.assertEqual(line["floor_cents"], 1111)
            self.assertEqual(line["allocated_cents"], 1111)
        self.assertEqual(voucher["totals"]["allocated_total_cents"], 3333)
        self.assertEqual(
            voucher["totals"]["voucher_difference_target_cents"],
            {"numerator": 1, "denominator": 3, "exact": "1/3"},
        )

    def test_invalid_ratio_sum_rejected(self) -> None:
        self.s.register_partner({"partner_id": "P1"})
        self.s.register_partner({"partner_id": "P2"})
        with self.assertRaises(ApiError) as cm:
            self.s.create_contract(
                {
                    "contract_id": "C_BAD",
                    "ratios": [
                        {"partner_id": "P1", "ratio": "1/2"},
                        {"partner_id": "P2", "ratio": "0.4"},
                    ],
                }
            )
        self.assertEqual(cm.exception.code, "RATIO_SUM_NOT_ONE")
        self.assertFalse(self.s.list_contracts())


class IngestionAtomicityTests(ServiceTestCase):
    def test_overaccept_batch_is_atomic_and_piece_cannot_be_claimed_twice(self) -> None:
        self.s.register_partner({"partner_id": "P1"})
        self.s.create_contract({"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.s.register_receipt({"receipt_id": "R", "currency": "CNY", "amount_cents": 1000})

        with self.assertRaises(ConflictError) as cm:
            self.s.register_delivery(
                {
                    "delivery_id": "D_BAD",
                    "receipt_id": "R",
                    "contract_id": "C",
                    "items": [
                        {"piece_no": 1, "amount_cents": 600},
                        {"piece_no": 2, "amount_cents": 500},
                    ],
                }
            )
        self.assertEqual(cm.exception.code, "RECEIPT_OVERACCEPT")
        self.assertEqual(cm.exception.details["receipts"][0]["overage_cents"], 100)
        receipt = self.s.get_receipt("R")
        self.assertEqual(receipt["registered_consumed_cents"], 0)
        self.assertEqual(self.s.list_deliveries(), [])

        self.s.register_delivery(
            {"delivery_id": "D1", "receipt_id": "R", "contract_id": "C",
             "items": [{"piece_no": 1, "amount_cents": 600}]}
        )
        with self.assertRaises(ConflictError) as cm2:
            self.s.register_delivery(
                {"delivery_id": "D2", "receipt_id": "R", "contract_id": "C",
                 "items": [{"piece_no": 2, "amount_cents": 500}]}
            )
        self.assertEqual(cm2.exception.code, "RECEIPT_OVERACCEPT")
        self.assertEqual(self.s.get_receipt("R")["registered_consumed_cents"], 600)

        with self.assertRaises(ConflictError) as cm3:
            self.s.register_delivery(
                {"delivery_id": "D_DUP", "receipt_id": "R", "contract_id": "C",
                 "items": [{"piece_no": 1, "amount_cents": 100}]}
            )
        self.assertEqual(cm3.exception.code, "PIECE_ALREADY_CLAIMED")
        self.assertEqual(len(self.s.list_deliveries()), 1)

    def test_contract_ratio_change_does_not_rewrite_delivery_snapshot(self) -> None:
        self.add_half_receipt_and_pieces([(1, 10000)])
        self.s.update_contract_ratios(
            "C_HALF",
            {"ratios": [{"partner_id": "P1", "ratio": "1/3"}, {"partner_id": "P2", "ratio": "2/3"}]},
        )
        voucher = self.settle_half_usd("V_SNAP", rate=1)
        line = voucher["lines"][0]
        # Ordered P1 first; snapshot remains the original 1/2.
        p1_line = next(l for l in voucher["lines"] if l["partner_id"] == "P1")
        p2_line = next(l for l in voucher["lines"] if l["partner_id"] == "P2")
        self.assertEqual(Fraction(p1_line["ratio"]["numerator"], p1_line["ratio"]["denominator"]), Fraction(1, 2))
        self.assertEqual(Fraction(p2_line["ratio"]["numerator"], p2_line["ratio"]["denominator"]), Fraction(1, 2))
        self.assertEqual(p1_line["original_share_cents_exact"]["numerator"], 5000)
        self.assertEqual(p2_line["original_share_cents_exact"]["numerator"], 5000)
        current = self.s.get_contract("C_HALF")
        self.assertEqual(Fraction(current["ratios"][0]["ratio"]["numerator"], current["ratios"][0]["ratio"]["denominator"]), Fraction(1, 3))
        piece = self.s.piece_reconciliation(1)
        self.assertEqual(piece["frozen_ratio_snapshot"][0]["ratio"]["exact"], "1/2")


class CancellationRefundTests(ServiceTestCase):
    def test_pre_settlement_cancel_excluded_and_latest_selection_order(self) -> None:
        self.s.register_partner({"partner_id": "P1"})
        self.s.create_contract({"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.s.register_receipt({"receipt_id": "R", "currency": "CNY", "amount_cents": 100000})
        self.s.register_delivery(
            {"delivery_id": "D_OLD", "receipt_id": "R", "contract_id": "C",
             "delivered_at": "2026-01-01T00:00:00Z",
             "items": [{"piece_no": 10, "amount_cents": 100}, {"piece_no": 20, "amount_cents": 200}]}
        )
        self.s.register_delivery(
            {"delivery_id": "D_NEW", "receipt_id": "R", "contract_id": "C",
             "delivered_at": "2026-02-01T00:00:00Z",
             "items": [{"piece_no": 30, "amount_cents": 300}]}
        )

        first = self.s.return_latest_for_receipt("R", {"return_id": "RET1"})
        self.assertEqual(first["piece"]["piece_no"], 30)
        self.assertEqual(first["returns"][0]["stage"], "pre_settlement")
        second = self.s.return_latest_for_receipt("R", {"return_id": "RET2"})
        self.assertEqual(second["piece"]["piece_no"], 20)  # same time, descending piece no
        third = self.s.return_latest_for_receipt("R", {"return_id": "RET3"})
        self.assertEqual(third["piece"]["piece_no"], 10)
        with self.assertRaises(ConflictError) as cm:
            self.s.return_latest_for_receipt("R", {"return_id": "RET4"})
        self.assertEqual(cm.exception.code, "NO_CANCELLABLE_PIECE")

        # A later uncancelled piece is the only one entering settlement.
        self.s.register_delivery(
            {"delivery_id": "D_LATER", "receipt_id": "R", "contract_id": "C",
             "delivered_at": "2026-03-01T00:00:00Z", "items": [{"piece_no": 40, "amount_cents": 400}]}
        )
        voucher = self.s.create_settlement(
            {"voucher_id": "V_ONLY40", "target_currency": "USD", "rates": {"CNY": "1"}}
        )
        self.assertEqual([l["piece_no"] for l in voucher["lines"]], [40])
        self.assertEqual(self.s.piece_reconciliation(20)["piece"]["status"], "cancelled_pre")

    def test_unpaid_post_settlement_refund_deducts_remaining_payable(self) -> None:
        self.add_half_receipt_and_pieces([(1, 10000), (2, 20000)])
        voucher = self.settle_half_usd()
        self.assertTrue(voucher["ok"])

        result = self.s.return_latest_for_receipt("R1", {"return_id": "RET_P2", "reason": "late customer refund"})
        self.assertEqual(result["piece"]["piece_no"], 2)
        self.assertEqual(result["piece"]["status"], "refunded")
        self.assertEqual(result["returns"][0]["stage"], "post_settlement")
        self.assertTrue(result["ok"], result["checks"])

        p2_lines = [l for l in result["settlement_lines"] if l["piece_no"] == 2]
        self.assertEqual({l["partner_id"] for l in p2_lines}, {"P1", "P2"})
        for line in p2_lines:
            self.assertEqual(line["allocated_cents"], 1400)
            self.assertEqual(line["remaining_cents"], 0)
            self.assertEqual(line["reversal_deducted_cents"], 1400)
            self.assertEqual(sum(e["amount_cents"] for e in line["reversal_effects"]), 1400)
            self.assertTrue(all(e["effect_type"] == "payable_deduction" for e in line["reversal_effects"]))
        self.assertEqual(
            sum(r["amount_cents"] for line in result["settlement_lines"] if line["piece_no"] == 2
                for r in line["reversals"]),
            2800,
        )

        # Signed voucher and its original integer allocations are unchanged.
        again = self.s.voucher_reconciliation("V1")
        self.assertTrue(again["ok"], again["checks"])
        p2_original = [l for l in again["lines"] if l["piece_no"] == 2]
        self.assertTrue(all(l["allocated_cents"] == 1400 for l in p2_original))
        self.assertEqual(
            sum(r["amount_cents"] for l in p2_original for r in l["reversal_records"]),
            2800,
        )
        self.assertEqual(again["totals"]["remaining_payable_cents"], 1400)  # piece 1 still unpaid

        # The next refund selects the remaining latest uncancelled settled piece 1.
        p1_return = self.s.return_latest_for_receipt("R1", {"return_id": "RET_P1"})
        self.assertEqual(p1_return["piece"]["piece_no"], 1)
        self.assertEqual(self.s.voucher_reconciliation("V1")["totals"]["remaining_payable_cents"], 0)

    def test_paid_refund_restores_claim_order_and_creates_cash_claim(self) -> None:
        self.add_half_receipt_and_pieces([(1, 10000), (2, 20000)])
        v1 = self.settle_half_usd("V1", rate={"numerator": 7, "denominator": 50})
        self.assertTrue(v1["ok"])
        self.s.register_payout({"payout_id": "PAY_P1_V1", "partner_id": "P1", "currency": "USD", "amount_cents": 2100})
        self.s.register_payout({"payout_id": "PAY_P2_V1", "partner_id": "P2", "currency": "USD", "amount_cents": 2100})

        refund_p2 = self.s.return_latest_for_receipt("R1", {"return_id": "RET_P2"})
        self.assertTrue(refund_p2["ok"], refund_p2["checks"])
        p1_claims = self.s.list_claims("P1", "USD")
        self.assertEqual(len(p1_claims), 1)
        old_claim = p1_claims[0]
        self.assertEqual(old_claim["amount_cents"], 1400)
        self.assertEqual(old_claim["remaining_cents"], 1400)
        self.assertEqual(old_claim["source_type"], "cash_reversal")
        old_claim_seq = old_claim["created_seq"]

        # New settlement at a different frozen rate; old voucher is not revalued.
        self.s.register_delivery(
            {"delivery_id": "D2", "receipt_id": "R1", "contract_id": "C_HALF",
             "delivered_at": "2026-03-01T00:00:00Z", "items": [{"piece_no": 3, "amount_cents": 10000}]}
        )
        v2 = self.s.create_settlement(
            {"voucher_id": "V2", "target_currency": "USD", "frozen_at": "2026-04-01T00:00:00Z",
             "rates": {"CNY": "0.2"}}
        )
        self.assertEqual(v2["totals"]["allocated_total_cents"], 2000)
        v1_reloaded = self.s.voucher_reconciliation("V1")
        self.assertEqual(v1_reloaded["voucher"]["frozen_rates"][0]["rate_per_minor_unit"],
                         {"numerator": 7, "denominator": 50, "exact": "7/50"})
        self.assertEqual(next(l for l in v1_reloaded["lines"] if l["piece_no"] == 2 and l["partner_id"] == "P1")
                         ["target_value_cents_exact"], {"numerator": 1400, "denominator": 1, "exact": "1400/1"})

        # Existing claims offset piece 3's payables.
        applied_p1 = self.s.apply_claims({"partner_id": "P1", "currency": "USD"})
        self.assertEqual(applied_p1["applied_cents"], 1000)
        applied_p2 = self.s.apply_claims({"partner_id": "P2", "currency": "USD"})
        self.assertEqual(applied_p2["applied_cents"], 1000)
        self.assertEqual(self.s.list_claims("P1", "USD")[0]["remaining_cents"], 400)

        # Refunding the claim-settled piece restores the same claims in place.
        refund_p3 = self.s.return_piece(3, {"return_id": "RET_P3"})
        self.assertTrue(refund_p3["ok"], refund_p3["checks"])
        restored = self.s.list_claims("P1", "USD")
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0]["claim_id"], old_claim["claim_id"])
        self.assertEqual(restored[0]["remaining_cents"], 1400)
        self.assertEqual(restored[0]["created_seq"], old_claim_seq)
        effects = [e for line in refund_p3["settlement_lines"] for e in line["reversal_effects"]
                   if line["partner_id"] == "P1"]
        self.assertEqual([(e["effect_type"], e["amount_cents"]) for e in effects],
                         [("claim_restore", 1000)])

        # A cash-paid piece creates a second, later claim.
        self.s.register_delivery(
            {"delivery_id": "D3", "receipt_id": "R1", "contract_id": "C_HALF",
             "delivered_at": "2026-05-01T00:00:00Z", "items": [{"piece_no": 4, "amount_cents": 10000}]}
        )
        self.s.create_settlement({"voucher_id": "V3", "target_currency": "USD", "rates": {"CNY": "0.2"}})
        self.s.register_payout({"payout_id": "PAY_P1_P4", "partner_id": "P1", "currency": "USD", "amount_cents": 1000})
        refund_p4 = self.s.return_piece(4, {"return_id": "RET_P4"})
        self.assertTrue(refund_p4["ok"], refund_p4["checks"])
        claims_before_fifo = self.s.list_claims("P1", "USD")
        self.assertEqual([c["source_type"] for c in claims_before_fifo], ["cash_reversal", "cash_reversal"])
        self.assertEqual([c["remaining_cents"] for c in claims_before_fifo], [1400, 1000])

        # Future payable 1500: earliest claim is exhausted first, then the new
        # claim is partially used; the later claim retains 900.
        self.s.register_delivery(
            {"delivery_id": "D4", "receipt_id": "R1", "contract_id": "C_HALF",
             "delivered_at": "2026-06-01T00:00:00Z", "items": [{"piece_no": 5, "amount_cents": 15000}]}
        )
        self.s.create_settlement({"voucher_id": "V4", "target_currency": "USD", "rates": {"CNY": "0.2"}})
        fifo = self.s.apply_claims({"partner_id": "P1", "currency": "USD"})
        self.assertEqual([(a["claim_id"], a["amount_cents"]) for a in fifo["applications"]],
                         [(claims_before_fifo[0]["claim_id"], 1400),
                          (claims_before_fifo[1]["claim_id"], 100)])
        final_claims = self.s.list_claims("P1", "USD")
        self.assertEqual([c["remaining_cents"] for c in final_claims], [0, 900])
        p5_p1 = next(l for l in self.s.voucher_reconciliation("V4")["lines"] if l["partner_id"] == "P1")
        self.assertEqual(p5_p1["remaining_cents"], 0)

        # For P2, the restored 1400 claim is insufficient for its 1500 payable;
        # the unpaid 100 remains as a payable balance.
        p2_apply = self.s.apply_claims({"partner_id": "P2", "currency": "USD"})
        self.assertEqual(p2_apply["applied_cents"], 1400)
        p5_p2 = next(l for l in self.s.voucher_reconciliation("V4")["lines"] if l["partner_id"] == "P2")
        self.assertEqual(p5_p2["remaining_cents"], 100)
        self.assertEqual(self.s.list_claims("P2", "USD")[0]["remaining_cents"], 0)

        for voucher_id in ("V1", "V2", "V3", "V4"):
            view = self.s.voucher_reconciliation(voucher_id)
            self.assertTrue(view["ok"], f"{voucher_id}: {view['checks']}")

    def test_claims_cannot_cross_currency(self) -> None:
        self.s.register_partner({"partner_id": "P1"})
        self.s.create_contract({"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.s.register_receipt({"receipt_id": "RUSD", "currency": "USD", "amount_cents": 1000})
        self.s.register_receipt({"receipt_id": "REUR", "currency": "EUR", "amount_cents": 1000})
        self.s.register_delivery(
            {"delivery_id": "DUSD", "receipt_id": "RUSD", "contract_id": "C",
             "items": [{"piece_no": 1, "amount_cents": 100}]}
        )
        self.s.register_delivery(
            {"delivery_id": "DEUR", "receipt_id": "REUR", "contract_id": "C",
             "items": [{"piece_no": 2, "amount_cents": 100}]}
        )
        self.s.create_settlement({"voucher_id": "VUSD", "target_currency": "USD",
                                  "rates": {"USD": "1"}, "piece_nos": [1]})
        self.s.create_settlement({"voucher_id": "VEUR", "target_currency": "EUR",
                                  "rates": {"EUR": "1"}, "piece_nos": [2]})
        self.s.register_claim({"claim_id": "C_USD", "partner_id": "P1", "currency": "USD", "amount_cents": 100})
        self.s.register_claim({"claim_id": "C_EUR", "partner_id": "P1", "currency": "EUR", "amount_cents": 100})

        usd_apply = self.s.apply_claims({"partner_id": "P1", "currency": "USD"})
        self.assertEqual(usd_apply["applied_cents"], 100)
        self.assertEqual(self.s._claim_dict(self.s.conn, "C_EUR")["remaining_cents"], 100)
        eur_apply = self.s.apply_claims({"partner_id": "P1", "currency": "EUR"})
        self.assertEqual(eur_apply["applied_cents"], 100)
        self.assertEqual(self.s._claim_dict(self.s.conn, "C_USD")["remaining_cents"], 0)


class PayoutTests(ServiceTestCase):
    def test_payout_allocates_pieces_in_ascending_number_order_and_withdraw_is_idempotent(self) -> None:
        self.s.register_partner({"partner_id": "P1"})
        self.s.create_contract({"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.s.register_receipt({"receipt_id": "R", "currency": "CNY", "amount_cents": 10000})
        self.s.register_delivery(
            {"delivery_id": "D", "receipt_id": "R", "contract_id": "C",
             "items": [
                 {"piece_no": 1, "amount_cents": 100},
                 {"piece_no": 2, "amount_cents": 100},
                 {"piece_no": 3, "amount_cents": 100},
             ]}
        )
        self.s.create_settlement({"voucher_id": "V", "target_currency": "USD", "rates": {"CNY": "1"}})

        payout = self.s.register_payout(
            {"payout_id": "PAY1", "partner_id": "P1", "currency": "USD", "amount_cents": 250}
        )
        self.assertEqual([(a["piece_no"], a["amount_cents"]) for a in payout["allocations"]],
                         [(1, 100), (2, 100), (3, 50)])
        voucher = self.s.voucher_reconciliation("V")
        self.assertEqual([l["remaining_cents"] for l in voucher["lines"]], [0, 0, 50])

        withdrawn = self.s.withdraw_payout("PAY1", {"reason": "simulated withdrawal"})
        self.assertEqual(withdrawn["status"], "withdrawn")
        self.assertEqual(withdrawn["withdrawn_cents"], 250)
        voucher = self.s.voucher_reconciliation("V")
        self.assertTrue(voucher["ok"], voucher["checks"])
        self.assertEqual([l["remaining_cents"] for l in voucher["lines"]], [100, 100, 100])
        self.assertTrue(all(a["reversed_cents"] == a["amount_cents"] for l in voucher["lines"] for a in l["applications"]))

        again = self.s.withdraw_payout("PAY1", {})
        self.assertTrue(again.get("replayed_withdrawal"))
        with self.s.lock:
            withdrawal_count = self.s.conn.execute("SELECT COUNT(*) AS c FROM payout_withdrawals").fetchone()["c"]
        self.assertEqual(withdrawal_count, 1)
        self.assertEqual(len(self.s.list_payouts()), 1)

    def test_payout_over_remaining_is_atomically_rejected(self) -> None:
        self.s.register_partner({"partner_id": "P1"})
        self.s.create_contract({"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.s.register_receipt({"receipt_id": "R", "currency": "CNY", "amount_cents": 1000})
        self.s.register_delivery(
            {"delivery_id": "D", "receipt_id": "R", "contract_id": "C",
             "items": [{"piece_no": 1, "amount_cents": 100}]}
        )
        self.s.create_settlement({"voucher_id": "V", "target_currency": "USD", "rates": {"CNY": "1"}})
        with self.assertRaises(ConflictError) as cm:
            self.s.register_payout({"payout_id": "PAY_BAD", "partner_id": "P1", "currency": "USD", "amount_cents": 101})
        self.assertEqual(cm.exception.code, "PAYOUT_EXCEEDS_PAYABLE")
        self.assertEqual(self.s.list_payouts(), [])
        self.assertEqual(self.s.voucher_reconciliation("V")["lines"][0]["remaining_cents"], 100)

    def test_idempotent_delivery_key_replays_same_result(self) -> None:
        self.s.register_partner({"partner_id": "P1"})
        self.s.create_contract({"contract_id": "C", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.s.register_receipt({"receipt_id": "R", "currency": "CNY", "amount_cents": 1000})
        payload = {
            "idempotency_key": "DELIVERY-KEY-1",
            "delivery_id": "D1",
            "receipt_id": "R",
            "contract_id": "C",
            "items": [{"piece_no": 1, "amount_cents": 100}],
        }
        first = self.s.register_delivery(payload)
        second = self.s.register_delivery(dict(payload))
        self.assertEqual(first["delivery_id"], second["delivery_id"])
        self.assertEqual(len(self.s.list_deliveries()), 1)
        self.assertEqual(self.s.get_receipt("R")["registered_consumed_cents"], 100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
