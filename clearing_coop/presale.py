"""Pre-sale fulfillment on top of the existing clearing ledger.

This module is a :class:`PresaleMixin` combined with
:class:`~clearing_coop.service.ClearingService`.  It adds:

* warehouses and editions (an edition number maps to exactly one contract);
* edition stock arrivals and two-phase warehouse transfers;
* pre-sale orders that reserve the full order payment quota at acceptance
  (even when stock is short) and share a receipt with direct deliveries;
* a deterministic replanning engine (lexicographic acceptance priority for
  satisfied quantities, then lexicographic warehouse-preference tie break);
* packing (locks order + warehouse + quantity), unpacking and shipment
  confirmation which registers real numbered pieces through the existing
  delivery/clearing ledger.

Every mutating method runs inside the service's ``_tx`` serialization
boundary; the plan is recomputed from current facts on every call, so
arrivals, transfers, packing, unpacking and cancellation all linearize in the
service acceptance order.
"""

from __future__ import annotations

import json
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any

from .money import ApiError, ConflictError, NotFoundError, as_cents


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# ----------------------------------------------------------------------
# Bipartite b-matching feasibility and deterministic lex planning
# ----------------------------------------------------------------------


class _Dinic:
    """Small integer-capacity max-flow used by the allocation planner."""

    def __init__(self, n: int):
        self.g: list[list[list[Any]]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int) -> None:
        forward = [v, cap, len(self.g[v])]
        backward = [u, 0, len(self.g[u])]
        self.g[u].append(forward)
        self.g[v].append(backward)

    def max_flow(self, source: int, sink: int) -> int:
        n = len(self.g)
        total = 0
        inf = 10**18
        while True:
            level = [-1] * n
            level[source] = 0
            queue: deque[int] = deque([source])
            while queue:
                u = queue.popleft()
                for v, cap, _rev in self.g[u]:
                    if cap > 0 and level[v] < 0:
                        level[v] = level[u] + 1
                        queue.append(v)
            if level[sink] < 0:
                return total
            pointer = [0] * n

            def dfs(u: int, pushed: int) -> int:
                if u == sink:
                    return pushed
                while pointer[u] < len(self.g[u]):
                    edge = self.g[u][pointer[u]]
                    v, cap, rev = edge
                    if cap > 0 and level[v] == level[u] + 1:
                        sent = dfs(v, min(pushed, cap))
                        if sent:
                            edge[1] -= sent
                            self.g[v][rev][1] += sent
                            return sent
                    pointer[u] += 1
                return 0

            while True:
                sent = dfs(source, inf)
                if not sent:
                    break
                total += sent


def _assignment_feasible(
    row_req: dict[str, int],
    col_cap: dict[str, int],
    edges: list[tuple[str, str]],
) -> bool:
    """Feasibility of a bipartite assignment with exact row totals.

    ``row_req[order]`` units must leave every order node (source->order cap
    is the exact required total and success means the whole total flows),
    while ``col_cap[warehouse]`` is the maximum the warehouse may receive.
    ``edges`` lists the allowed (order, warehouse) cells.
    """
    required_total = sum(max(0, int(r)) for r in row_req.values())
    if required_total <= 0:
        return True
    order_ids = [o for o, r in row_req.items() if int(r) > 0]
    warehouse_ids = list(col_cap.keys())
    order_index = {o: i for i, o in enumerate(order_ids)}
    warehouse_index = {w: len(order_ids) + i for i, w in enumerate(warehouse_ids)}
    source = len(order_ids) + len(warehouse_ids)
    sink = source + 1
    dinic = _Dinic(sink + 1)
    for order_id in order_ids:
        dinic.add_edge(source, order_index[order_id], int(row_req[order_id]))
    for warehouse_id, cap in col_cap.items():
        if int(cap) > 0:
            dinic.add_edge(warehouse_index[warehouse_id], sink, int(cap))
    for order_id, warehouse_id in edges:
        if order_id not in order_index or warehouse_id not in warehouse_index:
            continue
        cap = int(row_req[order_id])
        if cap > 0 and int(col_cap.get(warehouse_id, 0)) >= 0:
            dinic.add_edge(order_index[order_id], warehouse_index[warehouse_id], cap)
    return dinic.max_flow(source, sink) == required_total


def _lex_quantity_vector(
    order_ids: list[str],
    demands: dict[str, int],
    preferences: dict[str, list[str]],
    stock: dict[str, int],
) -> dict[str, int]:
    """Lexicographically maximize satisfied quantities in acceptance order.

    Earlier orders' achieved quantities are fixed before later orders are
    optimized; warehouse assignment remains freely rearrangeable.
    """
    fulfilled: dict[str, int] = {}
    for i, order_id in enumerate(order_ids):
        demand = max(0, int(demands.get(order_id, 0)))
        if demand == 0:
            fulfilled[order_id] = 0
            continue
        prefix = order_ids[: i + 1]

        def feasible(qty: int) -> bool:
            row_req = {
                oid: (fulfilled[oid] if j < i else qty)
                for j, oid in enumerate(prefix)
            }
            edges = [(oid, w) for oid in prefix for w in preferences.get(oid, [])]
            return _assignment_feasible(row_req, dict(stock), edges)

        low, high = 0, demand
        while low < high:
            mid = (low + high + 1) // 2
            if feasible(mid):
                low = mid
            else:
                high = mid - 1
        fulfilled[order_id] = low
    return fulfilled


def _lex_preference_assignment(
    order_ids: list[str],
    quantities: dict[str, int],
    preferences: dict[str, list[str]],
    stock: dict[str, int],
) -> dict[tuple[str, str], int]:
    """Choose the canonical warehouse assignment.

    Quantities per order are fixed (the lex-optimal vector).  Among all
    feasible assignments, cells are optimized in priority order
    (acceptance sequence, then the order's filled warehouse preference):
    each cell receives the largest value that still permits a complete
    feasible completion.  The returned mapping contains every preferred
    cell (zeros included).
    """
    fixed: dict[tuple[str, str], int] = {}
    all_cells = [(oid, w) for oid in order_ids for w in preferences.get(oid, [])]

    def row_remaining() -> dict[str, int]:
        return {
            oid: int(quantities[oid])
            - sum(v for (a, _w), v in fixed.items() if a == oid)
            for oid in order_ids
        }

    def col_remaining() -> dict[str, int]:
        return {
            w: int(stock.get(w, 0))
            - sum(v for (_o, ww), v in fixed.items() if ww == w)
            for w in stock
        }

    for order_id in order_ids:
        for warehouse_id in preferences.get(order_id, []):
            rows = row_remaining()
            cols = col_remaining()
            upper = min(int(rows[order_id]), int(cols.get(warehouse_id, 0)))
            if upper <= 0:
                fixed[(order_id, warehouse_id)] = 0
                continue
            undecided = [cell for cell in all_cells if cell not in fixed]

            def ge_feasible(value: int, oid: str = order_id, wid: str = warehouse_id) -> bool:
                # Pre-commit ``value`` units to this cell (lower bound) and
                # ask whether the residual rows/columns can still complete;
                # the cell stays in the edge set so the true cell may be
                # larger than the pre-commitment.
                row_req = dict(rows)
                col_cap = dict(cols)
                row_req[oid] = int(row_req[oid]) - value
                col_cap[wid] = int(col_cap.get(wid, 0)) - value
                return _assignment_feasible(row_req, col_cap, undecided)

            low, high = 0, upper
            while low < high:
                mid = (low + high + 1) // 2
                if ge_feasible(mid):
                    low = mid
                else:
                    high = mid - 1
            fixed[(order_id, warehouse_id)] = low
    return fixed


# ----------------------------------------------------------------------
# Mixin
# ----------------------------------------------------------------------


