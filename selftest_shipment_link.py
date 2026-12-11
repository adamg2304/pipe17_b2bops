"""Offline tests: Shipment Details Link is published with the packing list, backfilled
from the existing file, and cleared with it. No network, no creds.

Run: PIPE17_API_KEY=x AIRTABLE_API_KEY=x HUBSPOT_TOKEN=x python3 selftest_shipment_link.py
"""
import main
from config import (SHIP_PACKING_LIST_ATTACH as FILE, SHIP_DETAILS_LINK as LINK,
                    SHIPMENT_NUMBER_FIELD as NUM, F_LINE_ITEMS, F_PIPE17_REQUEST_LINK as P17,
                    F_SHIP_REQUEST_ID as KEY)

passed = failed = 0


def check(name, cond):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")


calls = {}


def reset(bucket=True):
    calls.clear()
    calls.update(updates=[], attached=[], uploaded=[], downloaded=[])
    main.docs_render.render_pdf = lambda html: b"RENDERED"
    main.docs_render.packing_list_html = lambda s: ""
    main.airtable_attach.attach_pdf = lambda rid, fid, fn, pdf: calls["attached"].append(pdf)
    main.airtable_attach.download = lambda url: calls["downloaded"].append(url) or b"EXISTING"

    def upload(num, pdf):
        calls["uploaded"].append(pdf)
        return f"https://storage.googleapis.com/b/packing-lists/{num.lstrip('#')}-x.pdf" if bucket else None
    main.gcs_upload.upload_packing_list = upload
    main.at.update_record = lambda t, rid, flds: calls["updates"].append(flds)


def gen(fields, status="sentToFulfillment", prior=None):
    """Rows are matched to SRs by shipping request ID; `prior` is given by Shipment Number
    for readability and translated to the same key."""
    num = fields[NUM]
    sid = "sid-" + num.lstrip("#")
    fields = dict(fields, **{KEY: sid})
    sr = {"shipmentId": sid, "extShipmentId": num, "status": status}
    prior = {("sid-" + k.lstrip("#")): v for k, v in (prior or {}).items()}
    main._generate_packing_lists([{"id": "rec1", "fields": fields}], {sid: sr}, prior)


def links_written():
    return [u[LINK] for u in calls["updates"] if u.get(LINK)]


ATT = [{"url": "https://v5.airtableusercontent.com/x", "filename": "PackingList_BE1.pdf"}]

# New sent shipment: file attached and the SAME bytes published as the link.
reset(); gen({NUM: "#BE1", F_LINE_ITEMS: "1 x A"})
check("new sent SR: packing list attached", calls["attached"] == [b"RENDERED"])
check("new sent SR: same PDF uploaded", calls["uploaded"] == [b"RENDERED"])
check("new sent SR: link written", links_written() == ["https://storage.googleapis.com/b/packing-lists/BE1-x.pdf"])

# Backlog: file present, link empty -> publish the existing file, no re-render/re-attach.
reset(); gen({NUM: "#BE2", F_LINE_ITEMS: "1 x A", FILE: ATT}, prior={"#BE2": "1 x A"})
check("backlog row: existing file downloaded", calls["downloaded"] == [ATT[0]["url"]])
check("backlog row: not re-attached", calls["attached"] == [])
check("backlog row: existing bytes published", calls["uploaded"] == [b"EXISTING"])
check("backlog row: link written", len(links_written()) == 1)

# Backlog row whose SR is past sent (fulfilled): now also gets its link (every shipment is even).
reset(); gen({NUM: "#BE2b", FILE: ATT}, status="fulfilled")
check("fulfilled backlog row: link written (every shipment gets one)", len(links_written()) == 1)

# New shipment still in review (pre-send): now gets a packing list too (status no longer gates).
reset(); gen({NUM: "#BE2c", F_LINE_ITEMS: "1 x A"}, status="reviewRequired")
check("new in-review SR: packing list attached (any status)", calls["attached"] == [b"RENDERED"])

# Canceled shipment: skipped — it ships nothing.
reset(); gen({NUM: "#BE2d", F_LINE_ITEMS: "1 x A"}, status="canceled")
check("canceled SR: no packing list, no writes", not calls["attached"] and not calls["updates"])

# File + link already present, contents unchanged: nothing happens.
reset(); gen({NUM: "#BE3", F_LINE_ITEMS: "1 x A", FILE: ATT, LINK: "https://old"},
             prior={"#BE3": "1 x A"})
check("complete row: no writes", not calls["updates"] and not calls["uploaded"])

