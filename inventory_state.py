"""Compute the sync-owned Inventory State + Exception Flag note for a Track A order.

Pure functions. The sync passes in the Pipe17 order object and its shipping requests
(SRs); nothing here touches the network, so the selftest can stub both.

Signal precedence (from real data — read carefully):
  - `exceptions` is STICKY: eRouteOutOfStock lingers on orders long after they routed,
    shipped or were fulfilled (38 of the 43 stale rows on Dec 8 still carried it), so
    the exception alone never flags an order. It only counts while a line is still short.
  - order.dispositions can be STALE; the SRs are ground truth for what routed. We compute
    `routed` from LIVE SR line quantities, never from order.dispositions. A canceled SR
    (canceled / canceledRestock / returned) routed nothing: counting it made fully
    cancelled orders look fully routed while the state still read "Partially Out of Stock".
  - An SR existing (even in reviewRequired) means those units are committed, i.e. routed.

Per order:
  1. ACTIVE GUARD — status in INACTIVE_ORDER_STATUSES or routingStatus == excluded -> the
     order is not awaiting inventory; CLEAR both state and note.
  2. DONE — status in DONE_ORDER_STATUSES (fulfilled): everything shipped -> Fully In
     Stock, note cleared, whatever the sticky exception says.
  3. ordered = shippable order-line qty net of canceled units; routed = live SR-line qty.
     short lines = ordered lines with routed < ordered (the note).
  4. State:
       no short lines (ordered > 0)              -> Fully In Stock (note cleared)
       short lines and an OOS signal             -> Awaiting Inventory (routed == 0) or
          (eRouteOutOfStock or pendingInventory)    Partially Out of Stock, note = the lines
       short lines, no OOS signal                -> UNSET (still routing; assert nothing)
       nothing shippable ordered                 -> UNSET

INVARIANT: Inventory State and Exception Flag are always written together. A flagged
state (Partially Out of Stock / Awaiting Inventory) is only ever written with a non-empty
"OOS: ..." note, and Fully In Stock or a cleared state always clears the note. The
Parent Order Status formula trusts the state only when the note says OOS, so the two
must never drift apart.

compute() returns a Result:
  write == False  -> leave both fields untouched (the UNSET case).
  write == True   -> set Inventory State to `state` (None clears) and Exception Flag to
                     `note` (None clears).
"""
import logging

from config import (
    INV_FULLY_IN_STOCK, INV_PARTIALLY_OOS, INV_AWAITING, INVENTORY_STATE_OPTIONS,
    OOS_EXCEPTION, ROUTING_PENDING_INVENTORY, ROUTING_EXCLUDED, INACTIVE_ORDER_STATUSES,
    DONE_ORDER_STATUSES, SR_CANCELED_STATUSES, SERVICE_SKUS,
)
FLAGGED_STATES = (INV_PARTIALLY_OOS, INV_AWAITING)

log = logging.getLogger("pipe17-airtable")


class Result:
    __slots__ = ("write", "state", "note")

    def __init__(self, write, state=None, note=None):
        self.write = write      # False -> omit both fields (leave as-is)
        self.state = state      # Inventory State value, or None to clear
        self.note = note        # Exception Flag note, or None to clear

    def __repr__(self):
        return f"Result(write={self.write}, state={self.state!r}, note={self.note!r})"

    def __eq__(self, other):
        return (isinstance(other, Result) and self.write == other.write
                and self.state == other.state and self.note == other.note)


UNSET = Result(False)


