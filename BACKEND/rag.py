"""Question answering: authorised retrieval -> evidence selection -> (entity facts | LLM | extractive) -> citations.

Honesty rules enforced in code:
  * no evidence  => the exact string NOT_FOUND
  * LLM output must cite supplied passages, else it is discarded for the extractive answer
  * conflicting values across documents are reported per document, never merged silently
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import llm, retrieval
from .models import (Citation, DocStatus, Document, Entity, EntityRelationship, ExtractedField)
from .pipeline.structure import norm_name

NOT_FOUND = "Not found in the indexed documents."


@dataclass
class Ev:
    document_id: str
    document_name: str
    page: int
    snippet: str
    bbox: list | None
    section: str | None = None
    label: str | None = None
    highlight: str | None = None
    citation_id: str | None = None


@dataclass
class Answer:
    answer: str
    status: str  # ANSWERED | NOT_FOUND | CONFLICT
    mode: str  # structured | llm | extractive | none
    evidence: list[Ev] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    groups: list[dict] = field(default_factory=list)  # for conflicts: [{label, value, evidence:[...]}]


INTENTS = [
    ("gstin_manufacturer", re.compile(r"(gstin|gst number|gst registration|registration number).*manufactur|manufactur.*(gstin|gst number|gst registration)", re.I)),
    ("gstin_seller", re.compile(r"(gstin|gst number).*(seller|supplier|vendor)|(seller|supplier|vendor).*(gstin|gst number)", re.I)),
    ("gstin_buyer", re.compile(r"(gstin|gst number).*(buyer|customer)|(buyer|customer).*(gstin|gst number)", re.I)),
    ("original_invoice", re.compile(r"original invoice|credit note.*(refer|against|relat|link)|(refer|against).*credit note|which invoice", re.I)),
    ("manufacturer", re.compile(r"manufactur|\bmaker\b|made by", re.I)),
    ("seller", re.compile(r"\bseller\b|\bsupplier\b|\bvendor\b|sold by|who sold|who issued|issued by", re.I)),
    ("buyer", re.compile(r"\bbuyer\b|bill(ed)? to|\bcustomer\b|who bought|who was billed", re.I)),
    ("grand_total", re.compile(r"grand total|total payable|amount due|invoice total|total amount|how much.*(due|payable|total)", re.I)),
    ("taxable_total", re.compile(r"taxable (total|value|amount)", re.I)),
    ("invoice_date", re.compile(r"(invoice|document|issue) date|what date|date of (the )?invoice|dated", re.I)),
]
INTENT_FIELDS = {
    "manufacturer": ["manufacturer"], "seller": ["vendor"], "buyer": ["buyer"], "grand_total": ["grand_total"],
    "taxable_total": ["taxable_total"], "invoice_date": ["invoice_date"], "original_invoice": ["original_invoice_reference"],
    "gstin_seller": ["vendor_gstin"], "gstin_buyer": ["buyer_gstin"],
}
INTENT_LABEL = {"manufacturer": "Manufacturer", "seller": "Seller", "buyer": "Buyer", "grand_total": "Printed grand total",
                "taxable_total": "Printed taxable total", "invoice_date": "Date", "original_invoice": "Original invoice referenced",
                "gstin_seller": "Seller GSTIN", "gstin_buyer": "Buyer GSTIN"}


def detect_intent(q: str) -> str | None:
    if re.search(r"\b(clause|section|agreement|deadline|within|days|penalt|remedy|terms?)\b", q, re.I) and \
            not re.search(r"manufactur|gstin|seller|buyer", q, re.I):
        return None
    for name, rx in INTENTS:
        if rx.search(q):
            return name
    return None


def _scope_docs(db: Session, firm_id, client_id, document_ids, question) -> list[Document]:
    q = select(Document).where(Document.firm_id == firm_id, Document.client_id == client_id,
                                Document.status == DocStatus.READY)
    if document_ids:
        q = q.where(Document.id.in_(document_ids))
    docs = list(db.scalars(q))
    ids = [i for i in retrieval.ID_RE.findall(question) if re.search(r"\d", i)]
    if ids:
        narrowed = [d for d in docs if any(
            i.lower() == (d.summary or {}).get("document_number", "").lower() or i.lower() in d.filename.lower() for i in ids)]
        docs = narrowed  # an identifier that matches nothing => no documents => NOT_FOUND
    return docs


def _field_ev(f: ExtractedField, d: Document, label=None) -> Ev:
    return Ev(d.id, d.filename, f.page_number or 1, f.snippet or f.value or "", f.bbox, None, label or f.label, f.value)


def entity_answer(db: Session, firm_id: str, client_id: str, intent: str, docs: list[Document]) -> Answer | None:
    if not docs:
        return Answer(NOT_FOUND, "NOT_FOUND", "none")
    by_id = {d.id: d for d in docs}
    if intent == "gstin_manufacturer":
        return _gstin_of_manufacturer(db, firm_id, client_id, docs)
    keys = INTENT_FIELDS[intent]
    fields = list(db.scalars(select(ExtractedField).where(
        ExtractedField.firm_id == firm_id, ExtractedField.client_id == client_id,
        ExtractedField.document_id.in_(list(by_id)), ExtractedField.key.in_(keys)).order_by(ExtractedField.document_id, ExtractedField.id)))
    fields = [f for f in fields if f.value]
    if not fields:
        return Answer(NOT_FOUND, "NOT_FOUND", "none")
    label = INTENT_LABEL[intent]
    groups: dict[str, list] = {}
    for f in fields:
        groups.setdefault(norm_name(f.value) or f.value, []).append(f)
    seen_docs = set()
    if len(groups) == 1:
        val = fields[0].value
        evs = []
        for f in fields:
            if f.document_id not in seen_docs:
                seen_docs.add(f.document_id)
                evs.append(_field_ev(f, by_id[f.document_id], label))
        n = len(evs)
        suffix = f" (stated in {n} documents)" if n > 1 else ""
        return Answer(f"{label}: {val}{suffix}.", "ANSWERED", "structured", evs[:6])
    # different values across documents: never pick one silently
    parts, glist, evs = [], [], []
    for _, fs in groups.items():
        e = []
        for f in fs:
            if f.document_id not in {x.document_id for x in e}:
                e.append(_field_ev(f, by_id[f.document_id], label))
        glist.append({"value": fs[0].value, "documents": [x.document_name for x in e], "evidence": e})
        parts.append(f"{', '.join(x.document_name for x in e[:3])} says {fs[0].value}")
        evs.extend(e[:2])
    return Answer(f"{label} differs between documents: " + "; ".join(parts) + ".", "CONFLICT", "structured", evs[:8],
                  ["Values are reported per document; no single value was chosen."], glist)


def _gstin_of_manufacturer(db, firm_id, client_id, docs) -> Answer:
    by_id = {d.id: d for d in docs}
    mf = list(db.scalars(select(ExtractedField).where(
        ExtractedField.firm_id == firm_id, ExtractedField.client_id == client_id,
        ExtractedField.document_id.in_(list(by_id)), ExtractedField.key == "manufacturer")))
    mf = [f for f in mf if f.value]
    if not mf:
        return Answer(NOT_FOUND, "NOT_FOUND", "none")
    lines, evs, missing, seen = [], [], [], set()
    for f in mf:
        key = norm_name(f.value)
        if key in seen:
            continue
        seen.add(key)
        rel = None
        ent = db.scalars(select(Entity).where(Entity.client_id == client_id, Entity.firm_id == firm_id,
                                              Entity.kind == "COMPANY", Entity.norm_name == key)).first()
        if ent:
            rels = db.scalars(select(EntityRelationship).where(
                EntityRelationship.firm_id == firm_id, EntityRelationship.client_id == client_id,
                EntityRelationship.rel_type == "REGISTERED_AS", EntityRelationship.source_id == ent.id,
                EntityRelationship.document_id.in_(list(by_id)))).all()
            rel = rels[0] if rels else None
        evs.append(_field_ev(f, by_id[f.document_id], "Manufacturer"))
        if rel:
            g = db.get(Entity, rel.target_id)
            d = by_id[rel.document_id]
            lines.append(f"The manufacturer is {f.value}; its registered GSTIN is {g.name}.")
            evs.append(Ev(d.id, d.filename, rel.page_number or 1, rel.snippet or g.name, rel.bbox, None, "GSTIN", g.name))
        else:
            missing.append(f.value)
            lines.append(f"The manufacturer is {f.value}; its GSTIN is not found in the indexed documents "
                         "(other parties' GSTINs are not substituted).")
    return Answer(" ".join(lines), "ANSWERED", "structured", evs[:8])


# ------------------------------------------------------------------ passage path

def _sentences(text: str) -> list[str]:
    text = re.sub(r"^\[[^\]]*\]\n", "", text)
    lines = text.split("\n")
    out, buf = [], ""
    for ln in lines:  # prose lines wrap mid-sentence; table rows ("a | b") stand alone
        if " | " in ln:
            if buf:
                out.append(buf)
                buf = ""
            out.append(ln)
        elif buf and ln[:1].islower():  # wrapped continuation of a prose sentence
            buf = buf + " " + ln.strip()
        else:
            if buf:
                out.append(buf)
            buf = ln.strip()
    if buf:
        out.append(buf)
    parts = []
    for chunk in out:
        parts.extend(re.split(r"(?<=[.!?])\s+", chunk) if " | " not in chunk else [chunk])
    return [p.strip() for p in parts if len(p.strip()) > 20]


def extractive_answer(question: str, passages: list[retrieval.Passage]) -> tuple[str, list[retrieval.Passage], list[str]]:
    q_terms = set(retrieval.content_terms(question))
    best: list[tuple[float, str, retrieval.Passage]] = []
    for rank, p in enumerate(passages[:3]):
        for s in _sentences(p.text):
            st = set(retrieval.tokens(s))
            ov = len(q_terms & st) / (len(q_terms) or 1)
            if ov > 0:
                best.append((ov - 0.03 * rank, s, p))
    best.sort(key=lambda t: -t[0])
    chosen, used, seen = [], [], set()
    for sc, s, p in best[:2]:
        if s not in seen and (not chosen or sc >= 0.6 * best[0][0]):
            chosen.append(s)
            used.append(p)
            seen.add(s)
    if not chosen:
        return "", [], []
    uniq = []
    for p in used:
        if p not in uniq:
            uniq.append(p)
    return " ".join(chosen), uniq, chosen


def passage_answer(question: str, res: retrieval.RetrievalResult) -> Answer:
    ev = res.evidence
    if not ev:
        return Answer(NOT_FOUND, "NOT_FOUND", "none")
    provider = llm.get_provider()
    if provider:
        try:
            out = provider.synthesize(question, [f"{p.document_name} - page {p.page}" + (f" - {p.section}" if p.section else "")
                                                 + "\n" + p.text for p in ev])
            cited = {n for c in out.get("claims", []) for n in c.get("passages", [])}
            if not out.get("found"):
                return Answer(NOT_FOUND, "NOT_FOUND", "llm")
            if cited and cited <= set(range(1, len(ev) + 1)) and out.get("answer"):
                used = [ev[i - 1] for i in sorted(cited)]
                return Answer(out["answer"], "CONFLICT" if out.get("conflict") else "ANSWERED", "llm",
                              [_pev(p) for p in used])
        except llm.LLMUnavailable as e:
            note = f"LLM unavailable ({e}); showing extractive answer."
            ans = _extractive(question, ev)
            ans.notes.append(note)
            return ans
    return _extractive(question, ev)


def _pev(p: retrieval.Passage, hl: str | None = None) -> Ev:
    return Ev(p.document_id, p.document_name, p.page, p.text[:900], p.bbox, p.section, None, hl)


def _extractive(question: str, ev: list[retrieval.Passage]) -> Answer:
    ans, used, sents = extractive_answer(question, ev)
    if not ans:
        return Answer(NOT_FOUND, "NOT_FOUND", "none")
    notes = []
    for p in ev:
        if re.search(r"\b(amends|supersedes|replaces|as amended)\b", p.text, re.I):
            notes.append(f"{p.document_name} (page {p.page}) mentions an amendment or replacement; read it with the answer.")
    evs = [_pev(p, next((s for s in sents if s in p.text), None)) for p in used]
    return Answer(ans, "ANSWERED", "extractive", evs, notes)


def answer_question(db: Session, firm_id: str, client_id: str, question: str, document_ids: list[str] | None = None) -> tuple[Answer, dict]:
    t0 = time.time()
    intent = detect_intent(question)
    if intent:
        docs = _scope_docs(db, firm_id, client_id, document_ids, question)
        ans = entity_answer(db, firm_id, client_id, intent, docs)
        if ans is not None:
            # still run (and cache) retrieval so the audit panel reflects what was searched
            res = retrieval.retrieve(db, firm_id, client_id, question, document_ids)
            return ans, _audit(res, len(ans.evidence), t0, intent)
    res = retrieval.retrieve(db, firm_id, client_id, question, document_ids)
    ans = passage_answer(question, res)
    return ans, _audit(res, len(ans.evidence), t0, None)


def _audit(res: retrieval.RetrievalResult, used: int, t0: float, intent: str | None) -> dict:
    return {"documents_searched": res.documents_searched, "candidate_passages": res.candidate_count,
            "considered": len(res.candidates), "evidence_used": used, "retrieval": res.cache,
            "reason": res.reason, "index_version": res.index_version, "intent": intent,
            "latency_ms": int((time.time() - t0) * 1000)}


def persist_citations(db: Session, firm_id: str, client_id: str, evs: list[Ev]) -> None:
    for e in evs:
        c = Citation(firm_id=firm_id, client_id=client_id, document_id=e.document_id, page_number=e.page,
                     section=e.section, bbox=e.bbox, snippet=e.snippet[:2000],
                     source_kind="field" if e.label else "chunk")
        db.add(c)
        db.flush()
        e.citation_id = c.id
