"""Map a HubSpot deal (+ line items) -> a Pipe17 create-order payload.

Pricing: itemPrice = NET unit price (line net amount / qty), not list price.
Payment: subTotalPrice = deal amount (net); totalPrice = subtotal + tax;
orderTax = the deal's tax (HS_TAX_TOTAL_PROP = b2b_deal_tax), set by an external workflow;
omitted when the deal carries no tax value.
extOrderId = <currency prefix><deal id>. No channelId — the API key selects US/CA channel.
"""
import datetime as dt
import logging

from config import (
    PIPE17_DRAFT_STATUS, PIPE17_AIRTABLE_TAG, PIPE17_ORDER_SOURCE,
    PIPE17_ORDER_PREFIX_MAP, SERVICE_SKUS,
    HS_CURRENCY_PROP, HS_SHIP_ADDR_PROPS, HS_TAX_TOTAL_PROP,
    ORDER_ROUTING_TAGS, ORDER_B2B_TAG, SHIPPING_TAG_MAP,
    PIPE17_HOLD_NOTE_FIELD, PIPE17_REP_CF_NAME,
    SO_RETAIL_PRICING, PIPE17_ORDER_DISCOUNT_FIELD,
)
from pipe17_catalog import get_resolver

log = logging.getLogger("hubspot-pipe17")

COUNTRY_BY_CURRENCY = {"USD": "US", "CAD": "CA"}


def _num(value):
    if value in (None, ""):
        return None
    try:
        f = float(value)
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError):
        return None


def currency_of(deal):
    return ((deal.get("properties") or {}).get(HS_CURRENCY_PROP) or "USD").upper()


def ext_order_id_of(deal, currency, suffix=""):
    prefix = PIPE17_ORDER_PREFIX_MAP.get(currency, "")
    return f"{prefix}{deal.get('id')}{suffix or ''}"


def _prop(props, key):
    name = HS_SHIP_ADDR_PROPS.get(key)
    return props.get(name) if name else None


def _ship_to(props, currency, contact=None):
    contact = contact or {}
    addr = {
        "firstName": contact.get("firstName"),
        "lastName": contact.get("lastName"),
        "company": props.get("dealname"),
        "address1": _prop(props, "address"),
        "address2": _prop(props, "address2"),
        "city": _prop(props, "city"),
        "stateOrProvince": _prop(props, "state"),
        "zipCodeOrPostalCode": _prop(props, "zip"),
        "country": _prop(props, "country") or COUNTRY_BY_CURRENCY.get(currency, ""),
        "email": contact.get("email") or _prop(props, "email"),
        "phone": contact.get("phone"),
    }
    return {k: v for k, v in addr.items() if v}


def _net_unit_price(li):
    """Net unit price = net line amount / quantity (falls back to list price)."""
    qty = _num(li.get("quantity")) or 1
    amount = _num(li.get("amount"))
    if amount is not None and qty:
        return round(amount / qty, 2)
    return _num(li.get("price"))


def _retail_unit_price(li):
    """Full retail unit price = HubSpot line `price` (pre-discount unit). Falls back to
    the net unit price when no list price is set, so a line without a catalog price just
    behaves as before (no phantom discount)."""
    price = _num(li.get("price"))
    return price if price is not None else _net_unit_price(li)


def _retail_line_total(li):
    """Pre-discount line total = retail unit * qty (falls back to net)."""
    qty = _num(li.get("quantity")) or 0
    price = _num(li.get("price"))
    if price is not None:
        return round(price * qty, 2)
    return _net_line_total(li)


def _net_line_total(li):
    """Net (post-discount) line total = HubSpot `amount`, else price * qty."""
    amount = _num(li.get("amount"))
    if amount is not None:
        return amount
    qty = _num(li.get("quantity")) or 0
    return round((_num(li.get("price")) or 0) * qty, 2)


def shipping_tags(line_items):
    """Order-level routing tags from the deal's shipping service lines: each named
    shipping line (White Glove, Free Shipping, Expedited Shipping) adds a same-named
    tag, and every order also gets the B2B tag. Matched on SKU or name so it works
    whichever field carries the service label."""
    present = set()
    for li in line_items or []:
        present.add((li.get("sku") or "").strip())
        present.add((li.get("name") or "").strip())
    tags = []
    for key, tag in SHIPPING_TAG_MAP.items():
        if key in present and tag not in tags:
            tags.append(tag)
    if ORDER_B2B_TAG and ORDER_B2B_TAG not in tags:
        tags.append(ORDER_B2B_TAG)
    return tags


def _line_items(items, resolver):
    out = []
    for idx, li in enumerate(items or [], start=1):
        qty = _num(li.get("quantity"))
        base_sku = li.get("sku") or ""
        resolved_sku, status = resolver.resolve(base_sku)
        if status == "unresolved" and base_sku and base_sku not in SERVICE_SKUS:
            log.warning("SKU %s has no Pipe17 product match on %s channel — sending as-is",
                        base_sku, resolver.currency)
        entry = {
            "sku": resolved_sku,
            "quantity": qty if qty is not None else 1,
            "name": li.get("name") or base_sku,
            "uniqueId": f"line-{idx}",
            "requiresShipping": base_sku not in SERVICE_SKUS,
        }
        # Retail mode carries the full list unit price; otherwise the net unit price.
        unit = _retail_unit_price(li) if SO_RETAIL_PRICING else _net_unit_price(li)
        if unit is not None:
            entry["itemPrice"] = unit
        out.append(entry)
    return out


