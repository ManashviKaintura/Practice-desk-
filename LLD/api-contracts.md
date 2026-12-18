# API contracts

Base URL: `http://localhost:8000`. Interactive schema: `/docs` (OpenAPI). JSON in and out unless noted. Authenticated routes need `Authorization: Bearer <jwt>`.

Errors: `{"detail": "<message>"}`. 401 unauthenticated, 403 not allowed (including "does not exist" for foreign or missing ids), 404 only for sub-resources of an already authorized document (e.g. a page number out of range), 422 validation, 500 generic with `request_id`.

| Method & path | Role | Purpose |
|---|---|---|
| `POST /auth/signup` | none | Creates a firm and its OWNER; returns token |
| `POST /auth/login` | none | Returns token and user/firm summary |
| `POST /auth/logout` | any | 204; token is dropped client-side |
| `GET /auth/me` | any | Current user, role, firm |
| `GET /firms/current` | any | Firm summary |
| `POST /firms/current/members` | OWNER/ADMIN | Add a member with a role (and client ids for accountants/client users) |
| `GET /clients` | any | Clients the caller may see, with document/review counts |
| `POST /clients` | OWNER/ADMIN | Create client |
| `GET /clients/{id}` | client access | Client detail |
| `GET/POST /clients/{id}/members`, `DELETE /clients/{id}/members/{user_id}` | OWNER/ADMIN | Client assignments |
| `POST /clients/{id}/documents` | write access | Multipart upload, one or more `files`; returns per-file result list |
| `GET /clients/{id}/documents` | client access | Paged list with status, stage, type, flags |
| `GET /documents/{id}` | doc access | Metadata |
| `GET /documents/{id}/status` | doc access | Step timeline (`steps`), `events`, failure info |
| `GET /documents/{id}/extraction` | doc access | Fields, items, warnings, reconciliation, relationships |
| `GET /documents/{id}/export` | doc access | Structured export |
| `GET /documents/{id}/pages/{n}` | doc access | Page text, lines, rows, method |
| `GET /documents/{id}/pages/{n}/image` | doc access | Rendered page image (authenticated) |
| `GET /documents/{id}/file` | doc access | Original file |
| `POST /documents/{id}/retry[?reprocess=true]` | write access | Resume a failed document, or reprocess a READY one; 202 |
| `DELETE /documents/{id}` | write access | Remove document and derived data; bumps `index_version` |
| `POST /clients/{id}/search` | client access | Ranked passages over READY documents |
| `POST /clients/{id}/chat` | client access | Answer with citations; creates or continues a session |
| `GET /clients/{id}/chat/{session_id}` | owner of session | History |
| `GET /citations/{id}` | citation's client access | Citation record for the viewer |
| `GET /clients/{id}/graph` | client access | Entities and evidence-backed relationships |
| `GET /admin/health` | OWNER/ADMIN | Firm-scoped operational numbers |
| `POST /admin/faults` | OWNER/ADMIN | Dev only; 403 unless `PD_ENABLE_FAULT_INJECTION=true` |
| `GET /healthz` | none | Liveness |

## Upload

`POST /clients/{id}/documents` (multipart, field `files`). Response, one entry per file:

```json
{ "results": [
  { "filename": "a.pdf", "status": "ACCEPTED", "document_id": "…" },
  { "filename": "a-copy.pdf", "status": "DUPLICATE", "document_id": "…",
    "error": "Duplicate document: identical file already uploaded as 'a.pdf'.",
    "existing": { "filename": "a.pdf", "uploaded_at": "…" } },
  { "filename": "big.pdf", "status": "REJECTED", "error": "File exceeds the 25 MB limit." } ] }
```

Accepted files return `{"status": "ACCEPTED", "document_id", "job_id", "document_status": "QUEUED"}`. Up to 100 files per request. Processing is asynchronous; poll `/documents/{id}/status`.

## Chat

Request: `{"question": "...", "session_id": null, "document_id": null}` (`question` 2–1000 chars; optional `document_id` restricts to one document of the same client; `session_id` continues a session bound to the same user and client).

Response:

```json
{ "session_id": "…",
  "answer": "…",           // exactly "Not found in the indexed documents." when nothing is supported
  "status": "…", "mode": "…", "notes": ["…"],
  "evidence": [ { "citation_id": "…", "document_id": "…", "document_name": "…", "page": 13,
                  "section": "…", "snippet": "…", "bbox": [x0,y0,x1,y1], "label": "…", "highlight": "…" } ],
  "groups": [ { "value": "…", "documents": ["…"], "evidence": [ /* same shape as evidence */ ] } ],
  "retrieval": { "documents_searched": 3, "candidate_passages": 156, "considered": 8, "evidence_used": 2,
                 "retrieval": "FRESH" | "REUSED", "reason": null | "…", "index_version": 3,
                 "intent": null | "…", "latency_ms": 24 } }
```

`groups` is the conflict presentation: when different documents state different values for the same question (for example two invoices with different totals), each distinct value is a group listing the documents and evidence that support it, and the answer says that sources differ instead of choosing one. `retrieval.reason` is `"same query, filters and index version"` on REUSED and `"index changed"` when an entry for the same query existed under an older `index_version`.

## Search

`POST /clients/{id}/search` with `{"query": "...", "document_id": null, "top_k": 8}` (`query` 2–500 chars, `top_k` 1–20) returns `{"query", "results": [...], "retrieval": {...}}`. Each result has `citation_id`, `document_id`, `document_name`, `page`, `section`, `snippet`, `bbox`, `score`, `semantic`, `lexical`, `kind`, and `is_evidence` (whether it cleared the evidence threshold).

## Citation

`GET /citations/{id}` returns `id`, `document_id`, `document_name`, `client_id`, `page`, `section`, `bbox`, `snippet`, `source_kind`, `page_image_url`, `document_status`. Access is re-checked from the citation's own firm and client; the id alone grants nothing.

## Graph

`GET /clients/{id}/graph` returns `{"nodes": [{id, kind, name, document_id?, in_workspace?}], "edges": [{source, target, label, evidence: [{document_id, document_name, page, bbox, snippet, label}]}]}`. Only READY documents contribute. Edge labels: "buys from", "distributes goods manufactured by", "registered GSTIN", "references".

The Pydantic models and `/docs` are authoritative for anything not listed here.
