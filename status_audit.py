"""Status audit: Airtable Shipments vs Pipe17 shipping requests. READ-ONLY.

Answers "do the statuses agree across systems?" for every active shipment. It writes
nothing to Airtable or Pipe17. It posts a summary to Slack and logs every finding as a
CSV line, so a run's log is the full report.

Statuses can't match one to one. Pipe17 stops at "fulfilled" once the warehouse ships,
while Airtable carries the shipment on (In-Transit, Arrived, Scheduled...). So both sides
are reduced to a STAGE and compared by stage:

  stage      Pipe17 SR status                         Airtable Shipment Status
  pending    draft, new, readyForFulfillment,         Out of Stock, Backordered, In Review,
             reviewRequired, onHold                   On Hold, Ready for Ops, PENDING_*...
  warehouse  sentToFulfillment, readyToShip           Processing, Ready to Book, Freight
                                                      Request Sent, Booked, On Dock, Waiting
                                                      On Split Order
  shipped    fulfilled, partialShipped, shipped,      In-Transit, Arrived, Arrived Damaged,
             inTransit, delivered                     Arrived/OnHold, Scheduled, Delivered
                                                      with Open Items, Completed, Claimed, Lost
  cancelled  canceled, canceledRestock, returned      Cancelled, CANCELLED, Replaced

"fulfilled" in Pipe17 next to "Arrived" in Airtable is a match. A finding is a pair whose
stages differ, named by what it means for Ops:

  cancelled_in_pipe17      Pipe17 cancelled the SR; Airtable still shows it live
  cancelled_in_airtable    Airtable shows Cancelled; the SR is live in Pipe17
  shipped_not_in_airtable  Pipe17 says shipped; Airtable is still before shipping
  shipped_not_in_pipe17    Airtable says shipped/arrived; the warehouse never marked it
                           fulfilled in Pipe17 (a process gap at the warehouse)
  at_warehouse_not_in_airtable   Pipe17 sent it to the warehouse; Airtable still pending
  ahead_of_pipe17          Airtable is at the warehouse stage; Pipe17 hasn't sent it
  missing_in_airtable      a live SR on an audited order has no Airtable row
  not_found_in_pipe17      the row's SR ID isn't on its order in Pipe17
  no_sr_id                 active row with no SR ID, so it can't be compared
  unmapped                 a status this audit doesn't know (add it to the stage maps)

Scope: every Shipments row whose Status is not settled (Completed, Cancelled, Replaced,
Lost, Claimed), plus every other SR and row on those rows' orders. One Pipe17 call per
order, two Airtable reads per order.

Run:
  python status_audit.py                 # full audit, Slack summary + CSV in the log
  python status_audit.py --csv out.csv   # also write the CSV to a file
  python status_audit.py --no-slack      # log only
"""
import csv
import io
import logging
import sys
from collections import Counter, defaultdict

from config import (
    SHIPMENTS_TABLE, F_SHIP_REQUEST_ID, SHIP_REQUEST_ID_NAME, F_SHIPMENT_NUMBER, F_STATUS,
    AIRTABLE_BASE_ID,
)

log = logging.getLogger("status-audit")

F_PARENT_ORDER = "fldgZr3LPyACbuaPv"      # Shipments "Parent Order (FX)"
STATUS_NAME = "Status"

P17_STAGE = {
    "draft": "pending", "new": "pending", "readyForFulfillment": "pending",
    "reviewRequired": "pending", "onHold": "pending",
    "sentToFulfillment": "warehouse", "readyToShip": "warehouse",
    "fulfilled": "shipped", "partialShipped": "shipped", "shipped": "shipped",
    "inTransit": "shipped", "delivered": "shipped",
    "canceled": "cancelled", "canceledRestock": "cancelled", "returned": "cancelled",
}
AT_STAGE = {
    "Out of Stock": "pending", "Backordered": "pending", "In Review": "pending",
    "On Hold": "pending", "Ready for Ops": "pending", "PENDING_FULFILLMENT": "pending",
    "PENDING_FULFILLMENT - RESOLVED": "pending", "AWAITING_3PL_EXPORT": "pending",
    "UNRESOLVED": "pending", "UNRESOLVED - OUT_OF_STOCK": "pending",
    "UNRESOLVED - MISSING_ORDER_INFO": "pending",
    "UNRESOLVED - MISSING_PICKING_LOCATION": "pending",
    "UNRESOLVED - MISSING_PRODUCT_INFO": "pending", "Unresolved Shipment Error": "pending",
    "QA Review": "pending",
    "Processing": "warehouse", "Ready to Book": "warehouse",
    "Freight Request Sent": "warehouse", "Booked": "warehouse", "On Dock": "warehouse",
    "Waiting On Split Order": "warehouse",
    "In-Transit": "shipped", "Arrived": "shipped", "Arrived Damaged": "shipped",
    "Arrived/OnHold": "shipped", "Scheduled": "shipped",
    "Delivered with Open Items": "shipped", "Completed": "shipped", "Claimed": "shipped",
    "Lost": "shipped",
    "Cancelled": "cancelled", "CANCELLED": "cancelled", "Replaced": "cancelled",
}
# Rows in these statuses are settled: they are not audited on their own, only when
# another row on the same order brings the order into scope.
SETTLED = ("Completed", "Cancelled", "CANCELLED", "Replaced", "Lost", "Claimed")
LIVE_P17_STAGES = ("pending", "warehouse", "shipped")