def _num(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def is_active(order):
    """An order is active (could be awaiting inventory) unless it's in a dead status or
    its routing was excluded. The guard that makes the sticky exception safe."""
    status = (order.get("status") or "").strip()
    routing = (order.get("routingStatus") or "").strip()
    if status in INACTIVE_ORDER_STATUSES:
        return False
    if routing == ROUTING_EXCLUDED:
        return False
    return True


def oos_active(order):
    if not is_active(order):
        return False
    if OOS_EXCEPTION in (order.get("exceptions") or []):
        return True
    return (order.get("routingStatus") or "").strip() == ROUTING_PENDING_INVENTORY


def _ordered_lines(order):
    """Shippable order lines as [(uniqueId, sku, ordered_qty)], net of canceled units.
    Service lines are excluded, matching SR contents: requiresShipping is False (e.g. a
    bundle parent), or the SKU is a known service SKU (White Glove Delivery, surcharges),
    which some orders carry without the requiresShipping flag. Lines with nothing left
    to ship are dropped."""
    out = []
    for li in order.get("lineItems") or []:
        if li.get("requiresShipping") is False or (li.get("sku") or "").strip() in SERVICE_SKUS:
            continue
        qty = _num(li.get("quantity") if li.get("quantity") is not None else li.get("ordered"))
        qty -= _num(li.get("canceled"))
        if qty <= 0:
            continue
        out.append((li.get("uniqueId"), li.get("sku"), qty))
    return out


def live_shipments(shipments):
    """SRs that still route units. A canceled SR routed nothing."""
    return [s for s in shipments or [] if (s.get("status") or "") not in SR_CANCELED_STATUSES]


def _routed_maps(shipments):
    """(routed_total, by_uniqueId, by_sku) summed over every SR line. SR lines carry the
    order line's uniqueId (verified), so uniqueId is the primary match key; sku is the
    fallback when a line lacks it."""
    total = 0
    by_uid, by_sku = {}, {}
    for sr in shipments or []:
        for li in sr.get("lineItems") or []:
            q = _num(li.get("quantity"))
            total += q
            uid, sku = li.get("uniqueId"), li.get("sku")
            if uid:
                by_uid[uid] = by_uid.get(uid, 0) + q
            if sku:
                by_sku[sku] = by_sku.get(sku, 0) + q
    return total, by_uid, by_sku


def _note(ordered_lines, by_uid, by_sku):
    """`OOS: <sku> x<short> short (<routed>/<ordered> routed); ...` for lines still short."""
    parts = []
    for uid, sku, ordered in ordered_lines:
        routed = by_uid.get(uid) if uid in by_uid else by_sku.get(sku, 0)
        short = ordered - routed
        if short > 0:
            parts.append(f"{sku} x{short} short ({routed}/{ordered} routed)")
    return "OOS: " + "; ".join(parts) if parts else ""


def compute(order, shipments):
    """-> Result. See module docstring for the precedence rules and the invariant."""
    if not is_active(order):
        return Result(True, state=None, note=None)   # active guard: clear both
    if (order.get("status") or "").strip() in DONE_ORDER_STATUSES:
        return Result(True, state=INV_FULLY_IN_STOCK, note=None)   # shipped: nothing short

    ordered_lines = _ordered_lines(order)
    if not ordered_lines:
        return UNSET   # nothing shippable to judge
    routed_total, by_uid, by_sku = _routed_maps(live_shipments(shipments))
    note = _note(ordered_lines, by_uid, by_sku)

    if not note:
        return Result(True, state=INV_FULLY_IN_STOCK, note=None)   # every line covered
    if oos_active(order):
        state = INV_AWAITING if routed_total == 0 else INV_PARTIALLY_OOS
        return Result(True, state=state, note=note)
    return UNSET   # short but no OOS signal -> still routing, assert nothing


def apply_to_fields(fields, order, shipments, state_field, note_field):
    """Merge the computed Inventory State / Exception Flag into an Airtable field dict.
    Never auto-creates a select option: a computed state outside the known options is
    logged and skipped. Mutates and returns `fields`."""
    res = compute(order, shipments)
    if not res.write:
        return fields
    if res.state is not None and res.state not in INVENTORY_STATE_OPTIONS:
        log.warning("Order %s: computed Inventory State %r is not an existing option — skipping",
                    order.get("extOrderId"), res.state)
        return fields
    if res.state in FLAGGED_STATES and not res.note:
        # Never write a flagged state without its note (the drift this module prevents).
        log.warning("Order %s: flagged state %r with no OOS note — not written",
                    order.get("extOrderId"), res.state)
        return fields
    fields[state_field] = res.state   # None clears the single-select
    fields[note_field] = res.note or None   # None/"" clears the long-text note
    return fields
