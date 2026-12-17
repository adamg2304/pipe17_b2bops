"""Pipe17 -> Airtable sync (GCP Cloud Run Job).

Runs orders first (so parent Orders exist before shipments resolve their links), then
shipments. Both gated by the Airtable tag, incremental on the lookback window, and
idempotent. Honors DRY_RUN (map + log, no writes). A fail-safe refuses any live run
with the tag gate disabled, so an ungated write can't happen by accident.
"""
import datetime as dt
import logging
import os
import sys

from config import (
    SYNC_LOOKBACK_MINUTES, SYNC_ORDERS, DRY_RUN, PIPE17_TAG_FILTER,
    ORDERS_TABLE, SHIPMENTS_TABLE,
    ORDER_NUMBER_FIELD, SHIPMENT_NUMBER_FIELD, F_SHIP_REQUEST_ID, SHIPMENTS_KEYED_SYNC,
    ORDER_SYNC_STATUSES, ORDER_MERGE_FIELD, O_ORDER_NUMBER,
    GENERATE_ORDER_SLIP, O_ORDER_ATTACHMENTS, O_ORDER_DETAILS,
    GENERATE_PACKING_LIST, SHIP_PACKING_LIST_ATTACH, SHIP_DETAILS_LINK,
    F_PIPE17_REQUEST_LINK,
    WRITEBACK_DEAL_ON_APPROVAL, HS_ADVANCE_DEAL_STAGE, HUBSPOT_TOKEN, HS_ORDERED_STAGE_ID,
    HS_ORDER_DETAILS_PROP, HS_DEAL_ID_CUSTOM_FIELD, PIPE17_ORDER_PREFIX_MAP,
    F_LINE_ITEMS,
    O_INVENTORY_STATE, O_EXCEPTION_FLAG, O_PARENT_ORDER_STATUS, PARENT_STATUS_CANCELLED,
    INVENTORY_STATE_NAME, STATUS_FIELD_NAME, PIPE17_ORDER_ID_NAME,
    RECOVERY_DONE_STATUSES, INV_AWAITING, INV_PARTIALLY_OOS,
    SYNC_HS_DEALS_TABLE, SYNC_OPS_STATUS, OPS_STATUS_LOOKBACK_MINUTES,
    PIPE17_HOLD_TAG,
)
import pipe17_client as p17
import airtable_client as at
import hubspot_client as hs
from transform import order_number_of
from order_transform import order_to_airtable
import inventory_state
import shipment_gate
import shipment_sync
import notify
import docs_render
import airtable_attach
import gcs_upload
import hubspot_deals_table
import ops_status_sync

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pipe17-airtable")


def sync_orders(since, tag):
    orders, raw_by_num, skipped = [], {}, 0
    new_orders = []
    for o in p17.iter_orders(since, tag=tag or None, statuses=ORDER_SYNC_STATUSES):
        if tag and tag not in (o.get("tags") or []):
            skipped += 1
            continue
        cust = p17.get_customer(o.get("customerId"))
        ext_order_id = o.get("extOrderId")
        # Status is create-only: is_new is False if the Orders row already exists,
        # so we never re-stamp Status on an existing (Ops-managed) order.
        is_new = at.find_record_id(ORDERS_TABLE, ORDER_NUMBER_FIELD, ext_order_id) is None
        fields = order_to_airtable(o, cust, is_new=is_new)
        if fields.get(O_ORDER_NUMBER):
            # Inventory State + Exception Flag, computed from the order + its SRs. Never
            # writes Status. Per-order failure is logged and never blocks the run.
            try:
                srs = p17.get_order_shipments(ext_order_id)
                inventory_state.apply_to_fields(fields, o, srs, O_INVENTORY_STATE, O_EXCEPTION_FLAG)
            except Exception:
                log.exception("Inventory State compute failed for order %s", ext_order_id)
            orders.append(fields)
            raw_by_num[ext_order_id] = o
            if is_new:   # first time we see this order Ops-approved -> write back to HubSpot
                new_orders.append(o)
    log.info("Orders: mapped %d (%d skipped: missing '%s' tag)", len(orders), skipped, tag)
    # Order numbers that had no Airtable row yet — i.e. the drift the reconcile sweep
    # heals. Populated whether or not we actually write (DRY_RUN reports would-create).
    created_numbers = [o.get("extOrderId") for o in new_orders]
    if orders and DRY_RUN:
        log.info("DRY_RUN: not writing %d orders. Sample:", len(orders))
        for f in orders[:5]:
            log.info("  %s", f)
        if SYNC_HS_DEALS_TABLE:
            _sync_hubspot_deals_table([], raw_by_num)
    elif orders:
        created, updated, records = at.upsert(ORDERS_TABLE, orders, [ORDER_MERGE_FIELD])
        log.info("Orders upserted: %d created, %d updated", created, updated)
        if GENERATE_ORDER_SLIP:
            _generate_order_slips(records, raw_by_num)
        if WRITEBACK_DEAL_ON_APPROVAL:
            _writeback_deals(new_orders)
        if SYNC_HS_DEALS_TABLE:
            _sync_hubspot_deals_table(records, raw_by_num)
    return created_numbers


