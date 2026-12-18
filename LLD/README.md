# Low-Level Design

Implementation-level documentation for Practice Desk. The high-level view is in [../HLD](../HLD/README.md).

| Document | Contents |
|---|---|
| [data-model.md](data-model.md) | Tables, keys, constraints, indexes, what each column means |
| [api-contracts.md](api-contracts.md) | Every endpoint: method, path, auth, request, response, errors |
| [authorization.md](authorization.md) | Roles, dependency functions, the 403 policy |
| [document-processing.md](document-processing.md) | Stages, extraction, OCR, structuring, reconciliation, retries |
| [retrieval.md](retrieval.md) | Corpus loading, scoring, evidence gate, cache, answers, conflicts |
| [deduplication.md](deduplication.md) | Hashing, scope, race handling, what is and is not a duplicate |
| [citations.md](citations.md) | Citation records, bounding boxes, viewer highlighting |
| [sequence-diagrams.md](sequence-diagrams.md) | Upload, retry, search/cache, citation open |

## Code map

```
backend/app/
  config.py        settings (PD_ env prefix)
  db.py, models.py engine/session, schema
  security.py      JWT, bcrypt, Principal, access dependencies
  storage.py       Storage protocol + LocalStorage
  jobqueue.py      enqueue (inline | thread | celery), recover_jobs
  celery_app.py    Celery app and process_job task
  processor.py     staged job runner
  faults.py        fault injection (tests/demo)
  pipeline/        ocr, extract, numbers, structure, reconcile, chunk, embed
  retrieval.py     hybrid retrieval + cache
  rag.py           answers (entity/structured/extractive/LLM) + citations
  llm.py           optional Anthropic provider
  routers/         auth, clients, documents, query, admin
backend/tests/     test_security, test_pipeline, test_retrieval
frontend/src/      Next.js app (app/ pages, components/, lib/api.ts)
scripts/seed.py    seeds demo data through the HTTP API
```
