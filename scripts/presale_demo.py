#!/usr/bin/env python3
"""Runnable end-to-end demo of the pre-sale fulfillment API.

By default the script starts the clearing HTTP service in-process on an
ephemeral port with a temporary SQLite database and walks the headline
scenario from the specification:

    甲 orders one copy, may ship from East or West (prefers East);
    乙 orders one copy, may ship only from East;
    East and West each hold one copy.
    The plan must assign 甲 -> West and 乙 -> East (the earlier order keeps
    its satisfied quantity but its warehouse is reassigned).

Then it packs, ships with global piece numbers (which registers real
delivery pieces in the existing clearing ledger), replays a duplicate
shipment, and traces the presale via its receipt.

Run from the repository root:

    python3 scripts/presale_demo.py

Or against an already running server:

    python3 scripts/presale_demo.py --url http://127.0.0.1:8080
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
from typing import Any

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


def run_scenario(base_url: str) -> None:
    step(base_url, "health", "GET", "/health")

    step(base_url, "partner", "POST", "/api/partners",
         {"partner_id": "P_DEMO", "name": "demo 合作方"})
    step(base_url, "contract (solo 100%)", "POST", "/api/contracts",
         {"contract_id": "C_DEMO", "work_title": "演示画册",
          "ratios": [{"partner_id": "P_DEMO", "ratio": "1"}]})
    step(base_url, "east warehouse", "POST", "/api/warehouses",
         {"warehouse_id": "E", "name": "东仓"})
    step(base_url, "west warehouse", "POST", "/api/warehouses",
         {"warehouse_id": "W", "name": "西仓"})
    step(base_url, "edition -> contract", "POST", "/api/editions",
         {"edition_id": "ED_DEMO", "contract_id": "C_DEMO", "title": "演示版次1"})
    step(base_url, "shared receipt", "POST", "/api/receipts",
         {"receipt_id": "R_DEMO", "currency": "CNY", "amount_cents": 100_000})

    step(base_url, "arrive East one", "POST", "/api/stock/arrivals",
         {"arrival_id": "ARR_DEMO_E", "warehouse_id": "E", "edition_id": "ED_DEMO", "quantity": 1})
    step(base_url, "arrive West one", "POST", "/api/stock/arrivals",
         {"arrival_id": "ARR_DEMO_W", "warehouse_id": "W", "edition_id": "ED_DEMO", "quantity": 1})

    step(base_url, "presale 甲 (pref E then W)", "POST", "/api/presales",
         {"presale_id": "JIA", "receipt_id": "R_DEMO", "edition_id": "ED_DEMO",
          "quantity": 1, "unit_amount_cents": 10_000, "warehouse_ids": ["E", "W"]})
    step(base_url, "presale 乙 (East only)", "POST", "/api/presales",
         {"presale_id": "YI", "receipt_id": "R_DEMO", "edition_id": "ED_DEMO",
          "quantity": 1, "unit_amount_cents": 10_000, "warehouse_ids": ["E"]})

    plan = step(base_url, "fulfillment plan", "GET", "/api/fulfillment/plan")
    by_id = {o["presale_id"]: o for o in plan["orders"]}
    jia_alloc = by_id["JIA"]["allocations"]
    yi_alloc = by_id["YI"]["allocations"]
    print(f"       plan 甲 allocations: {jia_alloc}")
    print(f"       plan 乙 allocations: {yi_alloc}")
    assert jia_alloc == [{"warehouse_id": "W", "planned_qty": 1}], jia_alloc
    assert yi_alloc == [{"warehouse_id": "E", "planned_qty": 1}], yi_alloc
    print("       ASSERTION PASSED: 甲 -> 西仓, 乙 -> 东仓")

    step(base_url, "pack 甲 at West", "POST", "/api/presales/JIA/boxes",
         {"box_id": "BOX_JIA", "warehouse_id": "W", "quantity": 1})
    step(base_url, "pack 乙 at East", "POST", "/api/presales/YI/boxes",
         {"box_id": "BOX_YI", "warehouse_id": "E", "quantity": 1})

    shipped_jia = step(base_url, "ship 甲 box with piece 3101", "POST",
                       "/api/boxes/BOX_JIA/ship", {"piece_nos": [3101]})
    step(base_url, "ship 乙 box with piece 3102", "POST",
         "/api/boxes/BOX_YI/ship", {"piece_nos": [3102]})

    replay = step(base_url, "duplicate shipment replays", "POST",
                  "/api/boxes/BOX_JIA/ship", {"piece_nos": [3101]})
    assert replay.get("replayed_shipment") is True

    detail = step(base_url, "trace presale 甲", "GET", "/api/presales/JIA")
    box = detail["boxes"][0]
    print(f"       box {box['box_id']}: status={box['status']} "
          f"pieces={box['shipment']['piece_nos']} delivery={box['shipment']['delivery_id']}")
    print(f"       receipt {detail['receipt']['receipt_id']}: "
          f"amount={detail['receipt']['amount_cents']} cents, "
          f"consumed={detail['receipt']['historical_consumed_cents']}, "
          f"reserved={detail['receipt']['presale_reserved_cents_all_orders']}")

    piece = step(base_url, "existing ledger sees piece 3101", "GET",
                 "/api/reconciliation/pieces/3101")
    assert piece["ok"] is True
    print("       piece 3101 is registered in the existing delivery/clearing ledger")

    # A transfer + cancellation release demonstration.
    step(base_url, "arrive 4 more at East", "POST", "/api/stock/arrivals",
         {"arrival_id": "ARR_DEMO_E2", "warehouse_id": "E", "edition_id": "ED_DEMO", "quantity": 4})
    step(base_url, "transfer 2 East -> West", "POST", "/api/stock/transfers",
         {"transfer_id": "TR_DEMO", "edition_id": "ED_DEMO",
          "from_warehouse_id": "E", "to_warehouse_id": "W", "quantity": 2})
    arrived = step(base_url, "confirm transfer arrival", "POST",
                    "/api/stock/transfers/TR_DEMO/arrive", {})
    assert arrived["destination_stock"]["available_qty"] == 2

    step(base_url, "presale 丙 qty2 East-only", "POST", "/api/presales",
         {"presale_id": "BING", "receipt_id": "R_DEMO", "edition_id": "ED_DEMO",
          "quantity": 2, "unit_amount_cents": 1000, "warehouse_ids": ["E"]})
    step(base_url, "pack 丙 two copies", "POST", "/api/presales/BING/boxes",
         {"box_id": "BOX_BING", "warehouse_id": "E", "quantity": 2})
    cancelled = step(base_url, "cancel 丙 releases box stock and quota", "POST",
                     "/api/presales/BING/cancel", {"cancel_id": "CAN_BING"})
    assert cancelled["cancel"]["released_reserved_cents"] == 2000
    stock = step(base_url, "final stock", "GET", "/api/stock")
    east = next(x for x in stock["stock"] if x["warehouse_id"] == "E")
    west = next(x for x in stock["stock"] if x["warehouse_id"] == "W")
    print(f"       final available stock: East={east['available_qty']} West={west['available_qty']}")
    # East: +4 arrival, -2 transferred out, -2 packed by 丙 then returned by
    # cancellation => 2.  West: the original JIA copy shipped from W, then the
    # transferred 2 arrived => 2.
    assert east["available_qty"] == 2
    assert west["available_qty"] == 2

    print("\nDemo completed successfully.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the pre-sale fulfillment HTTP demo")
    parser.add_argument("--url", default=None,
                        help="Base URL of a running server; default starts an in-process server")
    args = parser.parse_args(argv)

    httpd = None
    service = None
    tmp = None
    thread = None
    if args.url:
        base_url = args.url.rstrip("/")
    else:
        from clearing_coop.http_server import build_server

        tmp = tempfile.TemporaryDirectory()
        db_path = Path(tmp.name) / "presale-demo.db"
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
