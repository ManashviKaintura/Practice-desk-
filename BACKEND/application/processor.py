"""Document processing job: staged, resumable and idempotent.

Each stage (a) skips if already completed, (b) does delete-then-insert for the rows it owns inside ONE
transaction, using deterministic ids, so a crash or retry can never duplicate pages, fields, rows, chunks
or embeddings. A document becomes searchable only in the final INDEXING transaction.
"""
from __future__ import annotations

import io
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, select, update

from . import faults
from .config import get_settings
from .db import session_scope
from .logging_setup import get_logger
from .models import (STAGES, Chunk, Citation, Client, Document, DocumentJob, DocumentPage, DocumentWarning, DocStatus,
                     Entity, EntityRelationship, ExtractedField, FailureKind, InvoiceItem, ProcessingEvent,
                     RetrievalCache, utcnow)
from .pipeline import chunk as chunkmod
from .pipeline import embed, extract, ocr, reconcile, structure
from .pipeline.extract import ExtractionError, PageResult, Row, Seg, TransientError
from .pipeline.numbers import fmt
from .storage import get_storage

log = get_logger("pd.processor")
NS = uuid.NAMESPACE_URL


def det_id(*parts) -> str:
    return str(uuid.uuid5(NS, "|".join(str(p) for p in parts)))


@dataclass
class Outcome:
    kind: str  # done | failed | retry | yield
    delay: float = 0.0


class StageFailure(Exception):
    def __init__(self, kind: FailureKind, message: str, transient: bool = False):
        super().__init__(message)
        self.kind, self.transient = kind, transient


# ---- per-firm fairness: at most N OCR-heavy jobs per firm concurrently (in-process prototype)
_ocr_sems: dict[str, threading.BoundedSemaphore] = {}
_ocr_lock = threading.Lock()


def _ocr_sem(firm_id: str) -> threading.BoundedSemaphore:
    with _ocr_lock:
        if firm_id not in _ocr_sems:
            _ocr_sems[firm_id] = threading.BoundedSemaphore(get_settings().max_ocr_jobs_per_firm)
        return _ocr_sems[firm_id]


def _event(db, doc: Document, stage: str, status: str, message: str | None = None, ms: int | None = None):
    db.add(ProcessingEvent(firm_id=doc.firm_id, client_id=doc.client_id, document_id=doc.id, stage=stage,
                           status=status, message=message, duration_ms=ms))


def _set_stage(db, doc: Document, stage: str):
    doc.stage = stage
    db.commit()


