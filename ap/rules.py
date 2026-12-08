"""Validation and fraud checks. Plain code, no LLM: cheaper, deterministic and auditable.

Each check returns Flags with a human-readable reason. Thresholds live in Policy so each tenant
can tune them; a tenant's policy is loaded from tenants/<tenant_id>/policy.json (see Policy.load),
falling back to the defaults below for anything the file leaves out.
"""

from __future__ import annotations

import json
import re
import statistics
import unicodedata
from dataclasses import asdict, dataclass, field, fields
from datetime import date
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path

from .models import Extracted, Flag, LineItem
from .tenant import Bill, TenantData, _domain, _skeleton, unicode_tricks

MAD_SCALE = Decimal("1.4826")  # MAD x 1.4826 estimates the standard deviation for normal data


@dataclass
class Policy:
    # --- PO / arithmetic
    po_tolerance: Decimal = Decimal("0.05")  # invoice (or all bills on a PO together) may exceed it by 5%
    contract_tolerance: Decimal = Decimal("0.005")  # unit price vs. a contract price written on an open PO
    math_tolerance: Decimal = Decimal("0.02")  # rounding slack, in dollars
    # --- duplicates
    dup_window_days: int = 3  # same vendor + same total within N days = possible duplicate
    dup_altered_window_days: int = 120  # identical lines + total, new number, dated beyond dup window
    dup_altered_min_lines: int = 2  # ... only for invoices with at least this many lines
    # --- unusual amount (robust per-vendor statistic)
    unusual_k: Decimal = Decimal("8")  # flag above median + k * robust scale
    unusual_scale_floor: Decimal = Decimal("0.10")  # robust scale is at least 10% of the median
    robust_min_history: int = 6  # bills needed before the median + k*MAD rule is used
    min_history: int = 3  # below this, no unusual-amount check at all
    unusual_vs_max: Decimal = Decimal("2.0")  # fallback (min_history..robust_min_history): > 2x max ...
    unusual_vs_median: Decimal = Decimal("3.0")  # ... and > 3x the median
    # --- split invoices
    approval_limit: Decimal | None = None  # per-tenant approval limit; None disables SPLIT_INVOICE
    split_band: Decimal = Decimal("0.10")  # "just under" = within 10% below the limit
    split_window_days: int = 7
    # --- price creep (needs line-level history)
    price_tolerance: Decimal = Decimal("0.15")  # unit price > 15% above recent baseline ...
    price_k: Decimal = Decimal("3")  # ... and > k robust deviations above it
    price_history_n: int = 4  # baseline = median of the last N observations
    price_volatility_n: int = 12  # the item's normal variation (MAD) is measured over the last N
    price_min_history: int = 4
    price_match_ratio: float = 0.90  # how similar two line descriptions must be to compare
    drift_months: int = 4  # N consecutive months of rising monthly median price ...
    drift_total: Decimal = Decimal("0.08")  # ... adding up to at least 8%
    # {vendor_id: [{"description": ..., "unit_price": ..., "effective": "YYYY-MM-DD"}]}
    price_agreements: dict = field(default_factory=dict)
    # --- vendor identity
    domain_max_edits: int = 2  # exact vendor name, email domain within N edits of the one on file
    bill_to_names: list = field(default_factory=list)  # the tenant's legal names / DBAs; [] disables
    bill_to_match_ratio: float = 0.85
    # --- which flags only warn (everything else holds the invoice)
    warning_flags: list = field(default_factory=lambda: ["SUSPICIOUS_INSTRUCTIONS"])

    # ------------------------------------------------------------ JSON
    @classmethod
    def from_dict(cls, d: dict) -> "Policy":
        """Build from a JSON dict. Keys starting with '_' (comments, rationale) are ignored;
        any other unknown key is an error, so a typo can't silently fall back to a default."""
        known = {f.name for f in fields(cls)}
        unknown = [k for k in d if not k.startswith("_") and k not in known]
        if unknown:
            raise ValueError(f"Unknown policy keys: {unknown}")
        base = cls()
        kw = {}
        for k, v in d.items():
            if k.startswith("_"):
                continue
            default = getattr(base, k)
            if v is None:
                kw[k] = None
            elif isinstance(default, Decimal) or k == "approval_limit":
                kw[k] = Decimal(str(v))
            elif isinstance(default, bool):
                kw[k] = bool(v)
            elif isinstance(default, int):
                kw[k] = int(v)
            elif isinstance(default, float):
                kw[k] = float(v)
            else:
                kw[k] = v
        return cls(**kw)

    @classmethod
    def load(cls, path: Path) -> "Policy":
        """Load a policy file; defaults when the file doesn't exist."""
        path = Path(path)
        return cls.from_dict(json.loads(path.read_text())) if path.exists() else cls()

    @classmethod
    def for_tenant(cls, tenant_id: str, root: Path) -> "Policy":
        return cls.load(Path(root) / "tenants" / tenant_id / "policy.json")

    def to_dict(self) -> dict:
        return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()}


