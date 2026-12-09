"""Learned per-vendor parsers ("templates"): turn repeat invoices into zero-token extractions.

How it works
------------
1. learn(): after the LLM has extracted a *clean* invoice from a known vendor, record where every
   field sits in the text: the literal text around it on its line (or the heading line above it),
   the row format of the line items, and every other line verbatim (addresses, headings, footer).
2. apply(): a later document from that vendor is parsed with those anchors. It is accepted only if
     - every line is explained: a known static line, a known field line, or an item row;
     - required fields are present; and
     - the arithmetic is consistent.
   Otherwise apply() returns None and the pipeline falls back to the LLM. So an unexpected note,
   a new field, a changed layout, or injected instructions always gets a full read.

Templates are plain JSON data, never generated code. They are auditable and safe to store per tenant.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, asdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from .models import Extracted, LineItem, dec

MONEY = r"-?\$?-?[\d,]+\.\d{2}"
PRICE = r"-?\$?[\d,]+\.\d{2,4}"
QTY = r"-?[\d,]+(?:\.\d+)?"
ID = r"[A-Za-z0-9](?:[A-Za-z0-9/\-]|\s(?=[A-Za-z0-9]))*"  # allows "TPS 26 1043"
TEXT = r".+?"
DATE_FORMATS = [
    ("%m/%d/%Y", r"\d{1,2}/\d{1,2}/\d{4}"),
    ("%Y-%m-%d", r"\d{4}-\d{2}-\d{2}"),
    ("%d %b %Y", r"\d{1,2} [A-Z][a-z]{2} \d{4}"),
    ("%B %d, %Y", r"[A-Z][a-z]+ \d{1,2}, \d{4}"),
    ("%d %B %Y", r"\d{1,2} [A-Z][a-z]+ \d{4}"),
    ("%b %d, %Y", r"[A-Z][a-z]{2} \d{1,2}, \d{4}"),
    ("%d-%b-%Y", r"\d{1,2}-[A-Z][a-z]{2}-\d{4}"),
    ("%m.%d.%Y", r"\d{1,2}\.\d{1,2}\.\d{4}"),
    ("%d.%m.%Y", r"\d{1,2}\.\d{1,2}\.\d{4}"),
    ("%Y/%m/%d", r"\d{4}/\d{1,2}/\d{1,2}"),
    ("%d/%m/%Y", r"\d{1,2}/\d{1,2}/\d{4}"),
]
ROW_FORMATS = {
    "desc_qty_price_amount": rf"(?P<d>.+?) (?P<q>{QTY}) (?P<p>{PRICE}) (?P<a>{MONEY})",
    "desc_amount": rf"(?P<d>.+?) (?P<a>{MONEY})",
}
SUBLINE = rf"(?P<q>{QTY}) @ (?P<p>{PRICE})"  # "48,985 @ $0.184" under a desc_amount row

FIELDS = {  # field -> (kind, prefix keywords used to pick the right occurrence)
    "invoice_number": ("id", ["invoice", "number", "no", "#"]),
    "invoice_date": ("date", ["date", "issued"]),
    "due_date": ("date", ["due", "pay by", "payment due"]),
    "po_number": ("id", ["po", "purchase order", "order no"]),
    "subtotal": ("money", ["subtotal"]),
    "tax": ("money", ["tax"]),
    "shipping": ("money", ["shipping", "delivery", "freight", "pickup", "handling", "s&h"]),
    "discount": ("money", ["discount", "less"]),
    "total": ("money", ["total", "amount due", "balance due", "please pay", "pay this"]),
    "bank_account": ("id", ["acct", "account"]),
    "bank_name": ("text", ["remit", "ach"]),
}
REQUIRED = ["invoice_number", "invoice_date", "total", "bank_account"]
TOTAL_FIELDS = ("subtotal", "tax", "shipping", "discount", "total")
LABEL_REQUIRED = {"subtotal", "tax", "shipping", "discount", "total", "po_number", "due_date"}


@dataclass
class FieldSpec:
    field: str
    kind: str
    prefix: str  # literal text before the value on its line
    suffix: str  # literal text after the value on its line
    anchor: str | None = None  # literal previous line, when the value sits alone under a heading
    fmt: str | None = None  # date format
    # regex versions of prefix/suffix when they hold another field's value (e.g. "Invoice # {id} Issued
    # {date}"): that value changes on every invoice, so it is matched by shape, not literally
    prefix_re: str | None = None
    suffix_re: str | None = None
    ctx_refs: list = field(default_factory=list)  # [[field, fmt]] for named groups c0, c1.. in prefix/suffix_re

    def pattern(self) -> re.Pattern:
        val = _value_re(self.kind, self.fmt)
        pre = self.prefix_re if self.prefix_re is not None else re.escape(self.prefix)
        suf = self.suffix_re if self.suffix_re is not None else re.escape(self.suffix)
        return re.compile(pre + f"(?P<v>{val})" + suf)


def _value_re(kind: str, fmt: str | None) -> str:
    return {"money": MONEY, "id": ID, "text": TEXT}.get(kind) or dict(DATE_FORMATS)[fmt]


@dataclass
class Template:
    vendor_id: str
    text_method: str
    name_line: int
    fields: list[FieldSpec]
    items_after: str  # literal line right before the first item row
    row_format: str
    sublines: bool
    static: list[str] = field(default_factory=list)
    # fixed lines that repeat a field's value, e.g. "Please remit ... quoting invoice {invoice_number}.":
    # [regex with named groups e0, e1.., [[field, date format or None], ...]]; the repeated value must agree
    echo: list = field(default_factory=list)
    learned_from: str = ""
    uses: int = 0

    # ------------------------------------------------------------------ apply
    def apply(self, text: str) -> Extracted | None:
        lines = _lines(text)
        if self.name_line >= len(lines):
            return None
        explained = [False] * len(lines)
        static = set(self.static)
        for i, ln in enumerate(lines):
            if ln in static:
                explained[i] = True

        values: dict[str, str] = {}
        field_lines: set[int] = set()
        repeats: list[tuple[str, str, str | None]] = []  # (field, raw value, fmt) seen beside another field
        for spec in self.fields:
            pat = spec.pattern()
            found = set()
            for i, ln in enumerate(lines):
                if spec.anchor is not None and (i == 0 or lines[i - 1] != spec.anchor):
                    continue
                m = pat.fullmatch(ln)
                if m:
                    found.add(m.group("v"))
                    repeats += [(f, m.group(f"c{j}"), fmt) for j, (f, fmt) in enumerate(spec.ctx_refs)]
                    explained[i] = True
                    field_lines.add(i)
            if len(found) > 1:
                return None  # ambiguous: let the LLM read it
            if found:
                values[spec.field] = found.pop()

        # line items: rows between items_after and the first totals line
        try:
            start = lines.index(self.items_after) + 1
        except ValueError:
            return None
        total_specs = [s for s in self.fields if s.field in TOTAL_FIELDS]
        row_re, sub_re = re.compile(ROW_FORMATS[self.row_format]), re.compile(SUBLINE)
        items: list[LineItem] = []
        i = start
        while i < len(lines) and not any(s.pattern().fullmatch(lines[i]) for s in total_specs):
            m = row_re.fullmatch(lines[i])
            if not m:
                return None
            q, p = m.groupdict().get("q"), m.groupdict().get("p")
            explained[i] = True
            if self.sublines and i + 1 < len(lines):
                sm = sub_re.fullmatch(lines[i + 1])
                if sm:
                    q, p = sm.group("q"), sm.group("p")
                    explained[i + 1] = True
                    i += 1
            # quantity/unit price only when printed in a column we read; never invent "1 x amount"
            items.append(LineItem(m.group("d"), dec(q) if q else None, dec(p) if p else None, dec(m.group("a"))))
            i += 1

        for f, raw, fmt in repeats:  # e.g. the invoice number quoted again in the remittance line
            if f not in values or _norm_val(f, raw, fmt) != _norm_val(f, values[f], self._fmt(f)):
                return None
        for i, ln in enumerate(lines):
            if explained[i]:
                continue
            for rx, refs in self.echo:
                m = re.fullmatch(rx, ln)
                if not m:
                    continue
                for j, (f, fmt) in enumerate(refs):
                    if f not in values or _norm_val(f, m.group(f"e{j}"), fmt) != \
                            _norm_val(f, values[f], self._fmt(f)):
                        return None  # the document repeats a different value: let the LLM read it
                explained[i] = True
                break

        if not all(explained):
            return None  # an unexpected line: a note, new field or changed layout → full read
        ex = Extracted(
            doc_type="invoice", vendor_name=lines[self.name_line],
            invoice_number=values.get("invoice_number"),
            invoice_date=_iso(values.get("invoice_date"), self._fmt("invoice_date")),
            due_date=_iso(values.get("due_date"), self._fmt("due_date")),
            po_number=values.get("po_number"), line_items=items,
            subtotal=dec(values.get("subtotal")), tax=dec(values.get("tax")), total=dec(values.get("total")),
            shipping=dec(values.get("shipping")), discount=dec(values.get("discount")),
            bank_name=values.get("bank_name"), bank_account=values.get("bank_account"))
        return ex if valid(ex) else None

    def _fmt(self, f: str) -> str | None:
        return next((s.fmt for s in self.fields if s.field == f), None)


def valid(ex: Extracted) -> bool:
    """Accept a parse only if it is complete and internally consistent."""
    if any(getattr(ex, f) in (None, "") for f in REQUIRED) or not ex.line_items:
        return False
    s = sum((li.amount for li in ex.line_items), Decimal(0))
    sub = ex.subtotal if ex.subtotal is not None else s
    extra = (ex.tax or 0) + (ex.shipping or 0) - abs(ex.discount or 0)
    return abs(s - sub) <= Decimal("0.01") and abs(sub + extra - ex.total) <= Decimal("0.01")


# ---------------------------------------------------------------------- learning

def learn(text: str, ex: Extracted, vendor_id: str, vendor_name: str, text_method: str,
          doc_id: str = "") -> Template | None:
    """Build a template from a clean, LLM-extracted invoice. Returns None if it can't reproduce it."""
    if ex.doc_type != "invoice" or not valid(ex):
        return None
    lines = _lines(text)
    used: set[int] = set()

    name_line = next((i for i, ln in enumerate(lines) if ln.casefold() == vendor_name.casefold()), None)
    if name_line is None:
        return None

    specs: list[FieldSpec] = []
    for f, (kind, keywords) in FIELDS.items():
        val = getattr(ex, f)
        if val in (None, "") or (f in ("tax", "shipping", "discount") and val == 0):
            continue
        spec, line_i = _locate(lines, f, kind, keywords, val)
        if spec is None:
            if f in REQUIRED:
                return None
            continue
        specs.append(spec)
        used.add(line_i)

    # item rows: find the row format that reproduces the LLM's line items
    want = [li.amount for li in ex.line_items]
    first = _find_row(lines, ex.line_items[0])
    if first is None or first == 0:
        return None
    totals = [s for s in specs if s.field in TOTAL_FIELDS]
    tpl = None
    for fmt_name in ROW_FORMATS:
        for sub in (False, True):
            cand = Template(vendor_id, text_method, name_line, specs, lines[first - 1], fmt_name, sub)
            rows, row_lines = _rows(cand, lines, first, totals)
            if rows is not None and [r.amount for r in rows] == want:
                tpl = cand
                used |= row_lines
                break
        if tpl:
            break
    if tpl is None:
        return None

    tpl.static = [ln for i, ln in enumerate(lines) if i not in used]
    _generalize(tpl, ex)
    tpl.learned_from = doc_id
    # self-test: the template must reproduce the extraction it was learned from
    got = tpl.apply(text)
    if got is None or not _same(got, ex):
        return None
    return tpl


