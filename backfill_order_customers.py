"""One-time backfill: set the top-level Pipe17 `customer` object on legacy Track B orders
that carry the delivery contact on their shipping address but have an EMPTY customer object.

Context: orders created before the contact handling settled got the delivery contact written
to shippingAddress but not to the order-level `customer` object, and the live sync's update
path never rewrote `customer`. This fills `customer` from each order's OWN shippingAddress
(no HubSpot calls needed), set-if-missing only:
  - orders that already have a customer are left untouched (never overwritten),
  - orders with no individual on the shipping address (company-only, i.e. no contact on the
    HubSpot deal) are skipped — there is nothing to backfill,
  - the shipping address itself is never modified.

DRY_RUN by default: it lists what it WOULD set and writes nothing. Pass --apply to write.

  python backfill_order_customers.py                      # dry-run, all channels
  python backfill_order_customers.py --apply               # LIVE, all channels
  python backfill_order_customers.py --currency USD         # one channel only
  python backfill_order_customers.py --ext '#BE68663511123' # a single order (dry-run)
  python backfill_order_customers.py --apply --ext '#BE68663511123'
"""
import logging
import sys

import pipe17_write as p17w
from config import CURRENCY_API_KEY_MAP, PIPE17_ORDER_SOURCE

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("hubspot-pipe17")


def _arg(name):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return None


def _has_person(sa):
    sa = sa or {}
    return bool(sa.get("firstName") or sa.get("lastName") or sa.get("email"))


def _customer_from_ship(sa):
    """Build a Pipe17 customer object from the order's own shipping address. Mirrors what
    build_order writes at create time: name / email / phone / company."""
    sa = sa or {}
    cust = {"firstName": sa.get("firstName"), "lastName": sa.get("lastName"),
            "email": sa.get("email"), "phone": sa.get("phone"), "company": sa.get("company")}
    return {k: v for k, v in cust.items() if v}


def backfill_channel(currency, api_key, apply, only_ext=None):
    """Page this channel's hubspot-source orders newest-first; set customer where missing."""
    made = skipped_has_customer = skipped_no_contact = failed = 0
    skip = 0
    while True:
        params = {"orderSource": PIPE17_ORDER_SOURCE, "count": 100, "skip": skip,
                  "order": "createdAt:desc",
                  "keys": "orderId,extOrderId,customer,shippingAddress"}
        data = p17w.list_orders(api_key, params)
        orders = data.get("orders", []) or []
        for o in orders:
            ext = o.get("extOrderId") or ""
            if only_ext and ext != only_ext:
                continue
            if o.get("customer"):
                skipped_has_customer += 1
                continue
            cust = _customer_from_ship(o.get("shippingAddress"))
            if not _has_person(o.get("shippingAddress")) or not cust:
                skipped_no_contact += 1
                continue
            oid = o.get("orderId") or ext
            if not apply:
                log.info("[DRY_RUN] would set customer on %s (%s): %s", ext, currency, cust)
                made += 1
                continue
            try:
                p17w.update_order(oid, {"customer": cust}, api_key)
                made += 1
                log.info("set customer on %s (%s): %s %s", ext, currency,
                         cust.get("firstName", ""), cust.get("lastName", ""))
            except Exception:
                failed += 1
                log.exception("failed to set customer on %s (%s)", ext, currency)
        info = data.get("pagination") or {}
        if info.get("last") is True or len(orders) < 100:
            break
        skip += 100
    return made, skipped_has_customer, skipped_no_contact, failed


def main():
    apply = "--apply" in sys.argv
    only_currency = (_arg("--currency") or "").upper() or None
    only_ext = _arg("--ext")

    channels = {c: k for c, k in CURRENCY_API_KEY_MAP.items()
                if k and (not only_currency or c == only_currency)}
    if not channels:
        log.error("No channel key available for currency=%s", only_currency)
        sys.exit(1)

    log.info("Customer backfill | mode=%s | channels=%s | only_ext=%s",
             "APPLY (LIVE)" if apply else "DRY_RUN", sorted(channels), only_ext or "all")

    total = {"backfilled": 0, "skipped_has_customer": 0, "skipped_no_contact": 0, "failed": 0}
    for currency, api_key in channels.items():
        made, has_c, no_c, failed = backfill_channel(currency, api_key, apply, only_ext)
        log.info("%s: backfilled=%d, skipped(has customer)=%d, skipped(no contact)=%d, failed=%d",
                 currency, made, has_c, no_c, failed)
        total["backfilled"] += made
        total["skipped_has_customer"] += has_c
        total["skipped_no_contact"] += no_c
        total["failed"] += failed

    log.info("Customer backfill done (%s): %s", "APPLY" if apply else "DRY_RUN", total)
    if total["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("Customer backfill failed")
        sys.exit(1)
