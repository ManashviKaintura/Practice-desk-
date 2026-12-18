"""Authentication, tenant isolation and role checks. These are the properties the product must never lose."""
from conftest import FIX


def test_signup_login_and_password_not_stored_plaintext(api, app_env):
    h, user = api.signup("a@x.example.com", "F")
    assert user["role"] == "OWNER"
    from app.db import SessionLocal
    from app.models import User
    with SessionLocal() as db:
        u = db.query(User).one()
        assert u.password_hash != "password123" and u.password_hash.startswith("$2")
    assert api.c.post("/auth/login", json={"email": "a@x.example.com", "password": "wrong-password"}).status_code == 401
    assert api.c.get("/auth/me", headers=h).json()["email"] == "a@x.example.com"


def test_protected_routes_need_token(client):
    assert client.get("/clients").status_code == 401
    assert client.get("/clients", headers={"Authorization": "Bearer garbage"}).status_code == 401


def test_duplicate_signup_rejected(api):
    api.signup("dup@x.example.com", "F1")
    r = api.c.post("/auth/signup", json={"email": "dup@x.example.com", "password": "password123", "name": "n", "firm_name": "F2"})
    assert r.status_code == 409


def test_cross_firm_document_access_403(api, world):
    doc = api.upload_ok(world["ha"], world["x"], FIX / "ocr-recovery" / "01_text_invoice.pdf")
    h = world["hb"]
    for path in (f"/documents/{doc}", f"/documents/{doc}/status", f"/documents/{doc}/extraction",
                 f"/documents/{doc}/pages/1", f"/documents/{doc}/pages/1/image", f"/documents/{doc}/export",
                 f"/documents/{doc}/file"):
        assert api.c.get(path, headers=h).status_code == 403, path
    assert api.c.post(f"/documents/{doc}/retry", headers=h).status_code == 403
    assert api.c.delete(f"/documents/{doc}", headers=h).status_code == 403


def test_cross_firm_workspace_endpoints_403(api, world):
    h = world["hb"]
    x = world["x"]
    assert api.c.get(f"/clients/{x}", headers=h).status_code == 403
    assert api.c.get(f"/clients/{x}/documents", headers=h).status_code == 403
    assert api.c.get(f"/clients/{x}/graph", headers=h).status_code == 403
    assert api.upload(h, x, b"%PDF-1.4 x", "a.pdf").status_code == 403


def test_cross_firm_search_and_chat_403(api, world):
    x, h = world["x"], world["hb"]
    assert api.c.post(f"/clients/{x}/search", json={"query": "invoice total"}, headers=h).status_code == 403
    assert api.c.post(f"/clients/{x}/chat", json={"question": "who is the seller?"}, headers=h).status_code == 403


def test_cross_firm_chat_session_and_document_filter_403(api, world):
    ha, hb = world["ha"], world["hb"]
    doc = api.upload_ok(ha, world["x"], FIX / "ocr-recovery" / "01_text_invoice.pdf")
    r = api.c.post(f"/clients/{world['x']}/chat", json={"question": "who is the seller?"}, headers=ha)
    sid = r.json()["session_id"]
    # B tries to continue A's session inside B's own client
    r = api.c.post(f"/clients/{world['bx']}/chat", json={"question": "hello there", "session_id": sid}, headers=hb)
    assert r.status_code == 403
    # B tries to point its own search at A's document id
    r = api.c.post(f"/clients/{world['bx']}/search", json={"query": "invoice", "document_id": doc}, headers=hb)
    assert r.status_code == 403
    assert api.c.get(f"/clients/{world['x']}/chat/{sid}", headers=hb).status_code == 403


def test_cross_firm_citation_403(api, world):
    api.upload_ok(world["ha"], world["x"], FIX / "ocr-recovery" / "01_text_invoice.pdf")
    r = api.c.post(f"/clients/{world['x']}/chat", json={"question": "who is the seller?"}, headers=world["ha"]).json()
    cid = r["evidence"][0]["citation_id"]
    assert api.c.get(f"/citations/{cid}", headers=world["ha"]).status_code == 200
    assert api.c.get(f"/citations/{cid}", headers=world["hb"]).status_code == 403
    assert api.c.get("/citations/does-not-exist", headers=world["hb"]).status_code == 403


def test_same_firm_unassigned_client_403(api, world):
    acct, y, x = world["acct"], world["y"], world["x"]
    assert api.c.get(f"/clients/{y}", headers=acct).status_code == 403
    assert api.c.get(f"/clients/{x}", headers=acct).status_code == 200
    assert api.upload(acct, y, b"%PDF-1.4", "a.pdf").status_code == 403
    assert api.c.post(f"/clients/{y}/search", json={"query": "anything"}, headers=acct).status_code == 403
    listed = [c["id"] for c in api.c.get("/clients", headers=acct).json()]
    assert listed == [x]


def test_same_firm_unassigned_document_403(api, world):
    doc = api.upload_ok(world["ha"], world["y"], FIX / "ocr-recovery" / "01_text_invoice.pdf")
    assert api.c.get(f"/documents/{doc}", headers=world["acct"]).status_code == 403


def test_roles(api, world):
    # only owner/admin may create clients, members, see health
    assert api.c.post("/clients", json={"name": "N"}, headers=world["acct"]).status_code == 403
    assert api.c.get("/admin/health", headers=world["acct"]).status_code == 403
    assert api.c.get("/admin/health", headers=world["ha"]).status_code == 200
    # client user without upload permission cannot upload but can read/search
    assert api.upload(world["cu"], world["x"], b"%PDF-1.4", "a.pdf").status_code == 403
    assert api.c.post(f"/clients/{world['x']}/search", json={"query": "invoice"}, headers=world["cu"]).status_code == 200


def test_health_is_firm_scoped(api, world):
    api.upload_ok(world["ha"], world["x"], FIX / "ocr-recovery" / "01_text_invoice.pdf")
    a = api.c.get("/admin/health", headers=world["ha"]).json()
    b = api.c.get("/admin/health", headers=world["hb"]).json()
    assert a["documents"]["ready"] == 1 and b["documents"]["ready"] == 0

