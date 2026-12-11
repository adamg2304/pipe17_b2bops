"""HubSpot client: find deposit-paid deals, read their line items (net price + position),
write back the Pipe17 order id."""
import time
import requests

from config import (
    HUBSPOT_TOKEN, HUBSPOT_API_BASE,
    HS_TRIGGER_MODE, HS_DEPOSIT_PAID_DATE_PROP, HS_DEPOSIT_PAID_STAGE_ID,
    HS_DEAL_PIPELINE_ID, HS_PIPE17_ORDER_ID_PROP,
    HS_CURRENCY_PROP, HS_SHIP_ADDR_PROPS, HS_LI_PROPS,
    HS_DELIVERY_CONTACT_LABEL,
    HS_DEAL_STAGE_PROP, HS_INVENTORY_HOLD_PROP, HS_TAX_TOTAL_PROP,
    HS_HOLD_STAGE_IDS, HS_COMMITTED_STAGE_IDS,
    HS_READY_FOR_OPS_STAGE_ID, HS_LOST_STAGE_ID,
)

HEADERS = {"Authorization": f"Bearer {HUBSPOT_TOKEN}", "Content-Type": "application/json"}

# Extra line-item properties we always pull: net line total (amount) + display order.
_LI_EXTRA = ["amount", "hs_position_on_quote"]


def _request(method, path, **kwargs):
    url = f"{HUBSPOT_API_BASE}{path}"
    for attempt in range(4):
        resp = requests.request(method, url, headers=HEADERS, timeout=30, **kwargs)
        if resp.status_code == 429 or resp.status_code >= 500:
            time.sleep(2 ** attempt); continue
        resp.raise_for_status()
        return resp.json() if resp.content else {}
    resp.raise_for_status()


def _deal_properties():
    props = {HS_CURRENCY_PROP, HS_PIPE17_ORDER_ID_PROP, "dealname", "amount",
             HS_DEAL_STAGE_PROP, HS_INVENTORY_HOLD_PROP, HS_TAX_TOTAL_PROP}
    props.update(v for v in HS_SHIP_ADDR_PROPS.values() if v)
    return sorted(props)


def _search_filters(since_epoch_ms):
    not_synced = {"propertyName": HS_PIPE17_ORDER_ID_PROP, "operator": "NOT_HAS_PROPERTY"}
    if HS_TRIGGER_MODE == "stage":
        filters = [
            {"propertyName": "dealstage", "operator": "EQ", "value": HS_DEPOSIT_PAID_STAGE_ID},
            {"propertyName": "hs_lastmodifieddate", "operator": "GTE", "value": since_epoch_ms},
            not_synced,
        ]
        if HS_DEAL_PIPELINE_ID:
            filters.append({"propertyName": "pipeline", "operator": "EQ", "value": HS_DEAL_PIPELINE_ID})
    else:
        filters = [
            {"propertyName": HS_DEPOSIT_PAID_DATE_PROP, "operator": "GTE", "value": since_epoch_ms},
            not_synced,
        ]
    return [{"filters": filters}]


def find_deposit_paid_deals(since_epoch_ms):
    after = None
    while True:
        body = {
            "filterGroups": _search_filters(since_epoch_ms),
            "properties": _deal_properties(),
            "limit": 100,
            "sorts": [{"propertyName": "hs_lastmodifieddate", "direction": "ASCENDING"}],
        }
        if after:
            body["after"] = after
        data = _request("POST", "/crm/v3/objects/deals/search", json=body)
        for row in data.get("results", []):
            yield row
        after = (data.get("paging") or {}).get("next", {}).get("after")
        if not after:
            break
        time.sleep(0.2)


def find_hold_sync_deals(since_epoch_ms):
    """V2 (inventory hold): deals modified in the window whose stage is a hold stage,
    Ready for Ops, OR Closed lost. Unlike find_deposit_paid_deals this does NOT filter
    out already-synced deals (pipe17_order_id), because the update / cancel / release
    paths all act on deals that already carry an order. Per-deal branching (create vs
    update vs cancel vs release vs noop) happens in hold_sync."""
    stages = list(HS_HOLD_STAGE_IDS) + [HS_READY_FOR_OPS_STAGE_ID, HS_LOST_STAGE_ID]
    after = None
    while True:
        filters = [
            {"propertyName": "dealstage", "operator": "IN", "values": stages},
            {"propertyName": "hs_lastmodifieddate", "operator": "GTE", "value": since_epoch_ms},
        ]
        if HS_DEAL_PIPELINE_ID:
            filters.append({"propertyName": "pipeline", "operator": "EQ", "value": HS_DEAL_PIPELINE_ID})
        body = {
            "filterGroups": [{"filters": filters}],
            "properties": _deal_properties(),
            "limit": 100,
            "sorts": [{"propertyName": "hs_lastmodifieddate", "direction": "ASCENDING"}],
        }
        if after:
            body["after"] = after
        data = _request("POST", "/crm/v3/objects/deals/search", json=body)
        for row in data.get("results", []):
            yield row
        after = (data.get("paging") or {}).get("next", {}).get("after")
        if not after:
            break
        time.sleep(0.2)