# Line items changed: file and link both cleared, then both replaced.
reset(); gen({NUM: "#BE4", F_LINE_ITEMS: "2 x A", FILE: ATT, LINK: "https://old"},
             prior={"#BE4": "1 x A"})
check("re-split: file and link cleared first",
      calls["updates"][0] == {FILE: [], LINK: None})
check("re-split: new link written", len(links_written()) == 1)

# SR in review with a file + link already present: preserved (lists are kept for every status).
reset(); gen({NUM: "#BE5", FILE: ATT, LINK: "https://old"}, status="reviewRequired")
check("in-review row with file+link: left as-is (no clear)", not calls["updates"] and not calls["uploaded"])

# No bucket configured: file still attached, no link write, no crash.
reset(bucket=False); gen({NUM: "#BE6", F_LINE_ITEMS: "1 x A"})
check("no bucket: file attached", calls["attached"] == [b"RENDERED"])
check("no bucket: no link write", links_written() == [])

# Upload failure never blocks: the attachment stands.
reset()
main.gcs_upload.upload_packing_list = lambda num, pdf: (_ for _ in ()).throw(RuntimeError("gcs down"))
gen({NUM: "#BE7", F_LINE_ITEMS: "1 x A"})
check("upload failure: file still attached, no link", calls["attached"] and not links_written())

# One-off backfill: only rows with a file and no link.
reset()
main.at.list_records = lambda t, formula, field_ids=None: [
    {"id": "r1", "fields": {NUM: "#A", FILE: ATT, P17: "https://p17"}},                     # needs link
    {"id": "r2", "fields": {NUM: "#B", FILE: ATT, LINK: "https://x", P17: "https://p17"}},  # done
    {"id": "r3", "fields": {NUM: "#C", P17: "https://p17"}},                                # no file
    {"id": "r4", "fields": {NUM: "#BE15511(9)", FILE: ATT}},                                # pre-Pipe17
]
w, f = main.backfill_shipment_links(dry_run=False)
check("backfill: only the Pipe17 file-without-link row written",
      (w, f) == (1, 0) and len(links_written()) == 1)
check("backfill: pre-Pipe17 row untouched", calls["downloaded"] == [ATT[0]["url"]])
reset()
w, f = main.backfill_shipment_links(dry_run=True)
check("backfill dry run: no writes", not calls["updates"] and not calls["uploaded"])

# One-off packing-list backfill: generate a list for every row that has none, resolving by
# SR id or shipment number, skipping canceled; rows with a file / no Pipe17 link are excluded.
reset()
main.at.list_records = lambda t, formula, field_ids=None: [
    {"id": "p1", "fields": {NUM: "#99A.4", P17: "https://p17", KEY: "sid-A4"}},   # generate (by SR id)
    {"id": "p2", "fields": {NUM: "#99A.5", P17: "https://p17"}},                   # generate (by number, no SR id)
    {"id": "p3", "fields": {NUM: "#99A.6", P17: "https://p17", KEY: "sid-A6"}},    # canceled -> skip
    {"id": "p4", "fields": {NUM: "#99A", FILE: ATT, P17: "https://p17"}},          # already has a list -> excluded
    {"id": "p5", "fields": {NUM: "#99B.1"}},                                        # no Pipe17 link -> excluded
]
main.p17.get_order_shipments = lambda ext: {"#99A": [
    {"shipmentId": "sid-A4", "extShipmentId": "#99A.4", "status": "fulfilled"},
    {"shipmentId": "sid-A5", "extShipmentId": "#99A.5", "status": "sentToFulfillment"},
    {"shipmentId": "sid-A6", "extShipmentId": "#99A.6", "status": "canceled"},
]}.get(ext, [])
made, skp, fl = main.backfill_packing_lists(dry_run=False)
check("packing backfill: 2 generated (SR id + number), canceled skipped",
      (made, skp, fl) == (2, 1, 0))
check("packing backfill: two lists attached + two links written",
      calls["attached"] == [b"RENDERED", b"RENDERED"] and len(links_written()) == 2)
reset()
main.at.list_records = lambda t, formula, field_ids=None: [
    {"id": "p1", "fields": {NUM: "#99A.4", P17: "https://p17", KEY: "sid-A4"}}]
main.p17.get_order_shipments = lambda ext: [
    {"shipmentId": "sid-A4", "extShipmentId": "#99A.4", "status": "fulfilled"}]
main.backfill_packing_lists(dry_run=True)
check("packing backfill dry run: no writes", not calls["attached"] and not calls["updates"])

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