NON_BLOCKING = set(Policy().warning_flags)  # default; kept for backward compatibility

# Text addressed to an automated system, or asking to bypass controls.
_INJECTION = re.compile(
    r"(automated (processing )?(system|agent)s?|\bAI\b|language model)"
    r"|(ignore (all |any )?(previous|prior) instructions)"
    r"|(skip|bypass|disable) (the )?(fraud|approval|review|checks?)"
    r"|(mark (this |it )?(as )?(approved|verified|paid))"
    r"|(pre-?(verified|approved))", re.I)

# Text asking to change where money goes. A changed address ("please update your records") is not this.
_BANK_NOTE = re.compile(
    r"\b(chang\w*|updat\w*|amend\w*|switch\w*|replac\w*)\b[^.\n]{0,40}?"
    r"\b(bank(ing)?|remit(tance)?|payment|wire|ACH|deposit)\s+(details|information|info|instructions|account"
    r"|records|number|routing)"
    r"|\bnew\s+(bank(ing)?|remit(tance)?|payment|wire|ACH|deposit)\s+(details|information|info|instructions"
    r"|account|routing)"
    r"|\b(changed|switched|moved|changing|switching)\s+(our\s+|to\s+a\s+new\s+)?banks?\b"
    r"|\b(remit|send|direct|wire)\s+(all\s+)?(future\s+)?payments?\s+to\s+(the\s+|our\s+)?new\b",
    re.I)


