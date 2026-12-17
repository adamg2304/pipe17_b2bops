"""Offline tests for the parcel shipment tracking sync. No network, no creds.

Run: HUBSPOT_TOKEN=x PIPE17_API_KEY=x AIRTABLE_API_KEY=x python3 selftest_parcel_tracking.py
"""
import parcel_tracking as pt
from config import (
    F_STATUS, F_PARCEL_TRACKING, SHIP_STATUS_IN_TRANSIT, SHIP_REQUEST_ID_NAME,
    F_SHIPMENT_NUMBER,
)

passed = failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}")


# ---- is_parcel_carrier (default PARCEL_CARRIERS = "ups") ---------------------
check("UPS is parcel", pt.is_parcel_carrier("UPS") is True)
check("UPS Ground is parcel (substring)", pt.is_parcel_carrier("UPS Ground") is True)
check("FedEx not parcel by default (mostly freight PROs)", pt.is_parcel_carrier("FedEx") is False)
check("DHL not parcel by default (mostly freight PROs)", pt.is_parcel_carrier("DHL") is False)
check("blank carrier not parcel", pt.is_parcel_carrier("") is False)
check("None carrier not parcel", pt.is_parcel_carrier(None) is False)
check("Estes (LTL freight) not parcel", pt.is_parcel_carrier("Estes Express") is False)
check("RXO (LTL freight) not parcel", pt.is_parcel_carrier("RXO") is False)

# ---- forward-only guard parity with Track A's main._status_regresses -------
# The local copy must never drift from the canonical guard the SR sync uses.
import main  # noqa: E402  (imported here only to assert parity)
_PARITY = [
    (None, "In-Transit"), ("", "In-Transit"), ("Processing", "In-Transit"),
    ("In-Transit", "In-Transit"), ("Ready to Book", "Processing"),
    ("Arrived", "In-Transit"), ("Cancelled", "In-Transit"),
    ("On Hold - Customer", "In-Transit"), ("Out of Stock", "In-Transit"),
]
check("forward-only guard matches main._status_regresses",
      all(pt._status_regresses(c, n) == main._status_regresses(c, n) for c, n in _PARITY))

# ---- group_parcel_shipments ----------------------------------------------
FLEXE = "ac2828fbaa3d2a0e"
# The real #BE66021836346 shape: 4 UPS fulfillments, one shipmentId, overlapping tracking.
FFS = [
    {"shipmentId": "SID1", "extOrderId": "#BE1", "orderId": "O1", "shippingCarrier": "UPS",
     "status": "submitted", "integration": FLEXE, "tags": ["Airtable", "LTL"],
     "trackingNumber": ["1Z-A", "1Z-SHARED"]},
    {"shipmentId": "SID1", "extOrderId": "#BE1", "orderId": "O1", "shippingCarrier": "UPS",
     "status": "submitted", "integration": FLEXE, "tags": ["Airtable", "LTL"],
     "trackingNumber": ["1Z-B", "1Z-SHARED"]},
    {"shipmentId": "SID1", "extOrderId": "#BE1", "orderId": "O1", "shippingCarrier": "UPS",
     "status": "submitted", "integration": FLEXE, "tags": ["Airtable", "LTL"],
     "trackingNumber": ["1Z-SHARED"]},
    # Freight carrier -> excluded entirely.
    {"shipmentId": "SID2", "extOrderId": "#BE2", "orderId": "O2", "shippingCarrier": "Estes Express",
     "status": "submitted", "integration": FLEXE, "tags": ["Airtable"], "trackingNumber": ["FREIGHT-1"]},
    # Parcel but no tracking yet -> not shipped, excluded.
    {"shipmentId": "SID3", "extOrderId": "#BE3", "orderId": "O3", "shippingCarrier": "UPS",
     "status": "submitted", "integration": FLEXE, "tags": ["Airtable"], "trackingNumber": []},
    # Cancelled fulfillment -> excluded.
    {"shipmentId": "SID4", "extOrderId": "#BE4", "orderId": "O4", "shippingCarrier": "UPS",
     "status": "cancelled", "integration": FLEXE, "tags": ["Airtable"], "trackingNumber": ["CANCELLED-1"]},
    # UPS from Flexe on a DTC order that does NOT go to Airtable -> grouped, gated later.
    {"shipmentId": "SID5", "extOrderId": "#DTC", "orderId": "O5", "shippingCarrier": "UPS",
     "status": "submitted", "integration": FLEXE, "tags": ["web"], "trackingNumber": ["DTC-1"]},
    # DHL freight PRO on an Airtable order -> not a parcel carrier by default.
    {"shipmentId": "SID6", "extOrderId": "#BE6", "orderId": "O6", "shippingCarrier": "DHL",
     "status": "submitted", "integration": FLEXE, "tags": ["Airtable"], "trackingNumber": ["2130892768"]},
    # UPS entered by another source (not the 3PL integration) -> excluded.
    {"shipmentId": "SID7", "extOrderId": "#BE7", "orderId": "O7", "shippingCarrier": "UPS",
     "status": "submitted", "integration": "manual0000000000", "tags": ["Airtable"],
     "trackingNumber": ["1Z-MANUAL"]},
    # UPS from Flexe whose fulfillment predates the order's Airtable tag (inventory-hold
    # release): fulfillment tags lack Airtable, the ORDER has it now.
    {"shipmentId": "SID8", "extOrderId": "#BEHOLD", "orderId": "O8", "shippingCarrier": "UPS",
     "status": "submitted", "integration": FLEXE, "tags": ["B2BInventoryHold", "LTL"],
     "trackingNumber": ["1Z-HOLD"]},
]
groups = pt.group_parcel_shipments(FFS)
check("UPS + Flexe + tracking shipments grouped", sorted(groups) == ["SID1", "SID5", "SID8"])
check("SID1 tracking de-duped in order",
      groups["SID1"]["tracking"] == ["1Z-A", "1Z-SHARED", "1Z-B"])