def find_committed_deals(since_epoch_ms=0):
    """Deals currently at a committed / quote-signed stage (HS_COMMITTED_STAGE_IDS), for
    the one-time backfill. since_epoch_ms defaults to 0 (all such deals); pass a window to
    limit it. Like find_hold_sync_deals it does NOT filter out already-synced deals —
    reconcile_deal dedupes (verifies/corrects the one order, never creates a second)."""
    stages = list(HS_COMMITTED_STAGE_IDS)
    if not stages:
        return
    after = None
    while True:
        filters = [
            {"propertyName": "dealstage", "operator": "IN", "values": stages},
            {"propertyName": "hs_lastmodifieddate", "operator": "GTE", "value": since_epoch_ms},
        ]
        if HS_DEAL_PIPELINE_ID:
            filters.append({"propertyName": "pipeline", "operator": "EQ", "value": HS_DEAL_PIPELINE_ID})
        body = {
            "filterGroups": [{"filters": filters}],
            "properties": _deal_properties(),
            "limit": 100,
            "sorts": [{"propertyName": "hs_lastmodifieddate", "direction": "ASCENDING"}],
        }
        if after:
            body["after"] = after
        data = _request("POST", "/crm/v3/objects/deals/search", json=body)
        for row in data.get("results", []):
            yield row
        after = (data.get("paging") or {}).get("next", {}).get("after")
        if not after:
            break
        time.sleep(0.2)


def get_deal(deal_id):
    """Fetch a single deal by id with the same properties used by the search."""
    return _request("GET", f"/crm/v3/objects/deals/{deal_id}",
                    params={"properties": _deal_properties()})


def get_line_items(deal_id):
    """Return line items in HubSpot display order: [{sku,name,quantity,price,amount,position}].
    Preserves the association order, then sorts by hs_position_on_quote when any is set."""
    assoc = _request("GET", f"/crm/v4/objects/deals/{deal_id}/associations/line_items")
    ids = [r["toObjectId"] for r in assoc.get("results", [])]
    if not ids:
        return []

    wanted = list(HS_LI_PROPS.values()) + _LI_EXTRA
    body = {"inputs": [{"id": str(i)} for i in ids], "properties": wanted}
    data = _request("POST", "/crm/v3/objects/line_items/batch/read", json=body)
    by_id = {row["id"]: row.get("properties", {}) for row in data.get("results", [])}

    items = []
    for i in ids:  # association order
        p = by_id.get(str(i))
        if p is None:
            continue
        items.append({
            "sku": p.get(HS_LI_PROPS["sku"]),
            "name": p.get(HS_LI_PROPS["name"]),
            "quantity": p.get(HS_LI_PROPS["quantity"]),
            "price": p.get(HS_LI_PROPS["price"]),
            "amount": p.get("amount"),
            "position": p.get("hs_position_on_quote"),
        })

    # Order to match HubSpot: sort by hs_position_on_quote when present (it comes back as
    # a string, sometimes "0"), else keep the association order (already the display order).
    def _pos(it):
        p = it.get("position")
        try:
            return (0, int(float(p)))
        except (TypeError, ValueError):
            return (1, 0)  # no position -> after positioned items, association order preserved
    if any(str(it.get("position")) not in ("None", "") for it in items):
        items = sorted(enumerate(items), key=lambda t: (_pos(t[1]), t[0]))
        items = [it for _, it in items]
    return items


def get_labeled_contact(deal_id, label):
    """Return the contact associated to the deal under a specific association label
    (e.g. 'End User - Delivery Contact'), or None. Matches the label case-insensitively."""
    assoc = _request("GET", f"/crm/v4/objects/deals/{deal_id}/associations/contacts")
    want = (label or "").strip().lower()
    cid = None
    for r in assoc.get("results", []):
        for t in r.get("associationTypes", []):
            if (t.get("label") or "").strip().lower() == want:
                cid = r.get("toObjectId")
                break
        if cid:
            break
    if not cid:
        return None
    return _request("GET", f"/crm/v3/objects/contacts/{cid}",
                    params={"properties": ["firstname", "lastname", "email", "phone"]})


def delivery_contact_of(deal_id):
    """The deal's delivery contact as {firstName,lastName,email,phone}, or None."""
    c = get_labeled_contact(deal_id, HS_DELIVERY_CONTACT_LABEL)
    if not c:
        return None
    p = c.get("properties", {})
    contact = {"firstName": p.get("firstname"), "lastName": p.get("lastname"),
               "email": p.get("email"), "phone": p.get("phone")}
    contact = {k: v for k, v in contact.items() if v}
    return contact or None


