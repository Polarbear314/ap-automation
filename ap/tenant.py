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

from .facts import ClientFacts
from .models import LineItem, dec


@dataclass
class Vendor:
    vendor_id: str
    name: str
    email: str
    bank_account: str
    requires_po: bool
    address: str = ""  # remit-to / mailing address on file
    phone: str = ""  # phone number on file: the only number used for call-back verification


@dataclass
class Bill:
    vendor_id: str
    invoice_number: str
    invoice_date: str
    total: Decimal
    source: str  # history | processed
    lines: list[LineItem] | None = None  # optional line-level history; None = not kept
    held: bool = False  # held for a person (not yet approved); excluded from price baselines
    po_number: str | None = None  # PO the bill was charged against; for cumulative PO spend


@dataclass
class TenantData:
    tenant_id: str
    vendors: dict[str, Vendor]
    pos: dict[str, dict]
    bills: list[Bill] = field(default_factory=list)
    remit_seen: dict = field(default_factory=dict)  # vendor_id -> {remit-address fingerprints on accepted invoices}
    facts: ClientFacts = field(default_factory=ClientFacts)  # tenants/<id>/facts.json (ap/facts.py)

    @classmethod
    def from_csvs(cls, tenant_id: str, folder: Path) -> "TenantData":
        def rows(name):
            with (folder / name).open() as f:
                return [r for r in csv.DictReader(f) if r["tenant_id"] == tenant_id]
        vendors = {r["vendor_id"]: Vendor(r["vendor_id"], r["name"], r["email"], r["bank_account"],
                                          r["requires_po"].strip().lower() in ("true", "yes", "1", "y"),
                                          (r.get("address") or "").strip(), (r.get("phone") or "").strip())
                   for r in rows("vendors.csv")}
        pos = {r["po_number"]: r for r in rows("purchase_orders.csv")}
        bills = [Bill(r["vendor_id"], r["invoice_number"], r["invoice_date"], Decimal(r["total"]), "history",
                      po_number=(r.get("po_number") or "").strip() or None)
                 for r in rows("bill_history.csv")]
        # Optional line-level history (tenant_id, vendor_id, invoice_number, description, quantity,
        # unit_price, amount). Without it, line-level checks such as PRICE_CREEP simply skip.
        if (folder / "bill_lines.csv").exists():
            by_key = {(b.vendor_id, b.invoice_number): b for b in bills}
            for r in rows("bill_lines.csv"):
                b = by_key.get((r["vendor_id"], r["invoice_number"]))
                if b is not None:
                    if b.lines is None:
                        b.lines = []
                    b.lines.append(LineItem(r["description"], dec(r.get("quantity")), dec(r.get("unit_price")),
                                            dec(r.get("amount"))))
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
        tricky = bool(unicode_tricks(name))

        def exact(v):  # right name; still a lookalike if the email domain uses homoglyphs
            if email and v.email and unicode_tricks(_domain(email)) and \
                    _skeleton(_domain(email)) == _skeleton(_domain(v.email)):
                return "lookalike", v
            return "exact", v

        for v in self.vendors.values():
            if _plain(v.name) == _plain(name):
                return exact(v)  # character-for-character the name on file (even if non-Latin)
        for v in self.vendors.values():
            if tricky and _skeleton(v.name) == _skeleton(name):
                return "lookalike", v  # Cyrillic/Greek letters or invisible characters imitating a vendor
        for v in self.vendors.values():
            if _norm(v.name) == n:
                return ("lookalike", v) if tricky else exact(v)  # tricky chars stripped by _norm
        v = self._by_domain(name, email)
        if v is not None:
            return "exact", v  # name printed only as a logo; the model copied the web/email domain
        if not tricky:
            sq = _squash(name)
            for v in self.vendors.values():
                vs = _squash(v.name)
                # spacing lost in a stylised letterhead ("GREYFIELDEQUIPMENT RENTAL"), or a logo monogram in
                # front ("TE Tallgrass Electric Inc."): same letters, so not an impersonation
                if sq == vs or (sq.endswith(vs) and sq[:-len(vs)] == _initials(v.name)[:len(sq) - len(vs)]
                                and 0 < len(sq) - len(vs) <= 4):
                    return exact(v)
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

    def _by_domain(self, name: str, email: str | None) -> Vendor | None:
        """'brightfenmed.example' or 'Brightfenmed' for a vendor whose email domain is brightfenmed.example.
        Exact domain only (lookalike domains are caught elsewhere), and a printed email must agree."""
        token = name.strip().casefold().removeprefix("www.").split("@")[-1]
        squashed = re.sub(r"[^a-z0-9.]", "", unicodedata.normalize("NFKC", token))
        if not squashed or " " in token.strip():
            return None
        for v in self.vendors.values():
            if not v.email:
                continue
            dom = _domain(v.email)
            if squashed in (dom, dom.split(".")[0]) and (not email or _domain(email) == dom) \
                    and not unicode_tricks(name):
                return v
        return None

    def identify(self, text: str) -> str | None:
        """Cheap pre-match on raw text, used to pick a deterministic parser. Exact names/emails only."""
        low = text.lower()
        for v in self.vendors.values():
            if v.name.lower() in low or (v.email and v.email.lower() in low):
                return v.vendor_id
        return None


