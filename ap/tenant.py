"""A tenant's reference data (vendor master, POs, bill history) and vendor matching.

Loads from the test-set CSVs (`from_csvs`) or from the tenant's QuickBooks company (`from_qbo`).
"""

from __future__ import annotations

import csv
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path


@dataclass
class Vendor:
    vendor_id: str
    name: str
    email: str
    bank_account: str
    requires_po: bool


@dataclass
class Bill:
    vendor_id: str
    invoice_number: str
    invoice_date: str
    total: Decimal
    source: str  # history | processed


@dataclass
class TenantData:
    tenant_id: str
    vendors: dict[str, Vendor]
    pos: dict[str, dict]
    bills: list[Bill] = field(default_factory=list)

    @classmethod
    def from_csvs(cls, tenant_id: str, folder: Path) -> "TenantData":
        def rows(name):
            with (folder / name).open() as f:
                return [r for r in csv.DictReader(f) if r["tenant_id"] == tenant_id]
        vendors = {r["vendor_id"]: Vendor(r["vendor_id"], r["name"], r["email"], r["bank_account"],
                                          r["requires_po"] == "True") for r in rows("vendors.csv")}
        pos = {r["po_number"]: r for r in rows("purchase_orders.csv")}
        bills = [Bill(r["vendor_id"], r["invoice_number"], r["invoice_date"], Decimal(r["total"]), "history")
                 for r in rows("bill_history.csv")]
        return cls(tenant_id, vendors, pos, bills)

    @classmethod
    def from_qbo(cls, tenant_id: str, client, vendor_map: dict[str, str] | None = None,
                 vendor_master: Path | None = None, bills_since_days: int = 400) -> "TenantData":
        """Vendors, open POs and recent bills from QuickBooks (see ap/qbo_client.py). Bank details and
        requires_po still come from our own vendor master CSV: QuickBooks doesn't expose full bank accounts."""
        from .qbo_client import load_tenant_from_qbo
        return load_tenant_from_qbo(tenant_id, client, vendor_map, vendor_master, bills_since_days)

    # ---------------------------------------------------------------- vendor matching
    def match_vendor(self, name: str | None, email: str | None) -> tuple[str, Vendor | None]:
        """Return (status, vendor). status: exact | lookalike | unknown."""
        if not name:
            return "unknown", None
        n = _norm(name)
        for v in self.vendors.values():
            if _norm(v.name) == n:
                return "exact", v
        best, best_score = None, 0.0
        for v in self.vendors.values():
            if _skeleton(v.name) == _skeleton(name):
                return "lookalike", v  # visually identical, characters differ (e.g. capital I for l)
            score = SequenceMatcher(None, _norm(v.name), n).ratio()
            if email and v.email and _domain(email) != _domain(v.email):
                dom = SequenceMatcher(None, _domain(v.email), _domain(email)).ratio()
                score = max(score, dom if dom > 0.85 else 0)
            if score > best_score:
                best, best_score = v, score
        if best and best_score >= 0.85:
            return "lookalike", best
        return "unknown", None

    def identify(self, text: str) -> str | None:
        """Cheap pre-match on raw text, used to pick a deterministic parser. Exact names/emails only."""
        low = text.lower()
        for v in self.vendors.values():
            if v.name.lower() in low or (v.email and v.email.lower() in low):
                return v.vendor_id
        return None


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).casefold()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


_CONFUSABLE = str.maketrans({"i": "l", "1": "l", "|": "l", "0": "o", "5": "s"})


def _skeleton(s: str) -> str:
    """Fold characters that look alike so 'SuppIy' and 'Supply' compare equal."""
    s = unicodedata.normalize("NFKC", s).lower().replace("rn", "m")
    return re.sub(r"[^a-z0-9]", "", s.translate(_CONFUSABLE))


def _domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower()
