"""Facts read straight from a document's text, for the rules that compare invoices with client facts.

Deterministic and grounded in what is printed: no LLM, so no prompt change and no extra tokens. Each
reader returns None when the page doesn't say, and the rule that needs it then does nothing.

- dates in any printed style, resolved against the invoice date when the year or day/month order is
  left open ("Oct 10", "11/02/26", "30/11/2026", "24-Nov-26", "2026.10.30");
- work / service period, rental off-rent date and billed-through date;
- meter readings and delivery-ticket totals (to compare with the quantity billed);
- ship-to / jobsite / service-location addresses;
- subcontractor progress billing: schedule-of-values lines billed this period, retainage withheld,
  previous certificates, and the conditional lien waiver (amount, signature).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"

_DATE_RES = [
    ("iso", re.compile(r"\b(\d{4})[-./](\d{1,2})[-./](\d{1,2})\b")),
    ("mdy_name", re.compile(rf"\b{_MON}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?(?:\s+(\d{{4}}))?\b", re.I)),
    ("dmy_name", re.compile(rf"\b(\d{{1,2}})[\s-]+{_MON}[\s,-]+(\d{{2,4}})\b", re.I)),
    ("num", re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})\b")),
    ("md", re.compile(r"\b(\d{1,2})/(\d{1,2})\b(?![/.\d])")),
]


def _mk(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _year(y: str | None, ref: date) -> int:
    if not y:
        return ref.year
    y = int(y)
    return y + 2000 if y < 100 else y


def parse_dates(s: str, ref: date) -> list[date]:
    """Every date printed in s, in order. Missing years and ambiguous day/month are resolved by the
    reading closest to ref (the invoice date)."""
    found: list[tuple[int, date]] = []
    taken: list[tuple[int, int]] = []

    def free(a, b):
        return all(b <= x or a >= y for x, y in taken)

    for kind, rx in _DATE_RES:
        for m in rx.finditer(s):
            if not free(m.start(), m.end()):
                continue
            g = m.groups()
            cands: list[date | None] = []
            if kind == "iso":
                cands = [_mk(int(g[0]), int(g[1]), int(g[2]))]
            elif kind == "mdy_name":
                mo = MONTHS[g[0][:3].lower()]
                cands = [_mk(_year(g[2], ref), mo, int(g[1]))]
                if not g[2]:
                    cands += [_mk(ref.year - 1, mo, int(g[1])), _mk(ref.year + 1, mo, int(g[1]))]
            elif kind == "dmy_name":
                cands = [_mk(_year(g[2], ref), MONTHS[g[1][:3].lower()], int(g[0]))]
            elif kind == "num":
                a, b, y = int(g[0]), int(g[1]), _year(g[2], ref)
                cands = [_mk(y, a, b), _mk(y, b, a)]
            elif kind == "md":
                a, b = int(g[0]), int(g[1])
                cands = [_mk(y, a, b) for y in (ref.year - 1, ref.year, ref.year + 1)]
            cands = [c for c in cands if c]
            if cands:
                best = min(cands, key=lambda c: abs((c - ref).days))
                if abs((best - ref).days) <= 400:
                    found.append((m.start(), best))
                    taken.append((m.start(), m.end()))
    return [d for _, d in sorted(found, key=lambda x: x[0])]


def _labelled_dates(text: str, label: re.Pattern, ref: date, window: int = 60) -> list[date]:
    out = []
    for m in label.finditer(text):
        tail = text[m.end():m.end() + window].split("\n")[0]
        out += parse_dates(tail, ref)
    return out


# ---------------------------------------------------------------- work period
_PERIOD = re.compile(r"(?<!policy )(?<!coverage )\b(work\s+dates?|billing\s+period|service\s+period"
                     r"|period\s+(?:to|ending|through|covered)|through\s+date\s+of\s+work|final\s+work\s+date"
                     r"|dates?\s+of\s+(?:work|service)|work\s+performed\s+(?:through|from))\b\s*:?", re.I)


def work_period(text: str, ref: date) -> tuple[date | None, date | None]:
    """(first, last) date of the work billed, from labels such as 'Work dates 11/2/2026 - 11/20/2026',
    'Billing period Oct 1 - Oct 10', 'Period to October 14, 2026', 'Through date of work: ...'."""
    ds = _labelled_dates(text, _PERIOD, ref)
    if not ds:
        return None, None
    return min(ds), max(ds)


# ---------------------------------------------------------------- rental
_OFF_RENT = re.compile(r"\b(off[\s-]?rent(?:\s+(?:called|date|on))?|called\s+off(?:\s+rent)?|date\s+returned"
                       r"|returned(?:\s+on)?)\b\s*:?", re.I)
_BILLED_THROUGH = re.compile(r"\b(billed\s+(?:through|thru|to)|rental\s+(?:through|to)|period\s+end(?:ing)?)\b\s*:?",
                             re.I)


def rental_dates(text: str, ref: date) -> tuple[date | None, date | None]:
    """(off-rent date, billed-through date) printed on a rental invoice; None when not printed.
    The terms page's prose ('charges stop on the date the customer calls ... off rent') has no date."""
    off = [d for ln in text.splitlines() if _OFF_RENT.search(ln) and len(ln) < 80
           for d in _labelled_dates(ln, _OFF_RENT, ref, 30)]
    thru = [d for ln in text.splitlines() if _BILLED_THROUGH.search(ln) and len(ln) < 80
            for d in _labelled_dates(ln, _BILLED_THROUGH, ref, 30)]
    return (min(off) if off else None), (max(thru) if thru else None)


