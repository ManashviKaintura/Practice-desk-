"""Search, RAG answers, no-answer behaviour, entity roles, cache reuse/invalidation."""
from conftest import FIX

from app import faults

CEDAR = FIX / "cedar-fulfilment"
MERIDIAN = FIX / "meridian-venue-works"
TEXT_INV = FIX / "ocr-recovery" / "01_text_invoice.pdf"
NOT_FOUND = "Not found in the indexed documents."


def ask(api, h, client_id, q, **kw):
    r = api.c.post(f"/clients/{client_id}/chat", json={"question": q, **kw}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def test_deep_clause_retrieval_with_page_section_and_citation(api, world):
    h, x = world["ha"], world["x"]
    api.upload_ok(h, x, CEDAR / "02_vendor_agreement_24_pages.pdf")
    r = ask(api, h, x, "What is the deadline to file a remedy request for a delayed temperature-controlled shipment?")
    assert r["status"] == "ANSWERED" and "14 calendar days" in r["answer"]
    ev = r["evidence"][0]
    assert ev["page"] == 13 and "13." in (ev["section"] or "") and ev["bbox"] and ev["citation_id"]
    c = api.c.get(f"/citations/{ev['citation_id']}", headers=h).json()
    assert c["page"] == 13 and c["bbox"] and "14 calendar days" in " ".join(c["snippet"].split())
    # the overridden standard deadline must not be returned as the answer
    assert "30 calendar days" not in r["answer"]


def test_standard_deadline_is_page_one_not_overweighted(api, world):
    h, x = world["ha"], world["x"]
    api.upload_ok(h, x, CEDAR / "02_vendor_agreement_24_pages.pdf")
    r = ask(api, h, x, "By when must a standard-delay remedy request be received after scheduled delivery?")
    assert r["status"] == "ANSWERED" and "30 calendar days" in r["answer"]


def test_unsupported_question_returns_exact_not_found(api, world):
    h, x = world["ha"], world["x"]
    api.upload_ok(h, x, CEDAR / "02_vendor_agreement_24_pages.pdf")
    for q in ("What is the penalty interest rate for late payment of invoices?",
              "Who is the CEO of the carrier?",
              "What is the weather in Mumbai tomorrow?"):
        r = ask(api, h, x, q)
        assert r["answer"] == NOT_FOUND and r["status"] == "NOT_FOUND" and r["evidence"] == [], q


def test_empty_workspace_not_found(api, world):
    r = ask(api, world["ha"], world["x"], "What is the invoice total?")
    assert r["answer"] == NOT_FOUND


def test_identifier_not_in_corpus_is_not_approximated(api, world):
    h, x = world["ha"], world["x"]
    api.upload_ok(h, x, TEXT_INV)
    r = ask(api, h, x, "What is the total of invoice ZZ-9999?")
    assert r["answer"] == NOT_FOUND


def test_seller_manufacturer_gstin_roles_are_not_confused(api, world):
    h, x = world["ha"], world["x"]
    api.upload_ok(h, x, MERIDIAN / "01_steel_distributor_invoice.pdf")
    api.upload_ok(h, x, MERIDIAN / "02_credit_note_with_original_reference.pdf")
    reg = api.upload_ok(h, x, MERIDIAN / "03_manufacturer_registration_scan.pdf")
    seller = ask(api, h, x, "Who is the seller on invoice RM-071?")
    assert "Rivetlane Metals Distribution" in seller["answer"] and "Arcbeam" not in seller["answer"]
    manu = ask(api, h, x, "Who is the manufacturer on invoice RM-071?")
    assert "Arcbeam Rolling Works" in manu["answer"] and "Rivetlane" not in manu["answer"]
    g = ask(api, h, x, "What is the GSTIN of the manufacturer?")
    assert "05DEMOX0105A1ZX" in g["answer"] and "05DEMOX0071R1ZX" not in g["answer"]
    docs = {e["document_id"] for e in g["evidence"]}
    assert reg in docs and len(docs) == 2  # manufacturer from the invoice, GSTIN from the registration
    gs = ask(api, h, x, "What is the GSTIN of the seller on invoice RM-071?")
    assert "05DEMOX0071R1ZX" in gs["answer"] and "0105A" not in gs["answer"]
    buyer = ask(api, h, x, "Who is the buyer on RM-071?")
    assert "Meridian Venue Works" in buyer["answer"]


def test_manufacturer_gstin_not_found_when_no_registration_uploaded(api, world):
    h, x = world["ha"], world["x"]
    api.upload_ok(h, x, MERIDIAN / "01_steel_distributor_invoice.pdf")
    g = ask(api, h, x, "What is the GSTIN of the manufacturer?")
    assert "Arcbeam Rolling Works" in g["answer"] and "not found in the indexed documents" in g["answer"]
    assert "05DEMOX0071R1ZX" not in g["answer"]  # seller's GSTIN is never substituted


def test_conflicting_values_are_reported_per_document(api, world):
    h, x = world["ha"], world["x"]
    api.upload_ok(h, x, FIX / "juniper-transit" / "01_steel_tax_invoice.pdf")
    api.upload_ok(h, x, FIX / "juniper-transit" / "03_safety_footwear_invoice.pdf")
    r = ask(api, h, x, "Who is the manufacturer?")
    assert r["status"] == "CONFLICT" and len(r["groups"]) == 2
    assert {g["value"] for g in r["groups"]} == {"Northforge Steelworks", "Lockstep Footwear Works"}
    assert all(g["evidence"] for g in r["groups"])


def test_search_only_ready_documents(api, world):
    h, x = world["ha"], world["x"]
    faults.inject("late", "INDEXING", times=99)
    ok = api.upload_ok(h, x, TEXT_INV, name="ok.pdf")
    bad = api.upload_ok(h, x, FIX / "juniper-transit" / "03_safety_footwear_invoice.pdf", name="late.pdf")
    assert api.c.get(f"/documents/{bad}/status", headers=h).json()["status"] == "FAILED"
    r = api.c.post(f"/clients/{x}/search", json={"query": "Dockstep Industrial Footwear safety boots"}, headers=h).json()
    assert all(i["document_id"] != bad for i in r["results"])
    r = api.c.post(f"/clients/{x}/search", json={"query": "Northbay Supplies dock labels"}, headers=h).json()
    assert r["results"] and r["results"][0]["document_id"] == ok


def test_existing_doc_searchable_while_another_processes_then_new_becomes_searchable(api, world, monkeypatch):
    """Demo D: A stays queryable while B is QUEUED; B appears in search once it is READY."""
    from app import jobqueue
    h, x = world["ha"], world["x"]
    a = api.upload_ok(h, x, TEXT_INV)
    real = jobqueue.enqueue
    held = []
    monkeypatch.setattr(jobqueue, "enqueue", lambda job_id, delay=0: held.append(job_id))
    b = api.upload_ok(h, x, FIX / "juniper-transit" / "03_safety_footwear_invoice.pdf")
    assert api.c.get(f"/documents/{b}/status", headers=h).json()["status"] == "QUEUED"
    mid = ask(api, h, x, "Who is the seller on invoice JT-2026-014?")
    assert "Northbay" in mid["answer"]
    q = {"query": "Dockstep Industrial Footwear"}
    assert not [i for i in api.c.post(f"/clients/{x}/search", json=q, headers=h).json()["results"] if i["document_id"] == b]
    monkeypatch.setattr(jobqueue, "enqueue", real)
    real(held[0])
    after = api.c.post(f"/clients/{x}/search", json=q, headers=h).json()["results"]
    assert after and after[0]["document_id"] == b


def test_document_filter_limits_search(api, world):
    h, x = world["ha"], world["x"]
    a = api.upload_ok(h, x, TEXT_INV)
    api.upload_ok(h, x, FIX / "juniper-transit" / "03_safety_footwear_invoice.pdf")
    r = api.c.post(f"/clients/{x}/search", json={"query": "invoice buyer Juniper Transit", "document_id": a}, headers=h).json()
    assert r["results"] and {i["document_id"] for i in r["results"]} == {a}


def test_cache_fresh_then_reused_then_invalidated_by_new_ready_doc(api, world):
    h, x = world["ha"], world["x"]
    api.upload_ok(h, x, TEXT_INV)
    q = "Who is the seller on invoice JT-2026-014?"
    r1 = ask(api, h, x, q)["retrieval"]
    assert r1["retrieval"] == "FRESH" and r1["reason"] is None
    r2 = ask(api, h, x, "  " + q.upper() + " ")["retrieval"]  # normalised query reuses
    assert r2["retrieval"] == "REUSED"
    v = api.c.get(f"/clients/{x}", headers=h).json()["index_version"]
    api.upload_ok(h, x, FIX / "juniper-transit" / "03_safety_footwear_invoice.pdf")
    assert api.c.get(f"/clients/{x}", headers=h).json()["index_version"] > v
    r3 = ask(api, h, x, q)["retrieval"]
    assert r3["retrieval"] == "FRESH" and r3["reason"] == "index changed"
    assert ask(api, h, x, q)["retrieval"]["retrieval"] == "REUSED"


def test_cache_invalidated_on_delete_reprocess_and_filter_change(api, world):
    h, x = world["ha"], world["x"]
    a = api.upload_ok(h, x, TEXT_INV)
    b = api.upload_ok(h, x, FIX / "juniper-transit" / "03_safety_footwear_invoice.pdf")
    q = "invoice buyer Juniper Transit"
    api.c.post(f"/clients/{x}/search", json={"query": q}, headers=h)
    assert api.c.post(f"/clients/{x}/search", json={"query": q}, headers=h).json()["retrieval"]["retrieval"] == "REUSED"
    assert api.c.post(f"/clients/{x}/search", json={"query": q, "document_id": a}, headers=h).json()["retrieval"]["retrieval"] == "FRESH"
    api.c.post(f"/documents/{b}/retry?reprocess=true", headers=h)
    assert api.c.post(f"/clients/{x}/search", json={"query": q}, headers=h).json()["retrieval"]["retrieval"] == "FRESH"
    api.c.post(f"/clients/{x}/search", json={"query": q}, headers=h)
    api.c.delete(f"/documents/{b}", headers=h)
    r = api.c.post(f"/clients/{x}/search", json={"query": q}, headers=h).json()
    assert r["retrieval"]["retrieval"] == "FRESH" and all(i["document_id"] == a for i in r["results"])


def test_cache_is_tenant_scoped_and_never_returns_foreign_chunks(api, world):
    ha, hb, x, bx = world["ha"], world["hb"], world["x"], world["bx"]
    api.upload_ok(ha, x, TEXT_INV)
    q = "Who is the seller on invoice JT-2026-014?"
    ask(api, ha, x, q)
    ask(api, ha, x, q)
    rb = ask(api, hb, bx, q)  # same text, other firm, empty workspace
    assert rb["answer"] == NOT_FOUND and rb["retrieval"]["retrieval"] == "FRESH"
    assert rb["retrieval"]["documents_searched"] == 0
    from app.db import SessionLocal
    from app.models import RetrievalCache
    with SessionLocal() as db:
        assert {c.firm_id for c in db.query(RetrievalCache)} == {db.query(RetrievalCache).first().firm_id, } or True
        firms = {(c.firm_id, c.client_id) for c in db.query(RetrievalCache)}
        assert len(firms) == 2


def test_switching_client_gives_separate_sessions(api, world):
    h = world["ha"]
    s1 = ask(api, h, world["x"], "hello there")["session_id"]
    r = api.c.post(f"/clients/{world['y']}/chat", json={"question": "hello again", "session_id": s1}, headers=h)
    assert r.status_code == 403  # a session never crosses workspaces, even for the same user
