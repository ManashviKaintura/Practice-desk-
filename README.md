# Practice Desk

Practice Desk is a multi-tenant document-intelligence platform for accounting practices: firms upload client documents (invoices, credit notes, agreements, notices, scans), the system extracts and indexes them in the background, and staff ask questions that are answered only from the indexed documents, with citations that open the source page and highlight the evidence.

## What it does

- **Tenancy:** Firm → Members → Clients → Documents → Pages → Extracted data → Search index → Chats. Firm and client are enforced on the server for every protected operation; violations return 403.
- **Roles:** Owner/Admin (whole firm), Accountant (assigned clients), Client user (own client, optional upload).
- **Async pipeline:** upload returns immediately; a worker runs Validate → Extract → Structure → Chunk → Embed → Index with bounded retries, resumable and idempotent stages, and visible status per document.
- **Dedup:** SHA-256, scoped to firm + client.
- **Extraction:** native text, OCR fallback (with rotation correction), mixed pages, table rows; handwriting and low-confidence text flagged `NEEDS_REVIEW`; missing values stay null.
- **Invoices:** structured fields and line items, Decimal reconciliation (`RECONCILED` / `MISMATCH` / `INSUFFICIENT_DATA`), credit-note linking, seller / buyer / manufacturer / GST-registrant roles.
- **Graph:** relationships shown only where a document states them, each edge with clickable evidence.
- **Search and answers:** hybrid retrieval over READY documents only; answers with citations; exactly `Not found in the indexed documents.` when unsupported; conflicting values shown per document.
- **Cache:** repeat queries return `REUSED`; any index change makes them `FRESH`, with the reason shown.
- **Operations:** health dashboard, per-firm OCR limit, structured JSON logs.

## Architecture

```mermaid
flowchart LR
  Web["Next.js web :3000"] --> API["FastAPI :8000"]
  API --> DB[("PostgreSQL / SQLite")]
  API --> Files[("File storage")]
  API --> Redis[("Redis")]
  Redis --> Worker["Celery worker<br/>OCR, extract, embed"]
  Worker --> DB
  Worker --> Files
```

Design documents: [HLD](HLD/README.md) (architecture, scaling, reliability, security) and [LLD](LLD/README.md) (data model, API, authorization, processing, retrieval, dedup, citations, sequences). Evaluation: [evaluation/evaluation.md](evaluation/evaluation.md). Checklist of what is and is not done: [CHECKLIST.md](CHECKLIST.md).

## Run with Docker (verified on this machine)

Requires Docker with Compose.

```
copy .env.example .env      # then edit secrets (PD_JWT_SECRET, POSTGRES_PASSWORD)
docker compose up -d --build
python scripts/seed.py      # loads demo data through the normal upload pipeline
```

- Web: http://localhost:3000  API: http://localhost:8000 (docs at `/docs`)
- First build downloads CPU PyTorch and the embedding model, so it is slow.
- Seeding processes 14 files; OCR scans take tens of seconds each on CPU. Watch progress in the UI or `GET /documents/{id}/status`.
- `scripts/seed.py` needs only `httpx`; run it with any Python that has it (the backend venv does).

## Run locally without Docker

```
# backend (put the venv outside OneDrive to avoid sync churn)
python -m venv C:\venvs\pd
C:\venvs\pd\Scripts\pip install -r backend\requirements.txt
cd backend
set PD_QUEUE_BACKEND=thread
uvicorn app.main:app --port 8000

# frontend
cd frontend
npm install
npm run dev
```

With defaults it uses SQLite under `backend/data` and an in-process thread queue. The Postgres/Redis/Celery path is the Docker path.

## Demo accounts (created by the seed script, password `Passw0rd!demo`)

| Firm | User | Role | Sees |
|---|---|---|---|
| Harlow & Pike Accounting | owner@harlowpike.example.com | Owner | all clients, health |
| Harlow & Pike Accounting | accountant@harlowpike.example.com | Accountant | Juniper Transit, Meridian Venue Works |
| Harlow & Pike Accounting | client@juniper.example.com | Client user | Juniper Transit |
| Northgate Advisors | owner@northgate.example.com | Owner | nothing of Firm A |

