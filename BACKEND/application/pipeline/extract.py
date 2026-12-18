"""Adaptive page extraction: classify each page, then use native text, OCR, or both.

Everything downstream (structuring, chunking) works from the `Seg`/`Row` structures built here, so
native PDFs and scans go through the same logic. Bounding boxes are normalised to 0..1 of the page image.
"""
from __future__ import annotations

import io
import statistics
import time
from dataclasses import dataclass, field

import numpy as np
import pymupdf
from PIL import Image, ImageOps

from ..config import get_settings
from . import ocr as ocrmod

Box = tuple[float, float, float, float]


class ExtractionError(Exception):
    """Permanent extraction failure (bad file)."""


class TransientError(Exception):
    """Failure that may succeed on retry (dependency hiccup)."""


@dataclass
class Seg:
    text: str
    bbox: Box
    conf: float | None  # None = not provided by the engine (native text)
    source: str  # native | ocr


@dataclass
class Row:
    segs: list[Seg]

    @property
    def bbox(self) -> Box:
        return union([s.bbox for s in self.segs])

    @property
    def text(self) -> str:
        return "  ".join(s.text for s in self.segs)

    @property
    def y(self) -> float:
        b = self.bbox
        return (b[1] + b[3]) / 2


@dataclass
class PageResult:
    page_number: int
    method: str
    rows: list[Row]
    confidence: float | None
    rotation: int = 0
    ocr_ms: int = 0
    review: list[dict] = field(default_factory=list)  # low-confidence OCR regions
    image_png: bytes | None = None  # corrected page image (for uploaded images)

    @property
    def lines(self) -> list[dict]:
        return [{"text": t, "bbox": list(b), "conf": c} for t, b, c in self.line_items()]

    def line_items(self):
        """Transcription lines. Wide rows (table rows) stay together; key/value rows split per cell."""
        out = []
        for r in self.rows:
            if len(r.segs) >= 3:
                confs = [s.conf for s in r.segs if s.conf is not None]
                out.append((" | ".join(s.text for s in r.segs), r.bbox, min(confs) if confs else None))
            else:
                for s in r.segs:
                    out.append((s.text, s.bbox, s.conf))
        return out

    @property
    def text(self) -> str:
        return "\n".join(t for t, _, _ in self.line_items())


def union(boxes: list[Box]) -> Box:
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def build_rows(segs: list[Seg]) -> list[Row]:
    """Cluster segments into visual rows by vertical centre, ordered top-to-bottom, left-to-right."""
    if not segs:
        return []
    heights = [s.bbox[3] - s.bbox[1] for s in segs if s.bbox[3] > s.bbox[1]]
    tol = (statistics.median(heights) if heights else 0.01) * 0.55
    rows: list[list[Seg]] = []
    centres: list[float] = []
    for s in sorted(segs, key=lambda s: (s.bbox[1] + s.bbox[3]) / 2):
        c = (s.bbox[1] + s.bbox[3]) / 2
        if rows and abs(c - centres[-1]) <= tol:
            rows[-1].append(s)
            centres[-1] = statistics.fmean((x.bbox[1] + x.bbox[3]) / 2 for x in rows[-1])
        else:
            rows.append([s])
            centres.append(c)
    return [Row(sorted(r, key=lambda s: s.bbox[0])) for r in rows]


def merge_words(words: list[Seg], gap_factor: float = 1.6) -> list[Seg]:
    """Merge adjacent words on one visual row into cells; wide gaps mean a new column."""
    out: list[Seg] = []
    for row in build_rows(words):
        cur: Seg | None = None
        for w in row.segs:
            h = max(w.bbox[3] - w.bbox[1], 1e-6)
            if cur is not None and (w.bbox[0] - cur.bbox[2]) <= h * gap_factor * _aspect_hint(h):
                cur = Seg(cur.text + " " + w.text, union([cur.bbox, w.bbox]), _min_conf(cur.conf, w.conf), w.source)
            else:
                if cur:
                    out.append(cur)
                cur = w
        if cur:
            out.append(cur)
    return out


def _aspect_hint(h: float) -> float:
    return 1.0