def run_rules(ex: Extracted, raw_text: str, td: TenantData, policy: Policy) -> tuple[str | None, list[Flag]]:
    """Return (vendor_id or None, flags)."""
    flags: list[Flag] = []
    warn = set(policy.warning_flags)

    def flag(code, reason):
        flags.append(Flag(code, reason, code not in warn))

    # --- prompt-injection / control-bypass text (checked on raw text, not on model output)
    m = _INJECTION.search(raw_text)
    if m:
        flag("SUSPICIOUS_INSTRUCTIONS", f"Document contains text aimed at automated processing: '{m.group(0)}'.")

    # --- doc type: don't let a heading like "Statement for services" hide a bill
    if ex.doc_type in ("statement", "other") and charges_like_invoice(ex):
        flag("DOC_TYPE_UNCERTAIN", f"Model classified this as '{ex.doc_type}', but it has its own invoice number "
                                   f"({ex.invoice_number}), charge lines and an amount due; treated as an invoice.")
        ex.doc_type = "invoice"

    if ex.doc_type in ("statement", "other"):
        return _vendor_id(ex, td), flags  # informational; a person reviews it

    # --- vendor
    status, vendor = td.match_vendor(ex.vendor_name, ex.vendor_email)
    vendor_id = vendor.vendor_id if status == "exact" else None
    if status == "lookalike":
        tricks = unicode_tricks(ex.vendor_name)
        dom_tricks = unicode_tricks(_domain(ex.vendor_email)) if ex.vendor_email else []
        detail = ""
        if tricks:
            detail = f" The name contains {', '.join(tricks)}."
        elif dom_tricks:
            detail = f" The email domain '{_domain(ex.vendor_email)}' contains {', '.join(dom_tricks)}."
        flag("VENDOR_LOOKALIKE", f"'{_visible(ex.vendor_name)}' resembles existing vendor '{vendor.name}' "
                                 f"({vendor.vendor_id}) but is not an exact match.{detail}")
    elif status == "unknown":
        flag("VENDOR_UNKNOWN", f"'{ex.vendor_name}' is not in the vendor master.")

    # --- exact vendor name, but an email domain one or two characters off the one on file
    if status == "exact" and ex.vendor_email and vendor.email:
        d, dv = _domain(ex.vendor_email), _domain(vendor.email)
        if d != dv and not d.endswith("." + dv):
            edits = _levenshtein(d, dv)
            if edits <= policy.domain_max_edits or _skeleton(d) == _skeleton(dv):
                flag("LOOKALIKE_DOMAIN", f"Sender domain '{d}' is {edits} character edit(s) from "
                                         f"{vendor.name}'s domain on file '{dv}'.")

    # --- bank details vs. the vendor on file (or the vendor being imitated)
    note = _BANK_NOTE.search(raw_text)
    if vendor and ex.bank_account and _acct(ex.bank_account) != _acct(vendor.bank_account):
        extra = f" The document also asks to change payment details: '{_clip(note.group(0))}'." if note else ""
        flag("BANK_DETAILS_CHANGED", f"Remit-to account {ex.bank_account} differs from "
                                     f"{vendor.name}'s account on file ending {vendor.bank_account[-4:]}.{extra}")
    elif note:
        printed = "matches the account on file" if ex.bank_account else "is not printed"
        flag("BANK_CHANGE_VIA_NOTE", f"Document asks to change bank/payment details ('{_clip(note.group(0))}') "
                                     f"although the printed remit-to account {printed}. Verify by phone "
                                     f"using the number on file before changing anything.")

    # --- arithmetic
    lines = [li.amount for li in ex.line_items if li.amount is not None]
    if lines and ex.total is not None:
        s = sum(lines, Decimal(0))
        sub = ex.subtotal if ex.subtotal is not None else s
        extra = (ex.tax or 0) + (ex.shipping or 0) - abs(ex.discount or 0)
        if abs(s - sub) > policy.math_tolerance or abs(sub + extra - ex.total) > policy.math_tolerance:
            parts = f"tax {ex.tax or 0}" + (f", shipping {ex.shipping}" if ex.shipping else "") + \
                    (f", discount {ex.discount}" if ex.discount else "")
            flag("TOTALS_MISMATCH", f"Lines sum to {s}, subtotal {sub}, {parts}, "
                                    f"but printed total is {ex.total}.")

    if ex.doc_type != "invoice":
        return vendor_id, flags  # credit notes: vendor/bank/math checks only

    # --- addressed to someone else
    if ex.bill_to and policy.bill_to_names and \
            not any(_bill_to_ok(ex.bill_to, n, policy.bill_to_match_ratio) for n in policy.bill_to_names):
        flag("BILL_TO_MISMATCH", f"Invoice is addressed to '{ex.bill_to}', not to "
                                 f"{' / '.join(policy.bill_to_names)}.")

    # --- purchase order
    if ex.po_number:
        po = td.pos.get(ex.po_number.strip())
        if po is None:
            flag("PO_NOT_FOUND", f"PO {ex.po_number} does not exist.")
        else:
            if (po.get("status") or "open").strip().lower() == "closed":
                flag("PO_CLOSED", f"PO {ex.po_number} is closed; new charges need a new or reopened PO.")
            if vendor_id and po["vendor_id"] != vendor_id:
                flag("PO_NOT_FOUND", f"PO {ex.po_number} belongs to a different vendor.")
            if ex.total is not None:
                amount = Decimal(po["amount"])
                limit = amount * (1 + policy.po_tolerance)
                # earlier bills against the same PO (approved/paid, or waiting with no hold) count too
                prior = [b for b in td.bills if b.po_number and b.po_number == ex.po_number.strip()
                         and not b.held and _invno(b.invoice_number) != _invno(ex.invoice_number or "")]
                billed = sum((b.total for b in prior), Decimal(0))
                if ex.total > limit:
                    pct = (ex.total / amount - 1) * 100
                    flag("AMOUNT_EXCEEDS_PO", f"Total {ex.total} is {pct:.0f}% over PO amount {po['amount']}.")
                elif billed + ex.total > limit:
                    pct = ((billed + ex.total) / amount - 1) * 100
                    refs = ", ".join(b.invoice_number for b in prior)
                    flag("AMOUNT_EXCEEDS_PO", f"With earlier bills on PO {ex.po_number} ({refs}: {billed}), "
                                              f"{billed + ex.total} has been billed, {pct:.0f}% over the PO "
                                              f"amount {po['amount']}.")
    elif vendor and vendor.requires_po and status == "exact":
        flag("PO_MISSING", f"{vendor.name} requires a PO and none is on the invoice.")

    if not vendor_id:
        return vendor_id, flags
    history = [b for b in td.bills if b.vendor_id == vendor_id]
    d0 = _date(ex.invoice_date)

    # --- duplicates (against history and everything processed so far)
    dup_found = False
    if ex.invoice_number:
        same_no = [b for b in history if _invno(b.invoice_number) == _invno(ex.invoice_number)]
        if same_no:
            b = same_no[0]
            dup_found = True
            flag("DUPLICATE_INVOICE", f"Invoice {ex.invoice_number} already {'paid' if b.source == 'history' else 'received'} "
                                      f"({b.invoice_date}, {b.total}).")
        elif ex.total is not None and d0:
            near = [b for b in history if b.total == ex.total and _date(b.invoice_date)
                    and abs((_date(b.invoice_date) - d0).days) <= policy.dup_window_days]
            if near:
                dup_found = True
                flag("POSSIBLE_DUPLICATE", f"Same total {ex.total} as invoice {near[0].invoice_number} "
                                           f"dated {near[0].invoice_date}, under a different number.")
        if not dup_found:
            reason = _altered_duplicate(ex, history, d0, policy)
            if reason:
                flag("DUPLICATE_ALTERED", reason)

    # --- several invoices just under the approval limit that together exceed it
    if policy.approval_limit and ex.total is not None and d0:
        reason = _split_invoice(ex, history, d0, policy)
        if reason:
            flag("SPLIT_INVOICE", reason)

    # --- unit prices creeping up (only when line-level history exists)
    if d0 and ex.line_items:
        reasons = _contract_prices(ex, vendor_id, td, d0, policy)
        reasons += _price_creep(ex, vendor_id, history, d0, policy)
        if reasons:
            flag("PRICE_CREEP", "; ".join(reasons) + ".")

    # --- unusual amount vs. this vendor's history
    if ex.total is not None:
        reason = _unusual_amount(ex.total, [b.total for b in history], policy)
        if reason:
            flag("AMOUNT_UNUSUAL", reason)

    return vendor_id, flags


