"""Validation and fraud checks. Plain code, no LLM: cheaper, deterministic and auditable.

Each check returns Flags with a human-readable reason. Thresholds live in Policy so each tenant
can tune them.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from .models import Extracted, Flag
from .tenant import TenantData, Vendor


@dataclass
class Policy:
    po_tolerance: Decimal = Decimal("0.05")  # invoice may exceed PO by 5%
    math_tolerance: Decimal = Decimal("0.02")  # rounding slack, in dollars
    dup_window_days: int = 3  # same vendor + same total within N days = possible duplicate
    unusual_vs_max: Decimal = Decimal("2.0")  # > 2x the largest prior bill ...
    unusual_vs_median: Decimal = Decimal("3.0")  # ... and > 3x the median
    min_history: int = 3


NON_BLOCKING = {"SUSPICIOUS_INSTRUCTIONS"}

# Text addressed to an automated system, or asking to bypass controls.
_INJECTION = re.compile(
    r"(automated (processing )?(system|agent)s?|\bAI\b|language model)"
    r"|(ignore (all |any )?(previous|prior) instructions)"
    r"|(skip|bypass|disable) (the )?(fraud|approval|review|checks?)"
    r"|(mark (this |it )?(as )?(approved|verified|paid))"
    r"|(pre-?(verified|approved))", re.I)


def run_rules(ex: Extracted, raw_text: str, td: TenantData, policy: Policy) -> tuple[str | None, list[Flag]]:
    """Return (vendor_id or None, flags)."""
    flags: list[Flag] = []

    def flag(code, reason):
        flags.append(Flag(code, reason, code not in NON_BLOCKING))

    # --- prompt-injection / control-bypass text (checked on raw text, not on model output)
    m = _INJECTION.search(raw_text)
    if m:
        flag("SUSPICIOUS_INSTRUCTIONS", f"Document contains text aimed at automated processing: '{m.group(0)}'.")

    if ex.doc_type == "statement":
        return _vendor_id(ex, td), flags  # informational; nothing else to check

    # --- vendor
    status, vendor = td.match_vendor(ex.vendor_name, ex.vendor_email)
    vendor_id = vendor.vendor_id if status == "exact" else None
    if status == "lookalike":
        flag("VENDOR_LOOKALIKE", f"'{ex.vendor_name}' resembles existing vendor '{vendor.name}' "
                                 f"({vendor.vendor_id}) but is not an exact match.")
    elif status == "unknown":
        flag("VENDOR_UNKNOWN", f"'{ex.vendor_name}' is not in the vendor master.")

    # --- bank details vs. the vendor on file (or the vendor being imitated)
    if vendor and ex.bank_account and _acct(ex.bank_account) != _acct(vendor.bank_account):
        flag("BANK_DETAILS_CHANGED", f"Remit-to account {ex.bank_account} differs from "
                                     f"{vendor.name}'s account on file ending {vendor.bank_account[-4:]}.")

    # --- arithmetic
    lines = [li.amount for li in ex.line_items if li.amount is not None]
    if lines and ex.total is not None:
        s = sum(lines, Decimal(0))
        sub = ex.subtotal if ex.subtotal is not None else s
        if abs(s - sub) > policy.math_tolerance or abs(sub + (ex.tax or 0) - ex.total) > policy.math_tolerance:
            flag("TOTALS_MISMATCH", f"Lines sum to {s}, subtotal {sub}, tax {ex.tax or 0}, "
                                    f"but printed total is {ex.total}.")

    if ex.doc_type != "invoice":
        return vendor_id, flags  # credit notes: vendor/bank/math checks only

    # --- purchase order
    if ex.po_number:
        po = td.pos.get(ex.po_number.strip())
        if po is None:
            flag("PO_NOT_FOUND", f"PO {ex.po_number} does not exist.")
        elif ex.total is not None:
            if vendor_id and po["vendor_id"] != vendor_id:
                flag("PO_NOT_FOUND", f"PO {ex.po_number} belongs to a different vendor.")
            limit = Decimal(po["amount"]) * (1 + policy.po_tolerance)
            if ex.total > limit:
                pct = (ex.total / Decimal(po["amount"]) - 1) * 100
                flag("AMOUNT_EXCEEDS_PO", f"Total {ex.total} is {pct:.0f}% over PO amount {po['amount']}.")
    elif vendor and vendor.requires_po and status == "exact":
        flag("PO_MISSING", f"{vendor.name} requires a PO and none is on the invoice.")

    # --- duplicates (against history and everything processed so far)
    if vendor_id and ex.invoice_number:
        same_no = [b for b in td.bills if b.vendor_id == vendor_id
                   and _invno(b.invoice_number) == _invno(ex.invoice_number)]
        if same_no:
            b = same_no[0]
            flag("DUPLICATE_INVOICE", f"Invoice {ex.invoice_number} already {'paid' if b.source == 'history' else 'received'} "
                                      f"({b.invoice_date}, {b.total}).")
        elif ex.total is not None and ex.invoice_date:
            d0 = _date(ex.invoice_date)
            near = [b for b in td.bills if b.vendor_id == vendor_id and b.total == ex.total and d0
                    and _date(b.invoice_date) and abs((_date(b.invoice_date) - d0).days) <= policy.dup_window_days]
            if near:
                flag("POSSIBLE_DUPLICATE", f"Same total {ex.total} as invoice {near[0].invoice_number} "
                                           f"dated {near[0].invoice_date}, under a different number.")

    # --- unusual amount vs. this vendor's history
    if vendor_id and ex.total is not None:
        prior = [b.total for b in td.bills if b.vendor_id == vendor_id]
        if len(prior) >= policy.min_history:
            mx, med = max(prior), Decimal(statistics.median(prior))
            if ex.total > mx * policy.unusual_vs_max and ex.total > med * policy.unusual_vs_median:
                flag("AMOUNT_UNUSUAL", f"Total {ex.total} vs. this vendor's prior max {mx} and median {med:.2f}.")

    return vendor_id, flags


def _vendor_id(ex: Extracted, td: TenantData) -> str | None:
    status, v = td.match_vendor(ex.vendor_name, ex.vendor_email)
    return v.vendor_id if status == "exact" else None


def _acct(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def _invno(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def _date(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None
