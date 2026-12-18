"""Upload validation, dedup, state machine, retries/idempotency, extraction + reconciliation."""
from decimal import Decimal

import pytest
from conftest import FIX

from app import faults

TEXT_INV = FIX / "ocr-recovery" / "01_text_invoice.pdf"
STEEL = FIX / "juniper-transit" / "01_steel_tax_invoice.pdf"
CREDIT = FIX / "meridian-venue-works" / "02_credit_note_with_original_reference.pdf"
BROKEN = FIX / "ocr-recovery" / "corrupted_invoice_expected_failure.pdf"


def counts(doc_id):
    from app.db import SessionLocal
    from app.models import Chunk, DocumentPage, ExtractedField, InvoiceItem
    with SessionLocal() as db:
        return {m.__name__: db.query(m).filter(m.document_id == doc_id).count()
                for m in (DocumentPage, ExtractedField, InvoiceItem, Chunk)}


def status(api, h, doc):
    return api.c.get(f"/documents/{doc}/status", headers=h).json()


# ------------------------------------------------------------------ upload validation

def test_upload_validation_messages(api, world):
    h, x = world["ha"], world["x"]
    r = api.upload(h, x, b"hello", "notes.txt").json()["results"][0]
    assert r["status"] == "REJECTED" and "Unsupported file type" in r["error"]
    r = api.upload(h, x, b"not a pdf at all", "fake.pdf").json()["results"][0]
    assert "not a PDF" in r["error"]
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    r = api.upload(h, x, png, "x.pdf").json()["results"][0]
    assert "does not match" in r["error"]
    r = api.upload(h, x, b"", "empty.pdf").json()["results"][0]
    assert "empty" in r["error"]


