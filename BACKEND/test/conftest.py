"""Test harness: isolated SQLite DB + storage per test, inline queue, deterministic hash embedder."""
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("PD_ENV", "test")
os.environ["PD_QUEUE_BACKEND"] = "inline"
os.environ["PD_EMBEDDING_BACKEND"] = "hash"
os.environ["PD_RETRY_BASE_SECONDS"] = "0"
os.environ["PD_JWT_SECRET"] = "test-secret"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FIX = Path(__file__).resolve().parents[2] / "fixtures"


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    from app import db, faults, retrieval, storage
    from app.config import get_settings
    from app.pipeline import embed, ocr
    get_settings.cache_clear()
    db.init_engine(f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    db.create_all()
    storage.set_storage(storage.LocalStorage(str(tmp_path / "files")))
    embed.set_embedder(None)
    ocr.set_engine(None)
    retrieval.clear_corpus_cache()
    faults.reset()
    faults.enabled_for_tests = True
    yield tmp_path
    faults.enabled_for_tests = False


@pytest.fixture()
def client(app_env):
    from fastapi.testclient import TestClient
    from app.main import create_app
    with TestClient(create_app()) as c:
        yield c


class Api:
    """Small helper around TestClient with auth tokens."""

    def __init__(self, client):
        self.c = client

    def signup(self, email, firm, name="Test"):
        r = self.c.post("/auth/signup", json={"email": email, "password": "password123", "name": name, "firm_name": firm})
        assert r.status_code == 201, r.text
        return {"Authorization": "Bearer " + r.json()["token"]}, r.json()["user"]

    def login(self, email):
        r = self.c.post("/auth/login", json={"email": email, "password": "password123"})
        assert r.status_code == 200, r.text
        return {"Authorization": "Bearer " + r.json()["token"]}

    def mk_client(self, h, name):
        r = self.c.post("/clients", json={"name": name}, headers=h)
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def add_member(self, h, email, role, client_ids=(), can_upload=True):
        r = self.c.post("/firms/current/members", headers=h, json={
            "email": email, "name": email.split("@")[0], "password": "password123", "role": role,
            "client_ids": list(client_ids), "can_upload": can_upload})
        assert r.status_code == 201, r.text
        return self.login(email)

    def upload(self, h, client_id, path_or_bytes, name=None, ctype=None):
        if isinstance(path_or_bytes, (str, Path)):
            p = Path(path_or_bytes)
            data, name = p.read_bytes(), name or p.name
        else:
            data = path_or_bytes
        files = [("files", (name, data, ctype or "application/octet-stream"))]
        r = self.c.post(f"/clients/{client_id}/documents", files=files, headers=h)
        return r

    def upload_ok(self, h, client_id, path, name=None):
        r = self.upload(h, client_id, path, name)
        assert r.status_code == 202, r.text
        res = r.json()["results"][0]
        assert res["status"] == "ACCEPTED", res
        return res["document_id"]


@pytest.fixture()
def api(client):
    return Api(client)


@pytest.fixture()
def world(api):
    """Firm A (owner, accountant on X only, client user on X) + Firm B (owner)."""
    ha, _ = api.signup("owner@a.example.com", "Firm A")
    x = api.mk_client(ha, "Client X")
    y = api.mk_client(ha, "Client Y")
    acct = api.add_member(ha, "acct@a.example.com", "ACCOUNTANT", [x])
    cu = api.add_member(ha, "cu@a.example.com", "CLIENT_USER", [x], can_upload=False)
    hb, _ = api.signup("owner@b.example.com", "Firm B")
    bx = api.mk_client(hb, "B Client")
    return dict(ha=ha, hb=hb, x=x, y=y, acct=acct, cu=cu, bx=bx)