def _min_conf(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


# ---------------------------------------------------------------- PDF


def _words_native(page: pymupdf.Page) -> list[Seg]:
    W, H = page.rect.width, page.rect.height
    segs = []
    for x0, y0, x1, y1, w, *_ in page.get_text("words"):
        if w.strip():
            segs.append(Seg(w, (x0 / W, y0 / H, x1 / W, y1 / H), None, "native"))
    return merge_words(segs)


def _image_coverage(page: pymupdf.Page) -> tuple[float, list[pymupdf.Rect]]:
    area = page.rect.width * page.rect.height
    rects = []
    for info in page.get_image_info():
        r = pymupdf.Rect(info["bbox"]) & page.rect
        if not r.is_empty and r.width * r.height > 0.04 * area:
            rects.append(r)
    cov = sum(r.width * r.height for r in rects) / area if area else 0
    return min(cov, 1.0), rects


def _pixmap_to_array(pix: pymupdf.Pixmap) -> np.ndarray:
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    return np.ascontiguousarray(arr[:, :, :3])


def _ocr_segments(img: np.ndarray, engine) -> tuple[np.ndarray, list[Seg], int, list[dict]]:
    h0, w0 = img.shape[:2]
    img2, osegs, rot = ocrmod.recognize_best_orientation(img, engine)
    h, w = img2.shape[:2]
    thr = get_settings().ocr_review_threshold
    segs, review = [], []
    for o in osegs:
        text = ocrmod.respace(o.text)
        b = (o.bbox[0] / w, o.bbox[1] / h, o.bbox[2] / w, o.bbox[3] / h)
        segs.append(Seg(text, b, round(o.conf, 3), "ocr"))
    if engine.name == "tesseract":  # word-level output -> merge into cells
        segs = merge_words(segs)
    for s in segs:
        coloured = _coloured_ink(img2, s.bbox)
        if s.conf is not None and s.conf < thr:
            review.append({"text": s.text, "bbox": list(s.bbox), "conf": s.conf,
                           "reason": f"OCR confidence {s.conf:.0%} is below {thr:.0%}; region may be handwritten, "
                                     "faint or ambiguous"})
        elif coloured:
            s.conf = min(s.conf or 1.0, thr - 0.01)  # annotation ink: never report it as a confident read
            review.append({"text": s.text, "bbox": list(s.bbox), "conf": s.conf,
                           "reason": "Text is in coloured ink unlike the printed document (likely a handwritten "
                                     "annotation); transcription needs human review"})
    return img2, segs, rot, review


def _coloured_ink(img: np.ndarray, bbox: Box) -> bool:
    """True when most dark pixels in the box are strongly coloured (e.g. blue pen over black print)."""
    h, w = img.shape[:2]
    x0, y0, x1, y1 = int(bbox[0] * w), int(bbox[1] * h), int(bbox[2] * w) + 1, int(bbox[3] * h) + 1
    crop = img[max(y0, 0):y1, max(x0, 0):x1].astype(int)
    if crop.size == 0:
        return False
    lum = crop.mean(axis=2)
    dark = lum < 170
    if dark.sum() < 20:
        return False
    chroma = crop.max(axis=2) - crop.min(axis=2)
    return float((chroma[dark] > 45).mean()) > 0.6


def extract_pdf(data: bytes, on_page=None) -> list[PageResult]:
    s = get_settings()
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as e:
        raise ExtractionError(f"Document unreadable: could not parse PDF ({type(e).__name__}).")
    if doc.needs_pass:
        raise ExtractionError("Document unreadable: the PDF is password protected.")
    if doc.page_count == 0:
        raise ExtractionError("Document unreadable: the PDF has no pages.")
    results = []
    for i in range(doc.page_count):
        try:
            page = doc[i]
            results.append(_extract_page(page, i + 1, s))
        except (ExtractionError, ocrmod.OcrUnavailable, TransientError):
            raise
        except Exception as e:
            raise ExtractionError(f"Document unreadable: page {i + 1} could not be read ({type(e).__name__}).")
        if on_page:
            on_page(i + 1, doc.page_count)
    return results


def _extract_page(page: pymupdf.Page, number: int, s) -> PageResult:
    native = _words_native(page)
    chars = sum(len(x.text) for x in native)
    cov, img_rects = _image_coverage(page)
    t0 = time.time()
    if chars >= s.native_min_chars and cov < 0.35:
        rows = build_rows(native)
        multi = sum(1 for r in rows if len(r.segs) >= 4)
        method = "TABLE_HEAVY" if rows and multi / len(rows) > 0.3 else "NATIVE_TEXT"
        return PageResult(number, method, rows, None)
    if chars < s.native_min_chars and not img_rects and cov == 0:
        # Vector-only or blank page: render and try OCR before giving up.
        if chars == 0 and not page.get_drawings():
            return PageResult(number, "NATIVE_TEXT", [], None)
    engine = ocrmod.get_engine()
    if chars >= s.native_min_chars:  # MIXED: native text + OCR over embedded images only
        segs = list(native)
        review: list[dict] = []
        for r in img_rects:
            clip_pix = page.get_pixmap(dpi=s.ocr_dpi, clip=r)
            img = _pixmap_to_array(clip_pix)
            _, osegs, _, rv = _ocr_segments(img, engine)
            W, H = page.rect.width, page.rect.height
            sx, sy = r.width / W, r.height / H
            ox, oy = r.x0 / W, r.y0 / H
            for o in osegs:
                o.bbox = (ox + o.bbox[0] * sx, oy + o.bbox[1] * sy, ox + o.bbox[2] * sx, oy + o.bbox[3] * sy)
                segs.append(o)
            for x in rv:
                b = x["bbox"]
                x["bbox"] = [ox + b[0] * sx, oy + b[1] * sy, ox + b[2] * sx, oy + b[3] * sy]
                review.append(x)
        confs = [o.conf for o in segs if o.conf is not None]
        return PageResult(number, "MIXED", build_rows(segs), _avg(confs), 0, int((time.time() - t0) * 1000), review)
    pix = page.get_pixmap(dpi=s.ocr_dpi)
    img, segs, rot, review = _ocr_segments(_pixmap_to_array(pix), engine)
    confs = [x.conf for x in segs if x.conf is not None]
    return PageResult(number, "OCR", build_rows(segs), _avg(confs), rot, int((time.time() - t0) * 1000), review)


def _avg(v):
    return round(float(sum(v) / len(v)), 3) if v else None


# ---------------------------------------------------------------- images


def extract_image(data: bytes) -> list[PageResult]:
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        im = ImageOps.exif_transpose(im).convert("RGB")
    except Exception as e:
        raise ExtractionError(f"Document unreadable: not a valid image ({type(e).__name__}).")
    t0 = time.time()
    max_side = 2600
    if max(im.size) > max_side:
        scale = max_side / max(im.size)
        im = im.resize((int(im.width * scale), int(im.height * scale)))
    img, segs, rot, review = _ocr_segments(np.array(im), ocrmod.get_engine())
    buf = io.BytesIO()
    Image.fromarray(img).save(buf, "PNG")
    confs = [x.conf for x in segs if x.conf is not None]
    return [PageResult(1, "OCR", build_rows(segs), _avg(confs), rot, int((time.time() - t0) * 1000), review,
                       buf.getvalue())]
