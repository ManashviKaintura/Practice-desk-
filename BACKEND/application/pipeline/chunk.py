"""Structure-aware chunking. Chunks follow clauses, table blocks and invoice logic instead of fixed windows."""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from .extract import union
from .structure import Structured, clean_text

MAX_CHARS = 1500
ROWS_PER_CHUNK = 8
Line = tuple[str, list, float | None]  # text, bbox, conf


@dataclass
class ChunkOut:
    page: int
    section: str | None
    kind: str
    text: str
    bbox: list | None


def chunk_id(document_id: str, index: int) -> str:
    return str(uuid.uuid5(uuid.UUID(document_id), f"chunk:{index}"))


CLAUSE_RE = re.compile(r"^\s*(\d{1,3}(?:\.\d{1,3})+)\s+([A-Z].{2,90})$")
SECTION_RE = re.compile(r"^\s*(\d{1,3})[.)]\s+([A-Z].{2,90})$")
HEADING_RE = re.compile(r"^(?:ARTICLE|SECTION|CLAUSE|SCHEDULE|ANNEX(?:URE)?)\s+[\dIVX]+[.:)]?\s*.*$", re.I)


def _bbox(lines: list[Line]) -> list | None:
    bs = [tuple(l[1]) for l in lines if l[1]]
    return list(union(bs)) if bs else None


def chunk_document(doc_type: str, filename: str, pages: dict[int, list[Line]], st: Structured) -> list[ChunkOut]:
    out: list[ChunkOut] = []
    fields = _field_chunk(doc_type, filename, st)
    if fields:
        out.append(fields)
    if doc_type in ("INVOICE", "CREDIT_NOTE"):
        out.extend(_invoice_chunks(pages, st))
    elif doc_type == "AGREEMENT":
        out.extend(_clause_chunks(pages, filename))
    else:
        out.extend(_generic_chunks(pages))
    return out


def _field_chunk(doc_type: str, filename: str, st: Structured) -> ChunkOut | None:
    """One chunk of explicit, role-labelled facts. Roles come from labels/sections, never from proximity."""
    names = {"document_number": "Document number", "invoice_date": "Date", "currency": "Currency",
             "vendor": "Seller (supplier)", "vendor_gstin": "Seller GSTIN", "buyer": "Buyer (bill to)",
             "buyer_gstin": "Buyer GSTIN", "ship_to_name": "Ship to (consignee)", "manufacturer": "Manufacturer",
             "registrant_name": "GST registrant (legal name)", "trade_name": "Trade name",
             "registrant_gstin": "Registrant GSTIN", "po_reference": "PO / purchase reference",
             "original_invoice_reference": "Original invoice referenced", "effective_date": "Effective from",
             "taxable_total": "Printed taxable total", "tax_total": "Printed tax total", "grand_total": "Printed grand total"}
    lines, first = [f"Document: {filename} ({doc_type.replace('_', ' ').title()})"], None
    for key, label in names.items():
        f = st.get(key)
        if f:
            lines.append(f"{label}: {f.value}")
            first = first or f
    other = [f for f in st.fields if f.key.startswith("other.") and f.value][:12]
    for f in other:
        lines.append(f"{f.label or f.key[6:]}: {f.value}")
        first = first or f
    if len(lines) == 1:
        return None
    return ChunkOut(first.page if first and first.page else 1, "Document facts", "fields", "\n".join(lines),
                    first.bbox if first else None)