class PresaleMixin:
    # The following attributes/methods are provided by ClearingService.
    conn: Any
    lock: Any

    # ----- small shared helpers (duck-typed on ClearingService) --------

    def _presale_now(self) -> str:
        return now_iso()

    def _presale_new_id(self, prefix: str) -> str:
        return new_id(prefix)

    def _presale_reserved_cents(self, conn: Any, receipt_id: str | None = None) -> int:
        sql = "SELECT COALESCE(SUM(reserved_cents), 0) AS r FROM presale_orders WHERE status = 'active'"
        args: list[Any] = []
        if receipt_id is not None:
            sql += " AND receipt_id = ?"
            args.append(receipt_id)
        return int(conn.execute(sql, args).fetchone()["r"])

    def _receipt_consumed_cents(self, conn: Any, receipt_id: str) -> int:
        return int(
            conn.execute(
                "SELECT COALESCE(SUM(amount_cents), 0) AS used FROM pieces WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()["used"]
        )

    def _ensure_warehouse_conn(self, conn: Any, warehouse_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM warehouses WHERE warehouse_id = ?", (warehouse_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(
                f"warehouse not found: {warehouse_id}", code="WAREHOUSE_NOT_FOUND"
            )
        return dict(row)

    def _ensure_edition_conn(self, conn: Any, edition_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM editions WHERE edition_id = ?", (edition_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"edition not found: {edition_id}", code="EDITION_NOT_FOUND")
        return dict(row)

    # ------------------------------------------------------------------
    # Warehouses and editions
    # ------------------------------------------------------------------

    def register_warehouse(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:  # type: ignore[attr-defined]
            key, request_hash, cached = self._idem_check(conn, "warehouse.register", payload)  # type: ignore[attr-defined]
            if cached is not None:
                return cached
            warehouse_id = str(payload.get("warehouse_id") or "").strip()
            if not warehouse_id:
                raise ApiError("warehouse_id is required", code="WAREHOUSE_ID_REQUIRED")
            existing = conn.execute(
                "SELECT * FROM warehouses WHERE warehouse_id = ?", (warehouse_id,)
            ).fetchone()
            seq = self._next_seq(conn)  # type: ignore[attr-defined]
            if existing is not None:
                # Stable business id: re-registering the same warehouse is a
                # replay; a changed name is adopted (idempotent upsert).
                name = str(payload.get("name") or existing["name"]).strip()
                conn.execute("UPDATE warehouses SET name = ? WHERE warehouse_id = ?", (name, warehouse_id))
                result = self._warehouse_dict_conn(conn, warehouse_id)
                self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
                return result
            name = str(payload.get("name") or warehouse_id).strip()
            conn.execute(
                "INSERT INTO warehouses(warehouse_id, name, created_at, created_seq) VALUES (?, ?, ?, ?)",
                (warehouse_id, name, self._presale_now(), seq),
            )
            self._log_op(conn, "warehouse.register", warehouse_id, key, {"name": name})  # type: ignore[attr-defined]
            result = self._warehouse_dict_conn(conn, warehouse_id)
            self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
            return result

    def list_warehouses(self) -> list[dict[str, Any]]:
        with self.lock:
            return [
                self._warehouse_dict_conn(self.conn, str(r["warehouse_id"]))
                for r in self.conn.execute(
                    "SELECT warehouse_id FROM warehouses ORDER BY created_seq, warehouse_id"
                )
            ]

    def get_warehouse(self, warehouse_id: str) -> dict[str, Any]:
        with self.lock:
            return self._warehouse_dict_conn(self.conn, warehouse_id)

    def _warehouse_dict_conn(self, conn: Any, warehouse_id: str) -> dict[str, Any]:
        warehouse = self._ensure_warehouse_conn(conn, warehouse_id)
        warehouse["stock"] = [
            dict(r)
            for r in conn.execute(
                """
                SELECT s.edition_id, e.title AS edition_title, s.available_qty, s.updated_at
                FROM warehouse_stock s
                LEFT JOIN editions e ON e.edition_id = s.edition_id
                WHERE s.warehouse_id = ?
                ORDER BY s.edition_id
                """,
                (warehouse_id,),
            )
        ]
        warehouse["packed"] = [
            dict(r)
            for r in conn.execute(
                """
                SELECT edition_id, COALESCE(SUM(quantity), 0) AS packed_qty,
                       COUNT(*) AS box_count
                FROM presale_boxes
                WHERE warehouse_id = ? AND status = 'packed'
                GROUP BY edition_id ORDER BY edition_id
                """,
                (warehouse_id,),
            )
        ]
        warehouse["in_transit_out"] = [
            dict(r)
            for r in conn.execute(
                """
                SELECT transfer_id, edition_id, to_warehouse_id, quantity, dispatched_at
                FROM stock_transfers
                WHERE from_warehouse_id = ? AND status = 'in_transit'
                ORDER BY created_seq
                """,
                (warehouse_id,),
            )
        ]
        return warehouse

    def register_edition(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:  # type: ignore[attr-defined]
            key, request_hash, cached = self._idem_check(conn, "edition.register", payload)  # type: ignore[attr-defined]
            if cached is not None:
                return cached
            edition_id = str(payload.get("edition_id") or payload.get("edition_no") or "").strip()
            if not edition_id:
                raise ApiError("edition_id is required", code="EDITION_ID_REQUIRED")
            contract_id = str(payload.get("contract_id") or "").strip()
            if not contract_id:
                raise ApiError("contract_id is required (an edition maps to exactly one contract)",
                               code="CONTRACT_ID_REQUIRED")
            contract = conn.execute(
                "SELECT * FROM contracts WHERE contract_id = ?", (contract_id,)
            ).fetchone()
            if contract is None:
                raise NotFoundError(f"contract not found: {contract_id}", code="CONTRACT_NOT_FOUND")
            existing = conn.execute(
                "SELECT * FROM editions WHERE edition_id = ?", (edition_id,)
            ).fetchone()
            seq = self._next_seq(conn)  # type: ignore[attr-defined]
            if existing is not None:
                if existing["contract_id"] != contract_id:
                    raise ConflictError(
                        f"edition {edition_id} is already bound to contract "
                        f"{existing['contract_id']}; one edition maps to exactly one contract",
                        code="EDITION_CONTRACT_MISMATCH",
                        details={"edition_id": edition_id,
                                 "existing_contract_id": existing["contract_id"],
                                 "requested_contract_id": contract_id},
                    )
                result = self._edition_dict_conn(conn, edition_id)
                result["replayed"] = True
                self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
                return result
            title = str(payload.get("title") or contract["work_title"] or edition_id).strip()
            conn.execute(
                "INSERT INTO editions(edition_id, contract_id, title, created_at, created_seq) "
                "VALUES (?, ?, ?, ?, ?)",
                (edition_id, contract_id, title, self._presale_now(), seq),
            )
            self._log_op(conn, "edition.register", edition_id, key,  # type: ignore[attr-defined]
                         {"contract_id": contract_id, "title": title})
            result = self._edition_dict_conn(conn, edition_id)
            self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
            return result

    def list_editions(self) -> list[dict[str, Any]]:
        with self.lock:
            return [
                self._edition_dict_conn(self.conn, str(r["edition_id"]))
                for r in self.conn.execute(
                    "SELECT edition_id FROM editions ORDER BY created_seq, edition_id"
                )
            ]

    def get_edition(self, edition_id: str) -> dict[str, Any]:
        with self.lock:
            return self._edition_dict_conn(self.conn, edition_id)

    def _edition_dict_conn(self, conn: Any, edition_id: str) -> dict[str, Any]:
        edition = self._ensure_edition_conn(conn, edition_id)
        edition["contract"] = self._contract_dict(conn, edition["contract_id"])  # type: ignore[attr-defined]
        return edition

    # ------------------------------------------------------------------
    # Stock arrivals and transfers
    # ------------------------------------------------------------------

    def register_arrival(self, payload: dict[str, Any], warehouse_id: str | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        if warehouse_id and not payload.get("warehouse_id"):
            payload["warehouse_id"] = warehouse_id
        with self._tx() as conn:  # type: ignore[attr-defined]
            key, request_hash, cached = self._idem_check(conn, "stock.arrival", payload)  # type: ignore[attr-defined]
            if cached is not None:
                return cached
            arrival_id = str(payload.get("arrival_id") or self._presale_new_id("ARR")).strip()
            warehouse = self._ensure_warehouse_conn(conn, str(payload.get("warehouse_id") or "").strip())
            edition = self._ensure_edition_conn(conn, str(payload.get("edition_id") or "").strip())
            quantity = self._validate_positive_int(payload.get("quantity"), "quantity")
            existing = conn.execute(
                "SELECT * FROM stock_arrivals WHERE arrival_id = ?", (arrival_id,)
            ).fetchone()
            seq = self._next_seq(conn)  # type: ignore[attr-defined]
            if existing is not None:
                self._assert_same_arrival(existing, warehouse["warehouse_id"],
                                          edition["edition_id"], quantity)
                result = {
                    "arrival": dict(existing),
                    "stock": self._stock_row_conn(conn, warehouse["warehouse_id"], edition["edition_id"]),
                    "replayed": True,
                }
                self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
                return result
            arrived_at = self._presale_now()
            conn.execute(
                "INSERT INTO stock_arrivals(arrival_id, warehouse_id, edition_id, quantity, note, "
                "arrived_at, created_at, created_seq, idempotency_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (arrival_id, warehouse["warehouse_id"], edition["edition_id"], quantity,
                 payload.get("note"), arrived_at, arrived_at, seq, key),
            )
            self._add_stock_conn(conn, warehouse["warehouse_id"], edition["edition_id"], quantity)
            self._log_op(conn, "stock.arrival", arrival_id, key,  # type: ignore[attr-defined]
                         {"warehouse_id": warehouse["warehouse_id"],
                          "edition_id": edition["edition_id"], "quantity": quantity})
            result = {
                "arrival": dict(conn.execute(
                    "SELECT * FROM stock_arrivals WHERE arrival_id = ?", (arrival_id,)).fetchone()),
                "stock": self._stock_row_conn(conn, warehouse["warehouse_id"], edition["edition_id"]),
                "replayed": False,
            }
            self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
            return result

    @staticmethod
    def _assert_same_arrival(row: Any, warehouse_id: str, edition_id: str, quantity: int) -> None:
        if (row["warehouse_id"], row["edition_id"], int(row["quantity"])) != (
            warehouse_id, edition_id, quantity
        ):
            raise ConflictError(
                f"arrival_id {row['arrival_id']} was already used with different details",
                code="ARRIVAL_ID_CONFLICT",
                details={"arrival_id": row["arrival_id"]},
            )

    def _add_stock_conn(self, conn: Any, warehouse_id: str, edition_id: str, quantity: int) -> None:
        conn.execute(
            "INSERT INTO warehouse_stock(warehouse_id, edition_id, available_qty, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(warehouse_id, edition_id) DO UPDATE SET "
            "available_qty = available_qty + excluded.available_qty, updated_at = excluded.updated_at",
            (warehouse_id, edition_id, quantity, self._presale_now()),
        )

    def _stock_row_conn(self, conn: Any, warehouse_id: str, edition_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT warehouse_id, edition_id, available_qty, updated_at "
            "FROM warehouse_stock WHERE warehouse_id = ? AND edition_id = ?",
            (warehouse_id, edition_id),
        ).fetchone()
        if row is None:
            return {"warehouse_id": warehouse_id, "edition_id": edition_id,
                    "available_qty": 0, "updated_at": None}
        return dict(row)

    def create_transfer(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:  # type: ignore[attr-defined]
            key, request_hash, cached = self._idem_check(conn, "stock.transfer.dispatch", payload)  # type: ignore[attr-defined]
            if cached is not None:
                return cached
            transfer_id = str(payload.get("transfer_id") or self._presale_new_id("TRF")).strip()
            edition = self._ensure_edition_conn(conn, str(payload.get("edition_id") or "").strip())
            source = self._ensure_warehouse_conn(conn, str(payload.get("from_warehouse_id") or "").strip())
            target = self._ensure_warehouse_conn(conn, str(payload.get("to_warehouse_id") or "").strip())
            if source["warehouse_id"] == target["warehouse_id"]:
                raise ApiError("from_warehouse_id and to_warehouse_id must differ",
                               code="TRANSFER_SAME_WAREHOUSE")
            quantity = self._validate_positive_int(payload.get("quantity"), "quantity")
            existing = conn.execute(
                "SELECT * FROM stock_transfers WHERE transfer_id = ?", (transfer_id,)
            ).fetchone()
            seq = self._next_seq(conn)  # type: ignore[attr-defined]
            if existing is not None:
                self._assert_same_transfer(existing, edition["edition_id"],
                                           source["warehouse_id"], target["warehouse_id"], quantity)
                result = self._transfer_result_conn(conn, transfer_id, replayed=True)
                self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
                return result
            source_stock = self._stock_row_conn(conn, source["warehouse_id"], edition["edition_id"])
            if int(source_stock["available_qty"]) < quantity:
                raise ConflictError(
                    "source warehouse has insufficient unboxed stock for transfer",
                    code="STOCK_INSUFFICIENT",
                    details={"transfer_id": transfer_id,
                             "warehouse_id": source["warehouse_id"],
                             "edition_id": edition["edition_id"],
                             "available_qty": int(source_stock["available_qty"]),
                             "requested_qty": quantity},
                )
            now = self._presale_now()
            conn.execute(
                "INSERT INTO stock_transfers(transfer_id, edition_id, from_warehouse_id, "
                "to_warehouse_id, quantity, status, note, dispatched_at, arrived_at, created_at, "
                "created_seq, idempotency_key) VALUES (?, ?, ?, ?, ?, 'in_transit', ?, ?, NULL, ?, ?, ?)",
                (transfer_id, edition["edition_id"], source["warehouse_id"], target["warehouse_id"],
                 quantity, payload.get("note"), now, now, seq, key),
            )
            # Dispatch removes the copies from every warehouse's available
            # quantity; they become the in-transit transfer only.
            cur = conn.execute(
                "UPDATE warehouse_stock SET available_qty = available_qty - ?, updated_at = ? "
                "WHERE warehouse_id = ? AND edition_id = ? AND available_qty >= ?",
                (quantity, now, source["warehouse_id"], edition["edition_id"], quantity),
            )
            if cur.rowcount != 1:
                raise ConflictError("stock changed before transfer dispatch", code="STOCK_INSUFFICIENT")
            self._log_op(conn, "stock.transfer.dispatch", transfer_id, key,  # type: ignore[attr-defined]
                         {"edition_id": edition["edition_id"],
                          "from": source["warehouse_id"], "to": target["warehouse_id"],
                          "quantity": quantity})
            result = self._transfer_result_conn(conn, transfer_id, replayed=False)
            self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
            return result

    @staticmethod
    def _assert_same_transfer(row: Any, edition_id: str, source_id: str, target_id: str,
                              quantity: int) -> None:
        if (row["edition_id"], row["from_warehouse_id"], row["to_warehouse_id"],
                int(row["quantity"])) != (edition_id, source_id, target_id, quantity):
            raise ConflictError(
                f"transfer_id {row['transfer_id']} was already used with different details",
                code="TRANSFER_ID_CONFLICT",
                details={"transfer_id": row["transfer_id"]},
            )

    def arrive_transfer(self, transfer_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        payload["transfer_id"] = transfer_id
        with self._tx() as conn:  # type: ignore[attr-defined]
            key, request_hash, cached = self._idem_check(conn, "stock.transfer.arrive", payload)  # type: ignore[attr-defined]
            if cached is not None:
                return cached
            transfer = conn.execute(
                "SELECT * FROM stock_transfers WHERE transfer_id = ?", (transfer_id,)
            ).fetchone()
            if transfer is None:
                raise NotFoundError(f"transfer not found: {transfer_id}", code="TRANSFER_NOT_FOUND")
            seq = self._next_seq(conn)  # type: ignore[attr-defined]
            if transfer["status"] == "arrived":
                result = self._transfer_result_conn(conn, transfer_id, replayed=True)
                self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
                return result
            now = self._presale_now()
            conn.execute(
                "UPDATE stock_transfers SET status = 'arrived', arrived_at = ? WHERE transfer_id = ?",
                (now, transfer_id),
            )
            self._add_stock_conn(conn, transfer["to_warehouse_id"], transfer["edition_id"],
                                 int(transfer["quantity"]))
            self._log_op(conn, "stock.transfer.arrive", transfer_id, key,  # type: ignore[attr-defined]
                         {"warehouse_id": transfer["to_warehouse_id"],
                          "edition_id": transfer["edition_id"],
                          "quantity": int(transfer["quantity"])})
            result = self._transfer_result_conn(conn, transfer_id, replayed=False)
            self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
            return result

    def _transfer_result_conn(self, conn: Any, transfer_id: str, *, replayed: bool) -> dict[str, Any]:
        transfer = dict(conn.execute(
            "SELECT * FROM stock_transfers WHERE transfer_id = ?", (transfer_id,)).fetchone())
        result: dict[str, Any] = {
            "transfer": transfer,
            "source_stock": self._stock_row_conn(
                conn, transfer["from_warehouse_id"], transfer["edition_id"]),
            "destination_stock": self._stock_row_conn(
                conn, transfer["to_warehouse_id"], transfer["edition_id"]),
            "replayed": replayed,
        }
        return result

    def list_stock(self) -> dict[str, Any]:
        with self.lock:
            stock = [dict(r) for r in self.conn.execute(
                """
                SELECT s.warehouse_id, w.name AS warehouse_name, s.edition_id,
                       e.title AS edition_title, s.available_qty, s.updated_at
                FROM warehouse_stock s
                JOIN warehouses w ON w.warehouse_id = s.warehouse_id
                JOIN editions e ON e.edition_id = s.edition_id
                ORDER BY s.edition_id, s.warehouse_id
                """
            )]
            arrivals = [dict(r) for r in self.conn.execute(
                "SELECT * FROM stock_arrivals ORDER BY created_seq ASC, arrival_id ASC")]
            transfers = [dict(r) for r in self.conn.execute(
                "SELECT * FROM stock_transfers ORDER BY created_seq ASC, transfer_id ASC")]
            in_transit = [t for t in transfers if t["status"] == "in_transit"]
            return {
                "stock": stock,
                "arrivals": arrivals,
                "transfers": transfers,
                "in_transit_quantity": sum(int(t["quantity"]) for t in in_transit),
            }

    # ------------------------------------------------------------------
    # Planner
    # ------------------------------------------------------------------

    def _gather_plan_facts(self, conn: Any, edition_id: str | None = None) -> dict[str, Any]:
        stock_map: dict[tuple[str, str], int] = {}
        for row in conn.execute("SELECT warehouse_id, edition_id, available_qty FROM warehouse_stock"):
            stock_map[(row["warehouse_id"], row["edition_id"])] = int(row["available_qty"])

        sql = "SELECT * FROM presale_orders WHERE status = 'active'"
        args: list[Any] = []
        if edition_id is not None:
            sql += " AND edition_id = ?"
            args.append(edition_id)
        sql += " ORDER BY created_seq ASC, presale_id ASC"
        orders = [dict(r) for r in conn.execute(sql, args)]

        packed_by_order: dict[str, int] = {}
        packed_by_cell: dict[tuple[str, str], int] = {}
        for row in conn.execute(
            "SELECT presale_id, warehouse_id, COALESCE(SUM(quantity), 0) AS qty "
            "FROM presale_boxes WHERE status = 'packed' "
            "GROUP BY presale_id, warehouse_id"
        ):
            qty = int(row["qty"])
            packed_by_order[row["presale_id"]] = packed_by_order.get(row["presale_id"], 0) + qty
            packed_by_cell[(row["presale_id"], row["warehouse_id"])] = qty
        return {
            "stock_map": stock_map,
            "orders": orders,
            "packed_by_order": packed_by_order,
            "packed_by_cell": packed_by_cell,
        }

    def _compute_allocations(
        self, conn: Any, edition_id: str | None = None
    ) -> tuple[dict[tuple[str, str], int], dict[str, int], dict[str, list[str]]]:
        """Return canonical unpacked allocations, lex quantities and prefs.

        Allocation is computed independently per edition because stock is
        edition-specific; acceptance ordering inside an edition group is
        the global acceptance order (created_seq).
        """
        facts = self._gather_plan_facts(conn, edition_id)
        stock_map = facts["stock_map"]
        alloc: dict[tuple[str, str], int] = {}
        quantities: dict[str, int] = {}
        preferences: dict[str, list[str]] = {}

        by_edition: dict[str, list[dict[str, Any]]] = {}
        for order in facts["orders"]:
            by_edition.setdefault(order["edition_id"], []).append(order)

        for eid, edition_orders in by_edition.items():
            edition_orders.sort(key=lambda o: (int(o["created_seq"]), o["presale_id"]))
            order_ids = [o["presale_id"] for o in edition_orders]
            pref_map: dict[str, list[str]] = {}
            for order in edition_orders:
                prefs = json.loads(order["warehouse_prefs_json"])
                pref_map[order["presale_id"]] = [str(w) for w in prefs]
                preferences[order["presale_id"]] = pref_map[order["presale_id"]]
            warehouse_ids = sorted({w for oid in order_ids for w in pref_map[oid]})
            stock = {w: int(stock_map.get((w, eid), 0)) for w in warehouse_ids}
            demands = {
                o["presale_id"]: max(
                    0,
                    int(o["quantity"])
                    - int(o["shipped_qty"])
                    - facts["packed_by_order"].get(o["presale_id"], 0),
                )
                for o in edition_orders
            }
            fulfilled = _lex_quantity_vector(order_ids, demands, pref_map, stock)
            quantities.update(fulfilled)
            assignment = _lex_preference_assignment(order_ids, fulfilled, pref_map, stock)
            alloc.update(assignment)
        return alloc, quantities, preferences

    def _plan_order_view(
        self,
        order: dict[str, Any],
        alloc: dict[tuple[str, str], int],
        quantities: dict[str, int],
        facts: dict[str, Any],
    ) -> dict[str, Any]:
        oid = order["presale_id"]
        eid = order["edition_id"]
        prefs = [str(w) for w in json.loads(order["warehouse_prefs_json"])]
        shipped = int(order["shipped_qty"])
        ordered = int(order["quantity"])
        packed_total = facts["packed_by_order"].get(oid, 0)
        remaining_demand = ordered - shipped
        unpacked_demand = max(0, remaining_demand - packed_total)
        planned_total = int(quantities.get(oid, 0))
        shortage = max(0, unpacked_demand - planned_total)

        options: list[dict[str, Any]] = []
        allocations: list[dict[str, Any]] = []
        for position, wid in enumerate(prefs):
            available = int(facts["stock_map"].get((wid, eid), 0))
            planned = int(alloc.get((oid, wid), 0))
            packed_here = int(facts["packed_by_cell"].get((oid, wid), 0))
            options.append({
                "warehouse_id": wid,
                "position": position,
                "available_qty": available,
                "planned_qty": planned,
                "packed_qty": packed_here,
                "can_pack_qty": planned,
            })
            if planned > 0:
                allocations.append({"warehouse_id": wid, "planned_qty": planned})
        return {
            "presale_id": oid,
            "receipt_id": order["receipt_id"],
            "edition_id": eid,
            "contract_id": order["contract_id"],
            "status": order["status"],
            "accepted_at": order["created_at"],
            "accepted_seq": int(order["created_seq"]),
            "ordered_qty": ordered,
            "unit_amount_cents": int(order["unit_amount_cents"]),
            "reserved_cents": int(order["reserved_cents"]),
            "shipped_qty": shipped,
            "packed_qty": packed_total,
            "remaining_demand_qty": remaining_demand,
            "unpacked_demand_qty": unpacked_demand,
            "planned_unpacked_qty": planned_total,
            "shortage_qty": shortage,
            "warehouse_preferences": [
                {"warehouse_id": w, "position": i} for i, w in enumerate(prefs)
            ],
            "warehouse_options": options,
            "allocations": allocations,
        }

    def fulfillment_plan(self, edition_id: str | None = None) -> dict[str, Any]:
        with self.lock:
            return self._fulfillment_plan_conn(self.conn, edition_id)

    def _fulfillment_plan_conn(self, conn: Any, edition_id: str | None = None) -> dict[str, Any]:
        facts = self._gather_plan_facts(conn, edition_id)
        alloc, quantities, _prefs = self._compute_allocations(conn, edition_id)
        order_views = [
            self._plan_order_view(o, alloc, quantities, facts)
            for o in facts["orders"]
        ]
        warehouses = [
            self._warehouse_dict_conn(conn, str(r["warehouse_id"]))
            for r in conn.execute(
                "SELECT warehouse_id FROM warehouses ORDER BY created_seq, warehouse_id"
            )
        ]
        warehouse_views = []
        for wh in warehouses:
            wid = wh["warehouse_id"]
            stock_rows = [
                {"edition_id": s["edition_id"], "available_qty": int(s["available_qty"])}
                for s in wh["stock"]
                if edition_id is None or s["edition_id"] == edition_id
            ]
            packed_rows = [
                {"edition_id": p["edition_id"], "packed_qty": int(p["packed_qty"]),
                 "box_count": int(p["box_count"])}
                for p in wh["packed"]
                if edition_id is None or p["edition_id"] == edition_id
            ]
            assignments = [
                {"presale_id": view["presale_id"], "edition_id": view["edition_id"],
                 "planned_qty": opt["planned_qty"], "packed_qty": opt["packed_qty"]}
                for view in order_views
                for opt in view["warehouse_options"]
                if opt["warehouse_id"] == wid and (opt["planned_qty"] > 0 or opt["packed_qty"] > 0)
            ]
            warehouse_views.append({
                "warehouse_id": wid,
                "name": wh["name"],
                "stock": stock_rows,
                "packed": packed_rows,
                "assignments": assignments,
            })
        return {
            "generated_at": now_iso(),
            "edition_id": edition_id,
            "orders": order_views,
            "warehouses": warehouse_views,
            "totals": {
                "active_orders": len(order_views),
                "ordered_qty": sum(v["ordered_qty"] for v in order_views),
                "shipped_qty": sum(v["shipped_qty"] for v in order_views),
                "packed_qty": sum(v["packed_qty"] for v in order_views),
                "shortage_qty": sum(v["shortage_qty"] for v in order_views),
                "planned_unpacked_qty": sum(v["planned_unpacked_qty"] for v in order_views),
            },
        }

    def warehouse_fulfillment(self, warehouse_id: str) -> dict[str, Any]:
        with self.lock:
            conn = self.conn
            warehouse = self._warehouse_dict_conn(conn, warehouse_id)
            plan = self._fulfillment_plan_conn(conn)
            work_orders: list[dict[str, Any]] = []
            for view in plan["orders"]:
                for opt in view["warehouse_options"]:
                    if opt["warehouse_id"] != warehouse_id:
                        continue
                    if opt["planned_qty"] <= 0 and opt["packed_qty"] <= 0:
                        continue
                    boxes = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT box_id, presale_id, quantity, status, shipment_id, packed_at "
                            "FROM presale_boxes WHERE presale_id = ? AND warehouse_id = ? "
                            "AND status = 'packed' ORDER BY created_seq",
                            (view["presale_id"], warehouse_id),
                        )
                    ]
                    work_orders.append({
                        "presale_id": view["presale_id"],
                        "edition_id": view["edition_id"],
                        "contract_id": view["contract_id"],
                        "ordered_qty": view["ordered_qty"],
                        "remaining_demand_qty": view["remaining_demand_qty"],
                        "planned_qty": opt["planned_qty"],
                        "packed_qty": opt["packed_qty"],
                        "shortage_qty": view["shortage_qty"],
                        "boxes_ready": boxes,
                    })
            return {
                "warehouse": warehouse,
                "work_orders": work_orders,
                "generated_at": now_iso(),
            }

    # ------------------------------------------------------------------
    # Presale orders
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_positive_int(value: Any, field: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ApiError(f"{field} must be a positive integer", code="INVALID_QUANTITY")
        if value <= 0:
            raise ApiError(f"{field} must be positive", code="INVALID_QUANTITY")
        return value

    def create_presale(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:  # type: ignore[attr-defined]
            key, request_hash, cached = self._idem_check(conn, "presale.create", payload)  # type: ignore[attr-defined]
            if cached is not None:
                return cached
            presale_id = str(payload.get("presale_id") or "").strip()
            if not presale_id:
                raise ApiError("presale_id is required", code="PRESALE_ID_REQUIRED")
            if conn.execute("SELECT 1 FROM presale_orders WHERE presale_id = ?", (presale_id,)).fetchone():
                raise ConflictError(f"presale already exists: {presale_id}", code="PRESALE_EXISTS")
            receipt_id = str(payload.get("receipt_id") or "").strip()
            if not receipt_id:
                raise ApiError("receipt_id is required", code="RECEIPT_ID_REQUIRED")
            receipt = conn.execute(
                "SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)
            ).fetchone()
            if receipt is None:
                raise NotFoundError(f"receipt not found: {receipt_id}", code="RECEIPT_NOT_FOUND")
            edition_id = str(payload.get("edition_id") or payload.get("edition_no") or "").strip()
            if not edition_id:
                raise ApiError("edition_id is required", code="EDITION_ID_REQUIRED")
            edition = self._ensure_edition_conn(conn, edition_id)
            contract_id = str(payload.get("contract_id") or "").strip()
            if contract_id and contract_id != edition["contract_id"]:
                raise ConflictError(
                    "presale contract_id does not match the contract bound to the edition",
                    code="PRESALE_CONTRACT_MISMATCH",
                    details={"edition_id": edition_id,
                             "edition_contract_id": edition["contract_id"],
                             "requested_contract_id": contract_id},
                )
            contract_id = edition["contract_id"]
            quantity = self._validate_positive_int(payload.get("quantity"), "quantity")
            unit_amount = as_cents(payload.get("unit_amount_cents"), "unit_amount_cents")

            raw_prefs = payload.get("warehouse_ids") or payload.get("warehouse_preferences")
            if not isinstance(raw_prefs, list) or not raw_prefs:
                raise ApiError(
                    "warehouse_ids must be a non-empty preference-ordered list",
                    code="WAREHOUSE_PREFS_REQUIRED",
                )
            prefs: list[str] = []
            seen: set[str] = set()
            for index, item in enumerate(raw_prefs):
                wid = item if isinstance(item, str) else (
                    item.get("warehouse_id") if isinstance(item, dict) else None
                )
                wid = str(wid or "").strip()
                if not wid:
                    raise ApiError(f"warehouse_ids[{index}] must be a warehouse id string",
                                   code="INVALID_WAREHOUSE_PREF")
                if wid in seen:
                    raise ApiError(f"duplicate warehouse in preference list: {wid}",
                                   code="DUPLICATE_WAREHOUSE_PREF")
                seen.add(wid)
                self._ensure_warehouse_conn(conn, wid)
                prefs.append(wid)

            reservation = quantity * unit_amount
            consumed = self._receipt_consumed_cents(conn, receipt_id)
            reserved = self._presale_reserved_cents(conn, receipt_id)
            free = int(receipt["amount_cents"]) - consumed - reserved
            if reservation > free:
                raise ConflictError(
                    "presale reservation would exceed the receipt's available quota "
                    "(historical delivery consumption plus unshipped presale reservations)",
                    code="PRESALE_CAPACITY_EXCEEDED",
                    details={
                        "receipt_id": receipt_id,
                        "currency": receipt["currency"],
                        "receipt_amount_cents": int(receipt["amount_cents"]),
                        "historical_consumed_cents": consumed,
                        "presale_reserved_cents": reserved,
                        "available_quota_cents": free,
                        "requested_reservation_cents": reservation,
                        "overage_cents": reservation - free,
                    },
                )

            seq = self._next_seq(conn)  # type: ignore[attr-defined]
            now = self._presale_now()
            conn.execute(
                "INSERT INTO presale_orders(presale_id, receipt_id, edition_id, contract_id, quantity, "
                "unit_amount_cents, warehouse_prefs_json, reserved_cents, shipped_qty, status, "
                "cancel_id, cancel_reason, cancelled_at, created_at, created_seq, idempotency_key, "
                "request_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'active', NULL, NULL, NULL, ?, ?, ?, ?)",
                (presale_id, receipt_id, edition_id, contract_id, quantity, unit_amount,
                 json.dumps(prefs, ensure_ascii=False), reservation, now, seq, key,
                 json.dumps(payload, ensure_ascii=False, default=str)),
            )
            self._log_op(conn, "presale.create", presale_id, key,  # type: ignore[attr-defined]
                         {"receipt_id": receipt_id, "edition_id": edition_id,
                          "quantity": quantity, "unit_amount_cents": unit_amount,
                          "reserved_cents": reservation, "warehouse_prefs": prefs})
            result = self._presale_detail_conn(conn, presale_id)
            self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
            return result

    def list_presales(self) -> list[dict[str, Any]]:
        with self.lock:
            ids = [
                str(r["presale_id"])
                for r in self.conn.execute(
                    "SELECT presale_id FROM presale_orders ORDER BY created_seq ASC, presale_id ASC"
                )
            ]
            return [self._presale_detail_conn(self.conn, pid) for pid in ids]

    def get_presale(self, presale_id: str) -> dict[str, Any]:
        with self.lock:
            return self._presale_detail_conn(self.conn, presale_id)

    def _box_dict_conn(self, conn: Any, box_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM presale_boxes WHERE box_id = ?", (box_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"box not found: {box_id}", code="BOX_NOT_FOUND")
        box = dict(row)
        shipment_row = conn.execute(
            "SELECT * FROM presale_shipments WHERE box_id = ?", (box_id,)
        ).fetchone()
        if shipment_row is not None:
            shipment = dict(shipment_row)
            shipment["piece_nos"] = json.loads(shipment["piece_nos_json"])
            shipment.pop("piece_nos_json", None)
            shipment["pieces"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT piece_no, amount_cents, status, voucher_id FROM pieces "
                    "WHERE delivery_id = ? ORDER BY piece_no ASC",
                    (shipment["delivery_id"],),
                )
            ]
            box["shipment"] = shipment
        else:
            box["shipment"] = None
        return box

    def get_box(self, box_id: str) -> dict[str, Any]:
        with self.lock:
            return self._box_dict_conn(self.conn, box_id)

    def _presale_detail_conn(self, conn: Any, presale_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM presale_orders WHERE presale_id = ?", (presale_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"presale not found: {presale_id}", code="PRESALE_NOT_FOUND")
        order = dict(row)
        prefs = [str(w) for w in json.loads(order["warehouse_prefs_json"])]
        order["warehouse_preferences"] = [
            {"warehouse_id": w, "position": i} for i, w in enumerate(prefs)
        ]

        receipt = dict(conn.execute(
            "SELECT * FROM receipts WHERE receipt_id = ?", (order["receipt_id"],)).fetchone())
        consumed = self._receipt_consumed_cents(conn, order["receipt_id"])
        reserved_all = self._presale_reserved_cents(conn, order["receipt_id"])
        receipt["historical_consumed_cents"] = consumed
        receipt["presale_reserved_cents_all_orders"] = reserved_all
        receipt["available_quota_cents"] = int(receipt["amount_cents"]) - consumed - reserved_all
        receipt["available_to_reserve_cents"] = receipt["available_quota_cents"]
        order["receipt"] = receipt

        edition = self._edition_dict_conn(conn, order["edition_id"])
        order["edition"] = edition
        order["contract"] = self._contract_dict(conn, order["contract_id"])  # type: ignore[attr-defined]

        order["boxes"] = [
            self._box_dict_conn(conn, str(r["box_id"]))
            for r in conn.execute(
                "SELECT box_id FROM presale_boxes WHERE presale_id = ? "
                "ORDER BY created_seq ASC, box_id ASC",
                (presale_id,),
            )
        ]
        cancel_row = conn.execute(
            "SELECT * FROM presale_cancels WHERE presale_id = ?", (presale_id,)
        ).fetchone()
        order["cancel"] = dict(cancel_row) if cancel_row is not None else None

        # Current deterministic plan for this order (active orders only).
        if order["status"] == "active":
            facts = self._gather_plan_facts(conn, order["edition_id"])
            alloc, quantities, _prefs = self._compute_allocations(conn, order["edition_id"])
            order["plan"] = self._plan_order_view(order, alloc, quantities, facts)
        else:
            order["plan"] = None
        return order

    # ------------------------------------------------------------------
    # Packing and unpacking
    # ------------------------------------------------------------------

    def create_box(self, presale_id: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        payload = dict(payload or {})
        pid = str(payload.get("presale_id") or presale_id or "").strip()
        if not pid:
            raise ApiError("presale_id is required", code="PRESALE_ID_REQUIRED")
        payload["presale_id"] = pid
        with self._tx() as conn:  # type: ignore[attr-defined]
            key, request_hash, cached = self._idem_check(conn, "presale.box_create", payload)  # type: ignore[attr-defined]
            if cached is not None:
                return cached
            order = conn.execute(
                "SELECT * FROM presale_orders WHERE presale_id = ?", (pid,)
            ).fetchone()
            if order is None:
                raise NotFoundError(f"presale not found: {pid}", code="PRESALE_NOT_FOUND")
            if order["status"] != "active":
                raise ConflictError(
                    f"presale {pid} is {order['status']}; no new boxes can be packed",
                    code="PRESALE_CANCELLED",
                )
            box_id = str(payload.get("box_id") or self._presale_new_id("BOX")).strip()
            existing_box = conn.execute(
                "SELECT * FROM presale_boxes WHERE box_id = ?", (box_id,)
            ).fetchone()
            seq = self._next_seq(conn)  # type: ignore[attr-defined]
            if existing_box is not None:
                if (existing_box["presale_id"], existing_box["warehouse_id"],
                        int(existing_box["quantity"])) != (
                        pid, str(payload.get("warehouse_id") or "").strip(),
                        self._validate_positive_int(payload.get("quantity"), "quantity")):
                    raise ConflictError(
                        f"box_id {box_id} was already used with different details",
                        code="BOX_ID_CONFLICT", details={"box_id": box_id},
                    )
                result = self._presale_detail_conn(conn, pid)
                result["replayed_box"] = True
                self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
                return result

            warehouse_id = str(payload.get("warehouse_id") or "").strip()
            warehouse = self._ensure_warehouse_conn(conn, warehouse_id)
            prefs = [str(w) for w in json.loads(order["warehouse_prefs_json"])]
            if warehouse_id not in prefs:
                raise ApiError(
                    f"warehouse {warehouse_id} is not in the presale preference list",
                    code="WAREHOUSE_NOT_ALLOWED",
                    details={"warehouse_id": warehouse_id, "warehouse_preferences": prefs},
                )
            quantity = self._validate_positive_int(payload.get("quantity"), "quantity")

            # The box may only consume quantity the current plan assigns to
            # this order at this warehouse for its unpacked demand.
            facts = self._gather_plan_facts(conn, order["edition_id"])
            alloc, quantities, _prefs = self._compute_allocations(conn, order["edition_id"])
            planned = int(alloc.get((pid, warehouse_id), 0))
            if quantity > planned:
                raise ConflictError(
                    "box quantity exceeds the quantity currently planned for this "
                    "presale at this warehouse",
                    code="BOX_QTY_EXCEEDS_PLAN",
                    details={"presale_id": pid, "warehouse_id": warehouse_id,
                             "planned_qty": planned, "requested_qty": quantity},
                )
            stock = self._stock_row_conn(conn, warehouse_id, order["edition_id"])
            if int(stock["available_qty"]) < quantity:
                raise ConflictError(
                    "warehouse available stock is insufficient for the box",
                    code="STOCK_INSUFFICIENT",
                    details={"warehouse_id": warehouse_id, "edition_id": order["edition_id"],
                             "available_qty": int(stock["available_qty"]),
                             "requested_qty": quantity},
                )

            now = self._presale_now()
            conn.execute(
                "INSERT INTO presale_boxes(box_id, presale_id, edition_id, warehouse_id, quantity, "
                "status, shipment_id, packed_at, shipped_at, unpacked_at, cancelled_at, created_at, "
                "created_seq, idempotency_key, request_json) "
                "VALUES (?, ?, ?, ?, ?, 'packed', NULL, ?, NULL, NULL, NULL, ?, ?, ?, ?)",
                (box_id, pid, order["edition_id"], warehouse_id, quantity, now, now, seq, key,
                 json.dumps(payload, ensure_ascii=False, default=str)),
            )
            # Packed copies leave available stock and are locked to this box.
            cur = conn.execute(
                "UPDATE warehouse_stock SET available_qty = available_qty - ?, updated_at = ? "
                "WHERE warehouse_id = ? AND edition_id = ? AND available_qty >= ?",
                (quantity, now, warehouse_id, order["edition_id"], quantity),
            )
            if cur.rowcount != 1:
                raise ConflictError("stock changed while packing", code="STOCK_INSUFFICIENT")
            self._log_op(conn, "presale.box_pack", box_id, key,  # type: ignore[attr-defined]
                         {"presale_id": pid, "warehouse_id": warehouse_id, "quantity": quantity})
            result = self._presale_detail_conn(conn, pid)
            result["last_box_id"] = box_id
            self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
            return result

    def unpack_box(self, box_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        payload["box_id"] = box_id
        with self._tx() as conn:  # type: ignore[attr-defined]
            key, request_hash, cached = self._idem_check(conn, "presale.box_unpack", payload)  # type: ignore[attr-defined]
            if cached is not None:
                return cached
            box = conn.execute(
                "SELECT * FROM presale_boxes WHERE box_id = ?", (box_id,)
            ).fetchone()
            if box is None:
                raise NotFoundError(f"box not found: {box_id}", code="BOX_NOT_FOUND")
            seq = self._next_seq(conn)  # type: ignore[attr-defined]
            if box["status"] == "unpacked":
                result = self._presale_detail_conn(conn, box["presale_id"])
                result["replayed_unpack"] = True
                self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
                return result
            if box["status"] == "shipped":
                raise ConflictError(
                    "a shipment-confirmed box cannot be unpacked",
                    code="BOX_ALREADY_SHIPPED", details={"box_id": box_id},
                )
            if box["status"] == "cancelled":
                raise ConflictError(
                    "box was released by presale cancellation and cannot be unpacked",
                    code="BOX_CANCELLED", details={"box_id": box_id},
                )
            now = self._presale_now()
            conn.execute(
                "UPDATE presale_boxes SET status = 'unpacked', unpacked_at = ? WHERE box_id = ?",
                (now, box_id),
            )
            self._add_stock_conn(conn, box["warehouse_id"], box["edition_id"], int(box["quantity"]))
            self._log_op(conn, "presale.box_unpack", box_id, key,  # type: ignore[attr-defined]
                         {"presale_id": box["presale_id"], "warehouse_id": box["warehouse_id"],
                          "quantity": int(box["quantity"])})
            result = self._presale_detail_conn(conn, box["presale_id"])
            result["last_unpacked_box_id"] = box_id
            self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
            return result

    # ------------------------------------------------------------------
    # Shipment confirmation -> register real delivery + numbered pieces
    # ------------------------------------------------------------------

    def ship_box(self, box_id: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        payload = dict(payload or {})
        box_id = str(payload.get("box_id") or box_id or "").strip()
        if not box_id:
            raise ApiError("box_id is required", code="BOX_ID_REQUIRED")
        payload["box_id"] = box_id
        with self._tx() as conn:  # type: ignore[attr-defined]
            key, request_hash, cached = self._idem_check(conn, "presale.box_ship", payload)  # type: ignore[attr-defined]
            if cached is not None:
                return cached
            box = conn.execute(
                "SELECT * FROM presale_boxes WHERE box_id = ?", (box_id,)
            ).fetchone()
            if box is None:
                raise NotFoundError(f"box not found: {box_id}", code="BOX_NOT_FOUND")

            # Duplicate confirmation of an already shipped box replays the
            # original shipment; it can never register pieces twice.
            if box["status"] == "shipped":
                result = self._presale_detail_conn(conn, box["presale_id"])
                result["replayed_shipment"] = True
                result["shipped_box_id"] = box_id
                seq = int(box["created_seq"])
                self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
                return result
            if box["status"] != "packed":
                raise ConflictError(
                    f"box {box_id} is {box['status']} and cannot be shipped",
                    code="BOX_NOT_PACKED", details={"box_id": box_id, "status": box["status"]},
                )

            order = conn.execute(
                "SELECT * FROM presale_orders WHERE presale_id = ?", (box["presale_id"],)
            ).fetchone()
            if order is None or order["status"] != "active":
                raise ConflictError("presale is no longer active", code="PRESALE_CANCELLED")

            raw_nos = payload.get("piece_nos")
            if not isinstance(raw_nos, list) or not raw_nos:
                raise ApiError("piece_nos must be a non-empty list of global piece numbers",
                               code="PIECE_NOS_REQUIRED")
            piece_nos: list[int] = []
            seen: set[int] = set()
            for index, value in enumerate(raw_nos):
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise ApiError(f"piece_nos[{index}] must be a positive integer",
                                   code="INVALID_PIECE_NO")
                if value in seen:
                    raise ConflictError(f"duplicate piece number in box: {value}",
                                         code="DUPLICATE_PIECE_NO")
                seen.add(value)
                if conn.execute("SELECT 1 FROM pieces WHERE piece_no = ?", (value,)).fetchone():
                    raise ConflictError(
                        f"piece number {value} has already been claimed",
                        code="PIECE_ALREADY_CLAIMED", details={"piece_no": value},
                    )
                piece_nos.append(value)
            if len(piece_nos) != int(box["quantity"]):
                raise ApiError(
                    f"piece_nos count {len(piece_nos)} does not match box quantity "
                    f"{int(box['quantity'])}",
                    code="PIECE_COUNT_MISMATCH",
                    details={"box_id": box_id, "box_quantity": int(box["quantity"]),
                             "piece_count": len(piece_nos)},
                )

            shipment_id = str(payload.get("shipment_id") or self._presale_new_id("SHP")).strip()
            if conn.execute(
                "SELECT 1 FROM presale_shipments WHERE shipment_id = ?", (shipment_id,)
            ).fetchone():
                raise ConflictError(f"shipment already exists: {shipment_id}",
                                     code="SHIPMENT_EXISTS")
            delivery_id = str(payload.get("delivery_id") or f"DLV_{shipment_id}").strip()
            if conn.execute(
                "SELECT 1 FROM deliveries WHERE delivery_id = ?", (delivery_id,)
            ).fetchone():
                raise ConflictError(f"delivery already exists: {delivery_id}",
                                     code="DELIVERY_EXISTS")

            # Freeze the contract ratios as they are at shipment time, exactly
            # like the direct delivery registration does.
            ratio_rows = conn.execute(
                "SELECT partner_id, position, ratio_num, ratio_den FROM contract_ratios "
                "WHERE contract_id = ? ORDER BY position, partner_id",
                (order["contract_id"],),
            ).fetchall()
            if not ratio_rows:
                raise ApiError(
                    f"contract {order['contract_id']} has no partner ratios",
                    code="CONTRACT_RATIOS_EMPTY",
                )
            ratio_snapshot = [dict(r) for r in ratio_rows]
            shipped_at = self._presale_now()
            seq = self._next_seq(conn)  # type: ignore[attr-defined]

            conn.execute(
                "INSERT INTO deliveries(delivery_id, receipt_id, contract_id, delivered_at, "
                "delivered_epoch, created_at, created_seq, idempotency_key, ratio_snapshot_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (delivery_id, order["receipt_id"], order["contract_id"], shipped_at,
                 datetime.now(timezone.utc).timestamp(), shipped_at, seq, key,
                 json.dumps(ratio_snapshot, ensure_ascii=False)),
            )
            for ratio in ratio_snapshot:
                conn.execute(
                    "INSERT INTO delivery_ratios(delivery_id, partner_id, position, ratio_num, ratio_den) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (delivery_id, ratio["partner_id"], ratio["position"],
                     ratio["ratio_num"], ratio["ratio_den"]),
                )
            unit_amount = int(order["unit_amount_cents"])
            for piece_no in piece_nos:
                conn.execute(
                    "INSERT INTO pieces(piece_no, delivery_id, receipt_id, contract_id, amount_cents, "
                    "delivered_at, delivered_epoch, created_at, created_seq, status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'delivered')",
                    (piece_no, delivery_id, order["receipt_id"], order["contract_id"],
                     unit_amount, shipped_at, datetime.now(timezone.utc).timestamp(),
                     shipped_at, self._next_seq(conn)),
                )

            converted_cents = unit_amount * len(piece_nos)
            new_reserved = int(order["reserved_cents"]) - converted_cents
            if new_reserved < 0:
                raise ConflictError("presale reservation would go negative at shipment",
                                     code="RESERVATION_INVARIANT")
            new_shipped = int(order["shipped_qty"]) + len(piece_nos)
            conn.execute(
                "UPDATE presale_orders SET reserved_cents = ?, shipped_qty = ? WHERE presale_id = ?",
                (new_reserved, new_shipped, order["presale_id"]),
            )
            conn.execute(
                "UPDATE presale_boxes SET status = 'shipped', shipment_id = ?, shipped_at = ? "
                "WHERE box_id = ?",
                (shipment_id, shipped_at, box_id),
            )
            conn.execute(
                "INSERT INTO presale_shipments(shipment_id, box_id, presale_id, delivery_id, "
                "piece_count, piece_nos_json, shipped_at, created_at, created_seq, idempotency_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (shipment_id, box_id, order["presale_id"], delivery_id, len(piece_nos),
                 json.dumps(piece_nos), shipped_at, shipped_at, self._next_seq(conn), key),
            )
            self._log_op(conn, "presale.ship", shipment_id, key,  # type: ignore[attr-defined]
                         {"box_id": box_id, "presale_id": order["presale_id"],
                          "delivery_id": delivery_id, "piece_nos": piece_nos,
                          "converted_reserved_cents": converted_cents})

            # Final capacity invariant: registered consumption plus remaining
            # active reservations never exceeds the receipt amount.
            receipt = conn.execute(
                "SELECT amount_cents FROM receipts WHERE receipt_id = ?", (order["receipt_id"],)
            ).fetchone()
            consumed = self._receipt_consumed_cents(conn, order["receipt_id"])
            reserved_all = self._presale_reserved_cents(conn, order["receipt_id"])
            if consumed + reserved_all > int(receipt["amount_cents"]):
                raise ConflictError(
                    "shipment would breach receipt capacity; transaction rolled back",
                    code="RECEIPT_OVERACCEPT",
                )

            result = self._presale_detail_conn(conn, order["presale_id"])
            result["last_shipment_id"] = shipment_id
            result["last_delivery_id"] = delivery_id
            self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
            return result

    # ------------------------------------------------------------------
    # Cancellation
    # ------------------------------------------------------------------

    def cancel_presale(self, presale_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        payload["presale_id"] = presale_id
        with self._tx() as conn:  # type: ignore[attr-defined]
            key, request_hash, cached = self._idem_check(conn, "presale.cancel", payload)  # type: ignore[attr-defined]
            if cached is not None:
                return cached
            order = conn.execute(
                "SELECT * FROM presale_orders WHERE presale_id = ?", (presale_id,)
            ).fetchone()
            if order is None:
                raise NotFoundError(f"presale not found: {presale_id}", code="PRESALE_NOT_FOUND")
            existing_cancel = conn.execute(
                "SELECT * FROM presale_cancels WHERE presale_id = ?", (presale_id,)
            ).fetchone()
            seq = self._next_seq(conn)  # type: ignore[attr-defined]
            if existing_cancel is not None or order["status"] == "cancelled":
                result = self._presale_detail_conn(conn, presale_id)
                result["replayed_cancel"] = True
                self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
                return result

            cancel_id = str(payload.get("cancel_id") or self._presale_new_id("CAN")).strip()
            if conn.execute(
                "SELECT 1 FROM presale_cancels WHERE cancel_id = ?", (cancel_id,)
            ).fetchone():
                raise ConflictError(f"cancel id already exists: {cancel_id}", code="CANCEL_EXISTS")
            reason = payload.get("reason")
            now = self._presale_now()

            # Release every still-packed box: its copies return to the
            # warehouse's available quantity and become replannable.
            packed_boxes = conn.execute(
                "SELECT * FROM presale_boxes WHERE presale_id = ? AND status = 'packed' "
                "ORDER BY created_seq",
                (presale_id,),
            ).fetchall()
            released_box_qty = 0
            for box in packed_boxes:
                qty = int(box["quantity"])
                released_box_qty += qty
                conn.execute(
                    "UPDATE presale_boxes SET status = 'cancelled', cancelled_at = ? "
                    "WHERE box_id = ?",
                    (now, box["box_id"]),
                )
                self._add_stock_conn(conn, box["warehouse_id"], box["edition_id"], qty)

            released_reserved = int(order["reserved_cents"])
            conn.execute(
                "INSERT INTO presale_cancels(cancel_id, presale_id, reason, released_reserved_cents, "
                "released_box_qty, cancelled_box_count, created_at, created_seq, idempotency_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cancel_id, presale_id, reason, released_reserved, released_box_qty,
                 len(packed_boxes), now, seq, key),
            )
            conn.execute(
                "UPDATE presale_orders SET status = 'cancelled', cancel_id = ?, cancel_reason = ?, "
                "cancelled_at = ?, reserved_cents = 0 WHERE presale_id = ?",
                (cancel_id, reason, now, presale_id),
            )
            self._log_op(conn, "presale.cancel", presale_id, key,  # type: ignore[attr-defined]
                         {"cancel_id": cancel_id, "released_reserved_cents": released_reserved,
                          "released_box_qty": released_box_qty,
                          "cancelled_box_count": len(packed_boxes)})
            result = self._presale_detail_conn(conn, presale_id)
            result["last_cancel_id"] = cancel_id
            self._idem_save(conn, key, request_hash, result, seq)  # type: ignore[attr-defined]
            return result