Clients: Juniper Transit, Meridian Venue Works, Cedar Fulfilment, OCR & Recovery Lab (fixtures in `fixtures/`).

## Demo walkthrough

1. Log in as the Harlow & Pike owner. Open **Cedar Fulfilment**, ask "What is the deadline for temperature-controlled delay claims?". The answer cites page 13; click the citation to see the highlighted passage. Ask something absent ("What is the late payment interest rate?") for the exact not-found reply.
2. Open **Juniper Transit → Documents**: the timber scan shows a reconciliation `MISMATCH` (273,802.48 computed vs 273,877.48 printed) and review flags on annotations.
3. Open **Meridian Venue Works → Graph**: buyer, seller, manufacturer, GSTIN and the credit note's reference to the original invoice, each edge with evidence.
4. Ask the same question twice in a client chat: `FRESH`, then `REUSED`. Upload a new document: the next ask is `FRESH` with reason "index changed".
5. **OCR & Recovery Lab**: the corrupted PDF shows `FAILED_VALIDATION` with a readable reason; the rest are READY.
6. Log in as `owner@northgate.example.com`: Firm A's data is not visible; direct API calls to its ids return 403.
7. **Admin → Health** as owner.

## Configuration

See [.env.example](.env.example). Key variables (prefix `PD_`): `JWT_SECRET`, `DATABASE_URL`, `QUEUE_BACKEND` (`thread`|`celery`|`inline`), `REDIS_URL`, `MAX_RETRIES`, `MAX_OCR_JOBS_PER_FIRM`, `MAX_UPLOAD_MB`, `STORAGE_DIR`, `OCR_ENGINE`, `EMBEDDING_BACKEND` (`st`|`hash`), `LLM_PROVIDER` (`none`|`anthropic`), `ANTHROPIC_API_KEY`, `ENABLE_FAULT_INJECTION`. No real secrets are committed; `.env` is git-ignored.

## Tests

```
cd backend
pytest -m "not slow"     # 49 tests: security, pipeline, retrieval (fast, offline)
pytest -m slow           # 2 real-OCR tests (~2 minutes)
```

Frontend: `npx tsc --noEmit` and `npm run build` (both pass).

## Security notes

Server-side tenancy checks with 403 for missing and foreign ids alike, bcrypt passwords, magic-byte upload checks, path-traversal guard in storage, no secrets or document text in logs, optional LLM off by default. Details and gaps in [HLD/security.md](HLD/security.md).

## Known limitations (please read)

- **Vector search is not pgvector.** Embeddings are stored as bytes and scored in-process with numpy, per client. Fine for the demo scale; pgvector is the documented next step.
- **OCR:** RapidOCR is the tested engine. A Tesseract engine is implemented and installed in the Docker image but I have not exercised it. OCR is slow on CPU.
- **Layout coverage is heuristic.** Unfamiliar label words produce null fields flagged for review; only one genuinely different layout was tested.
- **Per-firm OCR limit is per worker process,** not global.
- **Frontend was verified only by typecheck, production build and HTTP smoke checks.** I have not viewed it in a browser; layout bugs may exist.
- **Auth:** JWT in localStorage, no refresh/revocation, no login rate limiting.
- **No migrations:** tables are created with `create_all()`.
- **Storage:** local filesystem only; the S3 implementation is not written (interface exists).
- **Fixture gap:** the 173-row GST export mentioned in the fixture notes was not supplied, so it was not tested.
- **Not deployed.** Docker Compose configuration is verified locally; no hosted deployment was made.
- The extractive (no-LLM) answers can be terse; the Anthropic provider path is implemented but untested with a real key.

## Repository layout

`backend/` FastAPI app and tests · `frontend/` Next.js app · `scripts/seed.py` · `fixtures/` sample documents · `HLD/`, `LLD/`, `evaluation/` · `docker-compose.yml` · `.env.example`.
