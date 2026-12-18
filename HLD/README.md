# High-Level Design: Practice Desk

Practice Desk is a multi-tenant document-intelligence platform for accounting practices. A firm uploads client documents (invoices, notices, agreements, scans). The system extracts and indexes them, then answers questions with citations that open the source page with the evidence highlighted.

| Document | What it covers |
|---|---|
| [architecture.md](architecture.md) | Components, data flow, what is built vs. what production would change |
| [scaling.md](scaling.md) | Bottlenecks, queue and OCR fairness, vector search, cost trade-offs |
| [reliability.md](reliability.md) | Stage model, retries, idempotency, dependency failures, recovery |
| [security.md](security.md) | Tenancy model, authorization, uploads, secrets, logging, threats |

Low-level detail is in [../LLD](../LLD/README.md). Measured behaviour is in [../evaluation/evaluation.md](../evaluation/evaluation.md).

## Scope and assumptions

- Hierarchy: Firm → Members → Clients → Documents → Pages → Extracted data → Search index → Chats. Everything below Firm is tagged with `firm_id`; everything below Client is tagged with `client_id`.
- A user belongs to exactly one firm. Roles: `OWNER`/`ADMIN` (whole firm), `ACCOUNTANT` (only clients they are assigned to), `CLIENT_USER` (only their own client, read plus optional upload).
- Documents are PDFs or images, up to 25 MB, typically a few to a few dozen pages. Hundreds of pages per document is not tested.
- Nothing is specific to the fixtures. Extraction uses label vocabularies and layout geometry. A previously unseen invoice layout (`01_text_invoice.pdf`) goes through the same path.
- The system is a modular monolith plus a worker. It is not microservices, deliberately: one team, one schema, one deployment.

## The one-paragraph design

The API (FastAPI) authenticates, authorizes, and stores the original file. It writes a `Document` and a `DocumentJob` and enqueues the job. A worker runs staged processing: validate, extract text (native, OCR, or mixed per page), structure invoice fields, chunk, embed, index. The final transaction flips chunks to `searchable`, sets the document `READY`, and bumps the client's `index_version`. Search and chat only see `READY` documents of one client. Retrieval is hybrid (semantic + BM25 + identifier and role boosts) with an evidence threshold, and answers cite page and bounding box. A cache keyed on `index_version` returns `REUSED` for repeat queries and is invalidated by any index change.

## Prototype versus production

| Concern | This build | Production direction |
|---|---|---|
| Vector search | Embeddings as bytes in a normal table, scored in-process with numpy, per client | pgvector with HNSW, or a dedicated vector store |
| Queue | Celery + Redis (compose); thread or inline in dev/tests | Same, with autoscaled worker pools per queue (OCR separate from light work) |
| Storage | Local filesystem behind a `Storage` protocol | S3-compatible implementation (not written) |
| Auth | Email + password, JWT in localStorage | HttpOnly cookies or an IdP/SSO, refresh tokens, revocation list |
| OCR | RapidOCR (ONNX); Tesseract engine coded, installed in Docker image, untested | Managed OCR or GPU workers for volume |
| LLM | Optional Anthropic provider; default is an extractive answerer with no external calls | Configured provider with budgets and caching |
| Schema changes | `create_all()` | Alembic migrations |

Limitations are stated again, honestly, in the root README.