def _sync_hubspot_deals_table(records, raw_by_num):
    """Every order Track A writes is a deal committed to Pipe17: make sure the deal has a
    row in the Airtable Hubspot Deals table, linked to this Orders row (replaces the
    Operations Pipeline zap). Idempotent; never blocks the sync."""
    if not HUBSPOT_TOKEN:
        log.warning("Hubspot Deals table skipped: HUBSPOT_TOKEN not set on this job.")
        return
    rec_by_num = {(r.get("fields") or {}).get(O_ORDER_NUMBER): r.get("id") for r in records}
    items = [(_hubspot_deal_id(o), num, rec_by_num.get(num)) for num, o in raw_by_num.items()]
    try:
        hubspot_deals_table.ensure_rows(items, hs=hs, at=at, dry_run=DRY_RUN)
    except Exception:
        log.exception("Hubspot Deals table step failed (continuing)")


def _generate_order_slips(records, raw_by_num):
    """Render the order slip once, attach it to Airtable if missing, and publish a public
    copy to GCS whose URL goes in Order Details if that's missing. Each side is gated
    independently so a backlog row (attachment present, URL empty) still gets its URL."""
    attached = urls = 0
    for rec in records:
        f = rec.get("fields", {})
        num = f.get(O_ORDER_NUMBER)
        order = raw_by_num.get(num)
        if not order:
            continue
        need_attach = not f.get(O_ORDER_ATTACHMENTS)
        need_url = not f.get(O_ORDER_DETAILS)
        if not (need_attach or need_url):
            continue
        try:
            pdf = docs_render.render_pdf(docs_render.order_slip_html(order))
        except Exception:
            log.exception("Order slip render failed for %s", num)
            continue
        if need_attach:
            try:
                fname = "OrderSlip_%s.pdf" % (str(num or "order").lstrip("#"))
                airtable_attach.attach_pdf(rec["id"], O_ORDER_ATTACHMENTS, fname, pdf)
                attached += 1
            except Exception:
                log.exception("Order slip attach failed for %s", num)
        if need_url:
            try:
                public_url = gcs_upload.upload_order_slip(num, pdf)
                if public_url:
                    at.update_record(ORDERS_TABLE, rec["id"], {O_ORDER_DETAILS: public_url})
                    urls += 1
            except Exception:
                log.exception("Order slip public-URL upload failed for %s", num)
    if attached or urls:
        log.info("Order slips: %d attached, %d public URLs written", attached, urls)


def _hubspot_deal_id(order):
    """The HubSpot deal id behind a Pipe17 order: the hubspot_deal_id custom field
    Track B stamps at creation, falling back to stripping the currency prefix off
    extOrderId (production order numbers are just <prefix><dealId>)."""
    for cf in order.get("customFields") or []:
        if cf.get("name") == HS_DEAL_ID_CUSTOM_FIELD and cf.get("value"):
            return str(cf["value"])
    ext = order.get("extOrderId") or ""
    for prefix in PIPE17_ORDER_PREFIX_MAP.values():
        if prefix and ext.startswith(prefix):
            rest = ext[len(prefix):]
            return rest or None
    return None