# ---------------------------------------------------------------- quantities delivered
_NUMTOK = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_METER = re.compile(rf"(?<![\d.,/])({_NUMTOK})\s*[-–]\s*({_NUMTOK})(?![\d/])")


def _d(s: str) -> Decimal | None:
    try:
        return Decimal(s.replace(",", ""))
    except InvalidOperation:
        return None


def meter_readings(line: str) -> Decimal | None:
    """'tank T-2 19,229.5-19,689.5 640.0 ...' -> 460.0 (end - start). Only on pages that talk about meters."""
    for m in _METER.finditer(line):
        a, b = _d(m.group(1)), _d(m.group(2))
        if a is not None and b is not None and b > a and a >= 100 and ("." in m.group(1) or "," in m.group(1)):
            return b - a
    return None


_DELIVERED = re.compile(rf"\btotal\s+(?:delivered|quantity\s+delivered|tickets?)\s*:?\s*({_NUMTOK})\b", re.I)


def delivered_total(text: str) -> tuple[Decimal, str] | None:
    """('Total delivered 31.5', unit words of the ticket table header such as 'cu yd')."""
    m = _DELIVERED.search(text)
    if not m:
        return None
    unit = ""
    head = text[:m.start()].splitlines()
    for ln in reversed(head[-15:]):
        u = re.search(r"\b(cu\.?\s*yd|cy|gal(?:lons?)?|tons?|loads?|yd3|m3)\b", ln, re.I)
        if u and re.search(r"ticket", ln, re.I):
            unit = u.group(1)
            break
    return _d(m.group(1)), unit


# ---------------------------------------------------------------- addresses
_STREET = re.compile(r"(?<![\w-])(\d{1,6}(?:-\d{1,6})?)\s+([A-Za-z][A-Za-z.' ]{1,40}?)\s+(st|street|ave|avenue|rd|road|blvd"
                     r"|boulevard|lane|ln|way|dr|drive|pkwy|parkway|ct|court|pl|place|ter|terrace|cir|circle|spur"
                     r"|knoll|trail|trl|run|pike|hwy|highway|row|loop|path|walk)\b\.?", re.I)
_SHIP_LABEL = re.compile(r"\b(ship(?:ped)?\s+to|deliver(?:ed|y)\s+(?:to|address|location)|jobsite|job\s+site"
                         r"|service\s+(?:location|address)|pour\s+location|site\s+address|project\s+address"
                         r"|property\s+address)\b", re.I)