def any_contact_of(deal_id):
    """First associated contact on the deal as {firstName,lastName,email,phone}, or None.
    Fallback for orders whose deal has no 'End User - Delivery Contact' labelled contact, so
    the Pipe17 order still carries a customer/contact."""
    cid = first_associated_id(deal_id, "contacts")
    if not cid:
        return None
    p = get_object_props("contacts", cid, ["firstname", "lastname", "email", "phone"])
    contact = {"firstName": p.get("firstname"), "lastName": p.get("lastname"),
               "email": p.get("email"), "phone": p.get("phone")}
    contact = {k: v for k, v in contact.items() if v}
    return contact or None


def rep_name_of(deal):
    """The deal owner's (sales rep's) display name 'First Last', or '' when no owner."""
    owner_id = (deal.get("properties") or {}).get("hubspot_owner_id")
    if not owner_id:
        return ""
    o = get_owner(owner_id) or {}
    return " ".join(x for x in (o.get("firstName"), o.get("lastName")) if x).strip()


def set_pipe17_order_id(deal_id, pipe17_order_id):
    body = {"properties": {HS_PIPE17_ORDER_ID_PROP: pipe17_order_id}}
    _request("PATCH", f"/crm/v3/objects/deals/{deal_id}", json=body)


def update_deal(deal_id, properties):
    """PATCH arbitrary properties onto a deal (e.g. dealstage + Pipe17 order number)."""
    _request("PATCH", f"/crm/v3/objects/deals/{deal_id}", json={"properties": properties})


# --- Helpers for the Operations Pipeline retirement (Hubspot Deals table + ops status) ---

def get_deal_props(deal_id, properties):
    """One deal with an explicit property list -> its properties dict."""
    data = _request("GET", f"/crm/v3/objects/deals/{deal_id}",
                    params={"properties": list(properties)})
    return data.get("properties") or {}


def first_associated_id(deal_id, to_object):
    """First associated record id of `to_object` (e.g. 'companies', 'contacts'), or None."""
    assoc = _request("GET", f"/crm/v4/objects/deals/{deal_id}/associations/{to_object}")
    for r in assoc.get("results", []):
        if r.get("toObjectId"):
            return str(r["toObjectId"])
    return None


def get_object_props(object_type, object_id, properties):
    data = _request("GET", f"/crm/v3/objects/{object_type}/{object_id}",
                    params={"properties": list(properties)})
    return data.get("properties") or {}


def get_owner(owner_id):
    """Owner {firstName,lastName,email} by id (archived owners included), or {}."""
    if not owner_id:
        return {}
    try:
        return _request("GET", f"/crm/v3/owners/{owner_id}", params={"archived": "false"}) or {}
    except requests.HTTPError as e:
        if e.response is None or e.response.status_code != 404:
            raise
    # Owner left the portal: HubSpot only returns them with archived=true.
    return _request("GET", f"/crm/v3/owners/{owner_id}", params={"archived": "true"}) or {}


def get_property_options(object_type, prop):
    """Enumeration option values of a property (e.g. deals.operations_status)."""
    data = _request("GET", f"/crm/v3/properties/{object_type}/{prop}")
    return [o.get("value") for o in data.get("options", []) if o.get("value") is not None]


def batch_read_deals(deal_ids, properties):
    """{deal_id: properties} for the given ids, 100 per request. Unknown ids are absent."""
    out = {}
    ids = [str(i) for i in deal_ids]
    for i in range(0, len(ids), 100):
        body = {"inputs": [{"id": d} for d in ids[i:i + 100]],
                "properties": list(properties)}
        data = _request("POST", "/crm/v3/objects/deals/batch/read", json=body)
        for row in data.get("results", []):
            out[str(row.get("id"))] = row.get("properties") or {}
    return out


def find_deal_ids_by_property(prop, values):
    """{value: deal_id} for deals whose `prop` exactly equals one of `values` (first deal
    wins when several match). Used to find a deal by its Shopify Order Number
    (order_details) when Airtable has no deal id, as the old zap did."""
    out = {}
    vals = sorted({str(v) for v in values if v})
    for i in range(0, len(vals), 50):
        chunk = vals[i:i + 50]
        after = None
        while True:
            body = {"filterGroups": [{"filters": [
                        {"propertyName": prop, "operator": "IN", "values": chunk}]}],
                    "properties": [prop], "limit": 100,
                    "sorts": [{"propertyName": "createdate", "direction": "ASCENDING"}]}
            if after:
                body["after"] = after
            data = _request("POST", "/crm/v3/objects/deals/search", json=body)
            for row in data.get("results", []):
                v = (row.get("properties") or {}).get(prop)
                if v and v not in out:
                    out[v] = str(row.get("id"))
            after = (data.get("paging") or {}).get("next", {}).get("after")
            if not after:
                break
            time.sleep(0.2)
        time.sleep(0.2)
    return out
