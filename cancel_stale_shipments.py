"""One-time cleanup: set Status "Cancelled" on Airtable Shipments rows whose Pipe17
shipping request is canceled, without running the full keyed-sync catch-up. Dry run by
default; --apply writes.

The keyed sync was paused from Nov 19 to Dec 2 (SHIPMENTS_KEYED_SYNC off), so rows whose
SR was canceled in that window kept a live status ("In Review", "Booked", ...). Ops
healed many of them by hand, so this writes nothing but Status, and only on rows that
still need it. It creates no rows, sets no links or Orphaned flags, and posts nothing to
Slack.

Scope: rows with a Pipe17 Shipping Request ID, created in the last --days (default 45),
whose Status is not already Cancelled, Replaced or Completed. Each row's SR is read from
Pipe17 by shipping request ID. Rows whose SR is canceled are grouped by current Status:

  write   blank or a pre-shipment status (Out of Stock, Backordered, In Review,
          Processing, Ready to Book, Booked): set to Cancelled.
  review  a shipped status (In-Transit, Arrived) or any status not listed above. A
          canceled SR whose row says it shipped was probably set by hand on purpose, so
          these are logged and never written.

Rows created in the last SWEEP_RECHECK_DAYS are flagged `recheck`: once they read
Cancelled, the scheduled sync re-sweeps their order (shipment_sync.recheck_orders), which
may change Cancelled to Replaced, link the replacement and post an orphan alert.

Every planned row is logged as `STALE_CANCEL {json}` and the totals as `STALE_SUMMARY`.

Usage (as the pipe17-airtable-sync job via the "Run Cloud Run Job" workflow with args
`cancel_stale_shipments.py` and log_lines raised):
  python cancel_stale_shipments.py                  # dry run, last 45 days
  python cancel_stale_shipments.py --days 30
  python cancel_stale_shipments.py --apply          # write the `write` group
"""
import argparse
import datetime as dt
import json
import logging
import sys
from collections import Counter

from config import (
    SHIPMENTS_TABLE, F_SHIP_REQUEST_ID, SHIP_REQUEST_ID_NAME, F_SHIPMENT_NUMBER, F_STATUS,
    STATUS_FIELD_NAME, SR_CANCELED_STATUSES, SHIP_STATUS_CANCELLED, SHIP_STATUS_REPLACED,
    SHIP_STATUS_BACKORDERED, SHIP_STATUS_IN_REVIEW, SHIP_STATUS_PROCESSING,
    RECOVERY_DONE_STATUSES, SWEEP_RECHECK_DAYS, LEGACY_SHIP_STATUS_REPLACED,
)

log = logging.getLogger("pipe17-airtable")

SETTLED = {SHIP_STATUS_CANCELLED, SHIP_STATUS_REPLACED, LEGACY_SHIP_STATUS_REPLACED,
           *RECOVERY_DONE_STATUSES}
WRITABLE = {None, "Out of Stock", SHIP_STATUS_BACKORDERED, SHIP_STATUS_IN_REVIEW,
            SHIP_STATUS_PROCESSING, "Ready to Book", "Booked"}


def status_name(v):
    if isinstance(v, dict):
        v = v.get("name")
    return (v or "").strip() or None


def scope_formula(days):
    settled = ",".join('{%s}="%s"' % (STATUS_FIELD_NAME, s) for s in sorted(SETTLED))
    return ("AND(NOT({%s}=\"\"), IS_AFTER(CREATED_TIME(), DATEADD(NOW(), -%d, 'days')), "
            "NOT(OR(%s)))" % (SHIP_REQUEST_ID_NAME, days, settled))


def classify(row, sr, now, recheck_days=SWEEP_RECHECK_DAYS):
    """One plan entry for a row, or None when its SR isn't canceled (nothing to do)."""
    if not sr or sr.get("status") not in SR_CANCELED_STATUSES:
        return None
    f = row.get("fields") or {}
    cur = status_name(f.get(F_STATUS))
    if cur in SETTLED:
        return None
    created = dt.datetime.fromisoformat(row["createdTime"].replace("Z", "+00:00"))
    return {
        "record": row["id"],
        "number": f.get(F_SHIPMENT_NUMBER),
        "sid": f.get(F_SHIP_REQUEST_ID),
        "status": cur or "",
        "pipe17": sr.get("status"),
        "canceled_at": sr.get("canceledAt") or sr.get("updatedAt"),
        "row_created": row["createdTime"],
        "group": "write" if cur in WRITABLE else "review",
        "recheck": (now - created) <= dt.timedelta(days=recheck_days),
    }


def run(p17, at, *, days=45, apply=False, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = at.list_records(SHIPMENTS_TABLE, scope_formula(days),
                           field_ids=[F_SHIP_REQUEST_ID, F_SHIPMENT_NUMBER, F_STATUS])
    log.info("Rows in scope (SR ID set, created in last %d days, not settled): %d",
             days, len(rows))
    plan, live, missing, failed = [], 0, 0, 0
    for row in rows:
        sid = (row.get("fields") or {}).get(F_SHIP_REQUEST_ID)
        try:
            sr = p17.get_shipping_request(sid)
        except Exception:
            failed += 1
            log.exception("Pipe17 lookup failed for shipping request %s", sid)
            continue
        if not sr:
            missing += 1
            log.warning("Shipping request %s (row %s) not found in Pipe17", sid, row["id"])
            continue
        if sr.get("status") not in SR_CANCELED_STATUSES:
            live += 1
            continue
        entry = classify(row, sr, now)
        if entry is None:      # already settled (the formula normally excludes these)
            continue
        plan.append(entry)
        log.info("STALE_CANCEL %s", json.dumps(entry, sort_keys=True))

    writes = [e for e in plan if e["group"] == "write"]
    summary = {
        "rows_in_scope": len(rows), "sr_live": live, "sr_not_found": missing,
        "lookup_failed": failed, "sr_canceled": len(plan), "write": len(writes),
        "review": len(plan) - len(writes),
        "write_in_recheck_window": sum(1 for e in writes if e["recheck"]),
        "write_by_status": dict(Counter(e["status"] or "(blank)" for e in writes)),
        "review_by_status": dict(Counter(e["status"] for e in plan if e["group"] == "review")),
        "orders": len({(e["number"] or "").split(".")[0] for e in writes}),
    }
    log.info("STALE_SUMMARY %s%s", json.dumps(summary, sort_keys=True),
             "" if apply else " (DRY RUN, nothing written)")
    if apply and writes:
        done = at.update_records(SHIPMENTS_TABLE,
                                 [(e["record"], {F_STATUS: SHIP_STATUS_CANCELLED}) for e in writes])
        log.info("Wrote Status=%s on %d row(s)", SHIP_STATUS_CANCELLED, len(done))
    return plan, summary


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="write the plan (default: dry run)")
    ap.add_argument("--days", type=int, default=45, help="rows created in the last N days")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    import pipe17_client as p17
    import airtable_client as at
    run(p17, at, days=args.days, apply=args.apply)


if __name__ == "__main__":
    sys.exit(main())
