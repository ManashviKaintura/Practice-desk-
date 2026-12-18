"""Layout-agnostic structured extraction.

Nothing here knows a vendor, a template or a fixture. It uses (a) label vocabularies, (b) the geometry of
text cells (columns are recovered from the header row's x-positions), and (c) section headings that own
the cells below them. Values that are not found stay None - they are never defaulted to zero.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from ..config import get_settings
from .extract import PageResult, Row, Seg
from .numbers import find_amount, find_date, fmt, parse_decimal

GSTIN_RE = re.compile(r"\b\d{2}[A-Z0-9]{10}\d[A-Z0-9][A-Z0-9]\b")
SAMPLE_GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{3,5}[A-Z0-9]{4,9}[A-Z0-9]{2,4}\b")


def compact(s: str) -> str:
    return re.sub(r"[^a-z0-9/%]", "", s.lower())


def clean_text(s: str) -> str:
    s = re.sub(r"(?<=\w)\ufffd(?=\w)", "'", s)
    return s.replace("\ufffd", '"')


# ------------------------------------------------------------------ outputs


@dataclass
class FieldOut:
    key: str
    value: str | None
    label: str | None = None
    page: int | None = None
    bbox: list | None = None
    snippet: str | None = None
    confidence: float | None = None
    needs_review: bool = False


@dataclass
class ItemOut:
    row_index: int
    page: int
    sku: str | None = None
    description: str | None = None
    hsn: str | None = None
    quantity: Decimal | None = None
    unit: str | None = None
    unit_price: Decimal | None = None
    tax_rate: str | None = None
    taxable_amount: Decimal | None = None
    amount: Decimal | None = None
    bbox: list | None = None
    snippet: str | None = None
    confidence: float | None = None

    @property
    def row_amount(self) -> Decimal | None:
        return self.taxable_amount if self.taxable_amount is not None else self.amount


@dataclass
class Evidence:
    page: int | None = None
    bbox: list | None = None
    snippet: str | None = None


@dataclass
class RelOut:
    rel_type: str  # SOLD_BY | BILLED_TO | MANUFACTURED_BY | REGISTERED_AS | REFERENCES
    source: tuple[str, str]  # (entity kind, name)
    target: tuple[str, str]
    evidence: Evidence


@dataclass
class Structured:
    doc_type: str = "OTHER"
    fields: list[FieldOut] = field(default_factory=list)
    items: list[ItemOut] = field(default_factory=list)
    totals: dict = field(default_factory=dict)  # key -> (Decimal, Evidence)
    tax_lines: list[tuple[str, Decimal, Evidence]] = field(default_factory=list)
    charges: list[tuple[str, Decimal, Evidence]] = field(default_factory=list)
    relations: list[RelOut] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    table_headers: dict = field(default_factory=dict)

    def get(self, key: str) -> FieldOut | None:
        for f in self.fields:
            if f.key == key and f.value:
                return f
        return None

    def val(self, key: str) -> str | None:
        f = self.get(key)
        return f.value if f else None


# ------------------------------------------------------------------ document type

def detect_doc_type(pages: list[PageResult], has_items: bool) -> str:
    head = " ".join(compact(r.text) for r in pages[0].rows[:5]) if pages and pages[0].rows else ""
    alltext = " ".join(compact(r.text) for p in pages for r in p.rows)
    if "creditnote" in head or "debitnote" in head:
        return "CREDIT_NOTE"
    if "registration" in head and ("gstin" in alltext or "gstin" in alltext.replace("gstin", "gstin")):
        return "GST_REGISTRATION"
    if "invoice" in head:
        return "INVOICE"
    if "agreement" in head or "contractof" in head:
        return "AGREEMENT"
    if "notice" in head:
        return "NOTICE"
    if "register" in head or alltext.count("register") >= 2 or "receivinglog" in alltext:
        return "REGISTER"
    if has_items and ("invoice" in alltext or "taxable" in alltext):
        return "INVOICE"
    if "agreement" in alltext[:4000]:
        return "AGREEMENT"
    return "OTHER"


# ------------------------------------------------------------------ labels

LABELS: list[tuple[str, str]] = [
    # (compact label, canonical key)
    ("legalname", "party_name"), ("legalnameofbusiness", "party_name"), ("name", "party_name"),
    ("tradename", "trade_name"),
    ("supplier", "vendor"), ("seller", "vendor"), ("soldby", "vendor"), ("vendor", "vendor"), ("billedfrom", "vendor"),
    ("buyer", "buyer"), ("billto", "buyer"), ("billedto", "buyer"), ("customer", "buyer"), ("soldto", "buyer"),
    ("shipto", "ship_to"), ("consignee", "ship_to"), ("deliverto", "ship_to"),
    ("manufacturer", "manufacturer"), ("manufacturedby", "manufacturer"),
    ("gstinsample", "gstin"), ("gstin", "gstin"), ("gstinno", "gstin"), ("gstnumber", "gstin"), ("gstin/uin", "gstin"),
    ("gstregistrationnumber", "gstin"), ("gstregistrationno", "gstin"),
    ("documentno", "document_number"), ("documentnumber", "document_number"), ("invoiceno", "document_number"),
    ("invoicenumber", "document_number"), ("creditnoteno", "document_number"), ("creditnotenumber", "document_number"),
    ("billno", "document_number"), ("invoice#", "document_number"),
    ("date", "invoice_date"), ("invoicedate", "invoice_date"), ("documentdate", "invoice_date"),
    ("dateofissue", "invoice_date"), ("issuedate", "invoice_date"), ("dated", "invoice_date"),
    ("currency", "currency"),
    ("poreference", "po_reference"), ("purchasereference", "po_reference"), ("purchaseorder", "po_reference"),
    ("pono", "po_reference"), ("po", "po_reference"), ("porefno", "po_reference"),
    ("po/originalinvoice", "po_or_original"), ("originalinvoice", "original_invoice"),
    ("originalinvoiceno", "original_invoice"), ("againstinvoice", "original_invoice"),
    ("referenceinvoice", "original_invoice"),
    ("effectivefrom", "effective_date"), ("accountsreference", "accounts_reference"), ("accountsref", "accounts_reference"),
]
LABELS.sort(key=lambda t: -len(t[0]))
LABEL_MAP = dict(LABELS)

SECTION_ROLES = [
    (("supplier", "billedfrom", "seller", "soldby", "vendor"), "seller"),
    (("buyer", "billto", "billedto", "customer", "soldto"), "buyer"),
    (("consignee", "shipto", "deliverto"), "ship"),
    (("registrantprofile", "registrant", "registered"), "registrant"),
    (("reference", "dispatch"), "ref"),
]


COLONLESS_OK = re.compile(r"reference|ref$|number|no$|date|invoiceno|documentno")


def split_label(text: str)-> tuple[str, str] | None:
    """'Legal name: X' -> ('legalname', 'X'). Also accepts colon-less 'Purchase reference JT-18'."""
    if ":" in text:
        lab, val = text.split(":", 1)
        c = compact(lab)
        if c and len(lab) <= 40:
            return c, val.strip()
        return None
    c_full = compact(text)
    for lab in sorted(LABEL_MAP, key=len, reverse=True):
        if len(lab) >= 6 and c_full.startswith(lab) and len(c_full) > len(lab) and COLONLESS_OK.search(lab):
            # consume characters of text matching the label
            n, i = 0, 0
            while i < len(text) and n < len(lab):
                if re.match(r"[a-zA-Z0-9/%#]", text[i]):
                    n += 1
                i += 1
            rest = text[i:].strip(" :-")
            if rest:
                return lab, rest
    return None


def section_role(text: str) -> str | None:
    if ":" in text or len(text) > 45:
        return None
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 3 or sum(c.isupper() for c in letters) / len(letters) < 0.7:
        return None
    c = compact(text)
    for words, role in SECTION_ROLES:
        if any(w in c for w in words):
            return role
    return "other"


def is_value_like(text: str) -> bool:
    return not text.endswith(":") and bool(re.search(r"[A-Za-z]", text))


# ------------------------------------------------------------------ table columns

COLUMN_WORDS = [
    ("unit_price", ("unitprice", "rate", "price", "unitrate", "rateinr", "rate(inr)", "priceperunit")),
    ("qty", ("qty/uom", "qty", "quantity", "qtyuom", "qty.")),
    ("sku", ("sku", "itemcode", "partno", "code", "item#", "articleno")),
    ("hsn", ("hsn", "hsncode", "hsn/sac", "sac")),
    ("tax_rate", ("gst", "gst%", "tax", "taxrate", "igst%", "tax%", "vat")),
    ("taxable", ("taxableinr", "taxable", "taxablevalue", "taxableamount")),
    ("amount", ("amountinr", "amount", "linetotal", "total", "lineamount", "value")),
    ("unit", ("uom", "unit")),
    ("description", ("descriptionofgoods", "description", "item", "particulars", "details", "product", "goods")),
]


def classify_header(text: str) -> str | None:
    c = compact(text)
    for key, words in COLUMN_WORDS:
        if c in words or any(c.startswith(w) and len(c) <= len(w) + 4 for w in words if len(w) >= 3):
            return key
    return None


def find_header(row: Row) -> list[tuple[str, Seg]] | None:
    cols = [(classify_header(s.text), s) for s in row.segs]
    kinds = [k for k, _ in cols if k]
    if len(kinds) >= 3 and len(set(kinds)) == len(kinds) and ("description" in kinds or "sku" in kinds) \
            and any(k in kinds for k in ("amount", "taxable", "unit_price", "qty")) and len(kinds) >= len(row.segs) - 1:
        return [(k, s) for k, s in cols if k]
    return None


STOP_ROW = ("pagesubtotal", "subtotal", "nettaxable", "taxandsettlement", "grandtotal", "total", "amountdue",
            "dispatchnotes", "controlcopy", "printedtotal", "taxsummary", "handling", "freight")


def assign_columns(row: Row, header: list[tuple[str, Seg]]) -> dict[str, list[Seg]]:
    spans = []
    for i, (k, s) in enumerate(header):
        x0 = s.bbox[0] - 0.012
        x1 = header[i + 1][1].bbox[0] - 0.006 if i + 1 < len(header) else 1.0
        spans.append((k, x0, x1))
    out: dict[str, list[Seg]] = {}
    for seg in row.segs:
        best, best_ov = None, 0.0
        for k, x0, x1 in spans:
            ov = min(seg.bbox[2], x1) - max(seg.bbox[0], x0)
            if ov > best_ov:
                best, best_ov = k, ov
        if best:
            out.setdefault(best, []).append(seg)
    return out


QTY_RE = re.compile(r"^(-?[\d,]*\.?\d+)\s*([A-Za-z]{1,8}\.?)?$")


def parse_items(pages: list[PageResult], st: Structured) -> tuple[list[ItemOut], set[int]]:
    items: list[ItemOut] = []
    consumed: set[tuple[int, int]] = set()
    thr = get_settings().ocr_review_threshold
    idx = 0
    for p in pages:
        header = None
        prev: ItemOut | None = None
        prev_y = 0.0
        for ri, row in enumerate(p.rows):
            h = find_header(row)
            if h:
                header = h
                prev = None
                consumed.add((p.page_number, ri))
                st.table_headers[p.page_number] = [k for k, _ in h]
                continue
            if header is None:
                continue
            first = compact(row.segs[0].text) if row.segs else ""
            if any(first.startswith(s) for s in STOP_ROW) and not re.match(r"^[a-z]{2,5}-?\d", first):
                header = None
                continue
            cols = assign_columns(row, header)
            txt = {k: clean_text(" ".join(s.text for s in v)).strip() for k, v in cols.items()}
            numeric = any(parse_decimal(txt.get(k)) is not None for k in ("unit_price", "taxable", "amount")) or \
                (txt.get("qty") and QTY_RE.match(txt["qty"]) is not None)
            if not numeric:
                if prev is not None and set(txt) <= {"description"} and txt.get("description") and \
                        row.y - prev_y <= 0.03:
                    prev.description = (prev.description or "") + " " + txt["description"]
                    consumed.add((p.page_number, ri))
                    continue
                header = None if first and re.match(r"^[a-z ]*$", first) and len(row.segs) == 1 and \
                    section_role(row.segs[0].text) else header
                continue
            if "description" not in txt and "sku" not in txt:
                continue
            idx += 1
            qty, unit = None, None
            if txt.get("qty"):
                m = QTY_RE.match(txt["qty"].replace(" ", "") if re.search(r"\d\s+\d", txt["qty"]) is None else txt["qty"])
                if m:
                    qty = parse_decimal(m.group(1))
                    unit = m.group(2)
            if txt.get("unit"):
                unit = txt["unit"]
            confs = [s.conf for s in row.segs if s.conf is not None]
            item = ItemOut(
                row_index=idx, page=p.page_number, sku=txt.get("sku"), description=txt.get("description"),
                hsn=txt.get("hsn"), quantity=qty, unit=unit, unit_price=parse_decimal(txt.get("unit_price")),
                tax_rate=txt.get("tax_rate") if txt.get("tax_rate") and re.search(r"\d", txt["tax_rate"]) else None,
                taxable_amount=parse_decimal(txt.get("taxable")), amount=parse_decimal(txt.get("amount")),
                bbox=list(row.bbox), snippet=clean_text(" | ".join(s.text for s in row.segs)),
                confidence=round(min(confs), 3) if confs else None)
            items.append(item)
            consumed.add((p.page_number, ri))
            prev, prev_y = item, row.y
            if item.confidence is not None and item.confidence < thr:
                st.warnings.append({"kind": "NEEDS_REVIEW", "page": p.page_number, "bbox": item.bbox,
                                    "text": item.snippet, "confidence": item.confidence,
                                    "reason": f"Row {idx} was read with low OCR confidence ({item.confidence:.0%})."})
    return items, consumed  # type: ignore[return-value]


# ------------------------------------------------------------------ totals

TAXABLE_LABELS = ("nettaxable", "taxablevalue", "taxabletotal", "totaltaxable", "taxableamount", "subtotal",
                  "netamount", "totalbeforetax", "amountbeforetax")
GRAND_LABELS = ("amountdue", "grandtotal", "totalamount", "invoicetotal", "totalpayable", "printedtotal",
                "netpayable", "totalinvoicevalue", "balancedue", "total", "creditnotetotal", "totalcredit")
TAX_LABELS = ("igst", "cgst", "sgst", "utgst", "gst", "tax", "vat", "cess")
CHARGE_LABELS = ("handling", "freight", "shipping", "carriage", "packing", "roundoff", "rounding", "discount",
                 "othercharges", "delivery", "insurance")


def parse_totals(pages: list[PageResult], consumed: set, st: Structured) -> None:
    for p in pages:
        rows = p.rows
        for ri, row in enumerate(rows):
            if (p.page_number, ri) in consumed:
                continue
            label_text, value, vseg = None, None, None
            segs = row.segs
            if len(segs) >= 2 and parse_decimal(re.sub(r"^[A-Za-z]{3}\s*", "", segs[-1].text)) is not None \
                    and parse_decimal(segs[-1].text.replace("INR", "").strip()) is not None:
                label_text, value, vseg = " ".join(s.text for s in segs[:-1]), parse_decimal(
                    segs[-1].text.replace("INR", "").strip()), segs[-1]
            elif len(segs) == 1 and ":" in segs[0].text:
                lt, _, rest = segs[0].text.partition(":")
                v = find_amount(rest) if re.search(r"\d", rest) and not re.search(r"[A-Za-z]{4,}", re.sub(r"INR", "", rest)) else None
                if v is not None:
                    label_text, value, vseg = lt, v, segs[0]
            elif len(segs) >= 2 and ":" in segs[0].text:
                lt, _, rest = segs[0].text.partition(":")
                v = parse_decimal(re.sub(r"^(INR|Rs\.?|â‚¹)\s*", "", rest.strip())) if rest.strip() else None
                if v is None and len(segs) == 2:
                    v = parse_decimal(re.sub(r"^(INR|Rs\.?|â‚¹)\s*", "", segs[1].text))
                    vseg = segs[1]
                if v is not None:
                    label_text, value, vseg = lt, v, vseg or segs[0]
            elif len(segs) == 1 and ri + 1 < len(rows) and rows[ri + 1].segs and \
                    parse_decimal(rows[ri + 1].segs[0].text) is not None and len(rows[ri + 1].segs) == 1 \
                    and re.search(r"[A-Za-z]{3,}", segs[0].text):
                label_text, value, vseg = segs[0].text, parse_decimal(rows[ri + 1].segs[0].text), rows[ri + 1].segs[0]
            if value is None or label_text is None:
                continue
            c = compact(label_text)
            ev = Evidence(p.page_number, list(row.bbox), clean_text(row.text))
            if "page" in c and ("subtotal" in c or "total" in c):
                continue
            if any(c.startswith(x) or c == x for x in CHARGE_LABELS) and "taxable" not in c:
                v = -abs(value) if c.startswith("discount") and value > 0 else value
                st.charges.append((label_text.strip(), v, ev))
            elif any(c == x or c.startswith(x) for x in GRAND_LABELS) and "taxable" not in c:
                st.totals["grand_total"] = (value, ev)
            elif any(x in c for x in TAXABLE_LABELS) and not c.startswith("page"):
                st.totals["taxable_total"] = (value, ev)
            elif any(c.startswith(x) for x in TAX_LABELS) and "taxable" not in c.replace("ontaxablerows", ""):
                st.tax_lines.append((label_text.strip(), value, ev))
            elif c in ("subtotal", "total"):
                st.totals["taxable_total"] = (value, ev)


# ------------------------------------------------------------------ parties and header fields


def parse_header_fields(pages: list[PageResult], st: Structured, consumed: set) -> None:
    thr = get_settings().ocr_review_threshold
    seen: set[tuple[str, str]] = set()

    def add(key, value, p, seg, label=None):
        value = clean_text(value).strip()
        if not value or (key, value) in seen:
            return
        seen.add((key, value))
        conf = seg.conf
        st.fields.append(FieldOut(key, value, label, p.page_number, list(seg.bbox), clean_text(seg.text), conf,
                                  conf is not None and conf < thr))
        if conf is not None and conf < thr:
            st.warnings.append({"kind": "NEEDS_REVIEW", "page": p.page_number, "bbox": list(seg.bbox),
                                "text": clean_text(seg.text), "confidence": conf,
                                "reason": f"'{label or key}' was read with {conf:.0%} OCR confidence."})

    for p in pages:
        headers = []  # (y, x0, role)
        for ri, row in enumerate(p.rows):
            for s in row.segs:
                if (p.page_number, ri) in consumed:
                    continue
                role = section_role(s.text)
                if role:
                    headers.append((s.bbox[1], s.bbox[0], role, s))
        def owner(seg: Seg) -> str | None:
            best = None
            for y, x0, role, hs in headers:
                if y < seg.bbox[1] and abs(x0 - seg.bbox[0]) < 0.06 and hs is not seg:
                    if best is None or y > best[0]:
                        best = (y, role)
            return best[1] if best else None

        expecting_name: dict[int, str] = {}
        for ri, row in enumerate(p.rows):
            if (p.page_number, ri) in consumed:
                continue
            for s in row.segs:
                text = clean_text(s.text)
                if section_role(text) is not None:
                    continue
                lv = split_label(text)
                role = owner(s)
                if lv:
                    lab, val = lv
                    key = LABEL_MAP.get(lab)
                    if not val:
                        continue
                    if key == "party_name":
                        key = {"seller": "vendor", "buyer": "buyer", "ship": "ship_to_name", "registrant": "registrant_name",
                               }.get(role or "", None)
                        if key is None:
                            continue
                        if lab == "legalname" and role in (None, "ref"):
                            key = "legal_name"
                    elif key == "gstin":
                        key = {"seller": "vendor_gstin", "buyer": "buyer_gstin", "registrant": "registrant_gstin"}.get(
                            role or "", "gstin")
                    elif key == "document_number" and role not in (None, "ref", "other"):
                        pass
                    if key:
                        add(key, val, p, s, label=text.split(":")[0].strip() if ":" in text else None)
                    elif ":" in text and len(lab) <= 30 and len(val) <= 100 and not lab.startswith("page"):
                        add("other." + re.sub(r"[^a-z0-9]+", "_", lab)[:30], val, p, s, label=text.split(":")[0].strip())
                    continue
                # standalone party name under a "SUPPLIER"/"BILL TO" heading
                if role in ("seller", "buyer") and is_value_like(text):
                    key = "vendor" if role == "seller" else "buyer"
                    if not st.get(key) and not any(f.key == key for f in st.fields) and \
                            not re.search(r"\b(lane|road|street|st\.)\b", text, re.I) and not re.match(r"^\d", text):
                        add(key, text, p, s)


def parse_title_fields(pages: list[PageResult], st: Structured) -> None:
    thr = get_settings().ocr_review_threshold
    p0 = pages[0]
    head_rows = p0.rows[:8]
    if not st.get("document_number"):
        for row in head_rows:
            for s in row.segs:
                t = clean_text(s.text)
                m = re.search(r"(?:invoice|credit\s*note|debit\s*note|bill)\s*(?:no\.?|number|#)?\s*[:#\-]?\s*([A-Z0-9][A-Z0-9\-/]{3,})", t, re.I)
                if m and re.search(r"\d", m.group(1)) and m.group(1).lower() not in ("delivery", "challan"):
                    st.fields.append(FieldOut("document_number", m.group(1), "Title", p0.page_number, list(s.bbox), t, s.conf))
                    break
            if st.get("document_number"):
                break
    if not st.get("document_number") and len(p0.rows) > 1:
        for s in p0.rows[1].segs:  # subtitle like "CT-205 | 02 DEC 2026 | INR | ..."
            first = clean_text(s.text).split("|")[0].strip()
            if re.match(r"^[A-Z]{1,6}-[A-Z0-9\-]*\d[A-Z0-9\-]*$", first):
                st.fields.append(FieldOut("document_number", first, "Header", p0.page_number, list(s.bbox), clean_text(s.text), s.conf))
                break
    if st.get("invoice_date"):  # normalise a labelled date to ISO but keep the raw snippet as evidence
        f = st.get("invoice_date")
        d = find_date(f.value)
        if d:
            f.value = d[1]
    elif st.doc_type in ("INVOICE", "CREDIT_NOTE"):
        for row in p0.rows[:10]:
            for s in row.segs:
                d = find_date(clean_text(s.text))
                if d:
                    st.fields.append(FieldOut("invoice_date", d[1], "Date", p0.page_number, list(s.bbox), clean_text(s.text), s.conf))
                    break
            if st.get("invoice_date"):
                break
    if not st.get("currency"):
        for row in p0.rows[:12]:
            for s in row.segs:
                m = re.search(r"\b(INR|USD|EUR|GBP|AED|SGD)\b|(â‚¹)", s.text)
                if m:
                    st.fields.append(FieldOut("currency", "INR" if m.group(2) else m.group(1), "Currency", p0.page_number,
                                              list(s.bbox), clean_text(s.text), s.conf))
                    break
            if st.get("currency"):
                break
    # untitled supplier/buyer sections laid out as "SUPPLIER" then name are handled in parse_header_fields


def resolve_labels(st: Structured) -> None:
    """Turn raw label hits into role-correct fields (never guess a role)."""
    out = []
    for f in st.fields:
        if f.key == "po_or_original":
            if st.doc_type == "CREDIT_NOTE":
                out.append(FieldOut("original_invoice_reference", f.value, f.label, f.page, f.bbox, f.snippet, f.confidence))
            else:
                out.append(FieldOut("po_reference", f.value, f.label, f.page, f.bbox, f.snippet, f.confidence))
            continue
        if f.key == "original_invoice":
            f = FieldOut("original_invoice_reference", f.value, f.label, f.page, f.bbox, f.snippet, f.confidence)
        if f.key == "legal_name" and st.doc_type == "GST_REGISTRATION":
            f = FieldOut("registrant_name", f.value, f.label, f.page, f.bbox, f.snippet, f.confidence, f.needs_review)
        out.append(f)
    st.fields = out
    if st.doc_type == "GST_REGISTRATION":
        # "GSTIN" in a registration record belongs to the registrant
        for f in st.fields:
            if f.key == "gstin":
                f.key = "registrant_gstin"


def find_original_invoice_text(pages: list[PageResult], st: Structured) -> None:
    if st.doc_type != "CREDIT_NOTE" or st.get("original_invoice_reference"):
        return
    for p in pages:
        for row in p.rows:
            for s in row.segs:
                m = re.search(r"(?:against|original|reference(?:s)?)\s+invoice\s*(?:no\.?|number)?\s*[:#]?\s*([A-Z0-9][A-Z0-9\-/]{2,})", s.text, re.I)
                if m and re.search(r"\d", m.group(1)):
                    st.fields.append(FieldOut("original_invoice_reference", m.group(1), None, p.page_number,
                                              list(s.bbox), clean_text(s.text), s.conf))
                    return


# ------------------------------------------------------------------ relations


def norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def build_relations(st: Structured) -> None:
    def ev(f: FieldOut) -> Evidence:
        return Evidence(f.page, f.bbox, f.snippet)

    num = st.get("document_number")
    doc_ent = ("DOCUMENT", num.value) if num else None
    seller, buyer = st.get("vendor"), st.get("buyer")
    manu = st.get("manufacturer")
    if st.doc_type in ("INVOICE", "CREDIT_NOTE") and doc_ent:
        if seller:
            st.relations.append(RelOut("SOLD_BY", doc_ent, ("COMPANY", seller.value), ev(seller)))
        if buyer:
            st.relations.append(RelOut("BILLED_TO", doc_ent, ("COMPANY", buyer.value), ev(buyer)))
        if manu:
            st.relations.append(RelOut("MANUFACTURED_BY", doc_ent, ("COMPANY", manu.value), ev(manu)))
        vg = st.get("vendor_gstin")
        if seller and vg:
            st.relations.append(RelOut("REGISTERED_AS", ("COMPANY", seller.value), ("GSTIN", vg.value), ev(vg)))
        ref = st.get("original_invoice_reference")
        if st.doc_type == "CREDIT_NOTE" and ref:
            st.relations.append(RelOut("REFERENCES", doc_ent, ("DOCUMENT", ref.value), ev(ref)))
    if st.doc_type == "GST_REGISTRATION":
        reg, g = st.get("registrant_name"), st.get("registrant_gstin")
        if reg and g:
            st.relations.append(RelOut("REGISTERED_AS", ("COMPANY", reg.value), ("GSTIN", g.value), ev(g)))


# ------------------------------------------------------------------ orchestrator


def structure_document(pages: list[PageResult]) -> Structured:
    st = Structured()
    # pass 1: tentative type from titles so label resolution is role-aware
    consumed: set = set()
    pre_items = Structured()
    items, consumed = parse_items(pages, pre_items)
    st.doc_type = detect_doc_type(pages, bool(items))
    st.table_headers = pre_items.table_headers
    if st.doc_type in ("INVOICE", "CREDIT_NOTE"):
        st.items = items
        st.warnings.extend(pre_items.warnings)
        parse_totals(pages, consumed, st)
    parse_header_fields(pages, st, consumed if st.doc_type in ("INVOICE", "CREDIT_NOTE") else set())
    resolve_labels(st)
    if st.doc_type in ("INVOICE", "CREDIT_NOTE", "GST_REGISTRATION"):
        parse_title_fields(pages, st)
        find_original_invoice_text(pages, st)
    # a native number of rows with no parties still yields an invoice-like doc; keep type honest
    for k, (v, e) in st.totals.items():
        st.fields.append(FieldOut(k, fmt(v), k.replace("_", " "), e.page, e.bbox, e.snippet, None))
    for label, v, e in st.tax_lines:
        st.fields.append(FieldOut("tax_line", fmt(v), label, e.page, e.bbox, e.snippet, None))
    for label, v, e in st.charges:
        st.fields.append(FieldOut("other_charge", fmt(v), label, e.page, e.bbox, e.snippet, None))
    if st.tax_lines:
        st.fields.append(FieldOut("tax_total", fmt(sum((v for _, v, _ in st.tax_lines), Decimal(0))), "tax total",
                                  st.tax_lines[-1][2].page, st.tax_lines[-1][2].bbox, st.tax_lines[-1][2].snippet))
    build_relations(st)
    return st