KINDS = [
    ("cancelled_in_pipe17", "Cancelled in Pipe17, live in Airtable"),
    ("cancelled_in_airtable", "Cancelled in Airtable, live in Pipe17"),
    ("shipped_not_in_airtable", "Shipped in Pipe17, Airtable not updated"),
    ("shipped_not_in_pipe17", "Shipped/arrived in Airtable, not fulfilled in Pipe17"),
    ("at_warehouse_not_in_airtable", "Sent to warehouse in Pipe17, Airtable still pending"),
    ("ahead_of_pipe17", "Airtable at warehouse stage, Pipe17 hasn't sent it"),
    ("missing_in_airtable", "Live SR with no Airtable row"),
    ("not_found_in_pipe17", "Row's SR ID not found in Pipe17"),
    ("no_sr_id", "Active row with no SR ID (can't compare)"),
    ("unmapped", "Status this audit doesn't know"),
]
KIND_LABEL = dict(KINDS)
CSV_COLUMNS = ["kind", "order", "shipment_number", "airtable_status", "pipe17_status",
               "sr_id", "record_id", "airtable_link"]


def stage_pair_kind(at_status, p17_status):
    """Finding kind for one row/SR pair, or None when the stages agree."""
    a = AT_STAGE.get(at_status or "")
    p = P17_STAGE.get(p17_status or "")
    if a is None or p is None:
        return "unmapped"
    if a == p:
        return None
    if p == "cancelled":
        return "cancelled_in_pipe17"
    if a == "cancelled":
        return "cancelled_in_airtable"
    if p == "shipped":
        return "shipped_not_in_airtable"
    if a == "shipped":
        return "shipped_not_in_pipe17"
    if p == "warehouse":
        return "at_warehouse_not_in_airtable"
    return "ahead_of_pipe17"


def _status(fields):
    v = (fields or {}).get(F_STATUS)
    if isinstance(v, dict):
        v = v.get("name")
    return v or ""


def _link(record_id):
    return f"https://airtable.com/{AIRTABLE_BASE_ID}/{SHIPMENTS_TABLE}/{record_id}"


def active_rows_formula():
    return "AND(%s)" % ",".join('{%s}!="%s"' % (STATUS_NAME, s) for s in SETTLED)


