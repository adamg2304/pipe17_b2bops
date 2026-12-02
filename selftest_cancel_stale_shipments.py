"""Offline tests for cancel_stale_shipments. No network, no creds.

Run: PIPE17_API_KEY=x AIRTABLE_API_KEY=x HUBSPOT_TOKEN=x python3 selftest_cancel_stale_shipments.py
"""
import datetime as dt

import cancel_stale_shipments as c
from config import F_SHIP_REQUEST_ID as KEY, F_SHIPMENT_NUMBER as NUM, F_STATUS

passed = failed = 0


def check(name, cond):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")


NOW = dt.datetime(2026, 12, 2, 18, 0, tzinfo=dt.timezone.utc)


def row(rid, sid, status, created="2026-11-10T00:00:00.000Z", num="#BE1"):
    f = {KEY: sid, NUM: num}
    if status is not None:
        f[F_STATUS] = {"id": "sel", "name": status}
    return {"id": rid, "createdTime": created, "fields": f}


SRS = {
    "live": {"shipmentId": "live", "status": "sentToFulfillment"},
    "c1": {"shipmentId": "c1", "status": "canceledRestock", "updatedAt": "2026-11-20T00:00:00Z"},
    "c2": {"shipmentId": "c2", "status": "canceled"},
    "c3": {"shipmentId": "c3", "status": "canceledRestock"},
    "c4": {"shipmentId": "c4", "status": "canceledRestock"},
    "c5": {"shipmentId": "c5", "status": "canceledRestock"},
}
ROWS = [
    row("recLive", "live", "In Review"),
    row("recC1", "c1", "In Review", num="#BE1.2"),
    row("recC2", "c2", "Booked", num="#BE2"),
    row("recC3", "c3", "In-Transit", num="#BE3"),
    row("recC4", "c4", None, created="2026-11-28T00:00:00.000Z", num="#BE4"),
    row("recC5", "c5", "Cancelled", num="#BE5"),
    row("recGone", "gone", "In Review", num="#BE6"),
]


class FakeP17:
    def get_shipping_request(self, sid):
        return SRS.get(sid)


class FakeAT:
    def __init__(self):
        self.formula = None
        self.updates = []

    def list_records(self, table, formula, field_ids=None):
        self.formula = formula
        return ROWS

    def update_records(self, table, updates):
        self.updates.extend(updates)
        return [{"id": rid} for rid, _ in updates]


f = c.scope_formula(45)
check("scope: SR ID set", '{Pipe17 Shipping Request ID}=""' in f and f.startswith("AND(NOT("))
check("scope: last 45 days", "-45, 'days'" in f)
check("scope: settled statuses excluded",
      all('{Status}="%s"' % s in f for s in ("Cancelled", "Replaced", "Completed")))

at = FakeAT()
plan, s = c.run(FakeP17(), at, days=45, apply=False, now=NOW)
by = {e["record"]: e for e in plan}
check("live SR is left alone", "recLive" not in by and s["sr_live"] == 1)
check("SR missing from Pipe17 is counted, not planned",
      "recGone" not in by and s["sr_not_found"] == 1)
check("already Cancelled row is skipped", "recC5" not in by)
check("In Review on a canceled SR -> write", by["recC1"]["group"] == "write")
check("Booked on a canceled SR -> write", by["recC2"]["group"] == "write")
check("blank status on a canceled SR -> write", by["recC4"]["group"] == "write")
check("In-Transit on a canceled SR -> review, never written", by["recC3"]["group"] == "review")
check("row created inside the recheck window is flagged", by["recC4"]["recheck"])
check("older row is not flagged recheck", not by["recC1"]["recheck"])
check("summary counts", s["write"] == 3 and s["review"] == 1 and s["sr_canceled"] == 4)
check("summary by status",
      s["write_by_status"] == {"In Review": 1, "Booked": 1, "(blank)": 1}
      and s["review_by_status"] == {"In-Transit": 1})
check("dry run writes nothing", at.updates == [])

at = FakeAT()
c.run(FakeP17(), at, days=45, apply=True, now=NOW)
check("apply writes only Status=Cancelled on the write group",
      sorted(at.updates) == sorted([(r, {F_STATUS: "Cancelled"})
                                    for r in ("recC1", "recC2", "recC4")]))

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
