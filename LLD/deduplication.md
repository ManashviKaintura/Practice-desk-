# Deduplication

## Rule

A document is a duplicate if another document with the **same SHA-256 of the uploaded bytes** already exists for the **same firm and the same client**. The scope is enforced by the database constraint `uq_doc_dedup (firm_id, client_id, sha256)`.

## Consequences of the scope

| Case | Result |
|---|---|
| Same file uploaded twice to the same client | Second is `DUPLICATE`; no new row, no new job, no storage write |
| Same file uploaded to a different client of the same firm | Accepted: it is a separate document in that workspace |
| Same file uploaded by another firm | Accepted; firms never see each other's hashes |
| Same invoice rescanned or re-exported (different bytes) | Not a duplicate by this rule |
| Same file as one whose processing FAILED | Still `DUPLICATE`; the response names the existing document so the user can retry it |

Hashing is over the raw bytes after the size and type checks and before anything is written, so a duplicate costs one read and one indexed lookup.

## Response

```json
{ "filename": "copy.pdf", "status": "DUPLICATE", "document_id": "<existing id>",
  "error": "Duplicate document: identical file already uploaded as 'original.pdf'.",
  "existing": { "filename": "original.pdf", "status": "READY", "uploaded_at": "…" } }
```

In a multi-file upload each file gets its own result; duplicates do not block the others.

## Races

Two simultaneous uploads of identical bytes both pass the pre-check. The second `flush()` violates the unique constraint; the handler rolls back, re-reads the winner and returns `DUPLICATE`. Only one job is enqueued. Verified by a test that uploads the same bytes twice.

## Why not dedupe near-identical documents

Near-duplicate detection (same invoice number and total in different files) would be a *business* judgement, so it is handled as a visible conflict in answers, where both documents are cited and the user decides, instead of silently dropping one.

## Deleting

Deleting a document removes the row, so the same bytes can be uploaded again. Deletion also removes its chunks and bumps `index_version`.