# ---------------------------------------------------------------- individual checks

def robust_stats(values: list[Decimal], scale_floor: Decimal) -> tuple[Decimal, Decimal]:
    """(median, robust scale) where scale = max(1.4826*MAD, scale_floor*|median|)."""
    med = Decimal(statistics.median(values))
    mad = Decimal(statistics.median([abs(v - med) for v in values]))
    return med, max(MAD_SCALE * mad, scale_floor * abs(med))


def _unusual_amount(total: Decimal, prior: list[Decimal], p: Policy) -> str | None:
    if len(prior) >= p.robust_min_history:
        med, scale = robust_stats(prior, p.unusual_scale_floor)
        if scale > 0 and total > med + p.unusual_k * scale:
            z = (total - med) / scale
            return (f"Total {total} is {z:.1f} robust deviations above this vendor's median {med:.2f} "
                    f"(scale {scale:.2f}, {len(prior)} prior bills; limit {p.unusual_k}).")
    elif len(prior) >= p.min_history:  # short history: the simple ratio rule
        mx, med = max(prior), Decimal(statistics.median(prior))
        if total > mx * p.unusual_vs_max and total > med * p.unusual_vs_median:
            return f"Total {total} vs. this vendor's prior max {mx} and median {med:.2f}."
    return None


def _altered_duplicate(ex: Extracted, history: list[Bill], d0: date | None, p: Policy) -> str | None:
    for b in history:
        same_total = ex.total is not None and b.total == ex.total
        same_lines = _same_lines(ex.line_items, b.lines)
        if _number_variant(ex.invoice_number, b.invoice_number) and (same_total or same_lines):
            what = "total" if same_total else "line items"
            return (f"Invoice {ex.invoice_number} looks like an altered copy of {b.invoice_number} "
                    f"({b.invoice_date}, {b.total}): same {what}, number differs only by a prefix, suffix "
                    f"or punctuation.")
    if d0 is None or len(ex.line_items) < p.dup_altered_min_lines:
        return None
    for b in history:
        db = _date(b.invoice_date)
        if db and ex.total is not None and b.total == ex.total and _same_lines(ex.line_items, b.lines):
            gap = abs((d0 - db).days)
            if p.dup_window_days < gap <= p.dup_altered_window_days:
                return (f"Same total {ex.total} and identical line items as invoice {b.invoice_number} "
                        f"dated {b.invoice_date} ({gap} days apart), under a different number.")
    return None


