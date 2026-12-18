# Scaling

Numbers below are reasoning about the design plus the few measurements taken on the dev machine. They are not load-test results; no load test was run.

## Where load comes from

| Path | Cost driver | Observed locally |
|---|---|---|
| Upload | File size, hashing | milliseconds; the API returns 202 before processing |
| Native PDF processing | Text extraction, embedding | seconds per document |
| OCR processing | Image OCR, orientation retries | the dominant cost; the 2 OCR tests take ~105 s together on CPU |
| Search / chat | Scoring all searchable chunks of one client | 3–25 ms warm for the Cedar client (156 candidate passages); first call ~6 s while the embedding model loads |
| Repeat query | Cache hit | 3–4 ms |

## Bottlenecks and what to do about each

**1. OCR throughput (first to break).** OCR is CPU-bound and slow. Workers are separated conceptually into light and OCR work, and a **per-firm OCR semaphore** (`max_ocr_jobs_per_firm`, default 2) limits how many OCR jobs a single firm can run at once *per worker process* (it is an in-process semaphore, not a global counter). When a firm is at its limit, the job *yields*: it is re-enqueued with a short delay instead of blocking a worker slot. This means one firm uploading 200 scans cannot occupy every worker; other firms' jobs interleave. Production: dedicated OCR queue and autoscaled pool, or GPU/managed OCR.

**2. In-process vector scoring.** Chunk embeddings are loaded per query and scored with numpy. Cost grows linearly with chunks *per client*, not per system, because the query is scoped to one client first. For clients with ~10⁴ chunks this stays in the tens of milliseconds; beyond ~10⁵ per client it should move to pgvector (HNSW) with the same tenant predicate. pgvector is **not** used in this build.

**3. Embedding model in the API process.** MiniLM runs on CPU inside the API and worker. It is cheap (384 dims) but adds memory per process (~hundreds of MB with torch). Production: a separate embedding service so API replicas stay small.

**4. Database.** Chunk rows hold embedding bytes, which makes the table large. Indexes exist on `(firm_id, client_id)` paths and the dedup unique constraint. Production: move embeddings to pgvector columns, partition `processing_events` by time.

**5. Retrieval cache table.** Bounded by TTL (`cache_ttl_seconds`, 900) and per-client size (`cache_max_entries_per_client`, 200). Stale rows from older `index_version`s are not matched, and are pruned by those two limits.

## Horizontal scaling

- API: stateless; scale replicas. Needs shared DB and shared storage (S3 instead of the local volume).
- Workers: scale replicas, and tune `--concurrency`. Job state is in the DB so any worker can pick up any job.
- Redis: single instance is fine; the broker holds only job ids.

## Fairness beyond OCR

Retries use exponential backoff so a failing dependency does not create a hot loop. Search is not rate limited in this build; production should add per-user and per-firm limits at the gateway.

## Cost trade-offs

- **Default answers make no LLM call.** The extractive/structured answerer costs nothing per query and cannot hallucinate beyond retrieved text, but its phrasing is rougher. The optional LLM provider improves wording at per-query cost; citations are validated against retrieved evidence either way.
- **Local embeddings** avoid per-token fees at the price of CPU and memory.
- **OCR only where needed.** Pages with a usable native text layer skip OCR. Page classification (`NATIVE_TEXT`, `OCR`, `MIXED`, `TABLE_HEAVY`) is decided per page, so a mixed PDF pays OCR only on its scanned pages.
- **Caching** removes repeat-question cost entirely until the index changes.
