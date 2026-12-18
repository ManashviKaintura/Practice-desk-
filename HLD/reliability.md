# Reliability

## Processing model

A document has a `status` (`QUEUED`, `PROCESSING`, `READY`, `FAILED`) and a `DocumentJob` with `attempt`, `completed_stage`, and error details. Every stage transition writes a `ProcessingEvent`, which the UI shows as a step timeline.

### Idempotency

- Each stage first deletes what it produced earlier for that document, then inserts with deterministic `uuid5` IDs derived from the document ID and position.
- `completed_stage` advances only after a stage commits. A retry starts after it; re-running a completed stage is also safe.
- Search eligibility (`chunks.searchable`) and `READY` change in one transaction at the end. A crash before that leaves the document non-searchable.
- Upload dedup is a unique constraint on `(firm_id, client_id, sha256)`, so two concurrent uploads of the same bytes cannot both succeed.

### Retries

Errors are classified:

| Class | Meaning | Behaviour |
|---|---|---|
| `TransientError` | e.g. temporary I/O or model-load failure | Retry with exponential backoff (`retry_base_seconds`), up to `max_retries` (3) |
| `StageFailure` | Deterministic: unreadable file, no extractable content | Fail immediately with a failure kind |
| Unexpected exception | Bug or environment fault | Treated as transient until retries are exhausted, then failed |

Failure kinds shown to the user: `FAILED_VALIDATION`, `FAILED_EXTRACTION`, `FAILED_INDEXING`. The message is user-readable (for example "Document unreadable: the PDF is damaged or truncated.") and never includes file contents. Users with write access can retry a failed document, or re-process a READY one with `?reprocess=true`.

### Worker/queue failure

- **Worker crash mid-job:** Celery runs with `task_acks_late` and `task_reject_on_worker_lost`, so the message is redelivered; additionally `recover_jobs` at API start re-enqueues jobs stuck for more than 10 minutes. Either way the job resumes from `completed_stage`.
- **Redis loss:** queue contents are lost, state is not. Recovery as above.
- **Duplicate delivery:** two workers could pick up the same job. Deterministic IDs and delete-then-insert make the second run converge on identical rows. There is no distributed lock; the window is accepted and documented.

### Fault injection

`PD_ENABLE_FAULT_INJECTION=true` enables `inject(filename_contains, stage, times)` and `POST /admin/faults`. The test suite uses it to prove: a transient failure at EMBEDDING retries and completes; a permanent failure ends `FAILED` with the right kind; and after retry no duplicate chunks exist. It is off by default and the endpoint refuses when disabled.

## Dependency failures

| Dependency | Failure | Behaviour |
|---|---|---|
| Embedding model | Fails to load | Stage retries; searches fail with a safe 5xx, no stack trace to the client |
| OCR engine | Error on a page | Page marked failed with a warning; document continues if other pages succeed, otherwise `FAILED_EXTRACTION` |
| LLM provider | Timeout, refusal, malformed output | Falls back to the extractive answerer; refusals are surfaced rather than retried |
| Redis | Down at upload | Upload is stored and recorded; enqueue failure is logged and recovered by `recover_jobs` |
| Database | Down | `/healthz` reports unhealthy; API returns 5xx |
| Storage | Missing file at read | 404 for that document; processing fails with a clear message |

## Health and observability

`GET /admin/health` (owner/admin, scoped to the caller's own firm) reports document counts by status, queue depth and oldest queued job, average extraction time, average OCR ms per page, average search latency (in-process rolling average, resets on restart), and failure counts split into extraction and indexing. It does not report percentiles or cache hit rates. Logs are structured JSON with `request_id`, `firm_id`, `client_id`, `document_id`, `job_id`, `stage`, `attempt`, `duration_ms`. A whitelist of safe keys is enforced in the formatter, so passwords, tokens and document text cannot be logged by accident.

## Known reliability gaps

- Metrics are in-process only; multi-replica totals would need Prometheus or similar.
- No dead-letter queue UI; failed jobs are visible in the document list and health page.
- Celery visibility-timeout tuning for very long OCR jobs is not exercised.
- Found and fixed during verification: with Celery's prefork pool, an engine created before the fork shared a database connection across child processes and caused corrupted-result errors. Each child now builds its own engine (`worker_process_init`). Without that fix the Postgres/Celery path did not work.
