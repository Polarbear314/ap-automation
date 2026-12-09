"""Rules that compare an invoice with the client's onboarding facts (ap/facts.py) and with what the document
itself prints (ap/docfacts.py). Called from ap/rules.run_rules for invoices from a known vendor.

Each check returns (code, reason) or nothing, and does nothing when the facts it needs are missing, so a
tenant without facts.json gets only the document-internal checks (quantities vs. delivery tickets and
meters, which need no client facts).
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from .docfacts import (change_order_numbers, delivered_total, meter_readings, progress_billing, rental_dates)
from .facts import ClientFacts, address_pattern
from .models import Extracted

CENT = Decimal("0.02")


def fact_checks(ex: Extracted, text: str, td, vendor, po: dict | None, d_inv: date | None) -> list[tuple[str, str]]:
    f: ClientFacts = getattr(td, "facts", None) or ClientFacts()
    vid = vendor.vendor_id if vendor else None
    cat = f.category(vid)
    out: list[tuple[str, str]] = []

    def add(code, reason):
        if reason:
            out.append((code, reason))

    add("QTY_EXCEEDS_DELIVERED", _qty_vs_delivered(ex, text))
    if f.empty:
        return out
    add("SHIP_TO_NOT_JOBSITE", _ship_to(text, f, vendor))
    add("TAX_ON_NONTAXABLE", _tax_on_nontaxable(ex, f, cat))
    if not (cat and cat in f.nontaxable_categories):
        add("TAX_RATE_WRONG", _tax_rate(ex, text, f))
    add("COI_EXPIRED", _coi(ex, f, vid, d_inv))
    if f.rental_stops_at_off_rent and d_inv:
        add("BILLED_AFTER_OFF_RENT", _off_rent(text, d_inv))
    if cat and (cat in f.retainage_categories or cat in f.lien_waiver_categories):
        p = progress_billing(text)
        if p.is_progress or p.is_retainage_release:
            if cat in f.retainage_categories:
                add("RETAINAGE_NOT_WITHHELD", _retainage(ex, p, f, text, d_inv))
            if cat in f.lien_waiver_categories:
                add("LIEN_WAIVER_MISSING", _lien_waiver(ex, p))
            add("CHANGE_ORDER_UNAPPROVED", _change_orders(ex, p, po, f))
            add("PREVIOUS_BILLED_MISMATCH", _previous(ex, p, po, td, f))
    return out


# ---------------------------------------------------------------- delivery address
def _ship_to(text: str, f: ClientFacts, vendor) -> str | None:
    from .docfacts import ship_to_addresses
    if not f.known_places():
        return None
    own = getattr(vendor, "address", "") or ""
    for a in ship_to_addresses(text):
        if f.is_known_address(a) or (own and address_pattern(a).search(own)):
            continue
        places = "; ".join(f"{s.name} ({s.address})" for s in f.known_places() if s.status != "complete")
        return (f"Delivered to '{a}', which is not an active job site or the client's office/yard ({places}). "
                f"Confirm with the project manager that the goods were for the company.")
    return None


# ---------------------------------------------------------------- sales tax
_PCT = re.compile(r"(\d{1,2}(?:\.\d{1,3})?)\s*%")
_SALES_TAX = re.compile(r"\b(sales|use)?\s*tax\b", re.I)
_NOT_SALES_TAX = re.compile(r"\b(franchise|excise|fee|exempt|n/?a|911|telecom|communications?|withholding)\b", re.I)


def _sales_tax_lines(text: str) -> list[tuple[str, Decimal, Decimal]]:
    """(label, percent, amount) for printed sales-tax lines that state a rate."""
    out = []
    for ln in text.splitlines():
        if not _SALES_TAX.search(ln) or _NOT_SALES_TAX.search(ln) or len(ln) > 90:
            continue
        p = _PCT.search(ln)
        amt = re.search(r"(\d{1,3}(?:,\d{3})*\.\d{2})\s*$", ln.strip())
        if p and amt:
            out.append((ln.strip(), Decimal(p.group(1)), Decimal(amt.group(1).replace(",", ""))))
    return out


def _tax_on_nontaxable(ex: Extracted, f: ClientFacts, cat: str | None) -> str | None:
    if f.tax_exempt or not cat or cat not in f.nontaxable_categories or not ex.tax or ex.tax <= 0:
        return None
    labels = [lab for lab, _ in ex.tax_lines] or ["tax"]
    if all(_NOT_SALES_TAX.search(lab or "") for lab in labels):
        return None
    return (f"Sales tax {ex.tax} charged, but this vendor's charges ({cat.replace('_', ' ')}) are not taxable "
            f"for this client. Ask the vendor to reissue without tax.")


def _tax_rate(ex: Extracted, text: str, f: ClientFacts) -> str | None:
    if f.tax_exempt or not f.tax_rates or not ex.tax or ex.tax <= 0:
        return None
    sites = f.sites_in(text)
    counties = {s.county for s in sites if s.county}
    if len(counties) != 1:
        return None  # no job site printed, or several in different counties: can't tell which rate applies
    county = counties.pop()
    want = f.tax_rates.get(county)
    lines = _sales_tax_lines(text)
    if want is None or not lines:
        return None
    got = sum((p for _, p, _ in lines), Decimal(0))
    if abs(got - want) < Decimal("0.005"):
        return None
    where = ", ".join(sorted({s.name for s in sites}))
    return (f"Sales tax charged at {got}% ({'; '.join(l for l, _, _ in lines)}), but the delivery/service address "
            f"({where}) is in {county} County, where the rate is {want}%.")


# ---------------------------------------------------------------- insurance
def _coi(ex: Extracted, f: ClientFacts, vid: str | None, d_inv: date | None) -> str | None:
    exp = f.coi_expires.get(vid) if vid else None
    if not exp:
        return None
    last = _iso(ex.work_end) or d_inv
    if last and last > exp:
        first = _iso(ex.work_start)
        span = f"{first} to {last}" if first and first != last else f"{last}"
        return (f"Certificate of insurance on file expired {exp}; the work billed runs {span}. Get a current "
                f"certificate before paying.")
    return None


# ---------------------------------------------------------------- rental
def _off_rent(text: str, d_inv: date) -> str | None:
    off, thru = rental_dates(text, d_inv)
    if off and thru and thru > off:
        return (f"Rental billed through {thru}, but the equipment was called off rent on {off}; billing stops at "
                f"the off-rent call ({(thru - off).days} days too many).")
    return None


# ---------------------------------------------------------------- quantities delivered
def _qty_vs_delivered(ex: Extracted, text: str) -> str | None:
    lines = text.splitlines()
    if re.search(r"\bmeter\b", text, re.I):
        for ln in lines:
            used = meter_readings(ln)
            if used is None:
                continue
            for li in ex.line_items:
                if li.quantity and li.quantity > used + Decimal("0.05") and _on_line(li.quantity, ln):
                    return (f"'{li.description}': {li.quantity} billed, but the meter readings printed on the "
                            f"same line show {used} delivered.")
    dt = delivered_total(text)
    if dt and dt[0] is not None:
        total, unit = dt
        words = set(re.findall(r"[a-z]+", unit.lower()))
        for li in ex.line_items:
            if not li.quantity or li.quantity <= total + Decimal("0.05"):
                continue
            for ln in lines:
                if _on_line(li.quantity, ln) and li.amount is not None and _on_line(li.amount, ln) \
                        and words <= set(re.findall(r"[a-z]+", ln.lower())):
                    return (f"'{li.description}': {li.quantity} {unit} billed, but the delivery tickets on the "
                            f"invoice total {total}.")
    return None


def _on_line(n: Decimal, ln: str) -> bool:
    for t in re.findall(r"\d[\d,]*(?:\.\d+)?", ln):
        try:
            if Decimal(t.replace(",", "")) == n:
                return True
        except Exception:
            pass
    return False


# ---------------------------------------------------------------- subcontractor progress billing
def _retainage(ex: Extracted, p, f: ClientFacts, text: str, d_inv: date | None) -> str | None:
    if p.is_retainage_release:
        sites = f.sites_in(text)
        done = [s for s in sites if s.status == "complete" and s.complete and (not d_inv or s.complete <= d_inv)]
        if sites and not done:
            return ("Invoice releases retainage, but the job is not complete (no certificate of occupancy on file); "
                    "retainage is released only after completion and a final lien waiver.")
        return None
    if f.retainage_pct is None:
        return None
    work = p.this_period
    if work is None:
        amounts = [li.amount for li in ex.line_items if li.amount is not None]
        work = ex.subtotal if ex.subtotal is not None else (sum(amounts, Decimal(0)) if amounts else None)
    if not work or work <= 0:
        return None
    want = (work * f.retainage_pct / 100).quantize(Decimal("0.01"))
    got = p.retainage if p.retainage is not None else Decimal(0)
    if got + CENT < want:
        return (f"Work billed {work}; {f.retainage_pct}% retainage is {want}, but {got} is withheld. Pay only the "
                f"amount net of retainage.")
    return None


def _lien_waiver(ex: Extracted, p) -> str | None:
    if not p.waiver or p.waiver_to_follow and not p.waiver_amount:
        return "No signed conditional lien waiver is attached" + \
            (" (the invoice says it will follow)" if p.waiver_to_follow else "") + "; the client does not pay without one."
    if not p.waiver_signed:
        return "The lien waiver attached is not signed."
    if p.waiver_amount is not None and ex.total is not None and abs(p.waiver_amount - ex.total) > CENT:
        return f"The lien waiver covers {p.waiver_amount}, not the {ex.total} billed."
    return None


def _change_orders(ex: Extracted, p, po: dict | None, f: ClientFacts) -> str | None:
    billed = dict(p.change_orders)
    for li in ex.line_items:
        for co in change_order_numbers(li.description):
            if li.amount:
                billed.setdefault(co, li.amount)
    if not billed or po is None:
        return None
    approved = change_order_numbers(po.get("description") or "") | set(f.change_orders.get(po["po_number"], []))
    bad = {co: amt for co, amt in billed.items() if co not in approved}
    if not bad:
        return None
    what = ", ".join(f"{co} ({amt})" for co, amt in sorted(bad.items()))
    ok = ", ".join(sorted(approved)) or "none"
    return f"Bills change order {what}, which is not approved on PO {po['po_number']} (approved: {ok})."


def _previous(ex: Extracted, p, po: dict | None, td, f: ClientFacts) -> str | None:
    if po is None or (p.previous_certified is None and p.previous_billed is None):
        return None
    from .rules import _invno
    prior = [b for b in td.bills if b.po_number == po["po_number"] and not b.held
             and _invno(b.invoice_number) != _invno(ex.invoice_number or "")]
    paid = sum((b.total for b in prior), Decimal(0))  # net of retainage
    refs = ", ".join(b.invoice_number for b in prior) or "none"
    if p.previous_certified is not None:
        if abs(p.previous_certified - paid) > Decimal("1.00"):
            return (f"Application shows previous certificates of {p.previous_certified}, but {paid} was billed and "
                    f"booked on PO {po['po_number']} ({refs}).")
        return None
    if f.retainage_pct is not None and f.retainage_pct < 100:
        gross = (paid / (1 - f.retainage_pct / 100)).quantize(Decimal("0.01"))
        if abs(p.previous_billed - gross) > Decimal("1.00"):
            return (f"Schedule shows {p.previous_billed} billed previously, but bills booked on PO {po['po_number']} "
                    f"({refs}) come to {paid} net, {gross} before {f.retainage_pct}% retainage.")
    return None


def _iso(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None
