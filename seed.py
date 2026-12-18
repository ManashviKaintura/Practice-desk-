"""Seed demo data THROUGH THE PUBLIC API (so fixtures run the real upload/processing pipeline).

    python scripts/seed.py [--api http://localhost:8000] [--no-wait] [--skip-ocr]

Nothing here inserts extracted values. Re-running is safe: signup 409s are tolerated and
duplicate uploads are rejected by SHA-256 deduplication.
"""
import argparse
import sys
import time
from pathlib import Path

import httpx

FIX = Path(__file__).resolve().parents[1] / "fixtures"
PASSWORD = "Passw0rd!demo"
FIRM_A = {"firm": "Harlow & Pike Accounting", "owner": ("owner@harlowpike.example.com", "Asha Rao"),
          "accountant": ("accountant@harlowpike.example.com", "Dev Menon"),
          "client_user": ("client@juniper.example.com", "Juniper Transit (client login)")}
FIRM_B = {"firm": "Northgate Advisors", "owner": ("owner@northgate.example.com", "Ben Ortiz")}
CLIENTS = {"Juniper Transit": "juniper-transit", "Meridian Venue Works": "meridian-venue-works",
           "Cedar Fulfilment": "cedar-fulfilment"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--no-wait", action="store_true")
    ap.add_argument("--skip-ocr", action="store_true", help="skip scanned fixtures (faster)")
    a = ap.parse_args()
    c = httpx.Client(base_url=a.api, timeout=120)

    def auth(email, name, firm=None):
        if firm:
            r = c.post("/auth/signup", json={"email": email, "password": PASSWORD, "name": name, "firm_name": firm})
            if r.status_code not in (201, 409):
                sys.exit(f"signup failed: {r.text}")
        r = c.post("/auth/login", json={"email": email, "password": PASSWORD})
        r.raise_for_status()
        return {"Authorization": "Bearer " + r.json()["token"]}

    ha = auth(*FIRM_A["owner"], firm=FIRM_A["firm"])
    hb = auth(*FIRM_B["owner"], firm=FIRM_B["firm"])
    existing = {x["name"]: x["id"] for x in c.get("/clients", headers=ha).json()}
    ids = {}
    for name in CLIENTS:
        if name in existing:
            ids[name] = existing[name]
        else:
            ids[name] = c.post("/clients", json={"name": name}, headers=ha).json()["id"]
    if not c.get("/clients", headers=hb).json():
        c.post("/clients", json={"name": "Orchard Bakery"}, headers=hb)
    # accountant sees only Juniper + Meridian; client user only Juniper
    for email, name, role, cids, up in (
            (*FIRM_A["accountant"], "ACCOUNTANT", [ids["Juniper Transit"], ids["Meridian Venue Works"]], True),
            (*FIRM_A["client_user"], "CLIENT_USER", [ids["Juniper Transit"]], True)):
        r = c.post("/firms/current/members", headers=ha, json={"email": email, "name": name, "password": PASSWORD,
                                                               "role": role, "client_ids": cids, "can_upload": up})
        if r.status_code not in (201, 409):
            sys.exit(f"member failed: {r.text}")

    queued = []
    for cname, folder in CLIENTS.items():
        for f in sorted((FIX / folder).glob("*")):
            if a.skip_ocr and ("scan" in f.name or "handwritten" in f.name):
                continue
            r = c.post(f"/clients/{ids[cname]}/documents", headers=ha,
                       files=[("files", (f.name, f.read_bytes(), "application/octet-stream"))])
            res = r.json()["results"][0]
            print(f"{cname:22} {f.name:55} {res['status']}")
            if res["status"] == "ACCEPTED":
                queued.append(res["document_id"])
    # workspace 4 of the fixture pack: OCR + recovery files go to a dedicated workspace
    if "OCR & Recovery Lab" not in existing:
        ids["OCR & Recovery Lab"] = c.post("/clients", json={"name": "OCR & Recovery Lab"}, headers=ha).json()["id"]
    else:
        ids["OCR & Recovery Lab"] = existing["OCR & Recovery Lab"]
    for f in sorted((FIX / "ocr-recovery").glob("*")):
        if a.skip_ocr and f.suffix.lower() in (".png", ".jpg"):
            continue
        r = c.post(f"/clients/{ids['OCR & Recovery Lab']}/documents", headers=ha,
                   files=[("files", (f.name, f.read_bytes(), "application/octet-stream"))])
        res = r.json()["results"][0]
        print(f"{'OCR & Recovery Lab':22} {f.name:55} {res['status']}")
        if res["status"] == "ACCEPTED":
            queued.append(res["document_id"])
    if not a.no_wait:
        t0 = time.time()
        while queued and time.time() - t0 < 900:
            pending = []
            for d in queued:
                s = c.get(f"/documents/{d}/status", headers=ha).json()
                if s["status"] in ("QUEUED", "PROCESSING"):
                    pending.append(d)
            queued = pending
            if queued:
                time.sleep(3)
    print("\nDemo logins (password for all: %s)" % PASSWORD)
    for label, d in (("Firm A owner", FIRM_A["owner"]), ("Firm A accountant", FIRM_A["accountant"]),
                     ("Firm A client user", FIRM_A["client_user"]), ("Firm B owner", FIRM_B["owner"])):
        print(f"  {label:20} {d[0]}")


if __name__ == "__main__":
    main()
