# Sequence diagrams

## Upload with duplicate and concurrent-upload handling

```mermaid
sequenceDiagram
  participant B as Browser
  participant A as API
  participant D as DB
  participant S as Storage
  participant Q as Queue
  B->>A: POST /clients/{c}/documents [files]
  A->>A: require_client_access(write)
  loop each file
    A->>A: extension, size, magic bytes, sha256
    A->>D: SELECT by (firm, client, sha256)
    alt exists
      A-->>B: result DUPLICATE (existing id)
    else new
      A->>D: INSERT document (flush)
      alt unique violation (race)
        A->>D: rollback, read winner
        A-->>B: result DUPLICATE
      else ok
        A->>S: put original
        A->>D: INSERT job + events, commit
        A->>Q: enqueue(job_id)
        A-->>B: result ACCEPTED
      end
    end
  end
```

## Worker run with a transient failure

```mermaid
sequenceDiagram
  participant Q as Queue
  participant W as Worker
  participant D as DB
  Q->>W: process_job(job)
  W->>D: job RUNNING, attempt+1, document PROCESSING
  W->>D: VALIDATING, EXTRACTING, STRUCTURING, CHUNKING done
  W->>W: EMBEDDING raises TransientError
  W->>D: event FAILED(retrying), completed_stage = CHUNKING
  W-->>Q: outcome retry (delay = base * 2^attempt)
  Q->>W: process_job(job) again
  W->>D: skip to EMBEDDING (completed_stage = CHUNKING)
  W->>D: EMBEDDING done
  W->>D: INDEXING txn: searchable, READY, index_version + 1
```

## OCR yielding under firm limit

```mermaid
sequenceDiagram
  participant Q as Queue
  participant W as Worker
  Q->>W: process_job(scan)
  W->>W: try acquire firm OCR slot
  alt slot free
    W->>W: run OCR, release slot
  else all slots busy
    W-->>Q: outcome yield (re-enqueue shortly)
    Note over Q,W: worker is free for other firms' jobs
  end
```

## Query, cache hit, and invalidation

```mermaid
sequenceDiagram
  participant U as User
  participant A as API
  participant C as retrieval_cache
  participant X as Corpus
  U->>A: chat "…"
  A->>C: lookup key(…, index_version = 3)
  C-->>A: hit
  A->>A: hydrate with tenant + READY check
  A-->>U: answer, REUSED
  Note over A: a document becomes READY → index_version = 4
  U->>A: chat "…" (same)
  A->>C: lookup key(…, 4) → miss; older key exists
  A->>X: load corpus for version 4, score, gate
  A->>C: store
  A-->>U: answer, FRESH, reason "index changed"
```

## Opening a citation

```mermaid
sequenceDiagram
  participant U as User
  participant W as Web
  participant A as API
  U->>W: click citation chip
  W->>A: GET /citations/{id}
  A->>A: firm check, client access, document check
  A-->>W: page, bbox, snippet, page_image_url
  W->>A: GET page image (bearer)
  A-->>W: image bytes
  W-->>U: page with highlighted box, snippet panel
```

## Cross-tenant attempt

```mermaid
sequenceDiagram
  participant M as User in Firm B
  participant A as API
  M->>A: GET /documents/{id of Firm A doc}
  A->>A: document.firm_id != principal.firm_id
  A-->>M: 403 Access denied (same reply as for a non-existent id)
```
