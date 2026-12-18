# Evaluation

Every evaluation below is repeatable. "Automated" ones are pytest tests (`cd backend; pytest`, add `-m slow` for OCR). "Live" ones were run against the seeded Docker Compose stack (Postgres, Redis, Celery, real MiniLM embeddings) through the HTTP API.

How to reproduce:
```
pytest backend            # 49 fast tests (hash embedder, inline queue, SQLite)
pytest backend -m slow    # 2 OCR tests (~105 s on CPU)
docker compose up -d --build; python scripts/seed.py   # then query the API as in each row
```

Honest scope: these are functional checks on the 14 supplied fixtures plus synthetic cases inside the tests. They are not a statistical benchmark; there is no held-out question set, no precision/recall figures, and no load test.

Status key: **PASS** observed to hold. **PARTIAL** works with a stated caveat. Nothing is marked pass on the basis of reading code.

## Summary

| # | Evaluation | Type | Result |
|---|---|---|---|
| 1 | Clean native invoice extraction | Live + auto | PASS |
| 2 | OCR of scans, including rotated image | Live + auto (slow) | PASS (with caveats) |
| 3 | Table extraction and reconciliation (multi-page) | Live + auto | PASS |
| 4 | Long-document retrieval with citation | Live + auto | PASS |
| 5 | No-answer behaviour | Live + auto | PASS |
| 6 | Duplicate upload | Auto | PASS |
| 7 | Failure and recovery | Live + auto | PASS |
| 8 | Tenant isolation | Auto | PASS |
| 9 | Repeat-query cache reuse | Live + auto | PASS |
| 10 | Cache invalidation on index change | Auto | PASS |
| 11 | Unseen-layout invoice | Live | PARTIAL |
| 12 | Entity roles and conflicting values | Live + auto | PASS |
| 13 | Credit-note linking | Live + auto | PASS |
| 14 | Per-firm OCR fairness | Not measured | NOT EVALUATED |

## 1. Clean native invoice extraction
- **Input:** `juniper-transit/01_steel_tax_invoice.pdf`, `03_safety_footwear_invoice.pdf`, `meridian-venue-works/01_steel_distributor_invoice.pdf`.
- **Expected:** invoice number, dates, parties, GSTINs, line items, totals as exact text (confidence "exact", no OCR); reconciliation RECONCILED.
- **Observed (live, Compose):** all three READY, `recon_status` RECONCILED. Question "grand total of NST-441" answered 112,406.80 with a citation to the totals cell (dev stack run). Native pages recorded no OCR time.
- **Automated:** `test_native_pdf_does_not_use_ocr`, `test_invoice_schema_and_multi_page_reconciliation`, `test_missing_values_stay_null_not_zero`.
- **Notes:** the line-item column mapping depends on a header row being present.

## 2. OCR of scans (including rotation)
- **Input:** `juniper-transit/02_timber_handwritten_scan.pdf`, `ocr-recovery/02_scan_invoice.png`, `03_ct205_scan.png`, `04_ct205_rotated.jpg`.
- **Expected:** text recovered, rotated image auto-oriented, handwritten/coloured annotations flagged NEEDS_REVIEW rather than trusted, intentional totals discrepancy found.
- **Observed:** all four READY on Compose. CT-205: 24 rows, computed 273,802.48 vs printed 273,877.48, MISMATCH. QP-2026-031 image: rows sum 3,240 vs printed 3,250, MISMATCH. Slow tests `test_scanned_invoice_ocr_flags_mismatch_and_handwriting` and `test_rotated_jpeg_is_auto_oriented` passed earlier in the session (not re-run after the last `rag.py` change, which does not touch OCR).
- **Caveats:** RapidOCR only; Tesseract is coded but untested. OCR boxes are looser than native boxes. OCR time is high (about 50 s per scan test on CPU).

## 3. Table extraction and multi-page reconciliation
- **Input:** CT-205 (24 rows over several pages with "page subtotal" lines), steel invoice.
- **Expected:** line items captured, page subtotals excluded from the grand total, Decimal arithmetic, row-level and total-level checks.
- **Observed:** CT-205 arithmetic above; steel and footwear invoices RECONCILED.
- **Automated:** `test_invoice_schema_and_multi_page_reconciliation`, `test_row_mismatch_detected`, `test_row_arithmetic_mismatch`, `test_decimal_parsing`.
- **Notes:** continuation pages without a repeated header row are not stitched.

## 4. Long-document retrieval with page/section citation
- **Input:** `cedar-fulfilment/02_vendor_agreement_24_pages.pdf`, question "What is the deadline for temperature-controlled delay claims?"
- **Expected:** 14 calendar days from page 13, which overrides the 30-day standard deadline on page 1; the citation names page 13.
- **Observed:** Compose answer: "The parties agree that for a delayed temperature-controlled shipment, a remedy request must be received within …" with evidence from the agreement (first two evidence passages). Earlier dev-server run gave "14 calendar days", page 13.
- **Automated:** `test_deep_clause_retrieval_with_page_section_and_citation`, `test_standard_deadline_is_page_one_not_overweighted`.
- **Caveat:** the Compose run's answer text was truncated in my printout at 110 characters, so only the phrasing prefix was observed there; the 14-day figure was observed on the dev stack and in the test.

