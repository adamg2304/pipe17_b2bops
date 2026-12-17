"""Parcel shipment tracking: Pipe17 fulfillments -> Airtable shipment Status + tracking.

Pure, testable core for the parcel-tracking job (main_parcel_tracking.py). The carrier and
tracking number(s) for a shipment live on its FULFILLMENTS, not the shipping request, and an
SR sits at Pipe17 status "fulfilled" (unmapped) once shipped — so Track A's SR sync leaves
parcel shipments stuck at "Processing" with no tracking. This module reads fulfillments and:

  * keeps only PARCEL shipments: carrier in PARCEL_CARRIERS (UPS by default), reported by
    the 3PL integration (PARCEL_FULFILLMENT_INTEGRATIONS, Flexe by default), with tracking;
  * keeps only shipments on orders that go to Airtable: the ORDER carries the Airtable tag
    now. A fulfillment's own tags are a snapshot from when it was created, so an order that
    was tagged later (e.g. released from the inventory hold) is judged by the order itself;
  * advances the Airtable shipment Status to In-Transit, FORWARD-ONLY (reusing the same guard
    Track A uses, so a status Ops already moved ahead is never dragged back);
  * writes the de-duplicated parcel tracking number(s).

It never creates an Airtable row (update-only).
"""
from config import (
    PARCEL_CARRIERS, PARCEL_SKIP_FULFILLMENT_STATUSES, PARCEL_FULFILLMENT_INTEGRATIONS,
    F_STATUS, F_PARCEL_TRACKING, SHIP_STATUS_IN_TRANSIT,
    SHIPMENTS_TABLE, SHIP_REQUEST_ID_NAME, F_SHIPMENT_NUMBER, SHIP_STATUS_RANK,
)


def _status_regresses(current, new):
    """Forward-only Status guard — behaviourally identical to main._status_regresses (the
    Track A sync's guard). Kept local so this job imports only config + the two clients, not
    the full Track A module tree (docs/gcs/hubspot). selftest_parcel_tracking asserts parity
    with main's version, so the two can't drift. True means writing `new` would move the
    row BACKWARD past the status Airtable already shows (a blank or unmanaged current is
    never a regression / is preserved)."""
    if not current:
        return False
    cr = SHIP_STATUS_RANK.get(current)
    if cr is None:
        return True            # unmanaged current value — preserve it
    nr = SHIP_STATUS_RANK.get(new)
    if nr is None:
        return False           # unmanaged new value — allow the write
    return nr < cr


def is_parcel_carrier(carrier):
    """True when the fulfillment's shippingCarrier is a parcel carrier we auto-advance.
    Case-insensitive substring match, so "UPS Ground" / "USPS Priority" match on the base
    name. Freight carriers (not in PARCEL_CARRIERS) return False and are left to Airtable."""
    c = (carrier or "").strip().lower()
    return bool(c) and any(frag in c for frag in PARCEL_CARRIERS)


def group_parcel_shipments(fulfillments, integrations=None):
    """Collapse fulfillments to one entry per Pipe17 shipmentId, keeping only parcel
    shipments that have shipped: a parcel carrier, at least one tracking number, not a
    cancelled fulfillment, and (when `integrations` is non-empty) reported by one of those
    Pipe17 integrations. Returns {shipmentId: {"extOrderId", "orderId", "carrier",
    "tracking": [...], "tags": set(...)}} with tracking numbers de-duplicated in first-seen
    order. `tags` is the union of the fulfillments' tags (a hint only; see order_goes_to_airtable).

    `integrations` defaults to PARCEL_FULFILLMENT_INTEGRATIONS; pass an empty set to accept any."""
    if integrations is None:
        integrations = PARCEL_FULFILLMENT_INTEGRATIONS
    groups = {}
    for f in fulfillments or []:
        if (f.get("status") or "").strip() in PARCEL_SKIP_FULFILLMENT_STATUSES:
            continue
        if integrations and f.get("integration") not in integrations:
            continue
        if not is_parcel_carrier(f.get("shippingCarrier")):
            continue
        tns = [str(t).strip() for t in (f.get("trackingNumber") or []) if str(t).strip()]
        if not tns:
            continue
        sid = f.get("shipmentId")
        if not sid:
            continue
        g = groups.setdefault(
            sid, {"extOrderId": f.get("extOrderId"), "orderId": f.get("orderId"),
                  "carrier": f.get("shippingCarrier"), "tracking": [], "tags": set()})
        if not g.get("extOrderId"):
            g["extOrderId"] = f.get("extOrderId")
        if not g.get("orderId"):
            g["orderId"] = f.get("orderId")
        g["tags"].update(f.get("tags") or [])
        for t in tns:
            if t not in g["tracking"]:
                g["tracking"].append(t)
    return groups


