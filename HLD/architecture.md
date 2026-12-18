# Architecture

## Component view

```mermaid
flowchart LR
  Browser["Browser<br/>Next.js UI"] -->|HTTPS + JWT| API["API<br/>FastAPI"]
  API --> DB[("PostgreSQL<br/>SQLite in dev")]
  API --> Files[("Storage<br/>local FS / S3-swappable")]
  API -->|enqueue job id| Redis[("Redis")]
  Redis --> Worker["Celery worker<br/>staged processor"]
  Worker --> DB
  Worker --> Files
  Worker --> OCR["OCR engine<br/>RapidOCR / Tesseract"]
  Worker --> Emb["Embedding model<br/>MiniLM"]
  API --> Emb
  API -.optional.-> LLM["LLM provider<br/>Anthropic"]
```

- **web**: Next.js 14 app. Table-first UI. The token is kept in `localStorage`; page images are fetched as authenticated blobs.
- **api**: authentication, authorization, uploads, status, search, chat, graph, health. Stateless. Several instances can run behind a load balancer.
- **worker**: runs `process_job(job_id)`. It holds no state between jobs. A crash is recovered by re-running the job, which resumes after the last completed stage.
- **db**: single source of truth, including job state, events, chunks and the retrieval cache.
- **redis**: only a broker. Losing it loses queue messages but not state; `recover_jobs` re-enqueues unfinished jobs at API start.

## Upload to READY

```mermaid
sequenceDiagram
  participant U as User
  participant A as API
  participant S as Storage
  participant Q as Queue
  participant W as Worker
  participant D as DB
  U->>A: POST /clients/{id}/documents (file)
  A->>A: authz, size, type sniff, sha256
  A->>D: duplicate? (firm, client, sha256)
  alt duplicate
    A-->>U: per-file result status=DUPLICATE, existing document id
  else new
    A->>S: save original
    A->>D: Document(UPLOADED) + DocumentJob
    A->>Q: enqueue(job_id)
    A-->>U: 202 document id
    Q->>W: process_job
    loop each stage after completed_stage
      W->>D: stage output, delete-then-insert, advance completed_stage
    end
    W->>D: INDEXING txn: chunks searchable, READY, index_version += 1
  end
```

Stages: `UPLOADED → VALIDATING → EXTRACTING → STRUCTURING → CHUNKING → EMBEDDING → INDEXING → READY`.

## Query path

```mermaid
sequenceDiagram
  participant U as User
  participant A as API
  participant C as Cache
  participant R as Retriever
  U->>A: POST /clients/{id}/chat
  A->>A: client access check (firm + client)
  A->>C: key = firm|client|query|filters|index_version|model|version
  alt hit
    C-->>A: ranked chunk ids
    A->>A: re-check tenant and READY, hydrate
  else miss
    A->>R: semantic + BM25 + boosts over READY chunks of this client
    R-->>A: ranked passages, evidence gate
    A->>C: store
  end
  A->>A: answer from evidence (structured, extractive, or LLM) with citations
  A-->>U: answer, citations, retrieval FRESH or REUSED
```

## Key design decisions

1. **Tenant filter is part of every query, not a post-filter.** Retrieval loads only chunks `WHERE firm_id = ? AND client_id = ? AND searchable`. A cache hit re-validates tenant and status when hydrating.
2. **READY gate is atomic.** Chunks exist before `searchable` is true. Only the final transaction flips them, so a half-processed document is never retrievable.
3. **Idempotent stages with deterministic IDs.** Each stage deletes its previous output and re-inserts with `uuid5` IDs. A retry, or a duplicate delivery of the same job, converges on the same rows.
4. **Structured data and text are both first-class.** Invoice fields are extracted into tables (fields, items, entities, relationships), and the chunker also emits structured summaries so a question like "what is the grand total" can be answered from fields with a citation to the source cell.
5. **Evidence gating beats generation.** If the best passage does not clear `min_evidence_score`, or a queried identifier does not appear in the client's corpus, the answer is exactly `Not found in the indexed documents.`
6. **Cache key includes `index_version`.** Any document becoming READY or being deleted bumps it. Old entries stop matching without needing to be located and deleted.

## Entity roles and the relationship graph

Each extracted party is an `Entity` with a role per document (seller, buyer, manufacturer, GST registrant). `EntityRelationship` rows (`SOLD_BY`, `BILLED_TO`, `MANUFACTURED_BY`, `REGISTERED_AS`, `REFERENCES`) always point at a source field or cell, so every edge in the graph has evidence that opens in the viewer. The manufacturer's GSTIN is reached only through `REGISTERED_AS`. It is never inferred from the seller's GSTIN.

## What this architecture does not do

- No cross-client or cross-firm search, by design.
- No streaming of partial answers.
- No document versioning (a changed file is a new document with a different hash).