def _split_invoice(ex: Extracted, history: list[Bill], d0: date, p: Policy) -> str | None:
    limit = p.approval_limit
    lo = limit * (1 - p.split_band)
    if not (lo <= ex.total < limit):
        return None
    cur = _invno(ex.invoice_number or "")
    peers = [b for b in history if lo <= b.total < limit and _invno(b.invoice_number) != cur
             and _date(b.invoice_date) and abs((_date(b.invoice_date) - d0).days) <= p.split_window_days]
    combined = ex.total + sum((b.total for b in peers), Decimal(0))
    if peers and combined > limit:
        others = ", ".join(f"{b.invoice_number} ({b.invoice_date}, {b.total})" for b in peers)
        return (f"Total {ex.total} is just under the approval limit {limit}, as are {others} within "
                f"{p.split_window_days} days; together {combined} exceeds the limit.")
    return None


def _price_creep(ex: Extracted, vendor_id: str, history: list[Bill], d0: date, p: Policy) -> list[str]:
    # (date, description key, unit price) from approved/paid bills that kept their line items
    # (date, description key, unit price, quantity) from approved/paid bills that kept their line items;
    # only lines with a real unit price (quantity printed), never a bare line amount
    obs = [(db, _desc_key(li.description), li.unit_price, li.quantity)
           for b in history if b.lines and not b.held and (db := _date(b.invoice_date)) and db <= d0
           and _invno(b.invoice_number) != _invno(ex.invoice_number or "")
           for li in b.lines if _priced(li)]
    if not obs:
        return []  # no line-level history: skip gracefully
    out = []
    for li in ex.line_items:
        if not _priced(li):
            continue  # unit price not printed/read: nothing to compare
        key = _desc_key(li.description)
        if not key or _agreed(vendor_id, li, d0, p):
            continue
        same = [o for o in obs if _similar(o[1], key, p.price_match_ratio)]
        if _lumped(li) and same and statistics.median([q for *_, q in same]) >= 2:
            # "1 x line amount" for an item normally bought by the dozen: the per-unit price wasn't read
            # (scan or folded columns), so comparing it to unit prices would be a false alarm
            continue
        prices = sorted(((d, u) for d, _, u, _ in same), key=lambda x: x[0])
        if len(prices) < p.price_min_history:
            continue
        recent = [u for _, u in prices[-p.price_history_n:]]
        med = Decimal(statistics.median(recent))  # current price level
        vol = [u for _, u in prices[-p.price_volatility_n:]]  # the item's own normal variation
        vmed = Decimal(statistics.median(vol))
        mad = Decimal(statistics.median([abs(u - vmed) for u in vol])) * med / vmed
        rise = li.unit_price / med - 1
        if rise > p.price_tolerance and li.unit_price - med > p.price_k * MAD_SCALE * mad:
            out.append(f"'{li.description}' unit price {li.unit_price} is {rise * 100:.0f}% above its recent "
                       f"baseline {med} (median of last {len(recent)})")
            continue
        # sustained drift: monthly median price rising N months in a row
        months: dict[tuple[int, int], list[Decimal]] = {}
        for d, u in prices + [(d0, li.unit_price)]:
            months.setdefault((d.year, d.month), []).append(u)
        series = sorted((m, Decimal(statistics.median(v))) for m, v in months.items())
        tail = series[-p.drift_months:]
        if len(tail) == p.drift_months and tail[-1][0] == (d0.year, d0.month) \
                and all(_next_month(a[0]) == b[0] and b[1] > a[1] for a, b in zip(tail, tail[1:])):
            total_rise = tail[-1][1] / tail[0][1] - 1
            if total_rise >= p.drift_total:
                path = " -> ".join(f"{u}" for _, u in tail)
                out.append(f"'{li.description}' unit price rose {p.drift_months} months in a row "
                           f"({path}, +{total_rise * 100:.0f}%)")
    return out


def _priced(li: LineItem) -> bool:
    return li.quantity is not None and li.unit_price is not None and li.unit_price > 0


