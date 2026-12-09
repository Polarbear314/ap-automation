"""What the AP team knows about a client at onboarding, as structured data: tenants/<tenant_id>/facts.json.

Policy (tenants/<id>/policy.json) holds thresholds; facts hold the client's own business facts, which
rules compare invoices against:

- client_addresses / sites: valid delivery and service addresses (office, yard, job sites with status
  and dates) and the tax jurisdiction (county) of each;
- sales_tax: rates by jurisdiction, fees that are not sales tax, and which vendor categories are not
  taxable (labor, installed subcontract work, professional services, permits, insurance, motor fuel);
- vendor_categories: what each vendor sells, by vendor_id (from the vendor master / 1099 setup);
- subcontractors: certificate-of-insurance expiry per vendor_id;
- retainage and lien waivers for subcontractor progress billing;
- rental: whether billing stops at the off-rent call;
- surcharges: per-vendor excluded or capped surcharges not written on a PO;
- change_orders: approved change orders per PO, in addition to those listed on the PO itself.

Every section is optional; a rule whose facts are missing does nothing. Keys starting with "_" are
comments. Facts are entered by a person at onboarding and verified with the client, never inferred from
invoices.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

KNOWN = {"client_addresses", "sites", "sales_tax", "vendor_categories", "subcontractors", "retainage",
         "lien_waiver", "rental", "surcharges", "change_orders"}


@dataclass
class Site:
    id: str
    name: str
    address: str
    county: str | None = None
    status: str = "active"  # active | complete | yard | office
    start: date | None = None
    complete: date | None = None

    def matches(self, text: str) -> bool:
        """The site's street address (number + first word of the street name) or 'Job <id>' is printed."""
        return bool(address_pattern(self.address).search(text)) or \
            (self.id.isdigit() and re.search(rf"\bjob\s*(?:no\.?|#)?\s*{self.id}\b", text, re.I) is not None)


@dataclass
class ClientFacts:
    client_addresses: list[Site] = field(default_factory=list)
    sites: list[Site] = field(default_factory=list)
    tax_rates: dict[str, Decimal] = field(default_factory=dict)  # county -> total sales-tax %
    tax_exempt: bool = False
    nontaxable_categories: set[str] = field(default_factory=set)
    vendor_categories: dict[str, str] = field(default_factory=dict)
    coi_expires: dict[str, date] = field(default_factory=dict)  # vendor_id -> date
    retainage_pct: Decimal | None = None
    retainage_categories: set[str] = field(default_factory=set)
    lien_waiver_categories: set[str] = field(default_factory=set)
    rental_stops_at_off_rent: bool = False
    surcharges: dict[str, dict] = field(default_factory=dict)  # vendor_id -> {"excluded": [...], "caps": {...}}
    change_orders: dict[str, list[str]] = field(default_factory=dict)  # po_number -> ["CO-01", ...]

    @property
    def empty(self) -> bool:
        return not (self.sites or self.client_addresses or self.tax_rates or self.coi_expires
                    or self.retainage_pct or self.vendor_categories)

    @classmethod
    def from_dict(cls, d: dict) -> "ClientFacts":
        unknown = [k for k in d if not k.startswith("_") and k not in KNOWN]
        if unknown:
            raise ValueError(f"Unknown facts keys: {unknown}")

        def site(s: dict, status: str | None = None) -> Site:
            return Site(str(s.get("id", "")), s.get("name", ""), s["address"], s.get("county"),
                        status or s.get("status", "active"), _d(s.get("start")), _d(s.get("complete")))

        tax = d.get("sales_tax", {})
        ret = d.get("retainage", {})
        return cls(
            client_addresses=[site(s, s.get("status", "office")) for s in d.get("client_addresses", [])],
            sites=[site(s) for s in d.get("sites", [])],
            tax_rates={k: Decimal(str(v)) for k, v in tax.get("rates", {}).items() if not k.startswith("_")},
            tax_exempt=bool(tax.get("exempt", False)),
            nontaxable_categories=set(tax.get("nontaxable_categories", [])),
            vendor_categories={k: v for k, v in d.get("vendor_categories", {}).items() if not k.startswith("_")},
            coi_expires={k: _d(v["coi_expires"]) for k, v in d.get("subcontractors", {}).items()
                         if not k.startswith("_") and v.get("coi_expires")},
            retainage_pct=Decimal(str(ret["percent"])) if ret.get("percent") is not None else None,
            retainage_categories=set(ret.get("categories", [])),
            lien_waiver_categories=set(d.get("lien_waiver", {}).get("categories", [])),
            rental_stops_at_off_rent=bool(d.get("rental", {}).get("billing_stops_at_off_rent", False)),
            surcharges={k: v for k, v in d.get("surcharges", {}).items() if not k.startswith("_")},
            change_orders={k: list(v) for k, v in d.get("change_orders", {}).items() if not k.startswith("_")},
        )

    @classmethod
    def for_tenant(cls, tenant_id: str, root: Path) -> "ClientFacts":
        from .config import tenant_dir
        path = tenant_dir(tenant_id, root) / "facts.json"
        return cls.from_dict(json.loads(path.read_text())) if path.exists() else cls()

    # ------------------------------------------------------------ lookups
    def category(self, vendor_id: str | None) -> str | None:
        return self.vendor_categories.get(vendor_id) if vendor_id else None

    def known_places(self) -> list[Site]:
        return self.client_addresses + self.sites

    def sites_in(self, text: str) -> list[Site]:
        """Job sites printed on the document (not the client's office/yard)."""
        return [s for s in self.sites if s.matches(text)]

    def is_known_address(self, addr: str) -> bool:
        return any(address_pattern(s.address).search(addr) for s in self.known_places())


def address_pattern(addr: str) -> re.Pattern:
    """'41-43 Pell Creek Court, Ostley' -> matches '41-43 PELL CREEK' / '41-43 Pell  Creek'."""
    m = re.match(r"\s*([\d][\w-]*)\s+([A-Za-z']+)", addr)
    if not m:
        return re.compile(re.escape(addr), re.I)
    return re.compile(rf"(?<![\w-]){re.escape(m.group(1))}\s+{re.escape(m.group(2))}\b", re.I)


def _d(s) -> date | None:
    if not s:
        return None
    return s if isinstance(s, date) else date.fromisoformat(str(s))
