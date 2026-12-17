"""Offline test for status_audit.py (no network)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import status_audit as sa  # noqa: E402
from config import F_SHIP_REQUEST_ID as KEY, F_SHIPMENT_NUMBER as NUM, F_STATUS  # noqa: E402

passed = failed = 0


def check(name, cond):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")


PO = sa.F_PARENT_ORDER


def row(rid, sid, num, status, order):
    f = {NUM: num, F_STATUS: status, PO: order}
    if sid:
        f[KEY] = sid
    return {"id": rid, "fields": f}


class P17:
    def __init__(self, by_order):
        self.by_order = by_order

    def get_order_shipments(self, order):
        if order == "#BOOM":
            raise RuntimeError("pipe17 down")
        return self.by_order.get(order, [])


class AT:
    def __init__(self, rows):
        self.rows = rows

    def find_records_by_values(self, table, name, fid, values):
        found = {}
        for r in self.rows:
            v = r["fields"].get(KEY)
            if v in values and v not in found:
                found[v] = r
        return found, {}


def sr(sid, num, status, order):
    return {"shipmentId": sid, "extShipmentId": num, "status": status, "extOrderId": order}


print("-- stage mapping")
check("fulfilled vs Arrived matches", sa.stage_pair_kind("Arrived", "fulfilled") is None)
check("sentToFulfillment vs Ready to Book matches",
      sa.stage_pair_kind("Ready to Book", "sentToFulfillment") is None)
check("canceledRestock vs Processing -> cancelled_in_pipe17",
      sa.stage_pair_kind("Processing", "canceledRestock") == "cancelled_in_pipe17")
check("Cancelled vs sentToFulfillment -> cancelled_in_airtable",
      sa.stage_pair_kind("Cancelled", "sentToFulfillment") == "cancelled_in_airtable")
check("fulfilled vs Processing -> shipped_not_in_airtable",
      sa.stage_pair_kind("Processing", "fulfilled") == "shipped_not_in_airtable")
check("In-Transit vs sentToFulfillment -> shipped_not_in_pipe17",
      sa.stage_pair_kind("In-Transit", "sentToFulfillment") == "shipped_not_in_pipe17")
check("Out of Stock vs sentToFulfillment -> at_warehouse_not_in_airtable",
      sa.stage_pair_kind("Out of Stock", "sentToFulfillment") == "at_warehouse_not_in_airtable")
check("Processing vs readyForFulfillment -> ahead_of_pipe17",
      sa.stage_pair_kind("Processing", "readyForFulfillment") == "ahead_of_pipe17")
check("unknown status -> unmapped", sa.stage_pair_kind("Weird", "fulfilled") == "unmapped")
check("every Airtable option used by the sync has a stage",
      all(s in sa.AT_STAGE for s in ("Processing", "In Review", "Out of Stock", "Backordered",
                                      "Ready to Book", "In-Transit", "Arrived", "Cancelled")))

print("-- audit")
active = [
    row("rec1", "S1", "#A", "Arrived", "#A"),            # fulfilled: match
    row("rec2", "S2", "#A.2", "Processing", "#A"),       # canceled in Pipe17
    row("rec3", "", "#B", "Out of Stock", "#B"),         # no SR id
    row("rec4", "S9", "#C", "In-Transit", "#C"),         # SR not on order in Pipe17
    row("rec5", "S5", "#BOOM", "Processing", "#BOOM"),   # Pipe17 error
]
settled = [row("rec6", "S3", "#A.3", "Cancelled", "#A")]  # settled row, SR live
p17 = P17({"#A": [sr("S1", "#A", "fulfilled", "#A"), sr("S2", "#A.2", "canceledRestock", "#A"),
                  sr("S3", "#A.3", "sentToFulfillment", "#A"),
                  sr("S4", "#A.4", "sentToFulfillment", "#A")],
           "#C": []})
findings, stats = sa.audit(p17, AT(active + settled), rows=active)
kinds = sorted((f["kind"], f["shipment_number"]) for f in findings)
check("findings are exactly the expected set", kinds == sorted([
    ("cancelled_in_pipe17", "#A.2"), ("cancelled_in_airtable", "#A.3"),
    ("missing_in_airtable", "#A.4"), ("no_sr_id", "#B"), ("not_found_in_pipe17", "#C")]))
check("matched pair counted", stats["matched"] == 1)
check("Pipe17 error skips the order, never raises", stats["order_errors"] == 1)
check("records link to Airtable",
      next(f for f in findings if f["shipment_number"] == "#A.2")["airtable_link"].endswith("/rec2"))

print("-- report")
csv_text = sa.to_csv(findings)
check("CSV has a header and one line per finding",
      csv_text.splitlines()[0].startswith("kind,") and len(csv_text.splitlines()) == 6)
txt = sa.summary_text(findings, stats)
check("Slack summary names each kind present",
      "Cancelled in Pipe17, live in Airtable: 1" in txt and "Live SR with no Airtable row: 1" in txt)
check("all-clear summary", "Every audited shipment agrees" in sa.summary_text([], {"matched": 3}))
check("formula excludes settled statuses",
      '{Status}!="Completed"' in sa.active_rows_formula())

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
