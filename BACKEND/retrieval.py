"""Tenant-scoped hybrid retrieval (semantic + BM25 + entity/identifier awareness) with a versioned cache."""
from __future__ import annotations

import hashlib
import math
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import timedelta

import numpy as np
from sqlalchemy import delete, select

from .config import get_settings
from .models import Chunk, Client, DocStatus, Document, RetrievalCache, utcnow
from .pipeline import embed

STOP = set("""a an and are as at be been by for from has have how i in is it its of on or that the their there this to was were
what when where which who whom whose why will with would does do did can could should about into than then they them his her
any all per not no our your we you me my document documents file files please tell show give find""".split())

ROLE_HINTS = {
    "manufacturer": ("manufacturer", "manufactured", "manufacture", "maker", "made"),
    "seller": ("seller", "supplier", "vendor", "sold", "distributor"),
    "buyer": ("buyer", "customer", "billed", "bill"),
    "gstin": ("gstin", "gst", "registration", "registered", "registrant"),
    "reference": ("original", "references", "referenced", "credit"),
}
ID_RE = re.compile(r"\b[A-Za-z]{1,6}[-/]?[A-Za-z0-9]*\d[A-Za-z0-9\-/]*\b")


def stem(w: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def tokens(text: str) -> list[str]:
    return [stem(t) for t in re.findall(r"[a-z0-9]+", text.lower())]


def content_terms(q: str) -> list[str]:
    return [stem(t) for t in re.findall(r"[a-z0-9]+", q.lower()) if t not in STOP and len(t) > 1]


def normalise_query(q: str) -> str:
    return " ".join(re.findall(r"[a-z0-9\-/]+", q.lower()))


@dataclass
class Passage:
    chunk_id: str
    document_id: str
    document_name: str
    doc_type: str | None
    page: int
    section: str | None
    kind: str
    text: str
    bbox: list | None
    score: float
    semantic: float = 0.0
    lexical: float = 0.0
    coverage: float = 0.0


@dataclass
class RetrievalResult:
    evidence: list[Passage]
    candidates: list[Passage]
    documents_searched: int
    candidate_count: int
    cache: str  # FRESH | REUSED
    reason: str | None = None
    index_version: int = 0
    unmatched_identifiers: list[str] = field(default_factory=list)


# ------------------------------------------------------------ in-memory corpus cache (keyed by index version)
_corpus: "OrderedDict[tuple, dict]" = OrderedDict()
_corpus_lock = threading.Lock()


def _load_corpus(db, firm_id: str, client_id: str, version: int, model_id: str) -> dict:
    key = (firm_id, client_id, version, model_id)
    with _corpus_lock:
        if key in _corpus:
            _corpus.move_to_end(key)
            return _corpus[key]
    rows = db.execute(
        select(Chunk, Document.filename, Document.doc_type)
        .join(Document, Document.id == Chunk.document_id)
        .where(Chunk.firm_id == firm_id, Chunk.client_id == client_id, Chunk.searchable.is_(True),
               Document.firm_id == firm_id, Document.client_id == client_id, Document.status == DocStatus.READY)
        .order_by(Chunk.document_id, Chunk.chunk_index)).all()
    metas, vecs, toks = [], [], []
    for c, fname, dtype in rows:
        if c.embedding is None:
            continue
        metas.append((c.id, c.document_id, fname, dtype, c.page_number, c.section, c.kind, c.text, c.bbox))
        vecs.append(embed.from_bytes(c.embedding))
        toks.append(tokens(c.text))
    df: dict[str, int] = {}
    for t in toks:
        for w in set(t):
            df[w] = df.get(w, 0) + 1
    corpus = {"metas": metas, "matrix": np.vstack(vecs) if vecs else np.zeros((0, 1), np.float32), "toks": toks,
              "df": df, "avgdl": (sum(len(t) for t in toks) / len(toks)) if toks else 1.0,
              "docs": len({m[1] for m in metas})}
    with _corpus_lock:
        _corpus[key] = corpus
        while len(_corpus) > 16:
            _corpus.popitem(last=False)
    return corpus


def clear_corpus_cache() -> None:
    with _corpus_lock:
        _corpus.clear()


def _bm25(q_terms: list[str], toks: list[str], df: dict, n: int, avgdl: float) -> float:
    if not toks:
        return 0.0
    score, k1, b = 0.0, 1.4, 0.75
    tf: dict[str, int] = {}
    for t in toks:
        tf[t] = tf.get(t, 0) + 1
    for t in set(q_terms):
        if t in tf:
            idf = math.log(1 + (n - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))
            score += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * len(toks) / avgdl))
    return score