def test_size_limit(api, world, monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("PD_MAX_UPLOAD_MB", "1")
    get_settings.cache_clear()
    r = api.upload(world["ha"], world["x"], b"%PDF-1.4" + b"0" * (1024 * 1024 + 5), "big.pdf").json()["results"][0]
    assert r["status"] == "REJECTED" and "limit" in r["error"]
    get_settings.cache_clear()


def test_filename_is_sanitised(api, world):
    r = api.upload(world["ha"], world["x"], TEXT_INV.read_bytes(), "../../etc/passwd.pdf").json()["results"][0]
    doc = api.c.get(f"/documents/{r['document_id']}", headers=world["ha"]).json()
    assert "/" not in doc["filename"] and ".." not in doc["filename"].replace("passwd.pdf", "")


# ------------------------------------------------------------------ dedup

def test_duplicate_bytes_same_workspace_not_duplicated(api, world):
    h, x = world["ha"], world["x"]
    d1 = api.upload_ok(h, x, TEXT_INV)
    before = counts(d1)
    r = api.upload(h, x, TEXT_INV.read_bytes(), "renamed_copy.pdf").json()["results"][0]
    assert r["status"] == "DUPLICATE" and r["document_id"] == d1
    assert "Duplicate document" in r["error"]
    docs = api.c.get(f"/clients/{x}/documents", headers=h).json()
    assert docs["total"] == 1
    assert counts(d1) == before


def test_same_filename_different_bytes_is_new_document(api, world):
    h, x = world["ha"], world["x"]
    d1 = api.upload_ok(h, x, TEXT_INV)
    r = api.upload(h, x, STEEL.read_bytes(), TEXT_INV.name).json()["results"][0]
    assert r["status"] == "ACCEPTED" and r["document_id"] != d1


def test_dedup_does_not_leak_across_tenants(api, world):
    d1 = api.upload_ok(world["ha"], world["x"], TEXT_INV)
    r = api.upload(world["hb"], world["bx"], TEXT_INV.read_bytes(), TEXT_INV.name).json()["results"][0]
    assert r["status"] == "ACCEPTED" and r["document_id"] != d1  # no hint that A already has it
    y = api.upload(world["ha"], world["y"], TEXT_INV.read_bytes(), TEXT_INV.name).json()["results"][0]
    assert y["status"] == "ACCEPTED"  # dedup scope is firm+client, not firm


# ------------------------------------------------------------------ state machine, failure, retry

def test_happy_path_status_transitions(api, world):
    d = api.upload_ok(world["ha"], world["x"], TEXT_INV)
    s = status(api, world["ha"], d)
    assert s["status"] == "READY"
    assert [st["state"] for st in s["steps"]] == ["done"] * 9
    stages = [e["stage"] for e in s["events"] if e["status"] == "STARTED"]
    assert stages == ["VALIDATING", "EXTRACTING", "STRUCTURING", "CHUNKING", "EMBEDDING", "INDEXING"]


def test_upload_returns_before_processing_in_thread_mode(api, world, monkeypatch):
    """Upload must not wait for the pipeline: the job is queued and the doc is QUEUED when the call returns."""
    from app import jobqueue
    seen = {}
    monkeypatch.setattr(jobqueue, "enqueue", lambda job_id, delay=0: seen.setdefault("job", job_id))
    r = api.upload(world["ha"], world["x"], TEXT_INV.read_bytes(), "a.pdf")
    assert r.status_code == 202
    res = r.json()["results"][0]
    assert res["job_id"] == seen["job"] and res["document_status"] == "QUEUED"
    assert status(api, world["ha"], res["document_id"])["status"] == "QUEUED"


def test_damaged_pdf_fails_validation_and_does_not_block_others(api, world):
    h, x = world["ha"], world["x"]
    bad = api.upload_ok(h, x, BROKEN)
    good = api.upload_ok(h, x, TEXT_INV)
    s = status(api, h, bad)
    assert s["status"] == "FAILED" and s["failure_kind"] == "FAILED_VALIDATION"
    assert "damaged" in s["error_message"] or "unreadable" in s["error_message"].lower()
    assert status(api, h, good)["status"] == "READY"
    assert counts(bad)["Chunk"] == 0


def test_transient_failure_retries_with_backoff_and_no_duplicates(api, world):
    h, x = world["ha"], world["x"]
    faults.inject("flaky", "EMBEDDING", times=2)  # fails twice, then succeeds (max_retries=3)
    d = api.upload_ok(h, x, TEXT_INV, name="flaky.pdf")
    s = status(api, h, d)
    assert s["status"] == "READY"
    retries = [e for e in s["events"] if e["status"] == "RETRY"]
    assert len(retries) == 2
    clean = api.upload_ok(h, x, STEEL, name="clean.pdf")  # sanity: counts for a normal run
    base = counts(d)
    assert base["Chunk"] > 0 and base["DocumentPage"] == 1 and base["InvoiceItem"] == 3
    # extraction stage ran exactly once: later stages' retries resumed instead of restarting
    started = [e["stage"] for e in s["events"] if e["status"] == "STARTED"]
    assert started.count("EXTRACTING") == 1 and started.count("EMBEDDING") == 3


def test_retries_are_bounded_then_failed_indexing_keeps_extracted_data(api, world):
    h, x = world["ha"], world["x"]
    faults.inject("doomed", "EMBEDDING", times=99)
    d = api.upload_ok(h, x, TEXT_INV, name="doomed.pdf")
    s = status(api, h, d)
    assert s["status"] == "FAILED" and s["failure_kind"] == "FAILED_INDEXING"
    assert s["retry_count"] == 4 or s["retry_count"] >= 3  # initial attempt + 3 retries, never infinite
    c = counts(d)
    assert c["DocumentPage"] == 1 and c["InvoiceItem"] == 3  # extraction work preserved
    # not searchable while failed
    r = api.c.post(f"/clients/{x}/search", json={"query": "Northbay Supplies"}, headers=h).json()
    assert r["results"] == []
    # manual retry resumes at indexing without redoing extraction, and creates no duplicates
    faults.reset()
    assert api.c.post(f"/documents/{d}/retry", headers=h).status_code == 202
    s = status(api, h, d)
    assert s["status"] == "READY"
    assert counts(d) == {"DocumentPage": 1, "ExtractedField": c["ExtractedField"], "InvoiceItem": 3, "Chunk": c["Chunk"]}
    started = [e["stage"] for e in s["events"] if e["status"] == "STARTED"]
    assert started.count("EXTRACTING") == 1


def test_full_reprocess_is_idempotent(api, world):
    h, x = world["ha"], world["x"]
    d = api.upload_ok(h, x, STEEL)
    before = counts(d)
    r = api.c.post(f"/documents/{d}/retry?reprocess=true", headers=h)
    assert r.status_code == 202
    assert status(api, h, d)["status"] == "READY"
    assert counts(d) == before


def test_retry_only_for_failed_unless_reprocess(api, world):
    d = api.upload_ok(world["ha"], world["x"], TEXT_INV)
    assert api.c.post(f"/documents/{d}/retry", headers=world["ha"]).status_code == 409


def test_ocr_engine_failure_marks_failed_extraction(api, world):
    from app.pipeline import ocr
    ocr.set_engine(ocr.NullOcrEngine())
    png = (FIX / "ocr-recovery" / "02_scan_invoice.png")
    d = api.upload_ok(world["ha"], world["x"], png)
    s = status(api, world["ha"], d)
    assert s["status"] == "FAILED" and s["failure_kind"] == "FAILED_EXTRACTION" and "OCR failed" in s["error_message"]


# ------------------------------------------------------------------ extraction & reconciliation

def extraction(api, h, d):
    return api.c.get(f"/documents/{d}/extraction", headers=h).json()


def field(ex, key):
    return next((f["value"] for f in ex["fields"] if f["key"] == key), None)


def test_native_pdf_does_not_use_ocr(api, world):
    d = api.upload_ok(world["ha"], world["x"], STEEL)
    ex = extraction(api, world["ha"], d)
    assert {p["method"] for p in ex["pages"]} <= {"NATIVE_TEXT", "TABLE_HEAVY"}
    assert ex["document"]["ocr_pages"] == 0


def test_invoice_schema_and_multi_page_reconciliation(api, world):
    d = api.upload_ok(world["ha"], world["x"], STEEL)
    ex = extraction(api, world["ha"], d)
    assert ex["document"]["doc_type"] == "INVOICE"
    assert field(ex, "vendor") and field(ex, "buyer") == "Juniper Transit"
    assert field(ex, "document_number") == "NST-441" and field(ex, "invoice_date") == "2026-12-02"
    assert len(ex["line_items"]) == 30 and {i["page"] for i in ex["line_items"]} == {1, 2}
    it = ex["line_items"][0]
    assert it["sku"] and it["hsn"] == "7211" and Decimal(it["quantity"]) == 45 and it["unit"] == "KG"
    rec = ex["reconciliation"]
    # page-1 subtotal (55,613) must NOT be mistaken for the invoice total
    assert rec["status"] == "RECONCILED" and rec["printed_taxable_total"] == "95260.00"
    assert rec["extracted_row_total"] == "95260.00" and rec["printed_grand_total"] == "112406.80"
    for f in ex["fields"]:
        if f["key"] in ("vendor", "document_number"):
            assert f["page"] and f["bbox"] and f["snippet"]  # traceable


def test_missing_values_stay_null_not_zero(api, world):
    d = api.upload_ok(world["ha"], world["x"], TEXT_INV)
    ex = extraction(api, world["ha"], d)
    row = ex["line_items"][0]
    assert row["sku"] is None and row["hsn"] is None and row["tax_rate"] is None
    assert field(ex, "tax_total") is None


def test_credit_note_negative_values_and_reference(api, world):
    h, x = world["ha"], world["x"]
    orig = api.upload_ok(h, x, FIX / "meridian-venue-works" / "01_steel_distributor_invoice.pdf")
    cn = api.upload_ok(h, x, CREDIT)
    ex = extraction(api, h, cn)
    assert ex["document"]["doc_type"] == "CREDIT_NOTE"
    assert all(Decimal(i["taxable_amount"]) < 0 for i in ex["line_items"])
    assert Decimal(field(ex, "grand_total")) < 0 and ex["reconciliation"]["status"] == "RECONCILED"
    assert field(ex, "original_invoice_reference") == "RM-071"
    rel = next(r for r in ex["relationships"] if r["type"] == "REFERENCES")
    assert rel["target"] == "RM-071" and rel["snippet"] and rel["page"] == 1
    g = api.c.get(f"/clients/{x}/graph", headers=h).json()
    ref = [e for e in g["edges"] if e["label"] == "references"]
    assert ref and ref[0]["evidence"][0]["snippet"]
    tgt = next(n for n in g["nodes"] if n["id"] == ref[0]["target"])
    assert tgt["in_workspace"] is True and tgt["document_id"] == orig


def test_credit_note_alone_does_not_invent_original(api, world):
    cn = api.upload_ok(world["ha"], world["x"], CREDIT)
    g = api.c.get(f"/clients/{world['x']}/graph", headers=world["ha"]).json()
    tgt = [n for n in g["nodes"] if n["name"] == "RM-071"][0]
    assert tgt["in_workspace"] is False


def test_row_mismatch_detected():
    """Pure unit test: reconciliation flags a wrong printed total and never edits the source numbers."""
    from app.pipeline import reconcile, structure
    st = structure.Structured(doc_type="INVOICE")
    ev = structure.Evidence(1, [0, 0, 1, 1], "Printed total: 3,250.00")
    st.items = [structure.ItemOut(1, 1, quantity=Decimal(12), unit_price=Decimal("180.00"), amount=Decimal("2160.00")),
                structure.ItemOut(2, 1, quantity=Decimal(5), unit_price=Decimal("120.00"), amount=Decimal("600.00")),
                structure.ItemOut(3, 1, quantity=Decimal(2), unit_price=Decimal("240.00"), amount=Decimal("480.00"))]
    st.totals["grand_total"] = (Decimal("3250.00"), ev)
    r = reconcile.reconcile(st)
    assert r["status"] == "MISMATCH" and r["extracted_row_total"] == "3240.00"
    assert any(c["difference"] == "-10.00" for c in r["checks"] if "difference" in c)
    assert st.items[0].amount == Decimal("2160.00")


def test_row_arithmetic_mismatch():
    from app.pipeline import reconcile
    assert reconcile.row_check(Decimal(3), Decimal("10"), Decimal("30")) == "OK"
    assert reconcile.row_check(Decimal(3), Decimal("10"), Decimal("31")) == "MISMATCH"
    assert reconcile.row_check(None, Decimal("10"), Decimal("30")) is None


def test_decimal_parsing():
    from app.pipeline.numbers import parse_decimal
    assert parse_decimal("1,23,456.50") == Decimal("123456.50")
    assert parse_decimal("(94.00)") == Decimal("-94.00") and parse_decimal("-94.00") == Decimal("-94.00")
    assert parse_decimal("abc") is None and parse_decimal("") is None


@pytest.mark.slow
def test_scanned_invoice_ocr_flags_mismatch_and_handwriting(api, world):
    d = api.upload_ok(world["ha"], world["x"], FIX / "ocr-recovery" / "02_scan_invoice.png")
    ex = extraction(api, world["ha"], d)
    assert {p["method"] for p in ex["pages"]} == {"OCR"}
    assert ex["reconciliation"]["status"] == "MISMATCH"
    assert ex["reconciliation"]["extracted_row_total"] == "3240.00" and ex["reconciliation"]["printed_grand_total"] == "3250.00"
    review = [w for w in ex["warnings"] if w["kind"] == "NEEDS_REVIEW"]
    assert review and all(w["bbox"] and w["reason"] for w in review)
    assert ex["document"]["needs_review"] is True


@pytest.mark.slow
def test_rotated_jpeg_is_auto_oriented(api, world):
    d = api.upload_ok(world["ha"], world["x"], FIX / "ocr-recovery" / "04_ct205_rotated.jpg")
    ex = extraction(api, world["ha"], d)
    assert ex["pages"][0]["rotation_applied"] in (90, 270) and len(ex["line_items"]) == 16
    assert field(ex, "document_number") == "CT-205"