check("SID1 carries extOrderId + orderId",
      groups["SID1"]["extOrderId"] == "#BE1" and groups["SID1"]["orderId"] == "O1")
check("freight SID2 excluded", "SID2" not in groups)
check("no-tracking SID3 excluded", "SID3" not in groups)
check("cancelled SID4 excluded", "SID4" not in groups)
check("DHL freight PRO SID6 excluded", "SID6" not in groups)
check("non-3PL UPS SID7 excluded", "SID7" not in groups)
check("empty integrations set accepts any source",
      "SID7" in pt.group_parcel_shipments(FFS, integrations=set()))

# ---- order_goes_to_airtable ------------------------------------------------
TAGGED = {"O8", "#BEHOLD"}      # orders carrying Airtable now
check("fulfillment tag counts", pt.order_goes_to_airtable(groups["SID1"], "Airtable", set()))
check("order tagged later counts (hold release)",
      pt.order_goes_to_airtable(groups["SID8"], "Airtable", TAGGED))
check("order tagged later counts by extOrderId alone",
      pt.order_goes_to_airtable(groups["SID8"], "Airtable", {"#BEHOLD"}))
check("DTC order without the tag does not count",
      not pt.order_goes_to_airtable(groups["SID5"], "Airtable", TAGGED))
check("no tag configured -> every order counts",
      pt.order_goes_to_airtable(groups["SID5"], None, set()))

# ---- plan_shipment_update (forward-only Status + tracking) -----------------
# Processing -> In-Transit advances; tracking written.
p = pt.plan_shipment_update("Processing", None, ["1Z-A", "1Z-B"])
check("Processing advances to In-Transit", p.get(F_STATUS) == SHIP_STATUS_IN_TRANSIT)
check("tracking written joined", p.get(F_PARCEL_TRACKING) == "1Z-A, 1Z-B")

# Already In-Transit with the same tracking -> no write at all.
check("idempotent: no change", pt.plan_shipment_update("In-Transit", "1Z-A, 1Z-B", ["1Z-A", "1Z-B"]) == {})

# Already In-Transit but tracking changed -> only tracking written, not Status.
p = pt.plan_shipment_update("In-Transit", "1Z-OLD", ["1Z-A"])
check("In-Transit keeps status, updates tracking",
      F_STATUS not in p and p.get(F_PARCEL_TRACKING) == "1Z-A")

# More-advanced status (Arrived) -> Status held, tracking still written.
p = pt.plan_shipment_update("Arrived", None, ["1Z-A"])
check("Arrived not dragged back to In-Transit", F_STATUS not in p)
check("Arrived still gets tracking", p.get(F_PARCEL_TRACKING) == "1Z-A")

# Unmanaged/human status -> Status preserved, tracking still written.
p = pt.plan_shipment_update("On Hold - Customer", None, ["1Z-A"])
check("human status preserved", F_STATUS not in p)

# Blank current status -> In-Transit written.
p = pt.plan_shipment_update(None, None, ["1Z-A"])
check("blank status advances to In-Transit", p.get(F_STATUS) == SHIP_STATUS_IN_TRANSIT)

# ---- reconcile (end-to-end with fakes; update-only, keyed on shipmentId) --
class FakeP17:
    """reconcile must not need Pipe17 at all now: the fulfillment's shipmentId is the key."""
    def __init__(self):
        self.calls = []

    def get_order_shipments(self, ext_order):
        self.calls.append(ext_order)
        return []