def audit(p17, at, rows=None):
    """Run the audit. `rows` (Airtable records) can be injected for tests; otherwise the
    active Shipments rows are read. Returns a list of finding dicts (CSV_COLUMNS) and a
    stats dict."""
    if rows is None:
        rows = at.list_records(SHIPMENTS_TABLE, active_rows_formula(),
                               field_ids=[F_SHIP_REQUEST_ID, F_SHIPMENT_NUMBER, F_STATUS,
                                          F_PARENT_ORDER])
    findings = []
    stats = Counter()
    orders = defaultdict(list)
    for r in rows:
        f = r.get("fields") or {}
        order = f.get(F_PARENT_ORDER)
        stats["active_rows"] += 1
        if not f.get(F_SHIP_REQUEST_ID):
            findings.append(_finding("no_sr_id", order, f.get(F_SHIPMENT_NUMBER),
                                     _status(f), "", "", r["id"]))
            continue
        if order:
            orders[str(order)].append(r)
        else:
            findings.append(_finding("not_found_in_pipe17", "", f.get(F_SHIPMENT_NUMBER),
                                     _status(f), "", f.get(F_SHIP_REQUEST_ID), r["id"]))

    for order in sorted(orders):
        stats["orders"] += 1
        try:
            srs = [s for s in (p17.get_order_shipments(order) or []) if s.get("shipmentId")]
        except Exception:
            log.exception("Pipe17 lookup failed for %s; order skipped", order)
            stats["order_errors"] += 1
            continue
        by_sid = {s["shipmentId"]: s for s in srs}
        # Every row for every SR on the order (settled ones too), so a cancel on either
        # side is caught even when the other row is the only active one.
        try:
            keyed, _dupes = at.find_records_by_values(
                SHIPMENTS_TABLE, SHIP_REQUEST_ID_NAME, F_SHIP_REQUEST_ID, list(by_sid))
        except Exception:
            log.exception("Airtable lookup failed for %s; order skipped", order)
            stats["order_errors"] += 1
            continue
        rows_by_sid = {sid: rec for sid, rec in keyed.items()}
        for r in orders[order]:
            sid = (r.get("fields") or {}).get(F_SHIP_REQUEST_ID)
            rows_by_sid.setdefault(sid, r)

        for sid, rec in sorted(rows_by_sid.items()):
            f = rec.get("fields") or {}
            sr = by_sid.get(sid)
            stats["pairs"] += 1
            if sr is None:
                findings.append(_finding("not_found_in_pipe17", order, f.get(F_SHIPMENT_NUMBER),
                                         _status(f), "", sid, rec["id"]))
                continue
            kind = stage_pair_kind(_status(f), sr.get("status"))
            if kind:
                findings.append(_finding(kind, order, sr.get("extShipmentId"), _status(f),
                                         sr.get("status"), sid, rec["id"]))
            else:
                stats["matched"] += 1
        for sid, sr in sorted(by_sid.items()):
            if sid not in rows_by_sid and P17_STAGE.get(sr.get("status")) in LIVE_P17_STAGES:
                findings.append(_finding("missing_in_airtable", order, sr.get("extShipmentId"),
                                         "", sr.get("status"), sid, ""))
    stats["findings"] = len(findings)
    return findings, dict(stats)


def _finding(kind, order, number, at_status, p17_status, sid, record_id):
    return {"kind": kind, "order": order or "", "shipment_number": number or "",
            "airtable_status": at_status or "", "pipe17_status": p17_status or "",
            "sr_id": sid or "", "record_id": record_id or "",
            "airtable_link": _link(record_id) if record_id else ""}


def to_csv(findings):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_COLUMNS)
    w.writeheader()
    order = {k: i for i, (k, _) in enumerate(KINDS)}
    for row in sorted(findings, key=lambda r: (order.get(r["kind"], 99), r["order"],
                                               r["shipment_number"])):
        w.writerow(row)
    return buf.getvalue()


def summary_text(findings, stats, examples=8):
    """Slack summary: counts per kind plus a few examples each, newest kinds first."""
    by_kind = defaultdict(list)
    for f in findings:
        by_kind[f["kind"]].append(f)
    head = (f"*Weekly status audit: Airtable vs Pipe17* (read-only)\n"
            f"{stats.get('active_rows', 0)} active shipment rows on {stats.get('orders', 0)} "
            f"orders. {stats.get('matched', 0)} match, {len(findings)} to review.")
    if stats.get("order_errors"):
        head += f" {stats['order_errors']} order(s) could not be checked (see log)."
    if not findings:
        return head + "\n:white_check_mark: Every audited shipment agrees."
    lines = [head]
    for kind, label in KINDS:
        items = by_kind.get(kind)
        if not items:
            continue
        lines.append(f"\n*{label}: {len(items)}*")
        for f in sorted(items, key=lambda r: (r["order"], r["shipment_number"]))[:examples]:
            at_s = f["airtable_status"] or "no row"
            p_s = f["pipe17_status"] or "not in Pipe17"
            num = f["shipment_number"] or f["order"] or f["record_id"]
            ref = f"<{f['airtable_link']}|{num}>" if f["airtable_link"] else num
            lines.append(f"• {ref}: Airtable {at_s} / Pipe17 {p_s}")
        if len(items) > examples:
            lines.append(f"  …and {len(items) - examples} more (full list in the run log)")
    return "\n".join(lines)


def main(argv):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    import airtable_client as at
    import pipe17_client as p17
    import notify
    findings, stats = audit(p17, at)
    text = to_csv(findings)
    log.info("Status audit: %s", stats)
    for line in text.splitlines():
        log.info("AUDIT_CSV %s", line)
    if "--csv" in argv:
        i = argv.index("--csv")
        path = argv[i + 1] if i + 1 < len(argv) else "status_audit.csv"
        with open(path, "w", newline="") as fh:
            fh.write(text)
        log.info("Wrote %s", path)
    if "--no-slack" not in argv:
        notify.slack(summary_text(findings, stats))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