def ship_to_addresses(text: str) -> list[str]:
    """Street addresses printed under a ship-to / jobsite / delivery / service-location label (the label line
    and the next 7 lines, which covers 'SOLD TO SHIP TO' blocks printed side by side)."""
    lines = text.splitlines()
    out = []
    for i, ln in enumerate(lines):
        if _SHIP_LABEL.search(ln):
            for nxt in lines[i:i + 8]:
                for m in _STREET.finditer(nxt):
                    a = " ".join(m.group(0).split())
                    if a not in out:
                        out.append(a)
    return out


# ---------------------------------------------------------------- progress billing
_PROGRESS = re.compile(r"\b(progress\s+(?:invoice|billing)|payment\s+application|application\s+(?:no|for\s+payment)"
                       r"|schedule\s+of\s+values|less\s+(?:\d+%\s+)?retainage|retainage\s+(?:held|withheld|\d+%))", re.I)
_RET_RELEASE = re.compile(r"\b(release\s+of\s+retainage|retainage\s+release)\b", re.I)
_WAIVER = re.compile(r"\b(waiver\s+and\s+release|release\s+of\s+lien|lien\s+waiver|waiver\s+of\s+lien)\b", re.I)
_WAIVER_AMT = re.compile(rf"\b(?:amount\s+of\s+(?:this\s+)?payment|payment\s+amount|amount)\s*:?\s*\$?\s*({_NUMTOK})", re.I)
_SIGNED = re.compile(r"^\s*(signature|signed|claimant'?s?\s+signature)\b(.*)$", re.I | re.M)
_LATER = re.compile(r"\b(waiver|release)\b[^.\n]{0,40}\b(to\s+follow|under\s+separate\s+cover|will\s+be\s+sent|pending)\b"
                    r"|\b(to\s+follow|under\s+separate\s+cover)\b[^.\n]{0,40}\bwaiver\b", re.I)
_SOV_HEAD = re.compile(r"\b(previous|prev\.?)\b.*\b(this\s+(?:period|invoice|application)|current)\b", re.I)
_RET_THIS = re.compile(rf"\bless\s+(?:\d+(?:\.\d+)?\s*%\s+)?(?:retainage|retention)(?:\s*\(?\s*\d+(?:\.\d+)?\s*%\s*\)?)?\s*:?"
                       rf"\s*-?\s*\$?\s*-?\s*\$?({_NUMTOK})", re.I)
_PREV_CERT = re.compile(rf"\bless\s+previous\s+(?:certificates?|payments?|billings?)(?:\s+for\s+payment)?\s*\$?\s*({_NUMTOK})",
                        re.I)
_THIS_WORK = re.compile(rf"\b(?:work\s+completed\s+this\s+period|total\s+this\s+(?:invoice|period|application))\s*:?"
                        rf"\s*\$?\s*({_NUMTOK})", re.I)
_CO = re.compile(r"\b(?:CO|C\.O\.|change\s+order)\s*[-#]?\s*0*(\d{1,3})\b", re.I)


@dataclass
class Progress:
    is_progress: bool = False
    is_retainage_release: bool = False
    lines: list[tuple[str, Decimal]] = field(default_factory=list)  # (description, this-period amount)
    this_period: Decimal | None = None  # work billed this period, before retainage
    retainage: Decimal | None = None  # withheld on this period's work (0 when the page says so)
    previous_certified: Decimal | None = None  # "less previous certificates for payment"
    previous_billed: Decimal | None = None  # sum of the schedule's "previous" column
    change_orders: dict[str, Decimal] = field(default_factory=dict)  # "CO-03" -> amount billed this period
    waiver: bool = False
    waiver_amount: Decimal | None = None
    waiver_signed: bool = False
    waiver_to_follow: bool = False


