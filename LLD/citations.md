# Citations

A citation is a pointer from an answer (or search result) to the exact place in a source document.

## Record

`citations` row: `document_id`, `page_number`, `section`, `bbox`, `snippet`, `source_kind`, plus `firm_id`/`client_id`. It is created when an answer or search result is produced (`rag.persist_citations`), so a citation id can be opened later from chat history.

## Where the location comes from

| Source | Page | bbox |
|---|---|---|
| Structured field | the field's page | the bbox of the value cell recorded during structuring |
| Line item | the item's page | the row's bbox |
| Text chunk | the chunk's page | bbox of the chunk's source lines (union of line boxes) |
| Relationship | the relationship's page | the bbox of the stating text |

`bbox` is `[x0, y0, x1, y1]`, normalized to 0–1 of the page, origin top-left. Normalization makes the box independent of render DPI, zoom and of whether the page came from native text or OCR. For rotated scans the boxes are expressed in the corrected orientation (`rotation_applied`), and the page image served is rendered in that same orientation.

The `highlight` field on an evidence item is the text that should be highlighted inside the snippet (for example the value that answers the question).

## Opening a citation (frontend)

1. A citation chip in chat carries `citation_id`, document name and page.
2. Clicking it opens the evidence viewer: `GET /citations/{id}` (access re-validated) → `page_image_url`.
3. The page image is fetched with the bearer token as a blob (it is an authenticated endpoint, so a plain `<img src>` would not work) and shown with an absolutely positioned overlay rectangle computed from the normalized bbox.
4. The side panel shows the snippet, document, page, extraction method and confidence (or "exact text").
5. Documents in chat, document inspector, relationship graph edges and review warnings all use the same viewer.

## Guarantees and non-guarantees

- A citation never points at a document the caller cannot access, even with a guessed id.
- A citation to a document that was later deleted fails with 403 (the document row no longer matches).
- The highlight is as accurate as the extraction geometry. OCR boxes can be slightly loose; native-text boxes are exact.
- Page images are rendered on request from the stored original; they are not cached on disk.