def _locate(lines, f, kind, keywords, val):
    cands = []  # (score, line_i, start, end, fmt)
    for printed, fmt in _printed_forms(kind, val):
        for i, ln in enumerate(lines):
            for m in re.finditer(re.escape(printed), ln):
                s, e = m.start(), m.end()
                if kind == "money":  # extend over "$" / "-" and reject partial numbers
                    while s > 0 and ln[s - 1] in "$-":
                        s -= 1
                    if (s > 0 and (ln[s - 1].isdigit() or ln[s - 1] in ",.")) or \
                            (e < len(ln) and (ln[e].isdigit() or ln[e] == ",")):
                        continue
                elif kind == "id":
                    if (s > 0 and ln[s - 1].isalnum()) or (e < len(ln) and ln[e].isalnum()):
                        continue
                context = (ln[:s] or (lines[i - 1] if i else "")).casefold()
                score = sum(k in context for k in keywords)
                if f == "total" and "subtotal" in context:
                    score -= 5
                cands.append((score, i, s, e, fmt))
    if f in LABEL_REQUIRED:
        cands = [c for c in cands if c[0] > 0]  # optional amounts must sit next to their label
    if not cands:
        return None, None
    best = max(cands, key=lambda c: (c[0], c[1] if f == "total" else -c[1]))
    _, i, s, e, fmt = best
    ln = lines[i]
    prefix, suffix = ln[:s], ln[e:]
    anchor = lines[i - 1] if (prefix.strip() == "" and i > 0) else None
    spec = FieldSpec(f, kind, prefix, suffix, anchor, fmt)
    m = spec.pattern().fullmatch(ln)
    if not m or m.group("v") != ln[s:e]:
        return None, None
    return spec, i