def run_job(job_id: str) -> Outcome:
    """Run (or resume) one job. Never raises: failures are recorded on the document."""
    s = get_settings()
    with session_scope() as db:
        job = db.get(DocumentJob, job_id)
        if job is None or job.status in ("SUCCEEDED",):
            return Outcome("done")
        doc = db.get(Document, job.document_id)
        if doc is None:
            job.status = "FAILED"
            return Outcome("failed")
        job.status, job.started_at = "RUNNING", job.started_at or utcnow()
        job.attempt += 1
        attempt = job.attempt
        doc.status = DocStatus.PROCESSING
        doc.failure_kind, doc.error_message = None, None
        ctx = {"job_id": job_id, "document_id": doc.id, "firm_id": doc.firm_id, "client_id": doc.client_id}
        firm_id, doc_id = doc.firm_id, doc.id
    t_start = time.time()
    try:
        _run_stages(doc_id, job_id, ctx)
    except StageFailure as f:
        retry_ok = f.transient and attempt <= s.max_retries
        with session_scope() as db:
            doc = db.get(Document, doc_id)
            job = db.get(DocumentJob, job_id)
            if retry_ok:
                delay = s.retry_base_seconds * (2 ** (attempt - 1))
                doc.status, doc.retry_count = DocStatus.QUEUED, attempt
                job.status = "QUEUED"
                _event(db, doc, doc.stage, "RETRY", f"{f} - retry {attempt}/{s.max_retries} in {delay:.0f}s")
                log.warning("transient failure, will retry", extra={**ctx, "stage": doc.stage, "attempt": attempt})
                return Outcome("retry", delay)
            doc.status, doc.failure_kind, doc.error_message = DocStatus.FAILED, f.kind, str(f)
            doc.retry_count = attempt if f.transient else doc.retry_count
            job.status, job.finished_at = "FAILED", utcnow()
            _event(db, doc, doc.stage, "FAILED", str(f))
        log.error("job failed", extra={**ctx, "stage": ctx.get("stage"), "status": "FAILED", "attempt": attempt,
                                       "duration_ms": int((time.time() - t_start) * 1000)})
        return Outcome("failed")
    except _Yield:
        with session_scope() as db:
            db.get(Document, doc_id).status = DocStatus.QUEUED
            db.get(DocumentJob, job_id).status = "QUEUED"
            db.get(DocumentJob, job_id).attempt -= 1
        return Outcome("yield", 2.0)
    except Exception as e:  # unexpected bug: record, never crash the worker
        with session_scope() as db:
            doc = db.get(Document, doc_id)
            kind = FailureKind.FAILED_INDEXING if doc.stage in ("CHUNKING", "EMBEDDING", "INDEXING") \
                else FailureKind.FAILED_EXTRACTION
            doc.status, doc.failure_kind = DocStatus.FAILED, kind
            doc.error_message = f"Unexpected processing error ({type(e).__name__}) in stage {doc.stage}."
            db.get(DocumentJob, job_id).status = "FAILED"
            _event(db, doc, doc.stage, "FAILED", doc.error_message)
        log.exception("unexpected job error", extra={**ctx, "error_type": type(e).__name__})
        return Outcome("failed")
    with session_scope() as db:
        job = db.get(DocumentJob, job_id)
        job.status, job.finished_at = "SUCCEEDED", utcnow()
        doc = db.get(Document, doc_id)
        doc.processing_ms = int((time.time() - t_start) * 1000) + (doc.processing_ms or 0)
    log.info("job finished", extra={**ctx, "status": "READY", "duration_ms": int((time.time() - t_start) * 1000)})
    return Outcome("done")


class _Yield(Exception):
    pass


def _done(doc: Document, stage: str) -> bool:
    return STAGES.index(stage) <= STAGES.index(doc.completed_stage)


def _run_stages(doc_id: str, job_id: str, ctx: dict) -> None:
    s = get_settings()
    stages = [("VALIDATING", _validate), ("EXTRACTING", _extract), ("STRUCTURING", _structure),
              ("CHUNKING", _chunk), ("EMBEDDING", _embed), ("INDEXING", _index)]
    for name, fn in stages:
        with session_scope() as db:
            doc = db.get(Document, doc_id)
            if _done(doc, name):
                _event(db, doc, name, "SKIPPED", "already completed in an earlier attempt")
                continue
            doc.stage = name
            _event(db, doc, name, "STARTED")
            filename = doc.filename
        ctx["stage"] = name
        t0 = time.time()
        try:
            faults.maybe_fail(filename, name, s.enable_fault_injection)
            fn(doc_id)
        except StageFailure:
            raise
        except _Yield:
            raise
        except ExtractionError as e:
            raise StageFailure(FailureKind.FAILED_VALIDATION if name == "VALIDATING" else FailureKind.FAILED_EXTRACTION, str(e))
        except ocr.OcrUnavailable as e:
            raise StageFailure(FailureKind.FAILED_EXTRACTION, f"OCR failed: {e}", transient=True)
        except embed.EmbeddingUnavailable as e:
            raise StageFailure(FailureKind.FAILED_INDEXING, f"Indexing failed: {e}", transient=True)
        except TransientError as e:
            kind = FailureKind.FAILED_INDEXING if name in ("CHUNKING", "EMBEDDING", "INDEXING") else FailureKind.FAILED_EXTRACTION
            raise StageFailure(kind, str(e), transient=True)
        ms = int((time.time() - t0) * 1000)
        with session_scope() as db:
            doc = db.get(Document, doc_id)
            doc.completed_stage = name
            _event(db, doc, name, "DONE", None, ms)
        log.info("stage done", extra={**ctx, "duration_ms": ms})


# ----------------------------------------------------------------------------- stages


def _load_bytes(doc: Document) -> bytes:
    return get_storage().get(doc.storage_key)


