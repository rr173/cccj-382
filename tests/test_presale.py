"""Tests for pre-sale fulfillment on top of the clearing service.

Covers the deterministic acceptance-order / preference planner (including the
甲/乙 warehouse reassignment example), receipt quota sharing with direct
deliveries, arrivals and two-phase transfers, packing locks, unpacking,
atomic shipment registration into the existing delivery ledger, cancellation
semantics, return compatibility, restart persistence, HTTP routes and
concurrency linearization.

Run from the repository root::

    python3 -m unittest tests.test_presale -v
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

from clearing_coop.http_server import build_server  # noqa: E402
from clearing_coop.money import ApiError, ConflictError, NotFoundError  # noqa: E402
from clearing_coop.service import ClearingService  # noqa: E402


class PresaleServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "presale-test.db"
        self.s = ClearingService(str(self.db_path))

    def tearDown(self) -> None:
        self.s.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------------
    # Builders
    # ------------------------------------------------------------------

    def bootstrap(
        self,
        *,
        contract_id: str = "C1",
        edition_id: str = "ED1",
        receipt_id: str = "R1",
        amount: int = 100_000,
        currency: str = "CNY",
        ratios=None,
        warehouses=("E", "W"),
    ) -> None:
        self.s.register_partner({"partner_id": "P_A", "name": "合作方甲"})
        self.s.register_partner({"partner_id": "P_B", "name": "合作方乙"})
        if ratios is None:
            ratios = [{"partner_id": "P_A", "ratio": "1/2"},
                      {"partner_id": "P_B", "ratio": "1/2"}]
        self.s.create_contract({"contract_id": contract_id, "work_title": "预售画册",
                                "ratios": ratios})
        for wid in warehouses:
            self.s.register_warehouse({"warehouse_id": wid, "name": f"仓{wid}"})
        self.s.register_edition({"edition_id": edition_id, "contract_id": contract_id,
                                 "title": "版次一"})
        self.s.register_receipt({"receipt_id": receipt_id, "currency": currency,
                                 "amount_cents": amount})

    def arrive(self, warehouse: str, qty: int, edition: str = "ED1", arrival_id: str | None = None):
        return self.s.register_arrival({
            "arrival_id": arrival_id or f"ARR_{warehouse}_{edition}_{qty}_{len(self.s.list_stock()['arrivals'])}",
            "warehouse_id": warehouse, "edition_id": edition, "quantity": qty,
        })

    def order(self, pid: str, *, qty: int = 1, unit: int = 10_000,
              prefs=("E", "W"), receipt: str = "R1", edition: str = "ED1",
              contract: str | None = None, payload_extra: dict | None = None):
        body = {
            "presale_id": pid, "receipt_id": receipt, "edition_id": edition,
            "quantity": qty, "unit_amount_cents": unit,
            "warehouse_ids": list(prefs),
        }
        if contract is not None:
            body["contract_id"] = contract
        if payload_extra:
            body.update(payload_extra)
        return self.s.create_presale(body)

    def plan_by_id(self) -> dict[str, dict]:
        return {o["presale_id"]: o for o in self.s.fulfillment_plan()["orders"]}

    def pack(self, pid: str, box_id: str, warehouse: str, qty: int = 1):
        return self.s.create_box(pid, {"box_id": box_id, "warehouse_id": warehouse, "quantity": qty})

    def ship(self, box_id: str, piece_nos, **extra):
        body = {"piece_nos": list(piece_nos)}
        body.update(extra)
        return self.s.ship_box(box_id, body)

    def cancel(self, pid: str, cancel_id: str | None = None, reason: str = "test cancel"):
        body = {"reason": reason}
        if cancel_id:
            body["cancel_id"] = cancel_id
        return self.s.cancel_presale(pid, body)


class PlannerTests(PresaleServiceTestCase):
    def test_canonical_jia_yi_reassignment_matches_spec_example(self) -> None:
        self.bootstrap()
        self.arrive("E", 1, arrival_id="ARR_E1")
        self.arrive("W", 1, arrival_id="ARR_W1")
        self.order("JIA", qty=1, unit=10_000, prefs=("E", "W"))
        self.order("YI", qty=1, unit=10_000, prefs=("E",))

        plan = self.plan_by_id()
        self.assertEqual(
            plan["JIA"]["allocations"],
            [{"warehouse_id": "W", "planned_qty": 1}],
        )
        self.assertEqual(
            plan["YI"]["allocations"],
            [{"warehouse_id": "E", "planned_qty": 1}],
        )
        for pid in ("JIA", "YI"):
            view = plan[pid]
            self.assertEqual(view["shortage_qty"], 0)
            self.assertEqual(view["remaining_demand_qty"], 1)
            self.assertEqual(view["packed_qty"], 0)
            self.assertEqual(view["shipped_qty"], 0)
            self.assertEqual(view["planned_unpacked_qty"], 1)

        east = self.s.warehouse_fulfillment("E")
        east_work = {w["presale_id"]: w for w in east["work_orders"]}
        self.assertIn("YI", east_work)
        self.assertEqual(east_work["YI"]["planned_qty"], 1)
        self.assertNotIn("JIA", east_work)
        west = self.s.warehouse_fulfillment("W")
        west_work = {w["presale_id"]: w for w in west["work_orders"]}
        self.assertIn("JIA", west_work)
        self.assertEqual(west_work["JIA"]["planned_qty"], 1)

        global_plan = self.s.fulfillment_plan()
        self.assertEqual(global_plan["totals"]["shortage_qty"], 0)
        self.assertEqual(global_plan["totals"]["planned_unpacked_qty"], 2)

    def test_preference_tie_break_favours_earlier_order_first_choice(self) -> None:
        self.bootstrap()
        self.arrive("E", 1, arrival_id="ARR_E1")
        self.arrive("W", 1, arrival_id="ARR_W1")
        self.order("A", prefs=("E", "W"))
        self.order("B", prefs=("E", "W"))
        plan = self.plan_by_id()
        self.assertEqual(plan["A"]["allocations"], [{"warehouse_id": "E", "planned_qty": 1}])
        self.assertEqual(plan["B"]["allocations"], [{"warehouse_id": "W", "planned_qty": 1}])

    def test_earlier_order_quantity_protected_later_order_short(self) -> None:
        self.bootstrap(warehouses=("E", "W"))
        self.arrive("E", 1, arrival_id="ARR_E1")
        # W exists as a warehouse but has no stock.
        self.order("A", prefs=("E",))
        self.order("B", prefs=("E",))
        plan = self.plan_by_id()
        self.assertEqual(plan["A"]["allocations"], [{"warehouse_id": "E", "planned_qty": 1}])
        self.assertEqual(plan["A"]["shortage_qty"], 0)
        self.assertEqual(plan["B"]["allocations"], [])
        self.assertEqual(plan["B"]["shortage_qty"], 1)
        self.assertEqual(self.s.fulfillment_plan()["totals"]["shortage_qty"], 1)

    def test_replan_after_late_arrival_reassigns_earlier_warehouse(self) -> None:
        self.bootstrap()
        self.arrive("E", 1, arrival_id="ARR_E1")
        self.order("JIA", prefs=("E", "W"))
        self.order("YI", prefs=("E",))
        plan = self.plan_by_id()
        # Initially only East stock: earliest order takes East, YI is short.
        self.assertEqual(plan["JIA"]["allocations"], [{"warehouse_id": "E", "planned_qty": 1}])
        self.assertEqual(plan["YI"]["shortage_qty"], 1)

        self.arrive("W", 1, arrival_id="ARR_W2")
        plan = self.plan_by_id()
        # Quantities unchanged (both fully satisfied) but the earlier order's
        # warehouse is reassigned to leave the constrained warehouse for YI.
        self.assertEqual(plan["JIA"]["allocations"], [{"warehouse_id": "W", "planned_qty": 1}])
        self.assertEqual(plan["YI"]["allocations"], [{"warehouse_id": "E", "planned_qty": 1}])
        self.assertEqual(plan["JIA"]["shortage_qty"], 0)
        self.assertEqual(plan["YI"]["shortage_qty"], 0)

    def test_plan_filters_by_edition(self) -> None:
        self.bootstrap()
        self.s.register_edition({"edition_id": "ED2", "contract_id": "C1"})
        self.arrive("E", 2, edition="ED1", arrival_id="A1")
        self.arrive("E", 5, edition="ED2", arrival_id="A2")
        self.order("P1", edition="ED1", prefs=("E",), qty=2)
        self.order("P2", edition="ED2", prefs=("E",), qty=1)
        only_ed1 = self.s.fulfillment_plan(edition_id="ED1")
        self.assertEqual([o["presale_id"] for o in only_ed1["orders"]], ["P1"])
        self.assertEqual(only_ed1["orders"][0]["allocations"],
                         [{"warehouse_id": "E", "planned_qty": 2}])


class CapacityTests(PresaleServiceTestCase):
    def test_full_reservation_required_even_without_stock(self) -> None:
        self.bootstrap(amount=10_000)
        # No arrivals at all: the order cannot be fulfilled physically but the
        # full payment quota must still be reserved at acceptance.
        detail = self.order("PS1", qty=1, unit=10_000, prefs=("E", "W"))
        self.assertEqual(detail["reserved_cents"], 10_000)
        self.assertEqual(detail["receipt"]["available_to_reserve_cents"], 0)
        plan = self.plan_by_id()["PS1"]
        self.assertEqual(plan["shortage_qty"], 1)
        self.assertEqual(plan["planned_unpacked_qty"], 0)

        with self.assertRaises(ConflictError) as ctx:
            self.order("PS2", qty=1, unit=1, prefs=("E",))
        self.assertEqual(ctx.exception.code, "PRESALE_CAPACITY_EXCEEDED")
        self.assertEqual(ctx.exception.details["available_quota_cents"], 0)
        self.assertEqual(ctx.exception.details["presale_reserved_cents"], 10_000)

        with self.assertRaises(ConflictError) as ctx:
            self.s.register_delivery({
                "delivery_id": "D_DIRECT", "receipt_id": "R1", "contract_id": "C1",
                "items": [{"piece_no": 3001, "amount_cents": 1_000}],
            })
        self.assertEqual(ctx.exception.code, "RECEIPT_OVERACCEPT")
        self.assertEqual(ctx.exception.details["receipts"][0]["presale_reserved_cents"], 10_000)

        cancel = self.cancel("PS1", cancel_id="CAN1")
        self.assertEqual(cancel["status"], "cancelled")
        self.assertEqual(cancel["reserved_cents"], 0)
        self.assertEqual(cancel["cancel"]["released_reserved_cents"], 10_000)
        self.assertEqual(cancel["receipt"]["available_to_reserve_cents"], 10_000)

        # The quota is now usable by the existing direct delivery path.
        delivery = self.s.register_delivery({
            "delivery_id": "D_DIRECT", "receipt_id": "R1", "contract_id": "C1",
            "items": [{"piece_no": 3001, "amount_cents": 1_000}],
        })
        self.assertEqual(delivery["delivery_id"], "D_DIRECT")
        receipt = self.s.get_receipt("R1")
        self.assertEqual(receipt["registered_consumed_cents"], 1_000)
        self.assertEqual(receipt["presale_reserved_cents"], 0)

        # Duplicate cancel is a no-op replay.
        again = self.cancel("PS1", cancel_id="CAN1")
        self.assertTrue(again.get("replayed_cancel"))
        with self.s.lock:
            count = self.s.conn.execute(
                "SELECT COUNT(*) AS c FROM presale_cancels WHERE presale_id='PS1'").fetchone()["c"]
        self.assertEqual(count, 1)

    def test_one_receipt_supports_many_presales_and_direct_deliveries(self) -> None:
        self.bootstrap(amount=30_000)
        self.order("PS1", qty=1, unit=15_000, prefs=("E",))
        self.order("PS2", qty=1, unit=15_000, prefs=("W",))
        receipt = self.s.get_receipt("R1")
        self.assertEqual(receipt["presale_reserved_cents"], 30_000)
        self.assertEqual(receipt["available_to_reserve_cents"], 0)

        with self.assertRaises(ConflictError) as ctx:
            self.order("PS3", qty=1, unit=1, prefs=("E",))
        self.assertEqual(ctx.exception.code, "PRESALE_CAPACITY_EXCEEDED")
        with self.assertRaises(ConflictError):
            self.s.register_delivery({
                "delivery_id": "D_X", "receipt_id": "R1", "contract_id": "C1",
                "items": [{"piece_no": 3002, "amount_cents": 100}],
            })

        # Cancel one order frees exactly its reservation.
        self.cancel("PS2", cancel_id="CAN_PS2")
        receipt = self.s.get_receipt("R1")
        self.assertEqual(receipt["presale_reserved_cents"], 15_000)
        self.assertEqual(receipt["available_to_reserve_cents"], 15_000)

        # A direct delivery can consume the freed quota.
        self.s.register_delivery({
            "delivery_id": "D_DIRECT", "receipt_id": "R1", "contract_id": "C1",
            "items": [{"piece_no": 3003, "amount_cents": 15_000}],
        })
        receipt = self.s.get_receipt("R1")
        self.assertEqual(receipt["registered_consumed_cents"], 15_000)
        self.assertEqual(receipt["presale_reserved_cents"], 15_000)
        self.assertEqual(receipt["available_to_reserve_cents"], 0)
        with self.assertRaises(ConflictError):
            self.s.register_delivery({
                "delivery_id": "D_X2", "receipt_id": "R1", "contract_id": "C1",
                "items": [{"piece_no": 3004, "amount_cents": 1}],
            })

    def test_shipment_converts_reservation_into_delivery_consumption(self) -> None:
        self.bootstrap(amount=100_000)
        self.arrive("E", 2, arrival_id="ARR_E2")
        self.order("PS1", qty=2, unit=4_000, prefs=("E",))
        self.pack("PS1", "BOX1", "E", qty=2)
        detail = self.ship("BOX1", [4101, 4102])
        self.assertEqual(detail["shipped_qty"], 2)
        self.assertEqual(detail["reserved_cents"], 0)
        receipt = detail["receipt"]
        self.assertEqual(receipt["historical_consumed_cents"], 8_000)
        self.assertEqual(receipt["presale_reserved_cents_all_orders"], 0)
        self.assertEqual(receipt["available_quota_cents"], 92_000)
        # The shipped copies are real pieces in the existing ledger.
        recon = self.s.piece_reconciliation(4101)
        self.assertEqual(recon["piece"]["amount_cents"], 4_000)
        self.assertEqual(recon["piece"]["receipt_id"], "R1")
        self.assertTrue(recon["ok"])


class StockMovementTests(PresaleServiceTestCase):
    def test_arrival_registration_is_idempotent_and_upserts_stock(self) -> None:
        self.bootstrap()
        first = self.s.register_arrival({
            "arrival_id": "ARR_DUP", "warehouse_id": "E", "edition_id": "ED1", "quantity": 3})
        self.assertFalse(first["replayed"])
        second = self.s.register_arrival({
            "arrival_id": "ARR_DUP", "warehouse_id": "E", "edition_id": "ED1", "quantity": 3})
        self.assertTrue(second["replayed"])
        stock = self.s.list_stock()
        e_stock = next(x for x in stock["stock"] if x["warehouse_id"] == "E" and x["edition_id"] == "ED1")
        self.assertEqual(e_stock["available_qty"], 3)
        self.assertEqual(len(stock["arrivals"]), 1)

        with self.assertRaises(ConflictError) as ctx:
            self.s.register_arrival({
                "arrival_id": "ARR_DUP", "warehouse_id": "E", "edition_id": "ED1", "quantity": 4})
        self.assertEqual(ctx.exception.code, "ARRIVAL_ID_CONFLICT")
        with self.assertRaises(NotFoundError):
            self.s.register_arrival({
                "arrival_id": "ARR_X", "warehouse_id": "NOPE", "edition_id": "ED1", "quantity": 1})

    def test_transfer_dispatch_leaves_neither_warehouse_then_arrive_counts(self) -> None:
        self.bootstrap()
        self.arrive("E", 3, arrival_id="ARR_E3")
        dispatched = self.s.create_transfer({
            "transfer_id": "TR1", "edition_id": "ED1",
            "from_warehouse_id": "E", "to_warehouse_id": "W", "quantity": 2})
        self.assertEqual(dispatched["transfer"]["status"], "in_transit")
        self.assertEqual(dispatched["source_stock"]["available_qty"], 1)
        self.assertEqual(dispatched["destination_stock"]["available_qty"], 0)
        stock_view = self.s.list_stock()
        on_hand = sum(x["available_qty"] for x in stock_view["stock"])
        self.assertEqual(on_hand, 1)  # 2 copies belong to no warehouse yet
        self.assertEqual(stock_view["in_transit_quantity"], 2)

        # Re-dispatching the same transfer id replays without another deduction.
        replay = self.s.create_transfer({
            "transfer_id": "TR1", "edition_id": "ED1",
            "from_warehouse_id": "E", "to_warehouse_id": "W", "quantity": 2})
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 1)

        arrived = self.s.arrive_transfer("TR1", {})
        self.assertFalse(arrived["replayed"])
        self.assertEqual(arrived["transfer"]["status"], "arrived")
        self.assertEqual(arrived["destination_stock"]["available_qty"], 2)
        self.assertEqual(self.s.list_stock()["in_transit_quantity"], 0)

        # Duplicate arrival confirmation never counts twice.
        again = self.s.arrive_transfer("TR1", {})
        self.assertTrue(again["replayed"])
        self.assertEqual(again["destination_stock"]["available_qty"], 2)
        transfers = self.s.list_stock()["transfers"]
        self.assertEqual(len(transfers), 1)

        with self.assertRaises(ConflictError) as ctx:
            self.s.create_transfer({
                "transfer_id": "TR_BIG", "edition_id": "ED1",
                "from_warehouse_id": "E", "to_warehouse_id": "W", "quantity": 5})
        self.assertEqual(ctx.exception.code, "STOCK_INSUFFICIENT")
        with self.assertRaises(ApiError) as ctx:
            self.s.create_transfer({
                "transfer_id": "TR_SAME", "edition_id": "ED1",
                "from_warehouse_id": "E", "to_warehouse_id": "E", "quantity": 1})
        self.assertEqual(ctx.exception.code, "TRANSFER_SAME_WAREHOUSE")
        with self.assertRaises(NotFoundError):
            self.s.arrive_transfer("TR_MISSING", {})

    def test_transfer_cannot_take_packed_stock(self) -> None:
        self.bootstrap()
        self.arrive("E", 1, arrival_id="ARR_E1")
        self.order("PS1", prefs=("E",))
        self.pack("PS1", "BOX1", "E", 1)
        e = self.s._stock_row_conn(self.s.conn, "E", "ED1")
        self.assertEqual(e["available_qty"], 0)
        with self.assertRaises(ConflictError) as ctx:
            self.s.create_transfer({
                "transfer_id": "TR2", "edition_id": "ED1",
                "from_warehouse_id": "E", "to_warehouse_id": "W", "quantity": 1})
        self.assertEqual(ctx.exception.code, "STOCK_INSUFFICIENT")


class BoxLifecycleTests(PresaleServiceTestCase):
    def test_pack_only_uses_current_plan_quantity(self) -> None:
        self.bootstrap()
        self.arrive("E", 1, arrival_id="ARR_E1")
        self.arrive("W", 1, arrival_id="ARR_W1")
        self.order("JIA", prefs=("E", "W"))
        self.order("YI", prefs=("E",))

        # JIA's current plan assigns it to W, never E.
        with self.assertRaises(ConflictError) as ctx:
            self.pack("JIA", "BOX_BAD_E", "E", 1)
        self.assertEqual(ctx.exception.code, "BOX_QTY_EXCEEDS_PLAN")
        self.assertEqual(ctx.exception.details["planned_qty"], 0)

        packed = self.pack("JIA", "BOX_J", "W", 1)
        self.assertEqual(packed["last_box_id"], "BOX_J")
        box = next(b for b in packed["boxes"] if b["box_id"] == "BOX_J")
        self.assertEqual(box["status"], "packed")
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "W", "ED1")["available_qty"], 0)

        # The unpacked demand is now zero for JIA: a second box is rejected.
        with self.assertRaises(ConflictError) as ctx:
            self.pack("JIA", "BOX_J2", "W", 1)
        self.assertEqual(ctx.exception.code, "BOX_QTY_EXCEEDS_PLAN")

        # YI can still pack its planned East copy.
        self.pack("YI", "BOX_Y", "E", 1)
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 0)

        # A warehouse outside the preference list is rejected.
        self.s.register_warehouse({"warehouse_id": "X", "name": "新仓"})
        with self.assertRaises(Exception) as ctx:
            self.pack("YI", "BOX_X", "X", 1)
        self.assertEqual(ctx.exception.code, "WAREHOUSE_NOT_ALLOWED")

    def test_partial_pack_shrinks_next_plan_allocation(self) -> None:
        self.bootstrap()
        self.arrive("E", 3, arrival_id="ARR_E3")
        self.order("PS1", qty=3, unit=100, prefs=("E",))
        self.pack("PS1", "BOX1", "E", 1)
        plan = self.plan_by_id()["PS1"]
        self.assertEqual(plan["packed_qty"], 1)
        self.assertEqual(plan["unpacked_demand_qty"], 2)
        self.assertEqual(plan["allocations"], [{"warehouse_id": "E", "planned_qty": 2}])
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 2)
        self.pack("PS1", "BOX2", "E", 2)
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 0)

    def test_unpack_returns_stock_and_replans_idempotently(self) -> None:
        self.bootstrap()
        self.arrive("E", 1, arrival_id="ARR_E1")
        self.arrive("W", 1, arrival_id="ARR_W1")
        self.order("JIA", prefs=("E", "W"))
        self.order("YI", prefs=("E",))
        self.pack("JIA", "BOX_J", "W", 1)
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "W", "ED1")["available_qty"], 0)

        unpacked = self.s.unpack_box("BOX_J", {})
        self.assertEqual(unpacked["last_unpacked_box_id"], "BOX_J")
        box = self.s.get_box("BOX_J")
        self.assertEqual(box["status"], "unpacked")
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "W", "ED1")["available_qty"], 1)
        self.assertEqual(self.plan_by_id()["JIA"]["allocations"],
                         [{"warehouse_id": "W", "planned_qty": 1}])

        again = self.s.unpack_box("BOX_J", {})
        self.assertTrue(again.get("replayed_unpack"))
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "W", "ED1")["available_qty"], 1)

    def test_shipped_box_cannot_be_unpacked(self) -> None:
        self.bootstrap()
        self.arrive("E", 1, arrival_id="ARR_E1")
        self.order("PS1", prefs=("E",))
        self.pack("PS1", "BOX1", "E", 1)
        self.ship("BOX1", [5001])
        with self.assertRaises(ConflictError) as ctx:
            self.s.unpack_box("BOX1", {})
        self.assertEqual(ctx.exception.code, "BOX_ALREADY_SHIPPED")

    def test_duplicate_box_id_replays(self) -> None:
        self.bootstrap()
        self.arrive("E", 1, arrival_id="ARR_E1")
        self.order("PS1", prefs=("E",))
        first = self.pack("PS1", "BOX_DUP", "E", 1)
        second = self.pack("PS1", "BOX_DUP", "E", 1)
        self.assertTrue(second.get("replayed_box"))
        with self.s.lock:
            count = self.s.conn.execute(
                "SELECT COUNT(*) AS c FROM presale_boxes WHERE box_id='BOX_DUP'").fetchone()["c"]
        self.assertEqual(count, 1)
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 0)
        with self.assertRaises(ConflictError) as ctx:
            self.pack("PS1", "BOX_DUP", "W", 1)
        self.assertEqual(ctx.exception.code, "BOX_ID_CONFLICT")


class ShipmentTests(PresaleServiceTestCase):
    def test_ship_registers_delivery_using_contract_ratios_at_ship_time(self) -> None:
        self.bootstrap(ratios=[{"partner_id": "P_A", "ratio": "1/2"},
                               {"partner_id": "P_B", "ratio": "1/2"}])
        self.arrive("E", 1, arrival_id="ARR_E1")
        self.order("PS1", qty=1, unit=10_000, prefs=("E",))
        self.pack("PS1", "BOX1", "E", 1)

        # Change the contract proportions after acceptance but before shipment;
        # the shipment must snapshot the ratios in force at ship time.
        self.s.update_contract_ratios("C1", {"ratios": [
            {"partner_id": "P_A", "ratio": "1/3"},
            {"partner_id": "P_B", "ratio": "2/3"},
        ]})
        result = self.ship("BOX1", [7001])
        self.assertEqual(result["last_delivery_id"], result["boxes"][0]["shipment"]["delivery_id"])
        box = self.s.get_box("BOX1")
        self.assertEqual(box["status"], "shipped")
        self.assertEqual(box["shipment"]["piece_nos"], [7001])
        delivery = self.s.get_delivery(box["shipment"]["delivery_id"])
        snapshot = {r["partner_id"]: r["ratio"] for r in delivery["ratio_snapshot"]}
        self.assertEqual(snapshot["P_A"]["exact"], "1/3")
        self.assertEqual(snapshot["P_B"]["exact"], "2/3")

        voucher = self.s.create_settlement({
            "voucher_id": "V_PS", "target_currency": "USD",
            "rates": {"CNY": "1"}, "piece_nos": [7001],
        })
        self.assertTrue(voucher["ok"], voucher["checks"])
        by_partner = {l["partner_id"]: l["allocated_cents"] for l in voucher["lines"]}
        # 10000 * 1/3 -> floor 3333 (+ no award; remainder 1/3);
        # 10000 * 2/3 -> floor 6666 + the single rounding cent (remainder 2/3).
        self.assertEqual(by_partner["P_A"], 3333)
        self.assertEqual(by_partner["P_B"], 6667)

    def test_ship_validation_failures_leave_no_partial_effect(self) -> None:
        self.bootstrap(amount=100_000)
        self.arrive("E", 2, arrival_id="ARR_E2")
        self.order("PS1", qty=2, unit=1_000, prefs=("E",))
        self.pack("PS1", "BOX1", "E", 2)

        # Wrong piece count.
        with self.assertRaises(Exception) as ctx:
            self.ship("BOX1", [8001])
        self.assertEqual(ctx.exception.code, "PIECE_COUNT_MISMATCH")
        self.assertEqual(self.s.get_box("BOX1")["status"], "packed")

        # Duplicate numbers inside the submission.
        with self.assertRaises(ConflictError) as ctx:
            self.ship("BOX1", [8001, 8001])
        self.assertEqual(ctx.exception.code, "DUPLICATE_PIECE_NO")

        # A globally already-claimed piece number.
        self.s.register_delivery({
            "delivery_id": "D_PRE", "receipt_id": "R1", "contract_id": "C1",
            "items": [{"piece_no": 8002, "amount_cents": 1_000}],
        })
        with self.assertRaises(ConflictError) as ctx:
            self.ship("BOX1", [8001, 8002])
        self.assertEqual(ctx.exception.code, "PIECE_ALREADY_CLAIMED")

        # Nothing was partially registered and the box is still packable.
        with self.s.lock:
            self.assertEqual(self.s.conn.execute(
                "SELECT COUNT(*) AS c FROM presale_shipments WHERE box_id='BOX1'").fetchone()["c"], 0)
            self.assertIsNone(self.s.conn.execute(
                "SELECT piece_no FROM pieces WHERE piece_no=8001").fetchone())
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 0)

        # A valid confirmation now succeeds atomically.
        result = self.ship("BOX1", [8001, 8003])
        self.assertEqual(result["shipped_qty"], 2)
        box = self.s.get_box("BOX1")
        self.assertEqual(box["status"], "shipped")
        self.assertEqual(box["shipment"]["piece_nos"], [8001, 8003])
        self.assertEqual(self.s.piece_reconciliation(8001)["piece"]["amount_cents"], 1_000)
        self.assertEqual(self.s.piece_reconciliation(8003)["piece"]["amount_cents"], 1_000)

        # Repeating the confirmation cannot register the pieces twice.
        replay = self.ship("BOX1", [8001, 8003])
        self.assertTrue(replay.get("replayed_shipment"))
        with self.s.lock:
            self.assertEqual(self.s.conn.execute(
                "SELECT COUNT(*) AS c FROM presale_shipments WHERE box_id='BOX1'").fetchone()["c"], 1)
            self.assertEqual(self.s.conn.execute(
                "SELECT COUNT(*) AS c FROM pieces WHERE delivery_id = "
                "(SELECT delivery_id FROM presale_shipments WHERE box_id='BOX1')").fetchone()["c"], 2)

    def test_ship_unknown_box_404(self) -> None:
        with self.assertRaises(NotFoundError):
            self.ship("BOX_GHOST", [1])


class CancellationTests(PresaleServiceTestCase):
    def test_cancel_releases_unshipped_quota_and_box_stock_keeps_shipped(self) -> None:
        self.bootstrap(amount=100_000)
        self.arrive("E", 3, arrival_id="ARR_E3")
        self.order("PS1", qty=3, unit=10_000, prefs=("E",))
        self.pack("PS1", "BOX_SHIP", "E", 1)
        self.ship("BOX_SHIP", [9001])
        # Two copies remain demand; pack them into a second box.
        self.pack("PS1", "BOX_CANCEL", "E", 2)
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 0)

        result = self.cancel("PS1", cancel_id="CAN1", reason="customer cancelled pre-sale")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["shipped_qty"], 1)
        self.assertEqual(result["reserved_cents"], 0)
        self.assertEqual(result["cancel"]["released_reserved_cents"], 20_000)
        self.assertEqual(result["cancel"]["released_box_qty"], 2)
        self.assertEqual(result["cancel"]["cancelled_box_count"], 1)

        boxes = {b["box_id"]: b for b in result["boxes"]}
        self.assertEqual(boxes["BOX_CANCEL"]["status"], "cancelled")
        self.assertEqual(boxes["BOX_SHIP"]["status"], "shipped")
        self.assertEqual(boxes["BOX_SHIP"]["shipment"]["piece_nos"], [9001])

        # The cancelled box's copies return to the warehouse; the shipped copy
        # is not restored.
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 2)
        # The shipped album remains a real delivered piece traceable to the
        # original receipt.
        recon = self.s.piece_reconciliation(9001)
        self.assertEqual(recon["piece"]["status"], "delivered")
        self.assertEqual(recon["piece"]["receipt_id"], "R1")
        self.assertEqual(result["receipt"]["historical_consumed_cents"], 10_000)
        self.assertEqual(result["receipt"]["available_quota_cents"], 90_000)

        # The freed quota supports a direct delivery of exactly the remaining
        # receipt balance after the shipped piece.
        self.s.register_delivery({
            "delivery_id": "D_AFTER_CANCEL", "receipt_id": "R1", "contract_id": "C1",
            "items": [{"piece_no": 9099, "amount_cents": 90_000}],
        })

        # Duplicate cancellation is idempotent and does not return stock twice.
        again = self.cancel("PS1", cancel_id="CAN1")
        self.assertTrue(again.get("replayed_cancel"))
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 2)
        with self.s.lock:
            self.assertEqual(self.s.conn.execute(
                "SELECT COUNT(*) AS c FROM presale_cancels").fetchone()["c"], 1)

        # No further packing on a cancelled order; its released box cannot unpack.
        with self.assertRaises(ConflictError) as ctx:
            self.pack("PS1", "BOX_LATE", "E", 1)
        self.assertEqual(ctx.exception.code, "PRESALE_CANCELLED")
        with self.assertRaises(ConflictError) as ctx:
            self.s.unpack_box("BOX_CANCEL", {})
        self.assertEqual(ctx.exception.code, "BOX_CANCELLED")

    def test_cancel_with_single_full_box_returns_all_stock(self) -> None:
        self.bootstrap()
        self.arrive("E", 2, arrival_id="ARR_E2")
        self.order("PS1", qty=2, unit=500, prefs=("E",))
        self.pack("PS1", "BOX1", "E", 2)
        result = self.cancel("PS1", cancel_id="CAN2")
        self.assertEqual(result["cancel"]["released_reserved_cents"], 1_000)
        self.assertEqual(result["cancel"]["released_box_qty"], 2)
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 2)


class ReturnCompatibilityTests(PresaleServiceTestCase):
    def test_return_of_shipped_presale_piece_uses_existing_flow(self) -> None:
        self.bootstrap(ratios=[{"partner_id": "P_A", "ratio": "1"}])
        self.arrive("E", 1, arrival_id="ARR_E1")
        self.arrive("W", 1, arrival_id="ARR_W1")

        # Post-settlement return of a shipped pre-sale piece.
        self.order("PS1", unit=10_000, prefs=("E",))
        self.pack("PS1", "BOX1", "E", 1)
        self.ship("BOX1", [6001])
        self.s.create_settlement({
            "voucher_id": "V1", "target_currency": "USD",
            "rates": {"CNY": "1"}, "piece_nos": [6001],
        })
        returned = self.s.return_piece(6001, {"return_id": "RET_PS_6001"})
        self.assertEqual(returned["piece"]["status"], "refunded")
        self.assertTrue(returned["ok"])
        # Existing return business does not restock the warehouse or restore
        # the pre-sale reservation.
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "E", "ED1")["available_qty"], 0)
        detail = self.s.get_presale("PS1")
        self.assertEqual(detail["reserved_cents"], 0)
        self.assertEqual(detail["status"], "active")
        self.assertEqual(detail["boxes"][0]["status"], "shipped")

        # Pre-settlement return of another shipped piece follows the existing
        # pre_settlement cancellation branch.
        self.order("PS2", unit=2_000, prefs=("W",))
        self.pack("PS2", "BOX2", "W", 1)
        self.ship("BOX2", [6002])
        pre_return = self.s.return_piece(6002, {"return_id": "RET_PS_6002"})
        self.assertEqual(pre_return["piece"]["status"], "cancelled_pre")
        self.assertEqual(self.s._stock_row_conn(self.s.conn, "W", "ED1")["available_qty"], 0)
        self.assertEqual(self.s.get_presale("PS2")["reserved_cents"], 0)


class EditionMappingTests(PresaleServiceTestCase):
    def test_edition_maps_to_exactly_one_contract(self) -> None:
        self.bootstrap()
        self.s.register_partner({"partner_id": "P_C", "name": "丙"})
        self.s.create_contract({"contract_id": "C2", "ratios": [{"partner_id": "P_C", "ratio": "1"}]})
        self.s.register_edition({"edition_id": "EDX", "contract_id": "C1"})
        # Re-registering the same binding is a replay.
        again = self.s.register_edition({"edition_id": "EDX", "contract_id": "C1"})
        self.assertTrue(again.get("replayed"))
        with self.assertRaises(ConflictError) as ctx:
            self.s.register_edition({"edition_id": "EDX", "contract_id": "C2"})
        self.assertEqual(ctx.exception.code, "EDITION_CONTRACT_MISMATCH")
        with self.assertRaises(ConflictError) as ctx:
            self.order("PSX", edition="EDX", contract="C2", prefs=("E",))
        self.assertEqual(ctx.exception.code, "PRESALE_CONTRACT_MISMATCH")
        with self.assertRaises(NotFoundError):
            self.order("PSY", edition="ED_MISSING", prefs=("E",))


class RestartTests(PresaleServiceTestCase):
    def test_state_survives_restart_and_replays(self) -> None:
        self.bootstrap()
        self.arrive("E", 1, arrival_id="ARR_PERSIST")
        self.order("PS_PERSIST", unit=10_000, prefs=("E",))
        self.pack("PS_PERSIST", "BOX_PERSIST", "E", 1)
        self.ship("BOX_PERSIST", [4242])
        db_path = str(self.db_path)
        self.s.close()

        reopened = ClearingService(db_path)
        try:
            detail = reopened.get_presale("PS_PERSIST")
            self.assertEqual(detail["status"], "active")
            self.assertEqual(detail["shipped_qty"], 1)
            box = detail["boxes"][0]
            self.assertEqual(box["status"], "shipped")
            self.assertEqual(box["shipment"]["piece_nos"], [4242])
            self.assertEqual(reopened.piece_reconciliation(4242)["piece"]["piece_no"], 4242)
            plan = reopened.fulfillment_plan()
            self.assertEqual(plan["totals"]["shipped_qty"], 1)
            # Business-id replays still work after restart.
            arrival_replay = reopened.register_arrival({
                "arrival_id": "ARR_PERSIST", "warehouse_id": "E",
                "edition_id": "ED1", "quantity": 1})
            self.assertTrue(arrival_replay["replayed"])
            self.assertEqual(
                reopened._stock_row_conn(reopened.conn, "E", "ED1")["available_qty"], 0)
            ship_replay = reopened.ship_box("BOX_PERSIST", {"piece_nos": [4242]})
            self.assertTrue(ship_replay.get("replayed_shipment"))
        finally:
            reopened.close()


class InvariantTests(PresaleServiceTestCase):
    def assert_stock_conservation(self, edition: str = "ED1") -> None:
        with self.s.lock:
            conn = self.s.conn
            arrived = int(conn.execute(
                "SELECT COALESCE(SUM(quantity),0) FROM stock_arrivals WHERE edition_id=?",
                (edition,)).fetchone()[0])
            available = int(conn.execute(
                "SELECT COALESCE(SUM(available_qty),0) FROM warehouse_stock WHERE edition_id=?",
                (edition,)).fetchone()[0])
            in_transit = int(conn.execute(
                "SELECT COALESCE(SUM(quantity),0) FROM stock_transfers "
                "WHERE edition_id=? AND status='in_transit'", (edition,)).fetchone()[0])
            packed = int(conn.execute(
                "SELECT COALESCE(SUM(quantity),0) FROM presale_boxes "
                "WHERE edition_id=? AND status='packed'", (edition,)).fetchone()[0])
            shipped = int(conn.execute(
                "SELECT COALESCE(SUM(quantity),0) FROM presale_boxes "
                "WHERE edition_id=? AND status='shipped'", (edition,)).fetchone()[0])
        self.assertEqual(arrived, available + in_transit + packed + shipped,
                         {"arrived": arrived, "available": available, "in_transit": in_transit,
                          "packed": packed, "shipped": shipped})

    def test_stock_conservation_holds_through_mixed_movements(self) -> None:
        self.bootstrap(warehouses=("E", "W", "X"))
        self.arrive("E", 5, arrival_id="A_E5")
        self.arrive("W", 3, arrival_id="A_W3")
        self.arrive("X", 2, arrival_id="A_X2")
        self.assert_stock_conservation()

        self.s.create_transfer({"transfer_id": "T1", "edition_id": "ED1",
                               "from_warehouse_id": "E", "to_warehouse_id": "W", "quantity": 2})
        self.assert_stock_conservation()  # 2 copies now in transit

        self.order("O1", qty=3, unit=100, prefs=("E",))
        self.pack("O1", "BOX_O1", "E", 3)
        self.assert_stock_conservation()
        self.ship("BOX_O1", [5001, 5002, 5003])
        self.assert_stock_conservation()

        self.order("O2", qty=2, unit=100, prefs=("W", "E"))
        self.pack("O2", "BOX_O2", "W", 2)
        self.assert_stock_conservation()
        self.s.unpack_box("BOX_O2", {})
        self.assert_stock_conservation()  # copies returned to W available
        # O2's unpacked demand would re-enter the plan; cancel it so the rest
        # of the conservation sequence focuses on O3 (no packed box to release).
        self.cancel("O2", cancel_id="CAN_O2")
        self.assert_stock_conservation()

        self.s.arrive_transfer("T1", {})
        self.assert_stock_conservation()  # in-transit -> W available

        self.order("O3", qty=4, unit=100, prefs=("W",))
        self.pack("O3", "BOX_O3", "W", 4)
        self.assert_stock_conservation()
        self.cancel("O3", cancel_id="CAN_O3")
        self.assert_stock_conservation()  # cancelled box stock returned

        # Leave one transfer in transit at the end.
        self.s.create_transfer({"transfer_id": "T2", "edition_id": "ED1",
                               "from_warehouse_id": "X", "to_warehouse_id": "E", "quantity": 1})
        self.assert_stock_conservation()
        final_stock = self.s.list_stock()
        by_wh = {(x["warehouse_id"]): x["available_qty"] for x in final_stock["stock"]}
        self.assertEqual(by_wh["E"], 0)   # 5 - 2 transferred out - 3 packed/shipped
        self.assertEqual(by_wh["W"], 5)   # 3 arrived + 2 transfer arrived (pack/unpack net zero)
        self.assertEqual(by_wh["X"], 1)   # 2 - 1 in transit out
        self.assertEqual(final_stock["in_transit_quantity"], 1)

    def assert_receipt_quota_invariant(self, receipt_id: str = "R1") -> None:
        with self.s.lock:
            amount = int(self.s.conn.execute(
                "SELECT amount_cents FROM receipts WHERE receipt_id=?", (receipt_id,)).fetchone()[0])
            consumed = int(self.s.conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) FROM pieces WHERE receipt_id=?",
                (receipt_id,)).fetchone()[0])
            reserved = int(self.s.conn.execute(
                "SELECT COALESCE(SUM(reserved_cents),0) FROM presale_orders "
                "WHERE receipt_id=? AND status='active'", (receipt_id,)).fetchone()[0])
        self.assertLessEqual(consumed + reserved, amount,
                             {"amount": amount, "consumed": consumed, "reserved": reserved})

    def test_receipt_quota_invariant_through_mixed_sales(self) -> None:
        self.bootstrap(amount=100_000)
        self.arrive("E", 10, arrival_id="A_E10")
        self.order("A", qty=4, unit=10_000, prefs=("E",))
        self.order("B", qty=3, unit=10_000, prefs=("E",))
        self.assert_receipt_quota_invariant()  # reserved 70000

        self.s.register_delivery({
            "delivery_id": "D1", "receipt_id": "R1", "contract_id": "C1",
            "items": [{"piece_no": 7001, "amount_cents": 20_000}]})
        self.assert_receipt_quota_invariant()  # consumed 20000 + reserved 70000 = 90000

        self.pack("A", "BOX_A", "E", 4)
        self.ship("BOX_A", [7101, 7102, 7103, 7104])
        self.assert_receipt_quota_invariant()  # consumed 60000 + B reserved 30000 = 90000

        self.cancel("B", cancel_id="CAN_B")
        self.assert_receipt_quota_invariant()  # consumed 60000 + reserved 0

        self.s.register_delivery({
            "delivery_id": "D2", "receipt_id": "R1", "contract_id": "C1",
            "items": [{"piece_no": 7002, "amount_cents": 40_000}]})
        self.assert_receipt_quota_invariant()  # exactly 100000

        with self.assertRaises(ConflictError):
            self.s.register_delivery({
                "delivery_id": "D3", "receipt_id": "R1", "contract_id": "C1",
                "items": [{"piece_no": 7003, "amount_cents": 1}]})
        self.assert_receipt_quota_invariant()


class PresaleHttpTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "http-presale.db"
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

    def bootstrap_http(self) -> None:
        self.request("POST", "/api/partners", {"partner_id": "P1", "name": "甲"})
        self.request("POST", "/api/contracts",
                     {"contract_id": "C1", "ratios": [{"partner_id": "P1", "ratio": "1"}]})
        self.request("POST", "/api/warehouses", {"warehouse_id": "E", "name": "东仓"})
        self.request("POST", "/api/warehouses", {"warehouse_id": "W", "name": "西仓"})
        self.request("POST", "/api/editions", {"edition_id": "ED1", "contract_id": "C1"})
        self.request("POST", "/api/receipts",
                     {"receipt_id": "R1", "currency": "CNY", "amount_cents": 100_000})
        self.request("POST", "/api/stock/arrivals",
                     {"arrival_id": "A_E", "warehouse_id": "E", "edition_id": "ED1", "quantity": 1})
        self.request("POST", "/api/stock/arrivals",
                     {"arrival_id": "A_W", "warehouse_id": "W", "edition_id": "ED1", "quantity": 1})


class PresaleHttpApiTests(PresaleHttpTestCase):
    def test_http_full_flow_and_trace_queries(self) -> None:
        self.bootstrap_http()
        _, root = self.request("GET", "/")
        self.assertIn("POST /api/presales", root["primary_routes"])

        _, jia = self.request("POST", "/api/presales", {
            "presale_id": "JIA", "receipt_id": "R1", "edition_id": "ED1",
            "quantity": 1, "unit_amount_cents": 10_000, "warehouse_ids": ["E", "W"]})
        self.assertEqual(jia["presale_id"], "JIA")
        _, yi = self.request("POST", "/api/presales", {
            "presale_id": "YI", "receipt_id": "R1", "edition_id": "ED1",
            "quantity": 1, "unit_amount_cents": 10_000, "warehouse_ids": ["E"]})
        self.assertEqual(yi["plan"]["allocations"], [{"warehouse_id": "E", "planned_qty": 1}])

        _, plan = self.request("GET", "/api/fulfillment/plan")
        by_id = {o["presale_id"]: o for o in plan["orders"]}
        self.assertEqual(by_id["JIA"]["allocations"], [{"warehouse_id": "W", "planned_qty": 1}])
        self.assertEqual(by_id["YI"]["allocations"], [{"warehouse_id": "E", "planned_qty": 1}])

        _, work_w = self.request("GET", "/api/warehouses/W/fulfillment")
        self.assertEqual([w["presale_id"] for w in work_w["work_orders"]], ["JIA"])

        _, packed = self.request("POST", "/api/presales/JIA/boxes",
                                 {"box_id": "BOX_J", "warehouse_id": "W", "quantity": 1})
        self.assertEqual(packed["last_box_id"], "BOX_J")
        _, box_view = self.request("GET", "/api/boxes/BOX_J")
        self.assertEqual(box_view["status"], "packed")

        _, shipped = self.request("POST", "/api/boxes/BOX_J/ship", {"piece_nos": [7777]})
        self.assertEqual(shipped["last_shipment_id"], shipped["boxes"][0]["shipment"]["shipment_id"])

        # Per-presale trace: boxes, shipped pieces and the original receipt.
        _, detail = self.request("GET", "/api/presales/JIA")
        self.assertEqual(detail["receipt"]["receipt_id"], "R1")
        self.assertEqual(detail["boxes"][0]["status"], "shipped")
        self.assertEqual(detail["boxes"][0]["shipment"]["piece_nos"], [7777])
        self.assertEqual(detail["boxes"][0]["shipment"]["pieces"][0]["piece_no"], 7777)
        self.assertEqual(detail["boxes"][0]["shipment"]["pieces"][0]["amount_cents"], 10_000)

        # The shipped piece is visible through the existing reconciliation API.
        _, piece_view = self.request("GET", "/api/reconciliation/pieces/7777")
        self.assertTrue(piece_view["ok"])

        # Unpack route works for a fresh box; cancel route and replay.
        self.request("POST", "/api/presales/YI/boxes",
                     {"box_id": "BOX_Y", "warehouse_id": "E", "quantity": 1})
        _, unpacked = self.request("POST", "/api/boxes/BOX_Y/unpack", {})
        self.assertEqual(unpacked["last_unpacked_box_id"], "BOX_Y")
        _, cancelled = self.request("POST", "/api/presales/YI/cancel",
                                    {"cancel_id": "CAN_YI", "reason": "http cancel"})
        self.assertEqual(cancelled["status"], "cancelled")
        _, cancel_replay = self.request("POST", "/api/presales/YI/cancel",
                                        {"cancel_id": "CAN_YI"})
        self.assertTrue(cancel_replay.get("replayed_cancel"))

        # Error mapping.
        status, missing = self.request("GET", "/api/presales/NOPE", expected=404)
        self.assertEqual(missing["error"]["code"], "PRESALE_NOT_FOUND")
        status, dup = self.request("POST", "/api/presales", {
            "presale_id": "JIA", "receipt_id": "R1", "edition_id": "ED1",
            "quantity": 1, "unit_amount_cents": 1, "warehouse_ids": ["E"]}, expected=409)
        self.assertEqual(dup["error"]["code"], "PRESALE_EXISTS")

        # Stock and warehouse read endpoints reflect the final facts:
        # JIA's West copy was packed and shipped (W exhausted); YI's East box
        # was unpacked so the East copy is available again.
        _, stock = self.request("GET", "/api/stock")
        e_row = next(x for x in stock["stock"] if x["warehouse_id"] == "E")
        w_row = next(x for x in stock["stock"] if x["warehouse_id"] == "W")
        self.assertEqual(e_row["available_qty"], 1)
        self.assertEqual(w_row["available_qty"], 0)

    def test_idempotency_key_header_replays_presale(self) -> None:
        self.bootstrap_http()
        body = {"presale_id": "PS_IDEM", "receipt_id": "R1", "edition_id": "ED1",
                "quantity": 1, "unit_amount_cents": 500, "warehouse_ids": ["E"]}
        headers = {"Idempotency-Key": "PRESALE-IDEM-1"}
        s1, first = self.request("POST", "/api/presales", body, headers=headers)
        s2, second = self.request("POST", "/api/presales", body, headers=headers)
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(first["presale_id"], second["presale_id"])
        _, listing = self.request("GET", "/api/presales")
        self.assertEqual(len([p for p in listing["presales"] if p["presale_id"] == "PS_IDEM"]), 1)
        conflict_body = dict(body, unit_amount_cents=501)
        _, conflict = self.request("POST", "/api/presales", conflict_body,
                                   headers=headers, expected=409)
        self.assertEqual(conflict["error"]["code"], "IDEMPOTENCY_KEY_CONFLICT")

    def test_stock_and_transfer_http_routes(self) -> None:
        self.bootstrap_http()
        _, stock = self.request("GET", "/api/stock")
        self.assertEqual(len(stock["stock"]), 2)
        _, tr = self.request("POST", "/api/stock/transfers", {
            "transfer_id": "TR_HTTP", "edition_id": "ED1",
            "from_warehouse_id": "E", "to_warehouse_id": "W", "quantity": 1})
        self.assertEqual(tr["transfer"]["status"], "in_transit")
        _, arrived = self.request("POST", "/api/stock/transfers/TR_HTTP/arrive", {})
        self.assertEqual(arrived["destination_stock"]["available_qty"], 2)  # A_W + transfer
        _, replay = self.request("POST", "/api/transfers/TR_HTTP/arrival-confirm", {})
        self.assertTrue(replay["replayed"])


class PresaleConcurrencyHttpTests(PresaleHttpTestCase):
    def test_concurrent_presale_acceptance_respects_receipt_quota(self) -> None:
        self.bootstrap_http()
        barrier = threading.Barrier(15)

        def create_one(i: int):
            barrier.wait()
            body = {"presale_id": f"PS_RACE_{i}", "receipt_id": "R1", "edition_id": "ED1",
                    "quantity": 1, "unit_amount_cents": 10_000, "warehouse_ids": ["E"]}
            return self.request("POST", "/api/presales", body, expected=None)

        with ThreadPoolExecutor(max_workers=15) as pool:
            results = list(pool.map(create_one, range(15)))
        statuses = [st for st, _ in results]
        self.assertEqual(statuses.count(200), 10)
        self.assertEqual(statuses.count(409), 5)
        for _, payload in results:
            if payload.get("error"):
                self.assertEqual(payload["error"]["code"], "PRESALE_CAPACITY_EXCEEDED")
        receipt = self.service.get_receipt("R1")
        self.assertEqual(receipt["presale_reserved_cents"], 100_000)
        self.assertEqual(receipt["available_to_reserve_cents"], 0)
        self.assertEqual(len(self.service.list_presales()), 10)

    def test_concurrent_duplicate_ship_has_one_effect(self) -> None:
        self.bootstrap_http()
        # Build a packed box directly through the service (same DB/server).
        self.service.create_presale({
            "presale_id": "PS_DUP_SHIP", "receipt_id": "R1", "edition_id": "ED1",
            "quantity": 1, "unit_amount_cents": 10_000, "warehouse_ids": ["E"]})
        self.service.create_box("PS_DUP_SHIP",
                                {"box_id": "BOX_DUP_SHIP", "warehouse_id": "E", "quantity": 1})
        barrier = threading.Barrier(12)

        def ship_once(_: int):
            barrier.wait()
            return self.request("POST", "/api/boxes/BOX_DUP_SHIP/ship",
                                {"piece_nos": [9999]}, expected=None)

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(ship_once, range(12)))
        self.assertTrue(all(st == 200 for st, _ in results), results)
        with self.service.lock:
            shipments = self.service.conn.execute(
                "SELECT COUNT(*) AS c FROM presale_shipments WHERE box_id='BOX_DUP_SHIP'").fetchone()["c"]
            pieces = self.service.conn.execute(
                "SELECT COUNT(*) AS c FROM pieces WHERE piece_no=9999").fetchone()["c"]
            boxes = self.service.conn.execute(
                "SELECT status FROM presale_boxes WHERE box_id='BOX_DUP_SHIP'").fetchone()["status"]
        self.assertEqual(shipments, 1)
        self.assertEqual(pieces, 1)
        self.assertEqual(boxes, "shipped")

    def test_concurrent_arrivals_all_count(self) -> None:
        self.bootstrap_http()
        barrier = threading.Barrier(20)

        def arrive_one(i: int):
            barrier.wait()
            body = {"arrival_id": f"ARR_RACE_{i}", "warehouse_id": "E",
                    "edition_id": "ED1", "quantity": 1}
            return self.request("POST", "/api/stock/arrivals", body, expected=None)

        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(arrive_one, range(20)))
        self.assertTrue(all(st == 200 for st, _ in results), results)
        stock = self.service._stock_row_conn(self.service.conn, "E", "ED1")
        # bootstrap added A_E qty 1; the 20 racing arrivals add 20.
        self.assertEqual(stock["available_qty"], 21)
        with self.service.lock:
            count = self.service.conn.execute(
                "SELECT COUNT(*) AS c FROM stock_arrivals").fetchone()["c"]
        # A_E + A_W + 20 race arrivals.
        self.assertEqual(count, 22)

    def test_concurrent_packs_linearize_to_plan_capacity(self) -> None:
        # Fresh scenario with 5 free copies at warehouse R and one order of 5;
        # reuse the standard partner/contract bootstrap for C1.
        self.bootstrap_http()
        self.request("POST", "/api/warehouses", {"warehouse_id": "R", "name": "竞仓"})
        self.request("POST", "/api/editions", {"edition_id": "EDR", "contract_id": "C1"})
        self.request("POST", "/api/receipts",
                     {"receipt_id": "RR", "currency": "CNY", "amount_cents": 100_000})
        self.request("POST", "/api/stock/arrivals",
                     {"arrival_id": "ARR_R5", "warehouse_id": "R", "edition_id": "EDR", "quantity": 5})
        self.request("POST", "/api/presales", {
            "presale_id": "PS_RACE_PACK", "receipt_id": "RR", "edition_id": "EDR",
            "quantity": 5, "unit_amount_cents": 100, "warehouse_ids": ["R"]})
        barrier = threading.Barrier(6)

        def pack_one(i: int):
            barrier.wait()
            return self.request("POST", "/api/presales/PS_RACE_PACK/boxes",
                                {"box_id": f"BOX_RACE_{i}", "warehouse_id": "R", "quantity": 1},
                                expected=None)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(pack_one, range(6)))
        statuses = [st for st, _ in results]
        self.assertEqual(statuses.count(200), 5)
        self.assertEqual(statuses.count(409), 1)
        rejected = [p for st, p in results if st == 409]
        self.assertEqual(rejected[0]["error"]["code"], "BOX_QTY_EXCEEDS_PLAN")
        stock = self.service._stock_row_conn(self.service.conn, "R", "EDR")
        self.assertEqual(stock["available_qty"], 0)
        with self.service.lock:
            packed = self.service.conn.execute(
                "SELECT COALESCE(SUM(quantity),0) AS q FROM presale_boxes "
                "WHERE presale_id='PS_RACE_PACK' AND status='packed'").fetchone()["q"]
        self.assertEqual(packed, 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