def _printed_forms(kind, val):
    if kind == "money":
        d = Decimal(str(val))
        yield f"{abs(d):,.2f}", None
        yield f"{abs(d):.2f}", None
    elif kind == "date":
        try:
            d = date.fromisoformat(str(val))
        except ValueError:
            return
        for fmt, _ in DATE_FORMATS:
            padded = d.strftime(fmt)
            yield padded, fmt
            # %-d / %-m are glibc/BSD only; Windows strftime rejects them
            unpadded = d.strftime(fmt.replace("%d", str(d.day)).replace("%m", str(d.month)))
            if unpadded != padded:
                yield unpadded, fmt
    else:
        yield str(val), None


def _occurrences(ln: str, kind: str, printed: str):
    """(start, end) of printed in ln, not as part of a longer number/code."""
    for m in re.finditer(re.escape(printed), ln):
        s, e = m.start(), m.end()
        if kind == "money":
            while s > 0 and ln[s - 1] in "$-":
                s -= 1
            if (s > 0 and (ln[s - 1].isdigit() or ln[s - 1] in ",.")) or \
                    (e < len(ln) and (ln[e].isdigit() or ln[e] == ",")):
                continue
        elif kind in ("id", "date"):
            if (s > 0 and ln[s - 1].isalnum()) or (e < len(ln) and ln[e].isalnum()):
                continue
        yield s, e


