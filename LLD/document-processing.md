# Document processing

Entry point: `processor.run_job(job_id)`, called by the queue backend. It returns an outcome: `done`, `failed`, `retry` (re-enqueue with backoff) or `yield` (re-enqueue soon because the firm's OCR slots are full).

## Stages

| Stage | Work | Output |
|---|---|---|
| VALIDATING | Open the stored file; check it is a readable PDF or decodable image; read page count | `page_count`; `FAILED_VALIDATION` if unreadable |
| EXTRACTING | Per page: choose native / OCR / mixed; build lines, cell segments and visual rows | `document_pages` |
| STRUCTURING | Classify the document, extract fields and line items, build entities and relationships, reconcile | `extracted_fields`, `invoice_items`, `entities`, `entity_relationships`, `document_warnings`, `reconciliation` |
| CHUNKING | Build passages from page text, rows and structured data | `chunks` (not searchable) |
| EMBEDDING | Embed each chunk | `chunks.embedding` |
| INDEXING | One transaction: set `searchable`, mark READY, bump `clients.index_version` | READY |

Each stage: start event → delete previous output for the document → compute → insert with deterministic ids → `completed_stage` updated → done event. On retry the runner skips stages up to and including `completed_stage`.

## Extraction (pipeline/extract.py, ocr.py)

1. **Native text.** PyMuPDF words with coordinates. If a page has a real text layer (enough characters and not a full-page image), it is `NATIVE_TEXT`, confidence is null ("exact text"), and OCR is not run.
2. **OCR.** For image files and image-only pages, the page is rendered and passed to RapidOCR. The engine returns boxes, text and confidence. If the result looks wrong (very low confidence or few words), the page is retried at 90/180/270 degrees and the best orientation is kept (`rotation_applied`). Rendering/DPI is chosen per page.
3. **Mixed pages.** Native words plus OCR over image regions → `MIXED`. Pages with many aligned columns → `TABLE_HEAVY`.
4. **Respacing.** OCR often drops spaces. Regex rules plus `wordninja` split long run-ons (12+ letters), and reject splits that produce short fragments.
5. **Handwriting / ink.** Strongly coloured ink (not black/grey) in a region marks it as probably handwritten. Text read there is kept but flagged `NEEDS_REVIEW`, never treated as trusted.
6. **Rows.** Words are merged into cell segments by gap, then grouped into visual rows by y-clustering. Rows keep per-cell bboxes so a field or table cell can be cited precisely.
7. **Low confidence.** OCR lines under the confidence threshold become `NEEDS_REVIEW` warnings with their page and bbox.

## Structuring (pipeline/structure.py)

- **Document class:** invoice, credit note, agreement, notice, registration, other. It is decided from title text and labels, not from filename.
- **Labels, not positions.** A vocabulary of label synonyms ("Invoice No", "Inv #", "Bill No", …) is matched against cell segments. A value is the text to the right of, or below, the label. Section headers ("SUPPLIER / BILLED FROM", "BILL TO") own the cells below them in the same x-column, which is how seller and buyer are told apart.
- **Tables:** column roles (SKU, description, HSN, qty, unit, rate, tax, amount) come from the header row's x-positions; each following row is split on those x-ranges. "Page subtotal" rows are excluded from totals.
- **Null for missing.** A field not found is stored as absent/null. Nothing is defaulted.
- **Entities and roles:** seller, buyer, manufacturer and GST registrant are separate roles. The manufacturer's GSTIN is attached only through a `REGISTERED_AS` relationship from a document that states it (e.g. the registration certificate). "Manufacturer copy – not the seller" text is not mistaken for a manufacturer name.
- **Credit notes:** an original-invoice reference creates a `REFERENCES` relationship to a `DOCUMENT` entity. If that invoice exists in the workspace, the graph links it; otherwise it is shown as not in the workspace.

## Reconciliation (pipeline/reconcile.py)

All arithmetic uses `Decimal` with a 0.01 tolerance. Money strings are normalized (thousands separators, currency symbols) in `numbers.py`.

- Row check: quantity × rate ≈ amount (or taxable amount) → OK/MISMATCH per row.
- Total checks: sum of line amounts vs. subtotal; subtotal + tax − discounts ± rounding vs. grand total.
- Result: `RECONCILED` when total-level checks pass; `MISMATCH` when any check fails (differences recorded); `INSUFFICIENT_DATA` when no total-level check can be made. Row arithmetic alone never yields RECONCILED.
- A mismatch is a document **warning**, not an error: the document is still READY and searchable.

## Failure and retry

- `StageFailure(kind, message)`: deterministic; document FAILED with that kind.
- `TransientError`: re-run the same stage after `retry_base_seconds * 2^attempt`, up to `max_retries`.
- Unexpected exceptions are treated as transient until retries run out, then `FAILED_INDEXING` or `FAILED_EXTRACTION` depending on stage.
- OCR fairness: before OCR work, the worker takes one of `max_ocr_jobs_per_firm` slots for the firm. If none is free, the job returns `yield` and is re-enqueued shortly. The slots are an in-process `BoundedSemaphore` per firm, so the limit applies per worker process, not globally: with N worker processes a firm can hold up to N × `max_ocr_jobs_per_firm` OCR slots. A shared limit (DB or Redis counter) is the production fix.

## Chunking and embedding

Chunks are of kinds `text` (paragraph/clause windows with a small overlap, section heading attached), `fields` (key facts as sentences), `rows` (one chunk per line item), `totals`, and `clause`. A chunk keeps its page and the bbox of its source so a citation can highlight it. Embeddings come from `sentence-transformers/all-MiniLM-L6-v2` (`embedding_backend=st`) or a deterministic hash embedder (`hash`, tests only).

## Known limits

- Layout recognition is heuristic. A layout whose labels fall outside the vocabulary yields nulls and `NEEDS_REVIEW`, not guesses.
- Multi-page tables work when each page repeats the header; continuation pages without a header are not stitched.
- Handwriting recognition is not attempted beyond OCR; it is flagged.
- The Tesseract engine path exists but was not exercised; RapidOCR is the tested engine.
