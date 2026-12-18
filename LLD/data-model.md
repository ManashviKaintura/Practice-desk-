# Data model

IDs are 36-char UUID strings. Child tables carry `firm_id` and `client_id` redundantly (denormalized) so every query can filter by tenant without a join.

```mermaid
erDiagram
  FIRMS ||--o{ FIRM_MEMBERSHIPS : has
  USERS ||--o{ FIRM_MEMBERSHIPS : joins
  FIRMS ||--o{ CLIENTS : has
  CLIENTS ||--o{ CLIENT_MEMBERSHIPS : grants
  USERS ||--o{ CLIENT_MEMBERSHIPS : assigned
  CLIENTS ||--o{ DOCUMENTS : holds
  DOCUMENTS ||--o{ DOCUMENT_JOBS : processed_by
  DOCUMENTS ||--o{ PROCESSING_EVENTS : logs
  DOCUMENTS ||--o{ DOCUMENT_PAGES : has
  DOCUMENTS ||--o{ EXTRACTED_FIELDS : yields
  DOCUMENTS ||--o{ INVOICE_ITEMS : yields
  DOCUMENTS ||--o{ DOCUMENT_WARNINGS : flags
  DOCUMENTS ||--o{ CHUNKS : indexed_as
  DOCUMENTS ||--o{ ENTITY_RELATIONSHIPS : evidences
  ENTITIES ||--o{ ENTITY_RELATIONSHIPS : source_target
  CLIENTS ||--o{ ENTITIES : scopes
  CLIENTS ||--o{ CHAT_SESSIONS : has
  CHAT_SESSIONS ||--o{ CHAT_MESSAGES : contains
  CLIENTS ||--o{ RETRIEVAL_CACHE : caches
  DOCUMENTS ||--o{ CITATIONS : cited_by
```

## Tables

**users**: `email` unique, `password_hash` (bcrypt), `is_active`.

**firms**, **firm_memberships**: unique `(firm_id, user_id)`; `role` ∈ OWNER, ADMIN, ACCOUNTANT, CLIENT_USER. The signup flow creates a firm and an OWNER; further members are added by an owner/admin.

**clients**: unique `(firm_id, name)`. `index_version` is an integer incremented whenever the client's searchable corpus changes (a document becomes READY, is deleted, or is reprocessed). It is part of the retrieval cache key.

**client_memberships**: unique `(client_id, user_id)`; `can_upload`. Limits which clients an accountant or client user can see.

**documents**: unique `(firm_id, client_id, sha256)` (`uq_doc_dedup`), index on `(firm_id, client_id, status)`.
- `status`: QUEUED, PROCESSING, READY, FAILED. `stage` is the current stage; `completed_stage` is the last committed one (retry resumes after it).
- `failure_kind` and `error_message` explain a FAILED document in user terms.
- `doc_type` (e.g. invoice, credit note, agreement, notice, registration), `needs_review`, `extraction_methods`, `recon_status` (RECONCILED / MISMATCH / INSUFFICIENT_DATA / null), `reconciliation` JSON (checks and differences), `summary` JSON, `ocr_ms`/`ocr_pages`/`processing_ms` (feed the health page), `embedding_model`.

**document_jobs**: one row per processing attempt chain: `status` QUEUED/RUNNING/SUCCEEDED/FAILED, `attempt`.

**processing_events**: append-only stage log (`STARTED/DONE/FAILED/SKIPPED/INFO`, message, duration_ms). The UI timeline is built from this.

**document_pages**: unique `(document_id, page_number)`. `text`, `extraction_method` (NATIVE_TEXT, OCR, MIXED, TABLE_HEAVY), `confidence` (null for exact native text), `lines` (text + normalized bbox + confidence), `rows` (visual rows of cells, used for table extraction), `rotation_applied`. Bounding boxes are normalized 0–1 relative to the rendered page, so the viewer can overlay them at any zoom.

**extracted_fields**: key/label/value with `page_number`, `bbox`, `snippet`, `confidence`, `needs_review`. A value that could not be found is **null**, not an empty string or a default; a null field has no row value but may carry a review warning.

**invoice_items**: one row per line item. Money and quantities are stored as **strings holding Decimals** to avoid float rounding. `row_check` is OK/MISMATCH/null for qty×rate vs. amount.

**document_warnings**: kinds NEEDS_REVIEW, RECONCILIATION, ROW_MISMATCH, INFO, each with a page, bbox and reason.

**entities**: unique `(client_id, kind, norm_name)`; kind COMPANY, GSTIN or DOCUMENT. **entity_relationships**: unique `(document_id, rel_type, source_id, target_id)`; `rel_type` ∈ SOLD_BY, BILLED_TO, MANUFACTURED_BY, REGISTERED_AS, REFERENCES; each row has page, bbox and snippet as evidence.

**chunks**: unique `(document_id, chunk_index)`, index `(firm_id, client_id, searchable)`. `kind` ∈ text, fields, rows, totals, clause. `embedding` is float32 bytes (384 dims for MiniLM). `searchable` is false until the INDEXING transaction commits.

**citations**: stored when an answer is produced: document, page, section, bbox, snippet, `source_kind`. Fetched by id for the viewer.

**chat_sessions / chat_messages**: per user and client. `payload` holds the answer's citations, conflicts and retrieval audit.

**retrieval_cache**: unique `(firm_id, client_id, cache_key)`; `query_hash`, `index_version`, `payload` (ranked chunk ids and scores, not text), `expires_at`.

## Deliberate simplifications

- Embeddings live in `chunks.embedding`, not pgvector.
- Tables are created with `create_all()`; there are no migrations.
- A user can technically hold memberships in several firms (the schema allows it), but the API resolves a single current firm per user and the UI does not support switching.