class FakeAT:
    def __init__(self, records):
        self.records = records      # shipmentId -> record dict (or missing)
        self.writes = []
        self.lookups = []

    def find_record(self, table, field_name, value):
        self.lookups.append((field_name, value))
        assert field_name == SHIP_REQUEST_ID_NAME, "parcel rows must be found by shipmentId"
        return self.records.get(value)

    def update_record(self, table, record_id, fields):
        self.writes.append((record_id, fields))
        return {"id": record_id}


def _row(rid, status="Processing", number="#BE1-S1"):
    return {"id": rid, "fields": {F_STATUS: status, F_SHIPMENT_NUMBER: number}}


p17 = FakeP17()
at = FakeAT({"SID1": _row("recAAA")})
counts, updates = pt.reconcile(FFS, p17, at, dry_run=False, require_tag="Airtable",
                               tagged_orders=TAGGED)
check("reconcile updated exactly 1", counts["updated"] == 1)
check("DTC shipment skipped as not an Airtable order", counts["not_airtable_order"] == 1)
check("hold-release shipment passes the gate, row missing -> not_in_airtable",
      counts["not_in_airtable"] == 1)
check("reconcile wrote to recAAA", at.writes and at.writes[0][0] == "recAAA")
check("reconcile wrote In-Transit + tracking",
      at.writes[0][1].get(F_STATUS) == SHIP_STATUS_IN_TRANSIT
      and at.writes[0][1].get(F_PARCEL_TRACKING) == "1Z-A, 1Z-SHARED, 1Z-B")
check("reconcile looked rows up by shipmentId, never for the DTC order",
      sorted(at.lookups) == [(SHIP_REQUEST_ID_NAME, "SID1"), (SHIP_REQUEST_ID_NAME, "SID8")])
check("reconcile made no Pipe17 SR calls", p17.calls == [])
check("update reports the Shipment Number for logging", updates[0][0] == "#BE1-S1")

# A row that only shares the Shipment Number (different SR) is never matched.
at_other = FakeAT({"OTHER-SID": _row("recOTHER")})
counts_o, _ = pt.reconcile(FFS, FakeP17(), at_other, dry_run=False, require_tag="Airtable",
                           tagged_orders=TAGGED)
check("row with same number but different shipmentId not touched", at_other.writes == [])
check("...and counted not_in_airtable", counts_o["not_in_airtable"] == 2)

# Shipment not in Airtable -> never created, counted not_in_airtable.
at2 = FakeAT({})
counts2, _ = pt.reconcile(FFS, FakeP17(), at2, dry_run=False, require_tag="Airtable",
                          tagged_orders=TAGGED)
check("missing Airtable row -> no write (update-only)", at2.writes == [])
check("missing Airtable rows counted", counts2["not_in_airtable"] == 2)

# Hold-release shipment with a row -> updated even though its fulfillment lacks the tag.
at3 = FakeAT({"SID8": _row("recHOLD", number="#BEHOLD")})
counts3, _ = pt.reconcile(FFS, FakeP17(), at3, dry_run=False, require_tag="Airtable",
                          tagged_orders=TAGGED)
check("hold-release shipment updated",
      at3.writes == [("recHOLD", {F_STATUS: SHIP_STATUS_IN_TRANSIT, F_PARCEL_TRACKING: "1Z-HOLD"})])

# Same run again with the row already advanced -> no writes (idempotent).
at3b = FakeAT({"SID8": {"id": "recHOLD", "fields": {F_STATUS: SHIP_STATUS_IN_TRANSIT,
                                                     F_PARCEL_TRACKING: "1Z-HOLD"}}})
counts3b, _ = pt.reconcile(FFS, FakeP17(), at3b, dry_run=False, require_tag="Airtable",
                           tagged_orders=TAGGED)
check("re-run makes no changes", at3b.writes == [] and counts3b["unchanged"] == 1)

# Without the order list, the hold-release shipment is (correctly) not trusted.
at3c = FakeAT({"SID8": _row("recHOLD")})
pt.reconcile(FFS, FakeP17(), at3c, dry_run=False, require_tag="Airtable", tagged_orders=set())
check("hold shipment skipped when its order is not known to be tagged", at3c.writes == [])

# Dry-run -> plans but writes nothing.
at4 = FakeAT({"SID1": _row("recAAA")})
counts4, updates4 = pt.reconcile(FFS, FakeP17(), at4, dry_run=True, require_tag="Airtable",
                                 tagged_orders=TAGGED)
check("dry-run writes nothing", at4.writes == [])
check("dry-run counts would_update", counts4["would_update"] == 1 and counts4["updated"] == 0)

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