## 5. No-answer behaviour
- **Input:** "What is the late payment interest rate?" on the Cedar client; a question naming an identifier that exists nowhere; an empty workspace.
- **Expected:** exactly `Not found in the indexed documents.`
- **Observed:** exact string on Compose; evidence_used 0.
- **Automated:** `test_unsupported_question_returns_exact_not_found`, `test_empty_workspace_not_found`, `test_identifier_not_in_corpus_is_not_approximated`.
- **Caveat:** thresholds are heuristic. A badly worded question about something that is present could also return not-found (false negative); not measured.

## 6. Duplicate upload
- **Expected:** identical bytes in the same firm+client → DUPLICATE with existing document named; same bytes in another client or firm accepted; same filename with different bytes is a new document.
- **Automated:** `test_duplicate_bytes_same_workspace_not_duplicated`, `test_same_filename_different_bytes_is_new_document`, `test_dedup_does_not_leak_across_tenants`. All pass.

## 7. Failure and recovery
- **Input:** `ocr-recovery/corrupted_invoice_expected_failure.pdf` (starts with `%PDF-`, truncated); injected transient failures.
- **Expected:** the corrupted file fails in the worker with FAILED_VALIDATION and a readable message without blocking other uploads; transient failures retry with backoff and finish with no duplicate rows; retries are bounded; after exhausted retries extracted data is kept and the document is FAILED_INDEXING; full reprocess is idempotent.
- **Observed (live):** corrupted PDF FAILED / FAILED_VALIDATION, "Document unreadable: the PDF is damaged or truncated.", other 13 documents READY. A Celery fork-safety defect (documents ended FAILED with database errors) was found here on Postgres and fixed; after the fix the failed documents were retried through the API and reached READY.
- **Automated:** `test_damaged_pdf_fails_validation_and_does_not_block_others`, `test_transient_failure_retries_with_backoff_and_no_duplicates`, `test_retries_are_bounded_then_failed_indexing_keeps_extracted_data`, `test_full_reprocess_is_idempotent`, `test_ocr_engine_failure_marks_failed_extraction`.
- **Not tested:** killing a worker mid-job on the Compose stack.

## 8. Tenant isolation
- **Expected:** every cross-firm or unassigned-client access returns 403 with no content, across documents, pages, files, search, chat, chat sessions, document filters, citations, graph, health.
- **Automated:** 12 tests in `test_security.py`; all pass. `test_cache_is_tenant_scoped_and_never_returns_foreign_chunks` covers the cache.
- **Caveat:** tests use the API with SQLite. No external penetration test.

## 9. Repeat-query cache reuse
- **Observed (live, Compose):** the same question twice: first `FRESH` (6,392 ms including model warm-up), second `REUSED` with reason "same query, filters and index version" (4 ms). The not-found question: FRESH 24 ms, REUSED 3 ms.
- **Automated:** `test_cache_fresh_then_reused_then_invalidated_by_new_ready_doc`.

## 10. Cache invalidation on index change
- **Expected:** after a new document becomes READY, or one is deleted or reprocessed, or the filter changes, the same query is FRESH again with reason "index changed" (where applicable).
- **Automated:** `test_cache_fresh_then_reused_then_invalidated_by_new_ready_doc`, `test_cache_invalidated_on_delete_reprocess_and_filter_change`, `test_search_only_ready_documents`, `test_existing_doc_searchable_while_another_processes_then_new_becomes_searchable`. All pass.

## 11. Unseen-layout invoice
- **Input:** `ocr-recovery/01_text_invoice.pdf`, whose layout differs from the other invoices; no fixture-specific code exists.
- **Observed (live):** READY, RECONCILED.
- **Why PARTIAL:** one genuinely different layout is a weak sample. Layouts using label words outside the vocabulary will yield null fields flagged for review rather than being extracted. I have not produced further synthetic layouts.

## 12. Entity roles and conflicting values
- **Expected:** the manufacturer's GSTIN is returned from the registration certificate through `REGISTERED_AS`, never the seller's GSTIN; with no registration uploaded the answer is not-found; different values for the same question across documents are shown as separate groups.
- **Observed (live, dev stack):** manufacturer GSTIN `05DEMOX0105A1ZX` from the registration scan.
- **Automated:** `test_seller_manufacturer_gstin_roles_are_not_confused`, `test_manufacturer_gstin_not_found_when_no_registration_uploaded`, `test_conflicting_values_are_reported_per_document`.

## 13. Credit-note linking
- **Observed (live, dev stack):** the credit note's reference resolved to invoice RM-071 and appears as a `REFERENCES` edge in the graph.
- **Automated:** `test_credit_note_negative_values_and_reference`, `test_credit_note_alone_does_not_invent_original`.

## 14. Per-firm OCR fairness
- **Status:** not evaluated. The mechanism (in-process per-firm semaphore, yield-and-requeue) is implemented and the yield path is exercised by code, but I did not run a test showing one firm's burst leaving another firm's job unaffected. Also, the limit is per worker process, not global.

## Not evaluated at all
- Frontend behaviour in a browser (only typecheck and build were run). The evidence-highlight overlay, graph rendering and the clean-browser walkthrough are unverified by me.
- pgvector (not used), the Tesseract engine, the LLM provider path with a real API key, S3 storage, load and latency under concurrency, production deployment.
