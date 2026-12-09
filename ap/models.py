"""Core data types shared by every pipeline stage."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from decimal import Decimal, InvalidOperation


def dec(x) -> Decimal | None:
    """Parse a money-ish value ("$1,234.50", 1234.5, None) into Decimal."""
    if x is None or x == "":
        return None
    try:
        s = str(x).replace("$", "").replace(",", "").strip()
        neg = s.startswith("(") and s.endswith(")")
        d = Decimal(s.strip("()"))
        return -d if neg else d
    except (InvalidOperation, ValueError):
        return None


@dataclass
class LineItem:
    description: str
    quantity: Decimal | None
    unit_price: Decimal | None
    amount: Decimal | None


@dataclass
class Extracted:
    doc_type: str = "invoice"  # invoice | credit_note | statement | other
    vendor_name: str | None = None
    vendor_email: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None  # ISO YYYY-MM-DD
    due_date: str | None = None
    po_number: str | None = None
    currency: str = "USD"
    line_items: list[LineItem] = field(default_factory=list)
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    shipping: Decimal | None = None  # delivery/freight/handling charged outside the line items
    discount: Decimal | None = None  # positive number subtracted from the subtotal
    total: Decimal | None = None  # as printed on the document
    bank_name: str | None = None
    bank_account: str | None = None
    bill_to: str | None = None  # customer the document is addressed to; None = not extracted
    tax_lines: list = field(default_factory=list)  # [[label, amount]] printed tax lines (set by normalize)
    # read from the page text by normalize (ap/docfacts.py), not by the model:
    ship_to: str | None = None  # first delivery / jobsite / service-location street address printed
    work_start: str | None = None  # ISO; work or service period billed
    work_end: str | None = None
    retainage: Decimal | None = None  # retainage withheld on this invoice (subcontractor progress billing)

    def to_json(self) -> dict:
        d = asdict(self)
        for k in ("subtotal", "tax", "shipping", "discount", "total", "retainage"):
            d[k] = None if d[k] is None else str(d[k])
        d["line_items"] = [{k: (str(v) if isinstance(v, Decimal) else v) for k, v in li.items()}
                           for li in d["line_items"]]
        return d


@dataclass
class Flag:
    code: str
    reason: str
    blocking: bool = True  # blocking flags hold the invoice for a person


@dataclass
class Result:
    doc_id: str
    tenant_id: str
    file: str
    text_method: str  # text | ocr
    extract_method: str  # parser:<vendor_id> | llm:<model> | cache:<model>
    extracted: Extracted
    vendor_id: str | None
    flags: list[Flag]
    action: str  # draft_bill | draft_vendor_credit | hold | review (statements/unreadable: a person looks)
    qbo_ref: str | None = None
    meta: dict = field(default_factory=dict)  # source info, e.g. email from/subject/message_id

    @property
    def should_create_bill(self) -> bool:
        return self.action == "draft_bill"

    def to_json(self) -> dict:
        return {
            "doc_id": self.doc_id, "tenant_id": self.tenant_id, "file": self.file,
            "text_method": self.text_method, "extract_method": self.extract_method,
            "vendor_id": self.vendor_id, "action": self.action, "qbo_ref": self.qbo_ref,
            "flags": [asdict(f) for f in self.flags], "extracted": self.extracted.to_json(),
            **({"meta": self.meta} if self.meta else {}),
        }