def _writeback_deals(new_orders):
    """On Ops approval (order now readyForFulfillment, first sync), record the Pipe17 order
    number on the HubSpot deal. The deal STAGE is left to Ops / a HubSpot workflow and is
    only advanced to Ordered-with-Warehouse when HS_ADVANCE_DEAL_STAGE is enabled (off by
    default). Per-deal errors are caught so a write-back failure never blocks the sync."""
    if not new_orders:
        return
    if not HUBSPOT_TOKEN:
        log.warning("Deal write-back skipped: HUBSPOT_TOKEN not set on this job.")
        return
    done = 0
    for o in new_orders:
        deal_id = _hubspot_deal_id(o)
        if not deal_id:
            log.warning("Deal write-back skipped for %s: no hubspot_deal_id.", o.get("extOrderId"))
            continue
        try:
            props = {HS_ORDER_DETAILS_PROP: o.get("extOrderId")}
            if HS_ADVANCE_DEAL_STAGE:
                props["dealstage"] = HS_ORDERED_STAGE_ID
            hs.update_deal(deal_id, props)
            done += 1
        except Exception:
            log.exception("Deal write-back failed for deal %s (order %s)",
                          deal_id, o.get("extOrderId"))
    if done:
        what = ("moved to Ordered-with-Warehouse + order number recorded"
                if HS_ADVANCE_DEAL_STAGE else "order number recorded (stage left to Ops)")
        log.info("HubSpot deal write-back: %d (%s)", done, what)


def _generate_packing_lists(records, raw_by_sid, prior_line_items):
    """Attach a packing list to EVERY shipment row, whatever its status, so the set is
    even: once a shipment reaches Airtable it has a packing list. Rows resolve to their
    shipping request by SR id, falling back to shipment number so a row without a keyed
    SR id still gets a list. A canceled shipment ships nothing (its lines moved to a
    replacement) and is the one status skipped.

    (Re)generation: generate when there is no list yet, or when the shipment's Line Items
    changed on the same shipping request (a re-split/re-route) — the stale list is cleared
    then replaced so Airtable never drifts from what Pipe17 will ship. Unchanged shipments
    that already have a list are skipped (idempotent). Errors are caught per-record and
    never block the sync.
    """
    made = cleared = linked = 0
    # Index the order's shipping requests by shipment number too, so a row with no keyed
    # SR id still resolves to its shipment.
    raw_by_num = {(s.get("extShipmentId") or "").lstrip("#"): s
                  for s in (raw_by_sid or {}).values() if s and s.get("extShipmentId")}
    for rec in records:
        f = rec.get("fields", {})
        sid = f.get(F_SHIP_REQUEST_ID)
        num = f.get(SHIPMENT_NUMBER_FIELD)
        shipment = raw_by_sid.get(sid) or raw_by_num.get((num or "").lstrip("#"))
        if not shipment:
            continue
        has_pl = bool(f.get(SHIP_PACKING_LIST_ATTACH))
        has_link = bool(f.get(SHIP_DETAILS_LINK))
        # Every shipment in Airtable gets a list regardless of status — we no longer skip
        # pre-send shipments or ones already shipped (In-Transit / fulfilled). A canceled
        # shipment is the one exception: it ships nothing.
        if shipment_gate.is_canceled(shipment):
            continue
        changed = sid in prior_line_items and prior_line_items[sid] != f.get(F_LINE_ITEMS)
        if has_pl and not changed:
            # Already generated, contents unchanged. Backlog row (file, no link): publish
            # the attached file itself so the link always matches Shipment Details.
            if not has_link and _link_existing_packing_list(rec["id"], num, f):
                linked += 1
            continue
        try:
            if has_pl and changed:   # clear the stale list before replacing it
                at.update_record(SHIPMENTS_TABLE, rec["id"],
                                 {SHIP_PACKING_LIST_ATTACH: [], SHIP_DETAILS_LINK: None})
            pdf = docs_render.render_pdf(docs_render.packing_list_html(shipment))
            fname = "PackingList_%s.pdf" % (str(num or "shipment").lstrip("#"))
            airtable_attach.attach_pdf(rec["id"], SHIP_PACKING_LIST_ATTACH, fname, pdf)
            made += 1
        except Exception:
            log.exception("Packing list failed for %s", num)
            continue
        if _publish_packing_list_link(rec["id"], num, pdf):
            linked += 1
    if made:
        log.info("Packing lists generated + attached: %d", made)
    if linked:
        log.info("Shipment Details links written: %d", linked)
    if cleared:
        log.info("Stale packing lists cleared (SR back before sent-to-fulfillment): %d", cleared)