def _validate(doc_id: str) -> None:
    import hashlib
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        data = _load_bytes(doc)
        if hashlib.sha256(data).hexdigest() != doc.sha256:
            raise ExtractionError("Stored file does not match its SHA-256; refusing to process.")
        if doc.mime_type == "application/pdf":
            import pymupdf
            try:
                d = pymupdf.open(stream=data, filetype="pdf")
                n = d.page_count
            except Exception:
                raise ExtractionError("Document unreadable: the PDF is damaged or truncated.")
            if d.needs_pass:
                raise ExtractionError("Document unreadable: the PDF is password protected.")
            if n == 0:
                raise ExtractionError("Document unreadable: the PDF has no pages.")
            doc.page_count = n
        else:
            from PIL import Image
            try:
                Image.open(io.BytesIO(data)).verify()
            except Exception:
                raise ExtractionError("Document unreadable: the image is damaged.")
            doc.page_count = 1


def _needs_ocr(doc: Document, data: bytes) -> bool:
    if doc.mime_type != "application/pdf":
        return True
    import pymupdf
    d = pymupdf.open(stream=data, filetype="pdf")
    n = get_settings().native_min_chars
    return any(len(p.get_text().strip()) < n for p in d)


def _extract(doc_id: str) -> None:
    s = get_settings()
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        data = _load_bytes(doc)
        firm_id, mime, client_id = doc.firm_id, doc.mime_type, doc.client_id
        need_ocr = _needs_ocr(doc, data)
    sem = _ocr_sem(firm_id) if need_ocr else None
    if sem is not None and not sem.acquire(timeout=0.2):
        raise _Yield()  # this firm already has its quota of OCR jobs running; let others go first
    t0 = time.time()
    try:
        results = extract.extract_pdf(data) if mime == "application/pdf" else extract.extract_image(data)
    finally:
        if sem is not None:
            sem.release()
    wall_ms = int((time.time() - t0) * 1000)
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        db.execute(delete(DocumentPage).where(DocumentPage.document_id == doc_id))
        db.execute(delete(DocumentWarning).where(DocumentWarning.document_id == doc_id,
                                                 DocumentWarning.kind == "NEEDS_REVIEW"))
        ocr_pages = 0
        ocr_ms_total = 0
        for p in results:
            if p.method in ("OCR", "MIXED"):
                ocr_pages += 1
                ocr_ms_total += p.ocr_ms
            db.add(DocumentPage(
                id=det_id(doc_id, "page", p.page_number), firm_id=doc.firm_id, client_id=doc.client_id,
                document_id=doc_id, page_number=p.page_number, text=structure.clean_text(p.text),
                extraction_method=p.method, confidence=p.confidence,
                lines=[{**l, "text": structure.clean_text(l["text"])} for l in p.lines], ocr_ms=p.ocr_ms or None,
                rows=[[{"text": x.text, "bbox": list(x.bbox), "conf": x.conf, "source": x.source} for x in r.segs]
                      for r in p.rows], rotation_applied=p.rotation))
            for i, r in enumerate(p.review):
                db.add(DocumentWarning(
                    id=det_id(doc_id, "review", p.page_number, i), firm_id=doc.firm_id, client_id=doc.client_id,
                    document_id=doc_id, kind="NEEDS_REVIEW", page_number=p.page_number, bbox=r["bbox"],
                    text=structure.clean_text(r["text"]), confidence=r["conf"], reason=r["reason"]))
            if p.image_png:
                get_storage().put(f"{doc.firm_id}/{doc.client_id}/{doc_id}/page_{p.page_number}.png", p.image_png)
        doc.page_count = len(results)
        doc.extraction_methods = sorted({p.method for p in results})
        doc.ocr_pages, doc.ocr_ms = ocr_pages, ocr_ms_total or None
        doc.needs_review = any(p.review for p in results)
        _event(db, doc, "EXTRACTING", "INFO", f"{len(results)} page(s): " +
               ", ".join(f"p{p.page_number}={p.method}" for p in results))


def _pages_from_db(db, doc_id: str) -> list[PageResult]:
    out = []
    for p in db.scalars(select(DocumentPage).where(DocumentPage.document_id == doc_id).order_by(DocumentPage.page_number)):
        rows = [Row([Seg(x["text"], tuple(x["bbox"]), x["conf"], x["source"]) for x in r]) for r in (p.rows or [])]
        out.append(PageResult(p.page_number, p.extraction_method, rows, p.confidence, p.rotation_applied))
    return out


