# Retrieval and answers

Code: `backend/app/retrieval.py`, `rag.py`, `llm.py`.

## Scope

`retrieve(db, firm_id, client_id, query, document_ids, top_k)` is only called with ids that already passed `require_client_access`. It also checks that the client belongs to the firm (`PermissionError` otherwise).

## Corpus

`_load_corpus` selects chunks `WHERE firm_id, client_id, searchable = true` joined to documents that are `READY` in the same firm and client. It builds, per `(firm, client, index_version, embedding model)`: metadata, an embedding matrix, tokenized text, document frequencies and average length. These are held in a small in-process LRU (16 entries). Because `index_version` is in the key, a new READY document or a delete produces a new corpus on the next query; the old one ages out. Memory cost is per process.

## Scoring

For each allowed chunk:

```
score = 0.45 * semantic            (cosine, MiniLM, normalized vectors)
      + 0.35 * bm25_normalized * min(1, 0.4 + coverage)
      + 0.20 * coverage             (share of query content terms present)
      + 0.12  if question mentions a role (manufacturer, seller, buyer, gstin, reference)
              and the chunk is a "fields" chunk containing that role word
      + 0.25  if the question contains an identifier (letters+digits, e.g. CT-205) found in the chunk text or filename
```

Tokens are lower-cased and crudely stemmed; stop words are removed from query terms. The weights are hand-set and were checked against the fixtures, not tuned on a dataset.

## Evidence gate

Top `top_k` candidates are returned for display. A candidate becomes **evidence** (usable for an answer) only if all hold:

1. No identifier in the question is absent from the whole client corpus. If one is (a question about invoice `XYZ-999` that does not exist), there is no evidence at all, rather than an approximate match.
2. `(coverage ≥ 0.5 and semantic ≥ 0.15)` or `semantic ≥ 0.5` or `(coverage ≥ 0.34 and score ≥ min_evidence_score + 0.15)`.
3. `score ≥ min_evidence_score` (0.28).

At most 4 evidence passages are kept. With zero evidence the answer is exactly `Not found in the indexed documents.`

## Retrieval cache

- Key: `sha256(firm | client | sha256(normalized query | sorted document filter) | index_version | embedding model id | retrieval_version)`.
- Stored value: ranked chunk ids with scores and the evidence id list, not chunk text.
- On a hit, `_hydrate` reloads the chunks with the tenant, `searchable` and `READY` predicates again. If any cached chunk no longer qualifies (deleted document, say), the hit is discarded and a fresh search runs.
- Result `retrieval` = `REUSED` with reason "same query, filters and index version". A miss is `FRESH`. If the same query had an entry under a different key, the reason says why: "index changed" (older `index_version`) or "retrieval settings changed" (model or `retrieval_version`).
- Expiry: `cache_ttl_seconds` (900). Expired rows are deleted on write; each client keeps at most `cache_max_entries_per_client` (200) newest rows.
- Invalidation by version: `bump_index_version` in the INDEXING transaction (READY), on delete, and on reprocess. Entries for old versions stop matching immediately.

## Answers (rag.py)

`answer_question` picks one path:

1. **Intent / structured answers.** `detect_intent` recognizes questions about invoice number, total, GSTIN, manufacturer, credit-note reference, etc. `entity_answer` reads `extracted_fields` and relationships directly, so the value is exactly what extraction recorded (with its page and bbox), not a paraphrase. Where several documents give different values, they are returned as separate **groups** (conflict presentation), each with its own evidence. The manufacturer's GSTIN is answered only via the `REGISTERED_AS` relationship; if none exists, the answer says it is not found rather than using the seller's GSTIN.
2. **LLM answer** (only if `PD_LLM_PROVIDER` is set): evidence passages are given to the model with a JSON schema; returned citation ids must be a subset of the evidence ids or the answer is discarded. Model refusals are reported, not retried.
3. **Extractive answer** (default): the best sentences from the evidence passages that cover the question terms. Wrapped prose lines are rejoined first so sentences are not cut; table rows are kept as rows.

Every answer returns evidence with `citation_id`, page, bbox and a `highlight` text. Citations are persisted in `citations`.

## Search endpoint versus chat

`/search` returns the ranked passages with all score components and `is_evidence`; it does not compose an answer. Both use the same cache.

## Limits

- Scores are not calibrated probabilities; the thresholds are heuristic and may need adjusting for other corpora.
- Linear scan per query over one client's chunks.
- Extractive answers can be terse or include table-row fragments; this was reduced but not eliminated.
- Query rewriting, multi-hop questions and cross-document arithmetic are not implemented.