def _publish_packing_list_link(record_id, num, pdf):
    """Upload the packing-list PDF to the public bucket and write its URL to Shipment
    Details Link. Returns True on a write. Never raises: a link failure must not undo
    the attachment or block the sync."""
    try:
        url = gcs_upload.upload_packing_list(num, pdf)
        if not url:
            return False   # bucket not configured
        at.update_record(SHIPMENTS_TABLE, record_id, {SHIP_DETAILS_LINK: url})
        return True
    except Exception:
        log.exception("Shipment Details link failed for %s", num)
        return False


def _link_existing_packing_list(record_id, num, fields):
    """Publish the PDF already in Shipment Details (not a re-render) and write its link."""
    att = (fields.get(SHIP_PACKING_LIST_ATTACH) or [{}])[0]
    if not att.get("url"):
        return False
    try:
        pdf = airtable_attach.download(att["url"])
    except Exception:
        log.exception("Downloading Shipment Details failed for %s", num)
        return False
    return _publish_packing_list_link(record_id, num, pdf)


def backfill_shipment_links(dry_run):
    """One-time, idempotent: every Pipe17-created Shipments row (Pipe17 Request Link set)
    with a Shipment Details file and an empty Shipment Details Link gets the file
    published and its link written. Pre-Pipe17 rows are left alone: their links came
    from the old Drive flow, and publishing years of packing lists is not wanted."""
    # Filtered here, not by formula: formulas need field names, and the sync only keys on
    # field IDs (a renamed column must not silently empty the backfill).
    rows = at.list_records(SHIPMENTS_TABLE, "TRUE()",
                           field_ids=[SHIPMENT_NUMBER_FIELD, SHIP_PACKING_LIST_ATTACH,
                                      SHIP_DETAILS_LINK, F_PIPE17_REQUEST_LINK])
    records = [r for r in rows
               if (r.get("fields") or {}).get(F_PIPE17_REQUEST_LINK)
               and (r.get("fields") or {}).get(SHIP_PACKING_LIST_ATTACH)
               and not (r.get("fields") or {}).get(SHIP_DETAILS_LINK)]
    log.info("Shipment link backfill: %d of %d rows have a file and no link",
             len(records), len(rows))
    wrote = failed = 0
    for rec in records:
        f = rec.get("fields") or {}
        num = f.get(SHIPMENT_NUMBER_FIELD)
        if dry_run:
            log.info("[DRY_RUN] would publish Shipment Details for %s", num)
            continue
        if _link_existing_packing_list(rec["id"], num, f):
            wrote += 1
        else:
            failed += 1
    log.info("Shipment link backfill done: wrote=%d failed=%d", wrote, failed)
    return wrote, failed


def _order_num_of_shipment(num):
    """Order number for a shipment number: '#99535468.4' -> '#99535468'. A bare order
    number (no '.N' suffix) is returned unchanged."""
    base, dot, suffix = (num or "").rpartition(".")
    return base if dot and suffix.isdigit() else (num or "")