def _plain(s: str) -> str:
    return " ".join(unicodedata.normalize("NFC", s).casefold().split())


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).casefold()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


_CONFUSABLE = str.maketrans({"i": "l", "1": "l", "|": "l", "0": "o", "5": "s"})

# Small confusables map: Cyrillic and Greek letters that render like Latin ones (lower-cased input).
_HOMOGLYPHS = str.maketrans({
    # Cyrillic
    "а": "a", "в": "b", "е": "e", "ё": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p",
    "с": "c", "т": "t", "у": "y", "х": "x", "ѕ": "s", "і": "i", "ї": "i", "ј": "j", "һ": "h",
    "ԁ": "d", "ԛ": "q", "ԝ": "w", "ӏ": "l", "ɡ": "g",
    # Greek
    "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p",
    "τ": "t", "υ": "u", "χ": "x", "γ": "y", "ϲ": "c", "μ": "u",
})
# Invisible characters that can be slipped into a name or domain.
_INVISIBLE = {"\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad", "\u180e"}


def unicode_tricks(s: str | None) -> list[str]:
    """Describe lookalike/invisible characters in s, e.g. ["Cyrillic 'а' (U+0430)"]. Empty if clean.

    Accented Latin letters (café, Müller) are fine. Flags: invisible/format characters anywhere, and
    Cyrillic/Greek letters mixed into otherwise-Latin text, or an IDN punycode label (xn--).
    """
    if not s:
        return []
    out = []
    latin = any("LATIN" in unicodedata.name(c, "") for c in s if c.isalpha())
    for c in dict.fromkeys(s):  # unique, in order
        if c in _INVISIBLE or unicodedata.category(c) == "Cf":
            out.append(f"invisible character U+{ord(c):04X}")
        elif c.isalpha() and latin:
            nm = unicodedata.name(c, "")
            for script in ("CYRILLIC", "GREEK"):
                if nm.startswith(script):
                    out.append(f"{script.title()} '{c}' (U+{ord(c):04X})")
    if re.search(r"(^|\.)xn--", s.lower()):
        out.append("internationalized (punycode) domain")
    return out


def _skeleton(s: str) -> str:
    """Fold characters that look alike so 'SuppIy', 'Suppаy' (Cyrillic а) and 'Supply' compare equal."""
    s = "".join(c for c in s if c not in _INVISIBLE and unicodedata.category(c) != "Cf")
    s = unicodedata.normalize("NFKC", s).lower().translate(_HOMOGLYPHS).replace("rn", "m")
    return re.sub(r"[^a-z0-9]", "", s.translate(_CONFUSABLE))


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", s).casefold())


def _initials(s: str) -> str:
    return "".join(w[0] for w in re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKC", s).casefold()))


def _domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower()