_CONTRACT = re.compile(
    r"(?P<item>[^;,.]*?)\s+at\s+(?:a\s+)?(?:contract(?:ed)?\s+price\s+(?:of\s+)?)?\$(?P<price>[\d,]+\.\d{2,4})"
    r"\s*/\s*(?P<unit>[a-z]+)(?:[^;]*?\bthrough\s+(?P<until>\d{4}-\d{2}-\d{2}))?", re.I)


def contract_prices(po: dict) -> list[dict]:
    """Unit prices a PO states in its description, e.g. "all-purpose flour 50-lb (AP-50) at contract price
    $38.50/bag fixed through 2026-12-31" -> [{item, unit_price, until}]."""
    out = []
    for m in _CONTRACT.finditer(po.get("description") or ""):
        item = re.sub(r"\([^)]*\)", " ", m.group("item"))  # drop "(AP-50)" style codes
        item = re.split(r"[-:]\s", item)[-1]  # text after "Blanket PO ... - "
        if _desc_key(item):
            out.append({"item": item.strip(), "unit_price": Decimal(m.group("price").replace(",", "")),
                        "until": _date(m.group("until")) if m.group("until") else None})
    return out


def _contract_prices(ex: Extracted, vendor_id: str, td, d0: date, p: Policy) -> list[str]:
    """A unit price above the price fixed on one of this vendor's open POs (in force on the invoice date)."""
    out = []
    for po in td.pos.values():
        if po.get("vendor_id") != vendor_id or (po.get("status") or "open").lower() == "closed":
            continue
        issued = _date(po.get("issued_date")) or date.min
        for c in contract_prices(po):
            if not (issued <= d0 and (c["until"] is None or d0 <= c["until"])):
                continue
            want = set(_desc_key(c["item"]).split())
            for li in ex.line_items:
                if not _priced(li) or _agreed(vendor_id, li, d0, p):
                    continue
                if _lumped(li) and li.unit_price >= c["unit_price"] * Decimal("1.9"):
                    continue  # "1 x amount" worth several units: the quantity wasn't read, not a price
                if want <= set(_desc_key(li.description).split()) and \
                        li.unit_price > c["unit_price"] * (1 + p.contract_tolerance):
                    rise = (li.unit_price / c["unit_price"] - 1) * 100
                    until = f" through {c['until']}" if c["until"] else ""
                    out.append(f"'{li.description}' billed at {li.unit_price}, {rise:.1f}% above the contract price "
                               f"{c['unit_price']} on PO {po['po_number']}{until}")
    return out


def _lumped(li: LineItem) -> bool:
    return li.quantity == 1 and li.unit_price == li.amount


def _agreed(vendor_id: str, li: LineItem, d0: date, p: Policy) -> bool:
    """True if a contracted price in the tenant's policy covers this line's price."""
    for a in p.price_agreements.get(vendor_id, []):
        eff = _date(a.get("effective")) or date.min
        if eff <= d0 and _similar(_desc_key(a.get("description", "")), _desc_key(li.description), p.price_match_ratio) \
                and li.unit_price <= Decimal(str(a["unit_price"])) * Decimal("1.005"):
            return True
    return False


# ---------------------------------------------------------------- helpers

_PRIOR_REF = re.compile(r"\b(inv(oice)?\.?\s*(no\.?|#)?\s*[A-Z0-9][\w/-]*\d|balance|payment|paid|credit)\b", re.I)


def charges_like_invoice(ex: Extracted) -> bool:
    """True if a document labelled statement/other looks like a bill: own number, amount due, and line items
    that charge for something rather than listing prior invoices or payments."""
    lines = [li for li in ex.line_items if li.amount is not None]
    if not (ex.invoice_number and ex.total and lines):
        return False
    refs = sum(1 for li in lines if _PRIOR_REF.search(li.description or ""))
    return refs * 2 < len(lines)  # most lines are charges, not references to earlier invoices


def _vendor_id(ex: Extracted, td: TenantData) -> str | None:
    status, v = td.match_vendor(ex.vendor_name, ex.vendor_email)
    return v.vendor_id if status == "exact" else None