def backfill_packing_lists(dry_run):
    """One-time, idempotent: every Pipe17-created Shipments row (Pipe17 Request Link set)
    that has NO packing list gets one generated, attached, and its Shipment Details Link
    published — so the whole table is even. Rows are grouped by order so each order's
    shipping requests are fetched from Pipe17 once, then matched by SR id or (fallback)
    shipment number. Canceled shipments are skipped (they ship nothing). Pre-Pipe17 rows
    (no Pipe17 Request Link) are left alone. Safe to re-run: rows that already have a list
    are filtered out."""
    rows = at.list_records(SHIPMENTS_TABLE, "TRUE()",
                           field_ids=[SHIPMENT_NUMBER_FIELD, SHIP_PACKING_LIST_ATTACH,
                                      F_PIPE17_REQUEST_LINK, F_SHIP_REQUEST_ID])
    records = [r for r in rows
               if (r.get("fields") or {}).get(F_PIPE17_REQUEST_LINK)
               and not (r.get("fields") or {}).get(SHIP_PACKING_LIST_ATTACH)]
    by_order = {}
    for rec in records:
        num = (rec.get("fields") or {}).get(SHIPMENT_NUMBER_FIELD) or ""
        by_order.setdefault(_order_num_of_shipment(num), []).append(rec)
    log.info("Packing-list backfill: %d of %d rows have no list, across %d order(s)",
             len(records), len(rows), len(by_order))
    made = skipped = failed = 0
    for order_num, recs in by_order.items():
        try:
            srs = p17.get_order_shipments(order_num) or []
        except Exception:
            log.exception("Packing-list backfill: could not read shipments for %s", order_num)
            failed += len(recs)
            continue
        by_sid = {shipment_sync.sid_of(s): s for s in srs if shipment_sync.sid_of(s)}
        by_num = {(s.get("extShipmentId") or "").lstrip("#"): s
                  for s in srs if s.get("extShipmentId")}
        for rec in recs:
            f = rec.get("fields") or {}
            num = f.get(SHIPMENT_NUMBER_FIELD)
            shipment = by_sid.get(f.get(F_SHIP_REQUEST_ID)) or by_num.get((num or "").lstrip("#"))
            if not shipment or shipment_gate.is_canceled(shipment):
                skipped += 1
                continue
            if dry_run:
                log.info("[DRY_RUN] would generate packing list for %s", num)
                continue
            try:
                pdf = docs_render.render_pdf(docs_render.packing_list_html(shipment))
                fname = "PackingList_%s.pdf" % (str(num or "shipment").lstrip("#"))
                airtable_attach.attach_pdf(rec["id"], SHIP_PACKING_LIST_ATTACH, fname, pdf)
                made += 1
            except Exception:
                log.exception("Packing-list backfill: generate failed for %s", num)
                failed += 1
                continue
            _publish_packing_list_link(rec["id"], num, pdf)
    log.info("Packing-list backfill done: made=%d skipped=%d failed=%d", made, skipped, failed)
    return made, skipped, failed


def _status_regresses(current, new):
    """Forward-only Status guard. Canonical copy lives in shipment_sync; kept here because
    parcel_tracking's selftest asserts parity with main._status_regresses."""
    return shipment_sync.status_regresses(current, new)


def _location_names():
    """Live {locationId: warehouse name} from Pipe17 /locations (org-wide read key), so
    Origin WH is the real name and new backorder locations are recognised by name. Falls
    back to the static LOCATION_MAP so a locations hiccup never blocks the sync."""
    from config import LOCATION_MAP, PIPE17_INVENTORY_READ_KEY
    try:
        import pipe17_inventory
        live = pipe17_inventory.location_name_map(PIPE17_INVENTORY_READ_KEY)
        if live:
            log.info("Resolved %d Pipe17 warehouse names for Origin WH", len(live))
            return live
    except Exception:
        log.exception("Could not read Pipe17 /locations; using static LOCATION_MAP for Origin WH")
    return LOCATION_MAP


def _after_order_write(rows, srs_by_sid, prior_line_items):
    if GENERATE_PACKING_LIST:
        _generate_packing_lists(list(rows.values()), srs_by_sid, prior_line_items)