def _variable_parts(ln: str, ex: Extracted, skip: str | None = None):
    """Spans in ln that print one of ex's field values: [(start, end, field, kind, date fmt)]."""
    spans = []
    for f, (kind, _) in FIELDS.items():
        val = getattr(ex, f)
        if f == skip or kind == "text" or val in (None, "") or (kind == "money" and Decimal(str(val)) == 0):
            continue
        if kind == "id" and len(str(val)) < 4:
            continue  # too short to tell apart from ordinary text
        for printed, fmt in _printed_forms(kind, val):
            for s, e in _occurrences(ln, kind, printed):
                if not any(s < b and a < e for a, b, *_ in spans):
                    spans.append((s, e, f, kind, fmt))
    return sorted(spans)


def _generalize(tpl: Template, ex: Extracted) -> None:
    # 1) a field's prefix/suffix that contains another field's value (several fields on one line)
    for spec in tpl.fields:
        for part in ("prefix", "suffix"):
            txt = getattr(spec, part)
            spans = _variable_parts(txt, ex, skip=spec.field)
            if spans:
                rx, pos = "", 0
                for s, e, f, kind, fmt in spans:
                    rx += re.escape(txt[pos:s]) + f"(?P<c{len(spec.ctx_refs)}>{_value_re(kind, fmt)})"
                    spec.ctx_refs.append([f, fmt])
                    pos = e
                setattr(spec, part + "_re", rx + re.escape(txt[pos:]))
    # 2) fixed lines that repeat a value (remittance sentences, "Re: Invoice No. ...")
    keep = []
    for ln in tpl.static:
        spans = _variable_parts(ln, ex)
        if not spans:
            keep.append(ln)
            continue
        rx, pos, refs = "", 0, []
        for j, (s, e, f, kind, fmt) in enumerate(spans):
            rx += re.escape(ln[pos:s]) + f"(?P<e{j}>{_value_re(kind, fmt)})"
            refs.append([f, fmt])
            pos = e
        tpl.echo.append([rx + re.escape(ln[pos:]), refs])
    tpl.static = keep