def progress_billing(text: str) -> Progress:
    p = Progress()
    p.is_progress = bool(_PROGRESS.search(text))
    p.is_retainage_release = bool(_RET_RELEASE.search(text))
    m = _THIS_WORK.search(text)
    if m:
        p.this_period = _d(m.group(1))
    m = _RET_THIS.search(text)
    if m:
        p.retainage = _d(m.group(1))
    m = _PREV_CERT.search(text)
    if m:
        p.previous_certified = _d(m.group(1))
    _schedule(text, p)
    # lien waiver: its heading, the amount it covers and a signature with a name after it
    w = _WAIVER.search(text)
    if w and re.search(r"\b(conditional|unconditional|claimant)\b", text[w.start():w.start() + 400], re.I):
        p.waiver = True
        body = text[w.start():]
        a = _WAIVER_AMT.search(body)
        p.waiver_amount = _d(a.group(1)) if a else None
        s = _SIGNED.search(body)
        if s:
            after = (s.group(2) + "\n" + body[s.end():].split("\n", 2)[1] if "\n" in body[s.end():] else s.group(2))
            p.waiver_signed = bool(re.search(r"[A-Za-z]{2,}\s+[A-Za-z]{2,}", re.sub(r"\b(date|signature)\b", "",
                                                                                   after, flags=re.I)))
    p.waiver_to_follow = bool(_LATER.search(text))
    return p


def _schedule(text: str, p: Progress) -> None:
    """Schedule-of-values table: header with a 'previous' and a 'this period/invoice' column; rows end with one
    number per numeric column. Reads (description, this-period amount) for every row."""
    lines = text.splitlines()
    for i, head in enumerate(lines):
        if not _SOV_HEAD.search(head):
            continue
        cols = _columns(head)
        if "this" not in cols or "prev" not in cols:
            continue
        k, ti, pi = len(cols), cols.index("this"), cols.index("prev")
        rows, prev_sum = [], Decimal(0)
        for ln in lines[i + 1:i + 60]:
            if re.match(r"\s*(totals?|contract\s+value|billed\s+to\s+date|page\s+\d)", ln, re.I):
                break
            toks = re.findall(rf"(?<![\w.-])-?(?:{_NUMTOK})(?![\w.])", ln)
            if len(toks) < k:
                continue
            nums = [_d(t) for t in toks[-k:]]
            if any(n is None for n in nums):
                continue
            # description = text before the numeric columns, without the leading item number
            cut = ln
            for t in toks[-k:]:
                cut = cut[:cut.rfind(t)]
            desc = re.sub(r"^\s*\d+\s+", "", cut).strip(" .:;")
            if not re.search(r"[A-Za-z]", desc):
                continue
            rows.append((desc, nums[ti]))
            prev_sum += nums[pi]
        if rows:
            p.lines = [(d, a) for d, a in rows if a != 0]
            p.previous_billed = prev_sum
            for d, a in rows:
                m = _CO.match(d)
                if m and a != 0:
                    p.change_orders[f"CO-{int(m.group(1)):02d}"] = a
            return


_COLS = [("sched", r"scheduled(?:\s+value)?|contract\s+value|\bvalue\b|original"),
         ("prev", r"prev(?:ious|\.)?(?:\s+billed|\s+applications?)?"),
         ("this", r"this\s+(?:period|invoice|application)|current"),
         ("todate", r"(?:total\s+)?(?:completed\s+)?to\s+date"),
         ("pct", r"%"),
         ("bal", r"balance(?:\s+to\s+finish)?|remaining")]


def _columns(head: str) -> list[str]:
    hits = []
    for name, rx in _COLS:
        for m in re.finditer(rx, head, re.I):
            hits.append((m.start(), name))
            break
    return [n for _, n in sorted(hits)]


def change_order_numbers(s: str) -> set[str]:
    return {f"CO-{int(m.group(1)):02d}" for m in _CO.finditer(s or "")}


def within(d: date | None, lo: date | None, hi: date | None, slack: int = 0) -> bool:
    if d is None:
        return True
    return (lo is None or d >= lo - timedelta(days=slack)) and (hi is None or d <= hi + timedelta(days=slack))