def sync_order(ext_order_id, loc_names=None, dry_run=None):
    """Sync one order's shipping requests (all of them, any tag) and sweep replacements.
    Used by the scheduled sync, the reconcile sweep, repair and `--order`."""
    dry_run = DRY_RUN if dry_run is None else dry_run
    loc_names = loc_names if loc_names is not None else _location_names()
    order_row = at.find_record_id(ORDERS_TABLE, ORDER_NUMBER_FIELD, ext_order_id)
    if not order_row:
        log.warning("Order %s has no Orders row; its shipments get no Order Link", ext_order_id)
    report = shipment_sync.sync_order(
        ext_order_id, p17=p17, at=at, loc_names=loc_names, order_row_id=order_row,
        dry_run=dry_run, notify=notify.slack, on_rows=_after_order_write)
    for a in report["actions"]:
        if a["action"] != "none":
            log.info("%s%s %s %s [%s] %s -> %s", "[DRY_RUN] " if dry_run else "",
                     ext_order_id, a["phase"], a["action"], a["sid"], a["number"], a["fields"])
    return report


def _released_hold_orders(since, tag):
    """Orders that carry `tag` but whose SRs do not.

    A held order's SRs are created with the hold tag and WITHOUT the Airtable tag. On
    release hold_sync adds the Airtable tag to the order only, and Pipe17 never re-tags
    the SRs, so the SR-tag gate above skips every one of them (#BE60486768915). Two
    cheap sources close the gap:
      1. orders tagged `tag` updated in the window (the release itself bumps the order);
      2. SRs still tagged with the hold tag updated in the window (later status changes
         on a released order), kept only when their order carries `tag` (one order
         lookup per order, cached).
    Each source is best-effort: a failure is logged and never stops the run."""
    found = set()
    try:
        for order in p17.iter_orders(since, tag=tag):
            ext = order.get("extOrderId")
            if ext:
                found.add(ext)
    except Exception:
        log.exception("Tagged-order query failed (continuing without it)")
    try:
        cache = {}
        for sr in p17.iter_shipping_requests(since, tag=PIPE17_HOLD_TAG):
            ext = order_number_of(sr)
            if not ext or ext in found or tag in (sr.get("tags") or []):
                continue
            if ext not in cache:
                order = p17.get_order_by_ext_id(ext) or {}
                cache[ext] = tag in (order.get("tags") or [])
            if cache[ext]:
                found.add(ext)
    except Exception:
        log.exception("Hold-tagged SR query failed (continuing without it)")
    return found


def sync_shipments(since, tag):
    """Shipments sync, keyed on the Pipe17 shipping request ID (shipmentId).

    Collects the orders behind every tagged SR updated since `since`, plus orders that
    still have an unsettled canceled row (the sweep recheck), then syncs each order as a
    whole. The tag is the only ingestion gate: an order with one tagged SR has ALL its SRs
    synced and swept, whatever their tags, so a replacement routed without the tag is
    still linked. Per-order failures are logged and never stop the run.

    Paused (writes nothing) until SHIPMENTS_KEYED_SYNC is on, which happens after the
    shipping request ID backfill has been applied."""
    if not SHIPMENTS_KEYED_SYNC:
        log.warning("Shipments sync PAUSED: SHIPMENTS_KEYED_SYNC is off. Run "
                    "backfill_shipment_ids.py --apply, then set SHIPMENTS_KEYED_SYNC=true.")
        return {"orders": 0, "creates": 0, "updates": 0, "orphans": 0, "failed": 0,
                "paused": True}
    loc_names = _location_names()
    orders, skipped = set(), 0
    for sr in p17.iter_shipping_requests(since, tag=tag or None):
        if tag and tag not in (sr.get("tags") or []):
            skipped += 1
            continue
        if order_number_of(sr):
            orders.add(order_number_of(sr))
    log.info("Shipments: %d order(s) with tagged SRs updated in the window (%d SRs skipped: "
             "missing '%s' tag)", len(orders), skipped, tag)
    if tag:
        extra = _released_hold_orders(since, tag) - orders
        if extra:
            log.info("Shipments: %d more order(s) tagged '%s' whose SRs lack the tag "
                     "(released holds)", len(extra), tag)
        orders |= extra
    try:
        recheck = shipment_sync.recheck_orders(p17, at) - orders
        if recheck:
            log.info("Shipments: %d more order(s) with unsettled canceled rows to re-sweep",
                     len(recheck))
        orders |= recheck
    except Exception:
        log.exception("Sweep recheck query failed (continuing with the window's orders)")

    totals = {"orders": 0, "creates": 0, "updates": 0, "orphans": 0, "failed": 0}
    for ext in sorted(orders):
        try:
            report = sync_order(ext, loc_names=loc_names)
        except Exception:
            totals["failed"] += 1
            log.exception("Shipment sync failed for order %s", ext)
            continue
        totals["orders"] += 1
        totals["creates"] += sum(1 for a in report["actions"] if a["action"] == "create")
        totals["updates"] += sum(1 for a in report["actions"] if a["action"] == "update")
        totals["orphans"] += sum(1 for r in report["plan"].values() if r["orphaned"])
    log.info("Shipments done%s: %s", " (DRY_RUN, nothing written)" if DRY_RUN else "", totals)
    return totals