def _structure(doc_id: str) -> None:
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        pages = _pages_from_db(db, doc_id)
        st = structure.structure_document(pages)
        recon = reconcile.reconcile(st) if st.doc_type in ("INVOICE", "CREDIT_NOTE") else None
        scope = dict(firm_id=doc.firm_id, client_id=doc.client_id, document_id=doc_id)
        for model in (ExtractedField, InvoiceItem, EntityRelationship):
            db.execute(delete(model).where(model.document_id == doc_id))
        db.execute(delete(DocumentWarning).where(DocumentWarning.document_id == doc_id,
                                                 DocumentWarning.kind != "NEEDS_REVIEW"))
        for i, f in enumerate(st.fields):
            db.add(ExtractedField(id=det_id(doc_id, "field", i), **scope, key=f.key, label=f.label, value=f.value,
                                  page_number=f.page, bbox=f.bbox, snippet=f.snippet, confidence=f.confidence,
                                  needs_review=f.needs_review))
        bad_rows = {r["row"] for c in (recon or {}).get("checks", []) for r in c.get("rows", [])}
        for it in st.items:
            rc = reconcile.row_check(it.quantity, it.unit_price, it.row_amount)
            db.add(InvoiceItem(
                id=det_id(doc_id, "item", it.row_index), **scope, row_index=it.row_index, page_number=it.page,
                sku=it.sku, description=it.description, hsn=it.hsn, quantity=fmt(it.quantity), unit=it.unit,
                unit_price=fmt(it.unit_price), tax_rate=it.tax_rate, taxable_amount=fmt(it.taxable_amount),
                amount=fmt(it.amount), row_check=rc, bbox=it.bbox, snippet=it.snippet, confidence=it.confidence))
            if it.row_index in bad_rows:
                db.add(DocumentWarning(
                    id=det_id(doc_id, "rowwarn", it.row_index), **scope, kind="ROW_MISMATCH", page_number=it.page,
                    bbox=it.bbox, text=it.snippet, reason=f"Row {it.row_index}: quantity x unit price does not equal "
                    f"the printed row amount (expected {fmt(it.quantity * it.unit_price)}, printed {fmt(it.row_amount)})."))
        if recon:
            for j, c in enumerate(recon["checks"]):
                if c["status"] == "MISMATCH" and not c.get("rows"):
                    e = c.get("evidence") or {}
                    msg = c.get("detail") or (f"{c['name']}: expected {c.get('expected')}, printed {c.get('printed')}"
                                              f" (difference {c.get('difference')}).")
                    db.add(DocumentWarning(id=det_id(doc_id, "reconwarn", j), **scope, kind="RECONCILIATION",
                                           page_number=e.get("page"), bbox=e.get("bbox"), text=e.get("snippet"),
                                           reason=msg))
        doc.doc_type = st.doc_type
        doc.reconciliation = recon
        doc.recon_status = recon["status"] if recon else None
        doc.summary = {k: st.val(k) for k in ("vendor", "buyer", "manufacturer", "document_number", "invoice_date",
                                              "currency", "registrant_name", "registrant_gstin", "grand_total")
                       if st.val(k)}
        _store_relations(db, doc, st)


def _store_relations(db, doc: Document, st) -> None:
    def ent(kind: str, name: str) -> str:
        norm = structure.norm_name(name) if kind != "GSTIN" else name.upper().strip()
        eid = det_id(doc.client_id, "entity", kind, norm)
        if db.get(Entity, eid) is None:
            db.add(Entity(id=eid, firm_id=doc.firm_id, client_id=doc.client_id, kind=kind, name=name.strip(), norm_name=norm))
            db.flush()
        return eid
    for i, r in enumerate(st.relations):
        a, b = ent(*r.source), ent(*r.target)
        db.add(EntityRelationship(id=det_id(doc.id, "rel", r.rel_type, a, b), firm_id=doc.firm_id, client_id=doc.client_id,
                                  document_id=doc.id, rel_type=r.rel_type, source_id=a, target_id=b,
                                  page_number=r.evidence.page, bbox=r.evidence.bbox, snippet=r.evidence.snippet))


