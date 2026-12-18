"""Currency-safe number parsing (Decimal only, never float)."""
import re
from datetime import date
from decimal import Decimal, InvalidOperation

_NUM = re.compile(r"^[\s]*(?P<neg1>[-−–(])?\s*(?:₹|Rs\.?|INR|USD|EUR|GBP|\$)?\s*(?P<num>\d[\d,]*(?:\.\d+)?|\.\d+)\s*(?P<neg2>\)|CR)?\s*$",
                  re.IGNORECASE)

MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def parse_decimal(text: str | None) -> Decimal | None:
    """'1,234.50' -> 1234.50, '(94.00)' / '-94.00' -> -94.00. Returns None if not a plain amount."""
    if text is None:
        return None
    t = text.strip().replace("\u2212", "-")
    m = _NUM.match(t)
    if not m:
        return None
    try:
        val = Decimal(m.group("num").replace(",", ""))
    except InvalidOperation:
        return None
    if m.group("neg1") in ("-", "−", "–") or (m.group("neg1") == "(" and m.group("neg2") == ")"):
        val = -val
    elif m.group("neg2") and m.group("neg2").upper() == "CR":
        val = -val
    return val


def find_amount(text: str) -> Decimal | None:
    """Last amount-like token in a string (used for 'Subtotal: INR 11,590.00')."""
    toks = re.findall(r"[-−(]?\s*\d[\d,]*\.\d{1,2}\)?|[-−(]?\d[\d,]{3,}\)?", text.replace("\u2212", "-"))
    for t in reversed(toks):
        v = parse_decimal(t.replace(" ", ""))
        if v is not None:
            return v
    return None


def fmt(d: Decimal | None) -> str | None:
    return None if d is None else format(d.quantize(Decimal("0.01")) if d == d.quantize(Decimal("0.01")) else d, "f")


_DATE_PATTERNS = [
    re.compile(r"\b(\d{1,2})[\s\-/.]*([A-Za-z]{3,9})[\s\-/.,]*(\d{4})\b"),
    re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"),
    re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b"),
]


def find_date(text: str) -> tuple[str, str] | None:
    """Return (raw, ISO) for the first date in text, or None."""
    t = text.strip()
    m = _DATE_PATTERNS[0].search(t)
    if m and m.group(2)[:3].lower() in MONTHS:
        try:
            return m.group(0), date(int(m.group(3)), MONTHS[m.group(2)[:3].lower()], int(m.group(1))).isoformat()
        except ValueError:
            pass
    m = _DATE_PATTERNS[1].search(t)
    if m:
        try:
            return m.group(0), date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            pass
    m = _DATE_PATTERNS[2].search(t)
    if m:  # day-first, as is standard for Indian invoices
        try:
            return m.group(0), date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
        except ValueError:
            pass
    return None