def order_goes_to_airtable(g, tag, tagged_orders):
    """True when the shipment's ORDER goes to Airtable. `tagged_orders` holds the orderIds
    and extOrderIds of orders that carry `tag` now. The fulfillment's own tags are accepted
    as a shortcut (the order had the tag when it shipped). No tag configured -> True."""
    if not tag:
        return True
    if tag in (g.get("tags") or ()):
        return True
    ids = tagged_orders or ()
    return (g.get("orderId") in ids) or (g.get("extOrderId") in ids)


def plan_shipment_update(current_status, current_tracking, tracking_numbers):
    """Airtable fields to write for one parcel shipment (empty dict = nothing changed).

    Status -> In-Transit, but only when that is forward (never clobbers a blank, a human
    status, or a more-advanced one like Arrived). Parcel Tracking Number -> the joined
    numbers, written only when it differs from what's stored (idempotent)."""
    fields = {}
    tracking_str = ", ".join(tracking_numbers or [])
    if (current_status != SHIP_STATUS_IN_TRANSIT
            and not _status_regresses(current_status, SHIP_STATUS_IN_TRANSIT)):
        fields[F_STATUS] = SHIP_STATUS_IN_TRANSIT
    if tracking_str and (current_tracking or "").strip() != tracking_str:
        fields[F_PARCEL_TRACKING] = tracking_str
    return fields


def reconcile(fulfillments, p17, at, *, dry_run, require_tag=None, tagged_orders=None,
              integrations=None, log=None):
    """Drive fulfillments -> Airtable updates. Returns (counts, updates).

    Only shipments whose order goes to Airtable are considered (order_goes_to_airtable with
    `require_tag` and `tagged_orders`). A fulfillment carries the Pipe17 shipmentId, which
    is the Shipments row key ("Pipe17 Shipping Request ID"), so each row is found directly
    by it; the reused Shipment Number is never used to match, and a missing row is never
    created. `p17` is unused (kept for the caller's signature); `at` needs find_record +
    update_record. updates is a list of (shipment number, record_id, fields, group)."""
    groups = group_parcel_shipments(fulfillments, integrations=integrations)
    counts = {"fulfillments": len(fulfillments or []), "parcel_shipments": len(groups),
              "updated": 0, "would_update": 0, "unchanged": 0,
              "not_airtable_order": 0, "not_in_airtable": 0}
    if not groups:
        return counts, []

    updates = []
    for sid, g in groups.items():
        if not order_goes_to_airtable(g, require_tag, tagged_orders):
            counts["not_airtable_order"] += 1
            continue
        rec = at.find_record(SHIPMENTS_TABLE, SHIP_REQUEST_ID_NAME, sid)
        if not rec:
            counts["not_in_airtable"] += 1          # update-only: never created here
            continue
        f = rec.get("fields") or {}
        fields = plan_shipment_update(f.get(F_STATUS), f.get(F_PARCEL_TRACKING), g["tracking"])
        if not fields:
            counts["unchanged"] += 1
            continue
        updates.append((f.get(F_SHIPMENT_NUMBER) or sid, rec["id"], fields, g))
        if dry_run:
            counts["would_update"] += 1
        else:
            at.update_record(SHIPMENTS_TABLE, rec["id"], fields)
            counts["updated"] += 1
    return counts, updates
