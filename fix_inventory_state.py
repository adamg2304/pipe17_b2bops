"""Phase 1 cleanup: Orders whose Inventory State is flagged ("Partially Out of Stock" /
"Awaiting Inventory") while Pipe17 Exception Flag is empty. Dry run by default; --apply
writes. Never deletes records, never touches formula fields.

For each such order it reads the live Pipe17 order (by Pipe17 Order ID) and its shipping
requests, runs the same inventory_state.compute() the sync uses, and plans:

  write    Pipe17 gives a definite answer: Fully In Stock (note cleared), or a flagged
           state WITH its "OOS: ..." note. Both fields are always written together.
  review   Airtable shows the order cancelled (Parent Order Status "Order Cancelled") but
           the Pipe17 order is still open and waiting on inventory. Pipe17 would say
           "Awaiting Inventory", which is not what Ops want, and the open Pipe17 order may
           route again when stock lands. Not written; cancel the order in Pipe17 first.
  leave    Pipe17 is still routing (compute() returns UNSET) or the order is missing.

Report: reports/inventory_state_dryrun.csv (always written, dry run or apply).

Usage (as the pipe17-airtable-sync job, "Run Cloud Run Job" workflow, args
`fix_inventory_state.py`):
  python fix_inventory_state.py            # dry run + CSV
  python fix_inventory_state.py --apply    # write the `write` group, 10 records/request
Offline (from saved Pipe17 + Airtable JSON, as used for the Dec 8 dry run):
  python fix_inventory_state.py --from-json orders.json shipments.json airtable_rows.json
"""
import argparse
import csv
import json
import logging
import os
import sys

import inventory_state
from config import (
    ORDERS_TABLE, O_ORDER_NUMBER, O_INVENTORY_STATE, O_EXCEPTION_FLAG, O_PIPE17_ORDER_ID,
    INV_PARTIALLY_OOS, INV_AWAITING, INVENTORY_STATE_NAME, O_PARENT_ORDER_STATUS,
    PARENT_STATUS_CANCELLED,
)

log = logging.getLogger("pipe17-airtable")

O_SHIPMENT_STATUSES = "fldfTm8Eod0yKKvOf"     # rollup of Shipments.Status
O_PARENT_STATUS = O_PARENT_ORDER_STATUS        # formula, read-only
EXCEPTION_FLAG_NAME = "Pipe17 Exception Flag"
REPORT = os.path.join("reports", "inventory_state_dryrun.csv")
COLUMNS = ["order_number", "record_id", "current_state", "pipe17_derived_state",
           "exception_text", "shipment_statuses", "reason", "action",
           "parent_order_status", "pipe17_status", "pipe17_routing", "pipe17_exceptions",
           "live_srs", "canceled_srs"]


def scope_formula():
    flagged = ",".join('{%s}="%s"' % (INVENTORY_STATE_NAME, s) for s in (INV_PARTIALLY_OOS, INV_AWAITING))
    return 'AND(OR(%s),{%s}="")' % (flagged, EXCEPTION_FLAG_NAME)


def _sel(v):
    return (v.get("name") if isinstance(v, dict) else v) or ""


