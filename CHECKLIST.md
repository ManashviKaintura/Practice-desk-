# Requirements checklist

`[x]` = demonstrated by a passing test or an observed run. `[~]` = implemented, but only partly verified or with a stated limit. `[ ]` = not done.

## Platform
- [x] Firm/client hierarchy; 403 on firm/client violations (12 security tests)
- [x] Roles Owner/Admin, Accountant, Client user
- [x] Async upload pipeline, staged, resumable, bounded retries (pipeline tests; Compose run)
- [x] SHA-256 dedup scoped to firm+client
- [x] Idempotent stages (reprocess test)
- [x] Failure kinds and readable messages; corrupted PDF → FAILED_VALIDATION (Compose)
- [x] Storage abstraction (local)
- [ ] S3 implementation (interface only)

## Extraction
- [x] Native text, OCR fallback, mixed/table-heavy page classes
- [x] Rotated image auto-orientation (slow test, Compose READY)
- [~] Handwriting flagged NEEDS_REVIEW (colour-ink heuristic; tested on fixtures only)
- [x] Invoice fields and items, null for missing
- [x] Decimal reconciliation incl. MISMATCH on CT-205 and QP scan
- [x] Credit-note linking
- [x] Entity roles; manufacturer GSTIN only via registration
- [~] Unseen layouts (one different layout tested)
- [~] Tesseract engine (coded, never run)

## Retrieval and answers
- [x] Hybrid retrieval over READY documents only
- [x] Citations with page and bbox; exact not-found string
- [x] Conflict groups per document
- [x] Cache FRESH/REUSED with index_version invalidation (tests + Compose)
- [~] LLM provider (implemented, no real-key run)
- [ ] pgvector

## Operations
- [x] Health dashboard endpoint and page (page not viewed in a browser)
- [~] Per-firm OCR fairness (per-process semaphore; no fairness test)
- [x] Structured logs with safe-key whitelist

## Frontend
- [x] Pages: login, signup, dashboard, client (documents, chat, graph), document inspector, admin health
- [x] Typecheck and production build pass
- [ ] Browser verification of highlights, graph and layout (not done)

## Delivery
- [x] pytest: 49 fast + 2 slow
- [x] Docker Compose: db, redis, api, worker, web; seeded and queried
- [x] HLD (5), LLD (9), evaluation (14 entries, one not evaluated), README, `.env.example`
- [x] Git repository initialised (nothing committed yet)
- [ ] Hosted deployment (needs the owner's hosting account)
- [ ] Clean-browser verification
