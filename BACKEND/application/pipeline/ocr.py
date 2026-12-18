"""OCR engines behind one interface, plus orientation handling and spacing repair.

Engines
  - RapidOcrEngine: pure-pip (ONNX) default. Works on Windows/Linux without system packages.
  - TesseractEngine: used when a `tesseract` binary is on PATH (the Docker image installs it).
  - NullOcrEngine: raises, used to test the "OCR engine failed" path.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

from ..config import get_settings


class OcrUnavailable(RuntimeError):
    pass


@dataclass
class OcrSegment:
    text: str
    bbox: tuple[float, float, float, float]  # pixels x0,y0,x1,y1
    conf: float


class OcrEngine(Protocol):
    name: str

    def recognize(self, img: np.ndarray) -> list[OcrSegment]: ...


class RapidOcrEngine:
    name = "rapidocr"

    def __init__(self):
        try:
            from rapidocr_onnxruntime import RapidOCR
            self._ocr = RapidOCR()
        except Exception as e:  # pragma: no cover
            raise OcrUnavailable(f"RapidOCR could not start: {e}")

    def recognize(self, img: np.ndarray) -> list[OcrSegment]:
        res, _ = self._ocr(img)
        out = []
        for box, text, conf in res or []:
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            out.append(OcrSegment(text.strip(), (min(xs), min(ys), max(xs), max(ys)), float(conf)))
        return [s for s in out if s.text]


class TesseractEngine:
    name = "tesseract"

    def __init__(self, binary: str):
        self.binary = binary

    def recognize(self, img: np.ndarray) -> list[OcrSegment]:
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "page.png"
            Image.fromarray(img).save(p)
            r = subprocess.run([self.binary, str(p), "stdout", "--psm", "6", "tsv"], capture_output=True,
                               text=True, timeout=120)
        if r.returncode != 0:
            raise OcrUnavailable("tesseract failed")
        words = []
        for line in r.stdout.splitlines()[1:]:
            c = line.split("\t")
            if len(c) < 12 or not c[11].strip() or float(c[10]) < 0:
                continue
            x, y, w, h = map(int, c[6:10])
            words.append(OcrSegment(c[11].strip(), (x, y, x + w, y + h), float(c[10]) / 100))
        return words  # merged into cells by the shared word->segment logic


class NullOcrEngine:
    name = "none"

    def recognize(self, img):
        raise OcrUnavailable("No OCR engine is configured.")


_engine: OcrEngine | None = None


def get_engine() -> OcrEngine:
    global _engine
    if _engine is None:
        choice = get_settings().ocr_engine
        tess = shutil.which("tesseract")
        if choice == "none":
            _engine = NullOcrEngine()
        elif choice == "tesseract" or (choice == "auto" and tess):
            if not tess:
                raise OcrUnavailable("tesseract binary not found")
            _engine = TesseractEngine(tess)
        else:
            _engine = RapidOcrEngine()
    return _engine


def set_engine(e: OcrEngine | None) -> None:
    global _engine
    _engine = e


def mean_conf(segs: list[OcrSegment]) -> float:
    if not segs:
        return 0.0
    w = [max(len(s.text), 1) for s in segs]
    return float(sum(s.conf * x for s, x in zip(segs, w)) / sum(w))


def recognize_best_orientation(img: np.ndarray, engine: OcrEngine) -> tuple[np.ndarray, list[OcrSegment], int]:
    """OCR the upright image first; only if the result looks poor try 90/180/270 and keep the best.

    Returns (image used, segments, clockwise degrees applied to the input to make it upright).
    """
    best = (img, engine.recognize(img), 0)
    if _looks_ok(best[1]):
        return best
    scored = [(_score(best[1]), best)]
    for k, deg in ((3, 90), (1, 270), (2, 180)):  # np.rot90 k is counter-clockwise
        rot = np.ascontiguousarray(np.rot90(img, k))
        segs = engine.recognize(rot)
        scored.append((_score(segs), (rot, segs, deg)))
    return max(scored, key=lambda t: t[0])[1]


def _looks_ok(segs: list[OcrSegment]) -> bool:
    return len(segs) >= 8 and mean_conf(segs) >= 0.9 and _horizontal_share(segs) > 0.8


def _horizontal_share(segs: list[OcrSegment]) -> float:
    if not segs:
        return 0.0
    return sum(1 for s in segs if (s.bbox[2] - s.bbox[0]) >= (s.bbox[3] - s.bbox[1]) * 1.2) / len(segs)


def _score(segs: list[OcrSegment]) -> float:
    # text mass * confidence * share of wide-and-short boxes (rotated text yields tall boxes)
    mass = sum(len(s.text) for s in segs)
    return mass * mean_conf(segs) * _horizontal_share(segs)


_WORDNINJA = None


def respace(text: str) -> str:
    """OCR often drops spaces (e.g. 'Legalname:CedarlineTimber'). Repair conservatively."""
    global _WORDNINJA
    t = re.sub(r":(?=\S)", ": ", text)
    t = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t)
    t = re.sub(r"(?<=[a-z])(?=\d)", " ", t)
    t = re.sub(r"(?<=\d)(?=[A-Z][a-z])", " ", t)

    def split_run(m: re.Match) -> str:
        global _WORDNINJA
        run = m.group(0)
        if _WORDNINJA is None:
            try:
                import wordninja
                _WORDNINJA = wordninja
            except ImportError:
                _WORDNINJA = False
        if not _WORDNINJA:
            return run
        parts = _WORDNINJA.split(run)
        if not parts or "".join(parts).lower() != run.lower() or any(len(p) < 3 and p.lower() not in ("a", "i", "of", "to", "in", "no", "by", "on", "at", "or", "an", "as", "is", "us") for p in parts):
            return run
        parts[0] = parts[0][:1].upper() + parts[0][1:] if run[0].isupper() else parts[0]
        return " ".join(parts)

    return re.sub(r"(?<![A-Za-z])[a-z][a-z]{11,}(?![A-Za-z])|(?<![A-Za-z0-9])[A-Z][a-z]{11,}(?![A-Za-z])", split_run, t)


def normalise_digits_like(text: str) -> str:
    return text


