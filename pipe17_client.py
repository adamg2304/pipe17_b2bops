"""Pipe17 REST client: incremental, paginated, tag-filtered reads with backoff."""
import time
import requests
from config import (
    PIPE17_API_BASE, PIPE17_API_KEY, PIPE17_AUTH_HEADER, PIPE17_SINCE_PARAM,
    PIPE17_SHIPMENTS_PATH, PIPE17_ORDERS_PATH,
    PIPE17_FULFILLMENTS_PATH, PIPE17_FULFILLMENT_READ_KEY,
)

HEADERS = {PIPE17_AUTH_HEADER: PIPE17_API_KEY, "Accept": "application/json"}
# Fulfillment reads may use a different key than orders/shipments (see config).
FULFILLMENT_HEADERS = {PIPE17_AUTH_HEADER: PIPE17_FULFILLMENT_READ_KEY,
                       "Accept": "application/json"}


def _get(path, params=None, max_retries=4, headers=None):
    url = f"{PIPE17_API_BASE}{path}"
    last = None
    for attempt in range(max_retries):
        last = requests.get(url, headers=headers or HEADERS, params=params, timeout=30)
        if last.status_code == 429 or last.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        last.raise_for_status()
        return last.json()
    last.raise_for_status()


def _iter(path, list_key, updated_since_iso, page_size=100, extra_params=None, headers=None):
    skip = 0
    while True:
        params = {PIPE17_SINCE_PARAM: updated_since_iso, "count": page_size,
                  "skip": skip, "keys": "*"}
        if extra_params:
            params.update(extra_params)
        data = _get(path, params=params, headers=headers)
        items = data.get(list_key, [])
        for item in items:
            yield item
        page = data.get("pagination") or {}
        if page.get("last") is True or len(items) < page_size:
            break
        skip += page_size


def iter_shipping_requests(updated_since_iso, tag=None, page_size=100):
    extra = {"tags": tag} if tag else None
    yield from _iter(PIPE17_SHIPMENTS_PATH, "shipments", updated_since_iso, page_size, extra)


def iter_orders(updated_since_iso, tag=None, statuses=None, page_size=100):
    """Yield tagged orders in the window. Each status is queried on its OWN request:
    passing several as one `status` list makes requests send a repeated query param
    (status=a&status=b), and Pipe17 honors only one of them — which silently dropped
    every readyForFulfillment order once sentToFulfillment was added alongside it.
    One request per status (a single value) is the behavior Pipe17 actually honors.
    Results are de-duplicated in case an order changes status between the calls."""
    base = {}
    if tag:
        base["tags"] = tag
    status_values = list(statuses) if statuses else [None]
    seen = set()
    for status in status_values:
        extra = dict(base)
        if status:
            extra["status"] = status
        for order in _iter(PIPE17_ORDERS_PATH, "orders", updated_since_iso, page_size,
                           extra or None):
            key = order.get("orderId") or order.get("id") or order.get("extOrderId")
            if key is not None and key in seen:
                continue
            if key is not None:
                seen.add(key)
            yield order


def iter_fulfillments(updated_since_iso, tag=None, page_size=100):
    """Yield fulfillments updated in the window. Fulfillments carry the shipping carrier +
    tracking number(s) for a shipment (the SR itself does not), so the parcel-tracking job
    reads these to advance Airtable Status + write tracking. Optionally tag-scoped."""
    extra = {"tags": tag} if tag else None
    yield from _iter(PIPE17_FULFILLMENTS_PATH, "fulfillments", updated_since_iso,
                     page_size, extra, headers=FULFILLMENT_HEADERS)


def get_order_fulfillments(ext_order_id):
    """Every fulfillment for one order (by external id). Used by the parcel-tracking job's
    single-order test path (--ext-order-id)."""
    if not ext_order_id:
        return []
    data = _get(PIPE17_FULFILLMENTS_PATH,
                params={"extOrderId": ext_order_id, "count": 100, "keys": "*"},
                headers=FULFILLMENT_HEADERS)
    return data.get("fulfillments", []) or []


def get_customer(customer_id):
    if not customer_id:
        return {}
    data = _get(f"/customers/{customer_id}")
    return data.get("customer", data) or {}


def get_order_by_ext_id(ext_order_id):
    """One order by external id (read path). Used by the inventory-state recovery pass +
    backfill to re-fetch an order's live state from Pipe17."""
    if not ext_order_id:
        return None
    data = _get(PIPE17_ORDERS_PATH, params={"extOrderId": ext_order_id, "count": 1, "keys": "*"})
    orders = data.get("orders", [])
    return orders[0] if orders else None


def get_order(order_id):
    """One order by Pipe17 orderId (the Orders table's Pipe17 Order ID), or None."""
    if not order_id:
        return None
    data = _get(PIPE17_ORDERS_PATH, params={"orderId": order_id, "count": 1, "keys": "*"})
    orders = data.get("orders", [])
    return orders[0] if orders else None


def get_shipments_by_order_id(order_id):
    """Every shipping request for one order, by Pipe17 orderId."""
    if not order_id:
        return []
    data = _get(PIPE17_SHIPMENTS_PATH, params={"orderId": order_id, "count": 100, "keys": "*"})
    return data.get("shipments", []) or []


def get_order_shipments(ext_order_id):
    """Every shipping request for one order (by external id). Low volume, so fetching per
    order is fine. Used to compute routed-vs-ordered for Inventory State."""
    if not ext_order_id:
        return []
    data = _get(PIPE17_SHIPMENTS_PATH, params={"extOrderId": ext_order_id, "count": 100, "keys": "*"})
    return data.get("shipments", []) or []


def get_shipping_request(shipment_id):
    """One shipping request by its Pipe17 shipmentId (the Shipments upsert key), or None."""
    if not shipment_id:
        return None
    data = _get(PIPE17_SHIPMENTS_PATH,
                params={"shipmentId": shipment_id, "count": 1, "keys": "*"})
    srs = data.get("shipments", []) or []
    return srs[0] if srs else None
