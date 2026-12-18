"""Accounting reconciliation with Decimal arithmetic. Source values are never altered."""
from __future__ import annotations

from decimal import Decimal

from .numbers import fmt
from .structure import Structured

TOL = Decimal("0.01")


def _money(d: Decimal | None) -> str | None:
    return fmt(d)


def row_check(qty: Decimal | None, rate: Decimal | None, amount: Decimal | None) -> str | None:
    """qty x unit price ~= row amount. None when there is not enough data."""
    if qty is None or rate is None or amount is None:
        return None
    return "OK" if abs(qty * rate - amount) <= TOL else "MISMATCH"


def reconcile(st: Structured) -> dict:
    checks: list[dict] = []
    items = st.items
    row_amounts = [i.row_amount for i in items if i.row_amount is not None]
    taxable = st.totals.get("taxable_total")
    grand = st.totals.get("grand_total")
    tax_total = sum((v for _, v, _ in st.tax_lines), Decimal(0)) if st.tax_lines else None
    charges = sum((v for _, v, _ in st.charges), Decimal(0)) if st.charges else Decimal(0)

    def ev(e):
        return {"page": e.page, "bbox": e.bbox, "snippet": e.snippet} if e else None

    # 1) row arithmetic
    checkable = [i for i in items if i.quantity is not None and i.unit_price is not None and i.row_amount is not None]
    bad = [i for i in checkable if row_check(i.quantity, i.unit_price, i.row_amount) == "MISMATCH"]
    if checkable:
        checks.append({"name": "Row arithmetic (qty x unit price = row amount)",
                       "status": "MISMATCH" if bad else "RECONCILED",
                       "detail": f"{len(checkable)} rows checked, {len(bad)} mismatched",
                       "rows": [{"row": i.row_index, "page": i.page, "expected": _money(i.quantity * i.unit_price),
                                 "printed": _money(i.row_amount), "bbox": i.bbox, "snippet": i.snippet} for i in bad]})

    sum_rows = sum(row_amounts, Decimal(0)) if row_amounts else None
    if sum_rows is not None and len(row_amounts) != len(items):
        checks.append({"name": "Row completeness", "status": "MISMATCH",
                       "detail": f"{len(items) - len(row_amounts)} extracted rows have no readable amount; the row sum "
                                 "below may be incomplete."})

    # 2) sum of rows vs printed taxable total (or printed total when no tax is printed)
    if sum_rows is not None:
        if taxable:
            printed, e = taxable
            label = "Sum of extracted rows vs printed taxable total"
        elif grand and not st.tax_lines:
            printed, e = grand[0] - charges, grand[1]
            label = "Sum of extracted rows (+ printed charges) vs printed total"
        else:
            printed, e, label = None, None, None
        if printed is not None:
            diff = sum_rows - printed
            checks.append({"name": label, "expected": _money(sum_rows), "printed": _money(printed),
                           "difference": _money(diff), "status": "RECONCILED" if abs(diff) <= TOL else "MISMATCH",
                           "evidence": ev(e)})

    # 3) taxable + tax (+ charges) vs printed grand total
    if grand:
        base = taxable[0] if taxable else sum_rows
        if base is not None and (tax_total is not None or (not st.tax_lines and not any(i.tax_rate for i in items))) \
                and (taxable or not st.tax_lines):
            expected = base + (tax_total or Decimal(0)) + charges
            diff = expected - grand[0]
            if taxable or tax_total is not None:  # skip duplicate of check 2 when there is no tax and no taxable line
                checks.append({"name": "Taxable + tax (+ charges) vs printed grand total", "expected": _money(expected),
                               "printed": _money(grand[0]), "difference": _money(diff),
                               "status": "RECONCILED" if abs(diff) <= TOL else "MISMATCH", "evidence": ev(grand[1])})
            elif charges and not tax_total:
                checks.append({"name": "Rows + charges vs printed grand total", "expected": _money(expected),
                               "printed": _money(grand[0]), "difference": _money(diff),
                               "status": "RECONCILED" if abs(diff) <= TOL else "MISMATCH", "evidence": ev(grand[1])})

    # 4) tax rate sanity: tax lines vs rate x taxable (only when one uniform rate is printed on the rows)
    rates = {i.tax_rate for i in items if i.tax_rate}
    if len(rates) == 1 and tax_total is not None and taxable:
        try:
            r = Decimal(next(iter(rates)).replace("%", "").strip())
            exp = (taxable[0] * r / 100).quantize(Decimal("0.01"))
            diff = exp - tax_total
            checks.append({"name": f"Tax at {r}% of taxable total vs printed tax", "expected": _money(exp),
                           "printed": _money(tax_total), "difference": _money(diff),
                           "status": "RECONCILED" if abs(diff) <= Decimal("0.05") else "MISMATCH",
                           "evidence": ev(st.tax_lines[-1][2])})
        except Exception:
            pass

    total_level = [c for c in checks if not c["name"].startswith("Row arithmetic")]
    if any(c["status"] == "MISMATCH" for c in checks):
        status = "MISMATCH"
    elif total_level:
        status = "RECONCILED"
    else:
        status = "INSUFFICIENT_DATA"  # no printed totals to compare against (e.g. only a partial page)
    return {"status": status, "currency": (st.val("currency")),
            "extracted_row_total": _money(sum_rows), "printed_taxable_total": _money(taxable[0]) if taxable else None,
            "printed_tax_total": _money(tax_total), "printed_grand_total": _money(grand[0]) if grand else None,
            "row_count": len(items), "checks": checks}

