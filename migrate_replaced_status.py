"""One-time migration: Shipments rows with the old Status "Replaced" -> "Cancelled".
Dry run by default; --apply writes.

"Replaced" meant: the shipping request was canceled in Pipe17 and its items moved to a
newer request. Ops read it as a cancellation, so from Dec 4 the sync writes "Cancelled"
and the Replaced By link alone shows where the items went. This moves the rows written
before that. Only Status changes; Replaced By, Orphaned and every other field stay. The
"Replaced" select option itself is left in place (other views may reference it).

Re-running after --apply finds no rows and writes nothing.

Usage (as the pipe17-airtable-sync job via the "Run Cloud Run Job" workflow with args
`migrate_replaced_status.py`):
  python migrate_replaced_status.py            # dry run
  python migrate_replaced_status.py --apply
"""
import argparse
import json
import logging
import sys

from config import (
    SHIPMENTS_TABLE, F_SHIPMENT_NUMBER, F_STATUS, STATUS_FIELD_NAME,
    SHIP_STATUS_CANCELLED, LEGACY_SHIP_STATUS_REPLACED, F_REPLACED_BY,
)

log = logging.getLogger("pipe17-airtable")


def scope_formula():
    return '{%s}="%s"' % (STATUS_FIELD_NAME, LEGACY_SHIP_STATUS_REPLACED)


def run(at, *, apply=False):
    fields = [F_SHIPMENT_NUMBER, F_STATUS] + ([F_REPLACED_BY] if F_REPLACED_BY else [])
    rows = at.list_records(SHIPMENTS_TABLE, scope_formula(), field_ids=fields)
    plan = []
    for row in rows:
        f = row.get("fields") or {}
        entry = {"record": row["id"], "number": f.get(F_SHIPMENT_NUMBER),
                 "replaced_by": len(f.get(F_REPLACED_BY) or []) if F_REPLACED_BY else None}
        plan.append(entry)
        log.info("REPLACED_TO_CANCELLED %s", json.dumps(entry, sort_keys=True))
    log.info("REPLACED_SUMMARY %s%s", json.dumps({"rows": len(plan)}),
             "" if apply else " (DRY RUN, nothing written)")
    if apply and plan:
        done = at.update_records(SHIPMENTS_TABLE,
                                 [(e["record"], {F_STATUS: SHIP_STATUS_CANCELLED}) for e in plan])
        log.info("Wrote Status=%s on %d row(s)", SHIP_STATUS_CANCELLED, len(done))
    return plan


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="write the plan (default: dry run)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    import airtable_client as at
    run(at, apply=args.apply)


if __name__ == "__main__":
    sys.exit(main())