def _norm_val(f: str, raw: str, fmt: str | None):
    kind = FIELDS[f][0]
    if kind == "money":
        return dec(raw)
    if kind == "date":
        return _iso(raw, fmt)
    return " ".join(raw.split()).casefold()


def _find_row(lines, item: LineItem) -> int | None:
    amt = f"{abs(item.amount):,.2f}"
    for i, ln in enumerate(lines):
        if amt in ln and item.description[:12].casefold() in ln.casefold():
            return i
    return None


def _rows(tpl: Template, lines, first, totals):
    row_re, sub_re = re.compile(ROW_FORMATS[tpl.row_format]), re.compile(SUBLINE)
    out, used, i = [], set(), first
    while i < len(lines) and not any(s.pattern().fullmatch(lines[i]) for s in totals):
        m = row_re.fullmatch(lines[i])
        if not m:
            return None, set()
        used.add(i)
        if tpl.sublines and i + 1 < len(lines) and sub_re.fullmatch(lines[i + 1]):
            used.add(i + 1)
            i += 1
        out.append(LineItem(m.group("d"), None, None, dec(m.group("a"))))
        i += 1
    return out, used


def _same(a: Extracted, b: Extracted) -> bool:
    keys = ["invoice_number", "invoice_date", "due_date", "po_number", "subtotal", "tax", "shipping", "discount",
            "total", "bank_account"]
    norm = lambda v: None if v in (None, "", 0) else str(v).strip().casefold()  # noqa: E731
    money = lambda v: None if v in (None, "") or Decimal(str(v)) == 0 else Decimal(str(v))  # noqa: E731
    for k in keys:
        f = money if k in TOTAL_FIELDS else norm
        if k == "subtotal" and None in (a.subtotal, b.subtotal):
            continue  # an unprinted subtotal is legitimately absent from the template
        if f(getattr(a, k)) != f(getattr(b, k)):
            return False
    if [li.amount for li in a.line_items] != [li.amount for li in b.line_items]:
        return False
    # where the model read a real quantity/unit price, the parser must read the same one; a row format
    # that folds "10 31.40" into the description would otherwise lose them (and break price checks)
    for x, y in zip(a.line_items, b.line_items):
        if (_informative(x) or _informative(y)) and (x.quantity, x.unit_price) != (y.quantity, y.unit_price):
            return False
    return True


def _informative(li: LineItem) -> bool:
    """A line whose quantity/unit price say more than "1 x amount"."""
    return li.quantity is not None and li.unit_price is not None and not (
        li.quantity == 1 and li.unit_price == li.amount)


def _iso(s: str | None, fmt: str | None) -> str | None:
    if not s or not fmt:
        return None
    try:
        return datetime.strptime(s, fmt).date().isoformat()
    except ValueError:
        return None


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


# ---------------------------------------------------------------------- storage

class TemplateStore:
    """Per-tenant JSON file of templates, keyed by vendor and text method (text vs OCR)."""

    MAX_PER_VENDOR = 3

    def __init__(self, path: Path):
        self.path = path
        self.templates: list[Template] = []
        if path.exists():
            for d in json.loads(path.read_text()):
                d["fields"] = [FieldSpec(**f) for f in d["fields"]]
                self.templates.append(Template(**d))

    def for_vendor(self, vendor_id: str, text_method: str) -> list[Template]:
        return [t for t in self.templates if t.vendor_id == vendor_id and t.text_method == text_method]

    def add(self, t: Template):
        same = self.for_vendor(t.vendor_id, t.text_method)
        if len(same) >= self.MAX_PER_VENDOR:
            self.templates.remove(min(same, key=lambda x: x.uses))
        self.templates.append(t)
        self.save()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps([asdict(t) for t in self.templates], indent=1))