def plan_row(row, order, srs):
    f = row.get("fields") or {}
    live = inventory_state.live_shipments(srs)
    base = {
        "order_number": f.get(O_ORDER_NUMBER), "record_id": row["id"],
        "current_state": _sel(f.get(O_INVENTORY_STATE)),
        "shipment_statuses": f.get(O_SHIPMENT_STATUSES) or "",
        "parent_order_status": f.get(O_PARENT_STATUS) or "",
        "pipe17_status": (order or {}).get("status", ""),
        "pipe17_routing": (order or {}).get("routingStatus", ""),
        "pipe17_exceptions": ",".join((order or {}).get("exceptions") or []),
        "live_srs": len(live), "canceled_srs": len(srs or []) - len(live),
    }
    if not order:
        return dict(base, pipe17_derived_state="", exception_text="", action="leave",
                    reason="Pipe17 order not found by Pipe17 Order ID")
    res = inventory_state.compute(order, srs)
    if not res.write:
        return dict(base, pipe17_derived_state="(unchanged)", exception_text="", action="leave",
                    reason="Pipe17 still routing: some lines short, no OOS signal")
    state, note = res.state or "", res.note or ""
    if base["parent_order_status"] == PARENT_STATUS_CANCELLED and state in inventory_state.FLAGGED_STATES:
        return dict(base, pipe17_derived_state=state, exception_text=note, action="review",
                    reason=("Airtable: every shipment cancelled. Pipe17 order is still open "
                            f"({base['pipe17_status']}/{base['pipe17_routing']}), all "
                            f"{base['canceled_srs']} SRs canceled. Cancel it in Pipe17; not written"))
    if base["pipe17_status"] in inventory_state.DONE_ORDER_STATUSES:
        why = "Pipe17 order fulfilled; OOS exception is left over"
    elif state == inventory_state.INV_FULLY_IN_STOCK:
        why = "every shippable line is on a live SR"
        if base["pipe17_exceptions"]:
            why += "; OOS exception is left over"
        if base["canceled_srs"]:
            why += f"; {base['canceled_srs']} canceled SR(s) ignored"
    elif state == "":
        why = f"Pipe17 order {base['pipe17_status']}: clear both"
    else:
        why = "lines still short in Pipe17; note added so state and flag agree"
    return dict(base, pipe17_derived_state=state or "(clear)", exception_text=note,
                action="write", reason=why, _fields={O_INVENTORY_STATE: res.state,
                                                      O_EXCEPTION_FLAG: res.note or None})


def write_report(plan, path=REPORT):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        for p in sorted(plan, key=lambda p: (p["action"], p["order_number"] or "")):
            w.writerow(p)
    return path


def run(rows, fetch, at=None, *, apply=False, report=REPORT):
    """rows: Airtable records in scope. fetch(row) -> (pipe17_order|None, [srs])."""
    plan = []
    for row in rows:
        try:
            order, srs = fetch(row)
        except Exception:
            log.exception("Pipe17 lookup failed for %s", row["id"])
            order, srs = None, []
        plan.append(plan_row(row, order, srs))
    write_report(plan, report)
    counts = {}
    for p in plan:
        counts[p["action"]] = counts.get(p["action"], 0) + 1
    log.info("INVENTORY_SUMMARY %s -> %s%s", json.dumps(counts, sort_keys=True), report,
             "" if apply else " (DRY RUN, nothing written)")
    writes = [p for p in plan if p["action"] == "write"]
    if apply and writes:
        done = at.update_records(ORDERS_TABLE, [(p["record_id"], p["_fields"]) for p in writes],
                                 typecast=False)
        log.info("Wrote Inventory State + Exception Flag on %d order(s)", len(done))
    return plan


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="write the plan (default: dry run)")
    ap.add_argument("--from-json", nargs=3, metavar=("ORDERS", "SHIPMENTS", "AIRTABLE"),
                    help="offline: saved Pipe17 list-orders / list-shipping-requests JSON "
                         "and Airtable rows; never writes")
    ap.add_argument("--report", default=REPORT)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.from_json:
        if args.apply:
            ap.error("--from-json is read-only; run --apply against the live APIs")
        orders = {o["orderId"]: o for o in json.load(open(args.from_json[0]))["orders"]}
        by_order = {}
        for s in json.load(open(args.from_json[1]))["shipments"]:
            by_order.setdefault(s.get("orderId"), []).append(s)
        rows = json.load(open(args.from_json[2]))

        def fetch(row):
            oid = (row.get("fields") or {}).get(O_PIPE17_ORDER_ID)
            return orders.get(oid), by_order.get(oid, [])
        run(rows, fetch, apply=False, report=args.report)
        return

    import airtable_client as at
    import pipe17_client as p17
    rows = at.list_records(ORDERS_TABLE, scope_formula(), field_ids=[
        O_ORDER_NUMBER, O_INVENTORY_STATE, O_EXCEPTION_FLAG, O_PIPE17_ORDER_ID,
        O_SHIPMENT_STATUSES, O_PARENT_STATUS])

    def fetch(row):
        oid = (row.get("fields") or {}).get(O_PIPE17_ORDER_ID)
        order = p17.get_order(oid) if oid else None
        return order, (p17.get_shipments_by_order_id(oid) if order else [])
    run(rows, fetch, at, apply=args.apply, report=args.report)


if __name__ == "__main__":
    sys.exit(main())