def _structured_for_chunks(db, doc: Document) -> structure.Structured:
    """Rebuild a Structured view from stored rows so CHUNKING is independent of STRUCTURING's memory."""
    from decimal import Decimal
    st = structure.Structured(doc_type=doc.doc_type or "OTHER")
    for f in db.scalars(select(ExtractedField).where(ExtractedField.document_id == doc.id).order_by(ExtractedField.id)):
        st.fields.append(structure.FieldOut(f.key, f.value, f.label, f.page_number, f.bbox, f.snippet, f.confidence))
    for it in db.scalars(select(InvoiceItem).where(InvoiceItem.document_id == doc.id).order_by(InvoiceItem.row_index)):
        st.items.append(structure.ItemOut(it.row_index, it.page_number, it.sku, it.description, it.hsn, None, it.unit,
                                          None, it.tax_rate, None, None, it.bbox, it.snippet))
    ev = lambda f: structure.Evidence(f.page_number, f.bbox, f.snippet)  # noqa: E731
    for f in st.fields:
        e = structure.Evidence(f.page, f.bbox, f.snippet)
        if f.key in ("taxable_total", "grand_total"):
            st.totals[f.key] = (f.value, e)
        elif f.key == "tax_line":
            st.tax_lines.append((f.label or "Tax", f.value, e))
        elif f.key == "other_charge":
            st.charges.append((f.label or "Charge", f.value, e))
    return st


def _chunk(doc_id: str) -> None:
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        st = _structured_for_chunks(db, doc)
        pages = {}
        headers = {}
        for p in db.scalars(select(DocumentPage).where(DocumentPage.document_id == doc_id).order_by(DocumentPage.page_number)):
            pages[p.page_number] = [(l["text"], l["bbox"], l.get("conf")) for l in p.lines]
        # recover per-page table column headers for the rows chunks
        for p in _pages_from_db(db, doc_id):
            for r in p.rows:
                h = structure.find_header(r)
                if h:
                    headers[p.page_number] = [k for k, _ in h]
        st.table_headers = headers
        chunks = chunkmod.chunk_document(doc.doc_type or "OTHER", doc.filename, pages, st)
        db.execute(delete(Chunk).where(Chunk.document_id == doc_id))
        for i, c in enumerate(chunks):
            db.add(Chunk(id=chunkmod.chunk_id(doc_id, i), firm_id=doc.firm_id, client_id=doc.client_id, document_id=doc_id,
                         chunk_index=i, page_number=c.page, section=c.section, doc_type=doc.doc_type, kind=c.kind,
                         text=c.text, bbox=c.bbox, embedding=None, searchable=False))
        _event(db, doc, "CHUNKING", "INFO", f"{len(chunks)} chunks")


def _embed(doc_id: str) -> None:
    emb = embed.get_embedder()
    with session_scope() as db:
        rows = list(db.scalars(select(Chunk).where(Chunk.document_id == doc_id, Chunk.embedding.is_(None))
                               .order_by(Chunk.chunk_index)))
        if rows:
            vecs = emb.encode([r.text for r in rows])
            for r, v in zip(rows, vecs):
                r.embedding = embed.to_bytes(v)
        db.get(Document, doc_id).embedding_model = emb.model_id


def _index(doc_id: str) -> None:
    """Atomic publish: searchable flag, READY status and index_version bump in one commit."""
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        n = db.execute(update(Chunk).where(Chunk.document_id == doc_id).values(searchable=True)).rowcount
        if n == 0:
            raise TransientError("No chunks were produced; nothing to index.")
        doc.status, doc.completed_stage, doc.stage = DocStatus.READY, "READY", "READY"
        doc.ready_at = utcnow()
        bump_index_version(db, doc.client_id)
        _event(db, doc, "READY", "DONE", f"{n} chunks searchable")


def bump_index_version(db, client_id: str) -> None:
    """Called whenever the searchable corpus changes. The cache key embeds index_version, so older entries become\n    unreachable immediately; they are pruned by TTL/size (and kept briefly so the UI can say "index changed")."""
    db.execute(update(Client).where(Client.id == client_id).values(index_version=Client.index_version + 1))