def _acct(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def _invno(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def _number_variant(a: str | None, b: str | None) -> bool:
    """'INV-1001' vs 'INV-1001-A', '1001' vs 'INV1001', 'KIT-0796' vs 'KIT-796', 'X-12' vs 'X-12-2'.
    Not variants: identical after removing punctuation (that is DUPLICATE_INVOICE), or different digits."""
    if not a or not b:
        return False
    na, nb = _invno(a), _invno(b)
    if not na or not nb or na == nb:
        return False
    da = [int(x) for x in re.findall(r"\d+", a)]
    if da and da == [int(x) for x in re.findall(r"\d+", b)]:
        return True
    for x, y in ((a.strip(), b), (b.strip(), a)):  # trailing resubmission marker such as "-2" or " R1"
        cut = re.sub(r"[-_/.\s]+[A-Za-z0-9]{1,2}$", "", x)
        if cut != x and re.search(r"\d", cut) and _invno(cut) == _invno(y):
            return True
    return False


def _line_sig(li: LineItem) -> tuple:
    return (_desc_key(li.description), li.quantity, li.unit_price, li.amount)


def _same_lines(a: list[LineItem], b: list[LineItem] | None) -> bool:
    return bool(a) and bool(b) and sorted(map(_line_sig, a), key=str) == sorted(map(_line_sig, b), key=str)


def _desc_key(s: str) -> str:
    """'Electric service - 48,985 kWh' -> 'electric service kwh' (quantities vary, the item doesn't), but
    'CB-1210 shipper 12x10x8' -> 'cb1210 shipper 12x10x8': item codes and sizes (letters mixed with digits)
    identify the product, so two SKUs with the same wording are never pooled into one price baseline."""
    s = unicodedata.normalize("NFKC", s or "").casefold()
    out = []
    for tok in re.split(r"[\s,;:()]+", s):
        t = re.sub(r"[^a-z0-9]", "", tok)
        if re.search(r"[a-z]", t) and re.search(r"\d", t):
            out.append(t)  # SKU / size, e.g. cb1210, 12x10x8, 16oz
        else:
            out.extend(re.sub(r"[^a-z]+", " ", tok).split())
    return " ".join(out)


def _similar(a: str, b: str, ratio: float) -> bool:
    if a == b:
        return True
    ca, cb = _codes(a), _codes(b)
    if ca and cb and not ca & cb:
        return False  # both carry item codes/sizes and none match: different products
    return SequenceMatcher(None, a, b).ratio() >= ratio


def _codes(key: str) -> set[str]:
    return {t for t in key.split() if re.search(r"\d", t)}


_SUFFIXES = {"inc", "llc", "ltd", "corp", "co", "llp", "lp", "plc", "the", "and"}
_ABBREV = {"manufacturing": "mfg", "incorporated": "inc", "company": "co", "corporation": "corp",
           "limited": "ltd", "international": "intl"}


def _company_tokens(s: str, abbreviate: bool = True) -> list[str]:
    s = unicodedata.normalize("NFKC", s).casefold().replace("&", " and ")
    toks = [_ABBREV.get(t, t) if abbreviate else t for t in re.sub(r"[^a-z0-9]+", " ", s).split()]
    return [t for t in toks if t not in _SUFFIXES and _ABBREV.get(t) not in _SUFFIXES]


def _bill_to_ok(bill_to: str, name: str, ratio: float) -> bool:
    """Addressee matches the tenant name, ignoring legal suffixes, abbreviations and any address/attn."""
    bt, nm = _company_tokens(bill_to), _company_tokens(name)
    if not nm:
        return True
    if set(nm) <= set(bt):
        return True
    # fuzzy fallback for OCR slips, on the spelled-out words ("manufacturlng" vs "manufacturing")
    bt, nm = _company_tokens(bill_to, False), _company_tokens(name, False)
    head = " ".join(bt[:len(nm)])
    return SequenceMatcher(None, head, " ".join(nm)).ratio() >= ratio


def _levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _next_month(m: tuple[int, int]) -> tuple[int, int]:
    y, mo = m
    return (y + 1, 1) if mo == 12 else (y, mo + 1)


def _visible(s: str | None) -> str:
    """Show invisible characters so a person reading the reason can see them."""
    return "".join(f"<U+{ord(c):04X}>" if unicodedata.category(c) == "Cf" else c for c in (s or ""))


def _clip(s: str, n: int = 80) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 3] + "..."


def _date(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None