# --- Inventory State recovery + backfill (read FROM Airtable, recompute from Pipe17) ---

def _not_done_clauses():
    return ['NOT({%s}="%s")' % (STATUS_FIELD_NAME, s) for s in RECOVERY_DONE_STATUSES]


def _reconcile_inventory_state(formula, label, dry_run):
    """Read Orders matching `formula` FROM Airtable, re-fetch each order + its SRs from
    Pipe17, recompute Inventory State + Exception Flag, and write the result. Idempotent;
    per-record errors are logged and never block. The UNSET case (still routing) writes
    nothing. Never writes Status. An order Airtable shows as cancelled (every shipment
    Cancelled) is never flagged, even while Pipe17 keeps the order open waiting on stock:
    that needs the order cancelled in Pipe17, which is logged instead."""
    records = at.list_records(ORDERS_TABLE, formula,
                              field_ids=[O_ORDER_NUMBER, O_PARENT_ORDER_STATUS])
    log.info("%s: %d candidate order rows", label, len(records))
    wrote = left = failed = 0
    for rec in records:
        num = (rec.get("fields") or {}).get(O_ORDER_NUMBER)
        if not num:
            continue
        try:
            order = p17.get_order_by_ext_id(num)
            if not order:
                left += 1
                continue
            srs = p17.get_order_shipments(num)
            fields = {}
            inventory_state.apply_to_fields(fields, order, srs, O_INVENTORY_STATE, O_EXCEPTION_FLAG)
            if not fields:   # UNSET -> leave the row's fields as they are
                left += 1
                continue
            parent = (rec.get("fields") or {}).get(O_PARENT_ORDER_STATUS)
            if parent == PARENT_STATUS_CANCELLED and fields.get(O_INVENTORY_STATE) in \
                    inventory_state.FLAGGED_STATES:
                log.warning("%s %s: cancelled in Airtable but Pipe17 order %s/%s is still open "
                            "— not flagged; cancel it in Pipe17", label, num,
                            order.get("status"), order.get("routingStatus"))
                left += 1
                continue
            if dry_run:
                log.info("[DRY_RUN] %s %s -> %s", label, num, fields)
            else:
                at.update_record(ORDERS_TABLE, rec["id"], fields)
            wrote += 1
        except Exception:
            failed += 1
            log.exception("%s: failed for order %s", label, num)
    log.info("%s done: wrote=%d left-as-is=%d failed=%d", label, wrote, left, failed)
    return wrote, left, failed


def recovery_pass(dry_run):
    """Each run: re-check already-flagged, not-done orders straight from Airtable (not the
    updatedSince window), so stock that returned gets cleared to Fully In Stock."""
    flagged = "OR(%s)" % ",".join('{%s}="%s"' % (INVENTORY_STATE_NAME, v)
                                  for v in (INV_AWAITING, INV_PARTIALLY_OOS))
    formula = "AND(%s)" % ",".join([flagged] + _not_done_clauses())
    return _reconcile_inventory_state(formula, "Inventory recovery", dry_run)