def cache_key(firm_id, client_id, qnorm, doc_filter, version, model_id, rver) -> tuple[str, str]:
    qh = hashlib.sha256(f"{qnorm}|{','.join(sorted(doc_filter or []))}".encode()).hexdigest()
    key = hashlib.sha256(f"{firm_id}|{client_id}|{qh}|{version}|{model_id}|{rver}".encode()).hexdigest()
    return qh, key


def retrieve(db, firm_id: str, client_id: str, query: str, document_ids: list[str] | None = None,
             top_k: int = 8, use_cache: bool = True) -> RetrievalResult:
    """firm_id/client_id MUST come from an already-authorised principal/client (see security.py)."""
    s = get_settings()
    emb = embed.get_embedder()
    client = db.get(Client, client_id)
    if client is None or client.firm_id != firm_id:
        raise PermissionError("client not in firm")
    version = client.index_version
    qnorm = normalise_query(query)
    qh, key = cache_key(firm_id, client_id, qnorm, document_ids, version, emb.model_id, s.retrieval_version)

    reason = None
    if use_cache:
        row = db.scalars(select(RetrievalCache).where(
            RetrievalCache.firm_id == firm_id, RetrievalCache.client_id == client_id,
            RetrievalCache.cache_key == key)).first()
        if row is not None and row.expires_at.replace(tzinfo=row.expires_at.tzinfo or utcnow().tzinfo) > utcnow():
            got = _hydrate(db, firm_id, client_id, row.payload)
            if got is not None:
                got.cache, got.reason, got.index_version = "REUSED", "same query, filters and index version", version
                return got
        else:
            prev = db.scalars(select(RetrievalCache).where(
                RetrievalCache.firm_id == firm_id, RetrievalCache.client_id == client_id,
                RetrievalCache.query_hash == qh, RetrievalCache.cache_key != key)
                .order_by(RetrievalCache.created_at.desc())).first()
            if prev is not None:
                reason = "index changed" if prev.index_version != version else "retrieval settings changed"

    res = _search(db, firm_id, client_id, query, document_ids, top_k, version, emb)
    res.cache, res.reason, res.index_version = "FRESH", reason, version
    if use_cache:
        payload = {"candidates": [[p.chunk_id, p.score, p.semantic, p.lexical, p.coverage] for p in res.candidates],
                   "evidence": [p.chunk_id for p in res.evidence], "docs": res.documents_searched,
                   "candidate_count": res.candidate_count, "unmatched": res.unmatched_identifiers}
        _store(db, firm_id, client_id, key, qh, version, payload)
    return res


