"""Deterministic clean-up of an extraction, checked against the document text.

Runs after the LLM or a parser and before the rules. Every change here is grounded in what is printed
on the page (or in when the document arrived), never in a guess:

- credit notes: amounts are stored positive; doc_type carries the sign (QuickBooks VendorCredit does
  the same), whether the PDF prints "-88.60", "(88.60)" or "88.60";
- several tax lines (state + county, communications tax + regulatory fee): summed into `tax` when that
  is what makes the printed arithmetic work; the labels are kept for tax-exemption checks;
- PO number: kept only if the page labels it as a purchase order, so a work order, job or ticket
  number isn't treated as a PO that "doesn't exist";
- ambiguous numeric dates (03/11/2026): the reading consistent with when the document arrived wins.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

from .models import Extracted, LineItem

_MONEY = re.compile(r"(?<![\d.,])\(?-?\$?\s?(\d{1,3}(?:,\d{3})+|\d+)\.(\d{2})\)?(?![\d%])")
_TAX_LABEL = re.compile(r"\b(tax(es)?|vat|gst|hst|pst)\b", re.I)
_NOT_TAX = re.compile(r"\btax\s*(id|no\.?|number|#|exempt\w*|certificate|cert)\b|\bexempt|\bein\b|before tax"
                      r"|pre-?tax|excl\w*|incl\w*|subtotal|\btotal\b(?!\s+tax)|tax\s+total", re.I)
_TOTAL_TAX = re.compile(r"\b(total\s+(sales\s+)?tax(es)?|tax(es)?\s+total)\b", re.I)


def normalize(ex: Extracted, text: str, received: date | None = None) -> Extracted:
    if ex.doc_type == "credit_note":
        _credit_positive(ex)
    _taxes(ex, text)
    _double_counted(ex)
    _po(ex, text)
    _dates(ex, text, received)
    _doc_facts(ex, text, received)
    return ex


# ---------------------------------------------------------------- fields read from the page (ap/docfacts.py)
def _doc_facts(ex: Extracted, text: str, received: date | None) -> None:
    from .docfacts import progress_billing, ship_to_addresses, work_period
    try:
        ref = date.fromisoformat(ex.invoice_date) if ex.invoice_date else (received or date.today())
    except ValueError:
        ref = received or date.today()
    ships = ship_to_addresses(text)
    ex.ship_to = ships[0] if ships else None
    a, b = work_period(text, ref)
    ex.work_start, ex.work_end = (a.isoformat() if a else None), (b.isoformat() if b else None)
    if ex.doc_type != "invoice":
        return
    p = progress_billing(text)
    if p.retainage is not None:
        ex.retainage = p.retainage
    # Payment application / progress invoice: the bill is the work done THIS period, less retainage. The model
    # tends to copy the schedule of values (contract value per line) instead. Rebuild the lines from the
    # schedule's this-period column, only when that reproduces the printed amount due.
    if p.lines and ex.total is not None:
        work = sum((amt for _, amt in p.lines), Decimal(0))
        ret = p.retainage or Decimal(0)
        if (p.this_period is None or work == p.this_period) and abs(work - ret - ex.total) <= Decimal("0.02"):
            ex.line_items = [LineItem(d, Decimal(1), amt, amt) for d, amt in p.lines]
            ex.subtotal, ex.discount, ex.tax, ex.shipping = work, (ret or None), None, None


# ---------------------------------------------------------------- credit notes
def _credit_positive(ex: Extracted) -> None:
    for f in ("subtotal", "tax", "shipping", "total"):
        v = getattr(ex, f)
        if v is not None:
            setattr(ex, f, abs(v))
    for li in ex.line_items:
        for f in ("quantity", "unit_price", "amount"):
            v = getattr(li, f)
            if v is not None:
                setattr(li, f, abs(v))


# ---------------------------------------------------------------- taxes
def tax_lines(text: str) -> list[tuple[str, Decimal]]:
    """(label, amount) for each printed tax line outside obvious non-tax mentions."""
    out = []
    for ln in text.splitlines():
        if not _TAX_LABEL.search(ln) or (_NOT_TAX.search(ln) and not _TOTAL_TAX.search(ln)):
            continue
        amounts = [m for m in _MONEY.finditer(ln)]
        if not amounts:
            continue
        m = amounts[-1]
        val = Decimal(m.group(1).replace(",", "") + "." + m.group(2))
        label = " ".join(re.sub(r"[\d$.,%()\-]+", " ", ln[:m.start()]).split())
        out.append((label, val))
    return out


def _consistent(ex: Extracted, tax: Decimal | None) -> bool:
    lines = [li.amount for li in ex.line_items if li.amount is not None]
    if not lines or ex.total is None:
        return False
    s = sum(lines, Decimal(0))
    sub = ex.subtotal if ex.subtotal is not None else s
    extra = (tax or 0) + (ex.shipping or 0) - abs(ex.discount or 0)
    return abs(s - sub) <= Decimal("0.01") and abs(sub + extra - abs(ex.total)) <= Decimal("0.01")


_SHIP_DISC = re.compile(r"(?i)ship|freight|deliver|handling|discount|less\b|credit|paid|payment|deposit|balance forward")


def _between_subtotal_and_total(ex: Extracted, text: str) -> bool:
    """Taxes/fees/surcharges printed between the subtotal and the total ("Taxes, fees & surcharges" on a
    phone bill): if together they are exactly what makes the total add up, they are the tax."""
    if _consistent(ex, ex.tax) or ex.total is None or not ex.line_items:
        return False
    sub = ex.subtotal if ex.subtotal is not None else sum((li.amount for li in ex.line_items if li.amount is not None),
                                                          Decimal(0))
    lines = text.splitlines()

    def has(ln, v):
        return any(Decimal(m.group(1).replace(",", "") + "." + m.group(2)) == abs(v) for m in _MONEY.finditer(ln))
    starts = [i for i, ln in enumerate(lines) if has(ln, sub)]
    ends = [i for i, ln in enumerate(lines) if has(ln, ex.total)]
    for a in starts:
        b = next((e for e in ends if e > a), None)
        if b is None or b - a > 12:
            continue
        picked = []
        for ln in lines[a + 1:b]:
            ms = list(_MONEY.finditer(ln))
            if not ms or _SHIP_DISC.search(ln):
                continue
            m = ms[-1]
            picked.append((" ".join(re.sub(r"[\d$.,%()\-]+", " ", ln[:m.start()]).split()),
                           Decimal(m.group(1).replace(",", "") + "." + m.group(2))))
        s = sum((v for _, v in picked), Decimal(0))
        if picked and _consistent(ex, s):
            ex.tax = s
            ex.tax_lines = [[lab, str(v)] for lab, v in picked]
            return True
    return False


def _taxes(ex: Extracted, text: str) -> None:
    found = tax_lines(text)
    if not found:
        _between_subtotal_and_total(ex, text)
        return
    totals = [(lab, v) for lab, v in found if _TOTAL_TAX.search(lab)]
    parts = [(lab, v) for lab, v in found if not _TOTAL_TAX.search(lab)]
    for cand in ([totals[-1]] if totals else []), parts:
        if not cand:
            continue
        s = sum((v for _, v in cand), Decimal(0))
        if ex.tax is not None and abs(ex.tax) == s:
            ex.tax_lines = [[lab, str(v)] for lab, v in parts or cand]
            return
        if not _consistent(ex, ex.tax) and _consistent(ex, s):
            ex.tax = s  # the model copied one of several tax lines; the printed lines add up
            ex.tax_lines = [[lab, str(v)] for lab, v in parts or cand]
            return
    if _between_subtotal_and_total(ex, text):
        return
    if ex.tax:
        ex.tax_lines = [[lab, str(v)] for lab, v in found if v == abs(ex.tax)][:1]


def _double_counted(ex: Extracted) -> None:
    """Shipping (or discount) copied twice: once as a line item and again outside the table."""
    for f in ("shipping", "discount"):
        v = getattr(ex, f)
        if v and not _consistent(ex, ex.tax) and any(li.amount == v for li in ex.line_items):
            setattr(ex, f, None)
            if _consistent(ex, ex.tax):
                continue
            setattr(ex, f, v)  # removing it didn't explain the total: keep what was read


# ---------------------------------------------------------------- PO number
_PO_LABEL = re.compile(r"\b(p\.?\s?o\.?(?:\s*/\s*subcontract)?|purchase\s+order|order\s*(no\.?|number|#)|your\s+order|cust(omer)?\s+po)"
                       r"\s*[:#.]?\s*(no\.?|number|#)?\s*[:#]?\s*$", re.I)
_NOT_PO = re.compile(r"\b(work\s+order|w\.?\s?o\.?|job|ticket|service\s+order|sales\s+order|case|ref(erence)?|"
                     r"account|acct|customer\s+(no|number|#|id)|quote|estimate|contract)\b[^:]*[:#]?\s*$", re.I)


_PO_VALUE = re.compile(r"(?i)\b(?:customer\s+|cust\.?\s+|your\s+)?(?:p\.?\s?o\.?|purchase\s+order)(?:\s*/\s*subcontract)?"
                       r"\s*(?:no\.?|number|#)?"
                       r"\s*[:#]?\s+([A-Z0-9][A-Z0-9/\-]{2,})\b")


def _po(ex: Extracted, text: str) -> None:
    po = (ex.po_number or "").strip()
    if not po:
        _recover_po(ex, text)
        return
    if re.match(r"(?i)p\.?o\.?[-\s#]", po):
        return  # the number itself says PO
    lines = [ln.strip() for ln in text.splitlines()]
    seen = False
    for i, ln in enumerate(lines):
        for m in re.finditer(re.escape(po), ln, re.I):
            seen = True
            # the model copied part of a printed token ("4150" of "PO-4150"): use the whole token
            a, b = m.start(), m.end()
            while a > 0 and not ln[a - 1].isspace() and ln[a - 1] not in ":#(":
                a -= 1
            while b < len(ln) and not ln[b].isspace() and ln[b] not in ",;)":
                b += 1
            token = ln[a:b].rstrip(".")
            if token != po and re.match(r"(?i)p\.?o\.?[-#]?\s?\w", token):
                ex.po_number = token
                return
            before = ln[:m.start()][-40:]
            if not before.strip() and i:
                before = lines[i - 1][-40:]  # value under its label
            if _PO_LABEL.search(before) and not _NOT_PO.search(before):
                return
    if seen:
        ex.po_number = None  # printed, but labelled as a work order / job / ticket, not a PO


def _recover_po(ex: Extracted, text: str) -> None:
    """The model left po_number empty, but the page labels a number as the PO: use it. Rules still check it
    against the PO list, so a bogus value becomes PO_NOT_FOUND rather than passing silently."""
    lines = [ln.strip() for ln in text.splitlines()]
    found = set()
    for i, ln in enumerate(lines):
        m = _PO_VALUE.search(ln)
        if m and re.search(r"\d", m.group(1)) and not _NOT_PO.search(ln[:m.start()]):
            # text glued by the PDF layout: "HL-4518Billed to" -> "HL-4518"
            found.add(re.sub(r"(?<=\d)[A-Z]?[a-z]{2,}.*$", "", m.group(1)))
        elif re.fullmatch(r"(?i)(customer\s+|your\s+)?(p\.?\s?o\.?|purchase\s+order)\s*(no\.?|number|#)?\s*:?", ln) \
                and i + 1 < len(lines) and re.fullmatch(r"[A-Z0-9][A-Z0-9/\-]{2,}", lines[i + 1]) \
                and re.search(r"\d", lines[i + 1]):
            found.add(lines[i + 1])  # label on one line, value under it
    if len(found) == 1:
        ex.po_number = found.pop()


# ---------------------------------------------------------------- ambiguous dates
def _numeric_forms(d: date, order: str) -> set[str]:
    a, b = (d.month, d.day) if order == "md" else (d.day, d.month)
    out = set()
    for sep in "/-.":
        for fa in (f"{a:02d}", str(a)):
            for fb in (f"{b:02d}", str(b)):
                out.add(f"{fa}{sep}{fb}{sep}{d.year}")
                out.add(f"{fa}{sep}{fb}{sep}{d.year % 100:02d}")
    return out


def _printed_as(d: date, text: str, order: str) -> bool:
    return any(re.search(r"(?<![\d/.\-])" + re.escape(f) + r"(?![\d/.\-])", text) for f in _numeric_forms(d, order))


def _swap(d: date) -> date | None:
    if d.day > 12 or d.day == d.month:
        return None
    try:
        return date(d.year, d.day, d.month)
    except ValueError:
        return None


def _anywhere(d: date, text: str) -> bool:
    """d printed on the page in any common format."""
    from .templates import _printed_forms  # local import: templates is heavier and imports models only
    low = text.casefold()
    return any(re.search(r"(?<![\w])" + re.escape(f.casefold()) + r"(?![\w])", low)
               for f, _ in _printed_forms("date", d.isoformat()))


def _misread_day_month(ex: Extracted, text: str) -> None:
    """The model swapped day and month of an unambiguous printed date ("3-Nov-2026" -> 2026-03-11)."""
    for f in ("invoice_date", "due_date"):
        try:
            d = date.fromisoformat(getattr(ex, f)) if getattr(ex, f) else None
        except ValueError:
            continue
        alt = _swap(d) if d else None
        if alt and not _anywhere(d, text) and _anywhere(alt, text):
            setattr(ex, f, alt.isoformat())


def _dates(ex: Extracted, text: str, received: date | None) -> None:
    _misread_day_month(ex, text)
    try:
        inv = date.fromisoformat(ex.invoice_date) if ex.invoice_date else None
    except ValueError:
        return
    if inv is None:
        return
    alt = _swap(inv)
    if alt is None:
        return
    # the model's reading and the swapped one must both come from the same printed numeric date
    read_md = _printed_as(inv, text, "md") and _printed_as(alt, text, "dm")
    read_dm = _printed_as(inv, text, "dm") and _printed_as(alt, text, "md")
    if not (read_md or read_dm):
        return
    due = None
    try:
        due = date.fromisoformat(ex.due_date) if ex.due_date else None
    except ValueError:
        pass

    def plausible(i: date, du: date | None) -> int:
        score = 0
        if received:
            if i > received + timedelta(days=1):
                score -= 2  # dated after it arrived
            elif (received - i).days > 120:
                score -= 1  # months older than it should be
        if du is not None and du < i:
            score -= 2
        return score

    due_alt = _swap(due) if due else None
    flip_due = due_alt is not None and (_printed_as(due, text, "md") and _printed_as(due_alt, text, "dm")
                                        or _printed_as(due, text, "dm") and _printed_as(due_alt, text, "md"))
    swapped_due = due_alt if flip_due else due
    if plausible(alt, swapped_due) > plausible(inv, due):
        ex.invoice_date = alt.isoformat()
        if flip_due:
            ex.due_date = due_alt.isoformat()