def build_order(deal, line_items, delivery_contact=None, order_suffix="", *,
                status=None, tags=None, note=None, rep_name=None):
    """Returns (order_body, currency, ext_order_id).

    order_suffix is appended to the minted extOrderId (default empty). Used for
    test iterations so a re-run of the same deal gets a fresh order number that
    doesn't collide with Pipe17's retained (cancelled) shipping-request keys.

    status / tags override the defaults. Left None (the existing Ready-for-Ops
    flow), the order is `draft` tagged Airtable + routing, exactly as before. The
    inventory-hold path passes its own status (readyForFulfillment) and tag set.

    note, when set, writes a visible order note (PIPE17_HOLD_NOTE_FIELD) — the hold
    path passes the "DO NOT RELEASE" note. Left None, no note field is sent.
    """
    props = deal.get("properties") or {}
    currency = currency_of(deal)
    ext_order_id = ext_order_id_of(deal, currency, order_suffix)

    # Translate each HubSpot base SKU to the Pipe17 product SKU for this channel
    # (built once per currency per process; see pipe17_catalog).
    resolver = get_resolver(currency)

    if tags is None:
        tags = [PIPE17_AIRTABLE_TAG]
        if ORDER_ROUTING_TAGS:
            for t in shipping_tags(line_items):
                if t not in tags:
                    tags.append(t)

    body = {
        "extOrderId": ext_order_id,
        "status": status or PIPE17_DRAFT_STATUS,
        "currency": currency,
        "extOrderCreatedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tags": tags,
        "shippingAddress": _ship_to(props, currency, delivery_contact),
        "lineItems": _line_items(line_items, resolver),
        "customFields": [{"name": "hubspot_deal_id", "value": str(deal.get("id"))}],
    }

    # Sales rep (deal owner) on every order, so Ops/reporting always sees the AE.
    if rep_name and PIPE17_REP_CF_NAME:
        body["customFields"].append({"name": PIPE17_REP_CF_NAME, "value": rep_name})

    if resolver.collisions:
        log.warning("Channel SKU alias collisions on %s channel (alias set on >1 product): %s",
                    currency, {a: sorted(s) for a, s in resolver.collisions.items()})

    # Customer (the order's CRM customer, searchable by name/email in Pipe17) — from the
    # deal's delivery contact. Separate from shippingAddress; Pipe17 finds/creates it.
    if delivery_contact:
        customer = {
            "firstName": delivery_contact.get("firstName"),
            "lastName": delivery_contact.get("lastName"),
            "email": delivery_contact.get("email"),
            "phone": delivery_contact.get("phone"),
            "company": props.get("dealname"),
        }
        customer = {k: v for k, v in customer.items() if v}
        if customer:
            body["customer"] = customer

    # Payment. The deal "Amount" field is deliberately ignored — it's a manual field
    # that's often blank; the line items are the source of truth (matches HubSpot's
    # TCV / Subtotal). Tax = the deal's b2b_deal_tax (external workflow) — total = subtotal + tax.
    tax = _num(props.get(HS_TAX_TOTAL_PROP))
    if SO_RETAIL_PRICING:
        # Finance view: full retail subtotal, one order-level discount on the bottom. The
        # net total owed (and thus totalPrice) is identical to net mode, so reconciliation
        # is unaffected — only subTotalPrice becomes retail and the discount is surfaced.
        retail_subtotal = round(sum(_retail_line_total(li) for li in (line_items or [])), 2)
        net_subtotal = round(sum(_net_line_total(li) for li in (line_items or [])), 2)
        total_discount = round(retail_subtotal - net_subtotal, 2)
        body["subTotalPrice"] = retail_subtotal
        if total_discount:
            body[PIPE17_ORDER_DISCOUNT_FIELD] = total_discount
        body["totalPrice"] = round(net_subtotal + (tax or 0), 2)
    else:
        # Net mode (unchanged): subtotal = sum of the line items' net totals (itemPrice * qty).
        subtotal = round(sum((li.get("itemPrice") or 0) * (li.get("quantity") or 0)
                             for li in body["lineItems"]), 2)
        body["subTotalPrice"] = subtotal
        body["totalPrice"] = round(subtotal + (tax or 0), 2)
    if tax is not None:
        body["orderTax"] = tax

    if PIPE17_ORDER_SOURCE:
        body["orderSource"] = PIPE17_ORDER_SOURCE
    # Visible "DO NOT RELEASE" note on a held order (hold path only). Field name is
    # config so it can be corrected/disabled if Pipe17 names the notes field differently.
    if note and PIPE17_HOLD_NOTE_FIELD:
        body[PIPE17_HOLD_NOTE_FIELD] = note
    if not body["shippingAddress"]:
        del body["shippingAddress"]
    return body, currency, ext_order_id