def backfill_inventory_state(dry_run):
    """One-time, idempotent: set initial Inventory State / Exception Flag on existing
    non-done orders that carry a Pipe17 Order ID (the sync-managed set)."""
    formula = "AND(%s)" % ",".join(['NOT({%s}="")' % PIPE17_ORDER_ID_NAME] + _not_done_clauses())
    return _reconcile_inventory_state(formula, "Inventory backfill", dry_run)


def _lookback_minutes():
    """Normal runs use SYNC_LOOKBACK_MINUTES. A backfill can widen the window with
    `--lookback-min N` (or the LOOKBACK_MIN env), e.g. to re-pull orders that advanced
    past the sync window before a run caught them."""
    for i, a in enumerate(sys.argv):
        if a == "--lookback-min" and i + 1 < len(sys.argv):
            return int(sys.argv[i + 1])
    env = os.environ.get("LOOKBACK_MIN")
    return int(env) if env else SYNC_LOOKBACK_MINUTES


def main():
    # One-time Shipment Details Link backfill (idempotent); does nothing else.
    if "--backfill-shipment-links" in sys.argv:
        log.info("Mode: Shipment Details Link backfill | DRY_RUN=%s", DRY_RUN)
        backfill_shipment_links(DRY_RUN)
        return

    # One-time packing-list backfill: generate a list for every shipment row that has none
    # (idempotent); does nothing else.
    if "--backfill-packing-lists" in sys.argv:
        log.info("Mode: packing-list backfill | DRY_RUN=%s", DRY_RUN)
        backfill_packing_lists(DRY_RUN)
        return

    # Single-order shipment sync + replacement sweep (honours DRY_RUN). For checking one
    # order: DRY_RUN=true python main.py --order '#BE63027606419'
    if "--order" in sys.argv:
        i = sys.argv.index("--order")
        ext = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        log.info("Mode: single-order shipment sync %s | DRY_RUN=%s", ext, DRY_RUN)
        sync_order(ext)
        return

    # One-time inventory-state backfill mode (idempotent); does nothing else.
    if "--backfill-inventory-state" in sys.argv:
        log.info("Mode: inventory-state backfill | DRY_RUN=%s", DRY_RUN)
        backfill_inventory_state(DRY_RUN)
        return

    # Ops-status backfill: push Airtable Status for every order whose Status changed in
    # the window (widen with --lookback-min). Diff-based, so safe to re-run.
    if "--backfill-ops-status" in sys.argv:
        dry = DRY_RUN or "--dry-run" in sys.argv
        log.info("Mode: ops-status backfill | DRY_RUN=%s", dry)
        ops_status_sync.run(_lookback_minutes(), dry)
        return

    minutes = _lookback_minutes()
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)).isoformat()
    tag = PIPE17_TAG_FILTER.strip()

    # Fail-safe: never write with the tag gate disabled.
    if not DRY_RUN and not tag:
        log.error("Refusing live run: tag gate disabled (PIPE17_TAG_FILTER empty). Aborting.")
        sys.exit(1)

    log.info("Sync window: updated since %s | tag gate: %s | DRY_RUN=%s",
             since, tag or "(disabled)", DRY_RUN)

    if SYNC_ORDERS:
        sync_orders(since, tag)      # orders first: parents exist before shipments link
    sync_shipments(since, tag)

    # Recovery pass: re-check already-flagged, not-done orders straight from Airtable
    # (independent of the updatedSince window), so returned stock clears to Fully In Stock.
    try:
        recovery_pass(DRY_RUN)
    except Exception:
        log.exception("Inventory recovery pass failed (continuing)")

    # Airtable Orders Status -> HubSpot deal operations_status (replaces the Operations
    # Pipeline zap). Reads Airtable, writes HubSpot only. Never fails the sync.
    if SYNC_OPS_STATUS:
        try:
            ops_status_sync.run(OPS_STATUS_LOOKBACK_MINUTES, DRY_RUN)
        except Exception:
            log.exception("Ops status sync failed (continuing)")

    log.info("Sync complete.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log.exception("Sync failed")
        import notify
        notify.slack(f":rotating_light: Pipe17 -> Airtable sync FAILED: {e}")
        sys.exit(1)