def _invoice_chunks(pages: dict[int, list[Line]], st: Structured) -> list[ChunkOut]:
    out: list[ChunkOut] = []
    by_page: dict[int, list] = {}
    for it in st.items:
        by_page.setdefault(it.page, []).append(it)
    for pg, items in by_page.items():
        header = " | ".join(h.replace("_", " ") for h in st.table_headers.get(pg, []))
        for i in range(0, len(items), ROWS_PER_CHUNK):
            grp = items[i:i + ROWS_PER_CHUNK]
            body = "\n".join(clean_text(g.snippet or "") for g in grp)
            out.append(ChunkOut(pg, f"Line items {grp[0].row_index}-{grp[-1].row_index}", "rows",
                                f"Line items table (columns: {header})\n{body}",
                                list(union([tuple(g.bbox) for g in grp if g.bbox])) if any(g.bbox for g in grp) else None))
    tl = [(k, v) for k, v in st.totals.items()] + [("tax", (v, e)) for _, v, e in st.tax_lines]
    if tl or st.charges:
        txt = ["Printed totals"]
        evs = []
        for k, (v, e) in st.totals.items():
            txt.append(f"{k.replace('_', ' ')}: {v}")
            evs.append(e)
        for lab, v, e in st.tax_lines:
            txt.append(f"{lab}: {v}")
            evs.append(e)
        for lab, v, e in st.charges:
            txt.append(f"{lab}: {v}")
            evs.append(e)
        evs = [e for e in evs if e and e.bbox]
        out.append(ChunkOut(evs[-1].page if evs else 1, "Totals", "totals", "\n".join(txt),
                            list(union([tuple(e.bbox) for e in evs[-1:]])) if evs else None))
    # remaining prose (notes, terms) that is not a table row
    row_snips = {clean_text(g.snippet or "") for g in st.items}
    for pg, lines in pages.items():
        prose = [l for l in lines if clean_text(l[0]) not in row_snips and len(l[0]) > 25 and " | " not in l[0]]
        if prose:
            for i in range(0, len(prose), 6):
                g = prose[i:i + 6]
                out.append(ChunkOut(pg, "Notes", "text", "\n".join(clean_text(l[0]) for l in g), _bbox(g)))
    return out


def _clause_chunks(pages: dict[int, list[Line]], filename: str) -> list[ChunkOut]:
    """Clause-level chunks: each numbered clause (1.2, 14.2 ...) becomes its own chunk with its heading path."""
    out: list[ChunkOut] = []
    section = None
    clause = None
    buf: list[Line] = []
    start_page = 1

    def flush():
        nonlocal buf
        if not buf:
            return
        path = " > ".join(x for x in (section, clause) if x)
        body = [clean_text(l[0]) for l in buf]
        text_parts, cur = [], []
        for ln in body:
            cur.append(ln)
            if sum(len(x) for x in cur) > MAX_CHARS:
                text_parts.append(cur)
                cur = []
        if cur:
            text_parts.append(cur)
        idx = 0
        for part in text_parts:
            n = len(part)
            seg = buf[idx:idx + n]
            idx += n
            out.append(ChunkOut(start_page, path or None, "clause", (f"[{path}]\n" if path else "") + "\n".join(part), _bbox(seg)))
        buf = []

    for pg in sorted(pages):
        for ln in pages[pg]:
            t = clean_text(ln[0]).strip()
            if re.match(r"^(Page \d+ of \d+|FICTIONAL QA SAMPLE.*)$", t) or t.startswith("Vendor Service Agreement") and len(t) < 40:
                continue
            m_clause, m_sec = CLAUSE_RE.match(t), SECTION_RE.match(t)
            if m_sec and not m_clause:
                flush()
                section = f"{m_sec.group(1)}. {m_sec.group(2)}"
                clause, start_page = None, pg
                continue
            if m_clause:
                flush()
                clause = f"{m_clause.group(1)} {m_clause.group(2)}"
                start_page = pg
                continue
            if not buf:
                start_page = pg
            buf.append((t, ln[1], ln[2]))
    flush()
    return out


def _generic_chunks(pages: dict[int, list[Line]]) -> list[ChunkOut]:
    out: list[ChunkOut] = []
    for pg in sorted(pages):
        lines = pages[pg]
        section = None
        i = 0
        while i < len(lines):
            t = clean_text(lines[i][0])
            if " | " in t:  # table block: keep header with its rows
                j = i
                while j < len(lines) and " | " in lines[j][0]:
                    j += 1
                block = lines[i:j]
                header = clean_text(block[0][0])
                rows = block[1:] or block
                for k in range(0, len(rows), ROWS_PER_CHUNK):
                    grp = rows[k:k + ROWS_PER_CHUNK]
                    body = "\n".join(clean_text(l[0]) for l in grp)
                    out.append(ChunkOut(pg, section, "rows", f"Table (columns: {header})\n{body}" if block[1:] else body,
                                        _bbox(grp)))
                i = j
                continue
            letters = [c for c in t if c.isalpha()]
            if letters and t.isupper() and len(t) < 60:
                section = t.title()
                i += 1
                continue
            grp, size = [], 0
            while i < len(lines) and " | " not in lines[i][0] and not (lines[i][0].isupper() and len(lines[i][0]) < 60) \
                    and size < 900:
                grp.append(lines[i])
                size += len(lines[i][0])
                i += 1
            if grp:
                out.append(ChunkOut(pg, section, "text", "\n".join(clean_text(l[0]) for l in grp), _bbox(grp)))
    return out
