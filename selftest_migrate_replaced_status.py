"""Offline tests for migrate_replaced_status. No network, no creds.

Run: PIPE17_API_KEY=x AIRTABLE_API_KEY=x HUBSPOT_TOKEN=x python3 selftest_migrate_replaced_status.py
"""
import migrate_replaced_status as m
from config import F_STATUS, F_SHIPMENT_NUMBER as NUM, F_REPLACED_BY

passed = failed = 0


def check(name, cond):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")


class FakeAT:
    def __init__(self, rows):
        self.rows, self.formula, self.updates = rows, None, []

    def list_records(self, table, formula, field_ids=None):
        self.formula = formula
        return self.rows

    def update_records(self, table, updates):
        self.updates.extend(updates)
        return [{"id": rid} for rid, _ in updates]


ROWS = [{"id": "recA", "fields": {NUM: "#BE1", F_STATUS: {"name": "Replaced"},
                                  F_REPLACED_BY: ["recB"]}},
        {"id": "recC", "fields": {NUM: "#BE2.2", F_STATUS: {"name": "Replaced"}}}]

check("scope is Status = Replaced", m.scope_formula() == '{Status}="Replaced"')

at = FakeAT(ROWS)
plan = m.run(at, apply=False)
check("dry run plans every Replaced row", [e["record"] for e in plan] == ["recA", "recC"])
check("dry run writes nothing", at.updates == [])

at = FakeAT(ROWS)
m.run(at, apply=True)
check("apply writes only Status=Cancelled",
      at.updates == [("recA", {F_STATUS: "Cancelled"}), ("recC", {F_STATUS: "Cancelled"})])

at = FakeAT([])
m.run(at, apply=True)
check("re-run with nothing left writes nothing", at.updates == [])

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