def _search(db, firm_id, client_id, query, document_ids, top_k, version, emb) -> RetrievalResult:
    s = get_settings()
    corpus = _load_corpus(db, firm_id, client_id, version, emb.model_id)
    metas = corpus["metas"]
    allowed = [i for i, m in enumerate(metas) if not document_ids or m[1] in document_ids]
    docs = len({metas[i][1] for i in allowed})
    if not allowed:
        return RetrievalResult([], [], 0, 0, "FRESH")
    q_terms = content_terms(query)
    qv = emb.encode([query])[0]
    sem = corpus["matrix"][allowed] @ qv
    q_lower = query.lower()
    roles = [r for r, words in ROLE_HINTS.items() if any(w in q_lower for w in words)]
    ids = [i for i in ID_RE.findall(query) if re.search(r"\d", i) and len(i) >= 3]
    results = []
    n = len(metas)
    bm = [_bm25(q_terms, corpus["toks"][i], corpus["df"], n, corpus["avgdl"]) for i in allowed]
    bm_max = max(bm) if bm and max(bm) > 0 else 1.0
    for j, i in enumerate(allowed):
        cid, did, fname, dtype, page, section, kind, text, bbox = metas[i]
        ts = set(corpus["toks"][i])
        cov = (sum(1 for t in set(q_terms) if t in ts) / len(set(q_terms))) if q_terms else 0.0
        lex = bm[j] / bm_max
        score = 0.45 * float(sem[j]) + 0.35 * lex * min(1.0, 0.4 + cov) + 0.20 * cov
        if kind == "fields" and roles:
            lt = text.lower()
            if any(w in lt for r in roles for w in ROLE_HINTS[r][:2]):
                score += 0.12
        if ids:
            hit = [x for x in ids if x.lower() in text.lower() or x.lower() in fname.lower()]
            score += 0.25 if hit else 0.0
        results.append(Passage(cid, did, fname, dtype, page, section, kind, text, bbox, round(score, 4),
                               round(float(sem[j]), 4), round(lex, 4), round(cov, 3)))
    results.sort(key=lambda p: -p.score)
    cands = results[:max(top_k, 1)]
    # identifiers named in the question that exist nowhere in the corpus => refuse rather than approximate
    all_text = " ".join(metas[i][7].lower() + " " + metas[i][2].lower() for i in allowed)
    unmatched = [x for x in ids if x.lower() not in all_text]
    evidence = []
    if not unmatched:
        for p in cands:
            ok = (p.coverage >= 0.5 and p.semantic >= 0.15) or p.semantic >= 0.5 or \
                (p.coverage >= 0.34 and p.score >= s.min_evidence_score + 0.15)
            if ok and p.score >= s.min_evidence_score:
                evidence.append(p)
            if len(evidence) >= 4:
                break
    return RetrievalResult(evidence, cands, docs, len(results), "FRESH", unmatched_identifiers=unmatched)


def _hydrate(db, firm_id, client_id, payload) -> RetrievalResult | None:
    """Rebuild passages from cached ids, re-checking tenant scope and READY status (never trust the cache blindly)."""
    ids = [c[0] for c in payload["candidates"]]
    if not ids:
        return RetrievalResult([], [], payload["docs"], payload["candidate_count"], "REUSED",
                               unmatched_identifiers=payload.get("unmatched", []))
    rows = db.execute(select(Chunk, Document.filename, Document.doc_type).join(Document, Document.id == Chunk.document_id)
                      .where(Chunk.id.in_(ids), Chunk.firm_id == firm_id, Chunk.client_id == client_id,
                             Chunk.searchable.is_(True), Document.status == DocStatus.READY)).all()
    by = {c.id: (c, f, t) for c, f, t in rows}
    if len(by) != len(ids):
        return None
    cands = []
    for cid, score, sem, lex, cov in payload["candidates"]:
        c, f, t = by[cid]
        cands.append(Passage(c.id, c.document_id, f, t, c.page_number, c.section, c.kind, c.text, c.bbox, score, sem, lex, cov))
    ev_ids = set(payload["evidence"])
    ev = [p for p in cands if p.chunk_id in ev_ids]
    return RetrievalResult(ev, cands, payload["docs"], payload["candidate_count"], "REUSED",
                           unmatched_identifiers=payload.get("unmatched", []))


def _store(db, firm_id, client_id, key, qh, version, payload) -> None:
    s = get_settings()
    now = utcnow()
    db.execute(delete(RetrievalCache).where(RetrievalCache.firm_id == firm_id, RetrievalCache.client_id == client_id,
                                            RetrievalCache.expires_at < now).execution_options(synchronize_session=False))
    exists = db.scalars(select(RetrievalCache).where(
        RetrievalCache.firm_id == firm_id, RetrievalCache.client_id == client_id, RetrievalCache.cache_key == key)).first()
    if exists:
        exists.payload, exists.created_at, exists.expires_at = payload, now, now + timedelta(seconds=s.cache_ttl_seconds)
    else:
        db.add(RetrievalCache(firm_id=firm_id, client_id=client_id, cache_key=key, query_hash=qh, index_version=version,
                              payload=payload, created_at=now, expires_at=now + timedelta(seconds=s.cache_ttl_seconds)))
    db.flush()
    ids = list(db.scalars(select(RetrievalCache.id).where(
        RetrievalCache.firm_id == firm_id, RetrievalCache.client_id == client_id)
        .order_by(RetrievalCache.created_at.desc()).offset(s.cache_max_entries_per_client)))
    if ids:
        db.execute(delete(RetrievalCache).where(RetrievalCache.id.in_(ids)).execution_options(synchronize_session=False))
    db.commit()

