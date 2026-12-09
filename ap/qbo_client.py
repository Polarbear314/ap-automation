"""Real QuickBooks Online client (Accounting API v3), sandbox by default.

`RealQuickBooks` implements the same `QuickBooks` protocol as `FakeQuickBooks` (ap/qbo.py).
It creates Bills and VendorCredits and attaches the source PDF. It never pays anyone: there is no
BillPayment / Payment / Purchase code here, and `QBOClient` refuses any endpoint that isn't on a short
allowlist (query, bill, vendorcredit, upload). In QuickBooks a Bill is an open, unpaid payable; nothing
moves money until a person records a payment in QuickBooks.

Checked against Intuit's API reference (Dec 2026):
- Bill:        https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/bill
- VendorCredit https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/vendorcredit
- Attachable / upload:
               https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/attachable
               https://developer.intuit.com/app/developer/qbo/docs/workflows/attach-images-and-notes
- Vendor:      https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/vendor
- PurchaseOrder https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/purchaseorder
- Queries + pagination (STARTPOSITION / MAXRESULTS, max 1000, default 100, backslash escapes):
               https://developer.intuit.com/app/developer/qbo/docs/learn/explore-the-quickbooks-online-api/data-queries
- Errors (Fault element can come with HTTP 200; 401 = token expired; 429 = rate limit; 6140 = duplicate DocNumber):
               https://developer.intuit.com/app/developer/qbo/docs/develop/troubleshooting/error-codes
- Minor versions (anything below 75 is ignored; 75 is the default):
               https://developer.intuit.com/app/developer/qbo/docs/learn/explore-the-quickbooks-online-api/minor-versions
"""

from __future__ import annotations

import base64
import csv
import json
import logging
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Callable

from .models import Extracted
from .qbo_auth import Settings, TokenStore, Transport, refresh_tokens, urllib_transport

log = logging.getLogger("ap.qbo")

MINOR_VERSION = "75"
PAGE_SIZE = 1000          # documented maximum for MAXRESULTS
DOC_NUMBER_MAX = 21       # Bill.DocNumber / VendorCredit.DocNumber max length
# The only endpoints this client may call. Payment endpoints (billpayment, payment, purchase, ...) are
# deliberately absent: the automation must never pay anyone.
TRANSIENT_FAULTS = {"3001", "3003", "10000"}  # throttle exceeded, service unavailable, internal server error
ALLOWED = {("GET", "query"), ("POST", "bill"), ("POST", "vendorcredit"), ("POST", "upload")}


class QBOError(RuntimeError):
    """A QuickBooks API error, carrying QBO's Fault text (never tokens)."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status, self.code = status, code


def _fault_message(body: dict) -> tuple[str, str | None] | None:
    """Extract (message, code) from a QBO Fault, wherever it sits. JSON keys mirror the documented XML
    (<Fault type><Error code element><Message/><Detail/></Error></Fault>); case varies, so match loosely."""
    fault = body.get("Fault") or body.get("fault")
    if not fault:
        return None
    errors = fault.get("Error") or fault.get("error") or []
    parts, code = [], None
    for e in errors:
        code = code or e.get("code")
        msg = " - ".join(x for x in (e.get("Message") or e.get("message"), e.get("Detail") or e.get("detail")) if x)
        el = e.get("element")
        parts.append(f"[{e.get('code')}] {msg}" + (f" (field: {el})" if el else ""))
    kind = fault.get("type") or fault.get("Type") or "Fault"
    return f"QuickBooks {kind}: " + ("; ".join(parts) or "no detail"), code


# ------------------------------------------------------------------------------------------ HTTP layer
class QBOClient:
    """Authenticated calls for one tenant (realm): token refresh, retries, Fault handling, pagination."""

    def __init__(self, settings: Settings, store: TokenStore, transport: Transport = urllib_transport,
                 sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.time,
                 max_retries: int = 4):
        self.s, self.store, self.transport = settings, store, transport
        self.sleep, self.now, self.max_retries = sleep, now, max_retries
        self.tokens = store.load()
        if self.tokens.get("env", settings.env) != settings.env:
            raise SystemExit(f"Stored tokens are for {self.tokens.get('env')}, but the client is set to "
                             f"{settings.env}. Reconnect with python -m ap.qbo_auth.")

    @property
    def realm_id(self) -> str:
        return self.tokens["realm_id"]

    def _refresh(self) -> None:
        log.info("Refreshing QuickBooks access token")
        self.tokens = refresh_tokens(self.s, self.tokens, self.transport, self.now)
        self.store.save(self.tokens)

    def request(self, method: str, endpoint: str, params: dict | None = None, body: bytes | None = None,
                content_type: str | None = None) -> dict:
        if (method, endpoint) not in ALLOWED:
            raise PermissionError(f"Endpoint {method} {endpoint} is not allowed (this client never pays anyone).")
        if self.now() > self.tokens.get("access_expires_at", 0) - 60:
            self._refresh()
        q = {**(params or {}), "minorversion": MINOR_VERSION}
        url = f"{self.s.api_base}/v3/company/{self.realm_id}/{endpoint}?{urllib.parse.urlencode(q)}"
        refreshed, attempt = False, 0
        while True:
            headers = {"Authorization": "Bearer " + self.tokens["access_token"], "Accept": "application/json"}
            if content_type:
                headers["Content-Type"] = content_type
            status, rh, raw = self.transport(method, url, headers, body)
            log.info("QBO %s /%s -> %s", method, endpoint, status)  # no headers, no tokens
            if status == 401 and not refreshed:
                refreshed = True
                self._refresh()
                continue
            transient = status == 429 or status >= 500
            if not transient and method == "GET" and status == 200 and b'"Fault"' in (raw or b""):
                # a temporary Fault inside HTTP 200 (throttle / service unavailable / internal error): reads are
                # safe to repeat; writes are not retried here, the item stays pending and can be approved again
                try:
                    f = _fault_message(json.loads(raw))
                except ValueError:
                    f = None
                transient = bool(f) and f[1] in TRANSIENT_FAULTS
            if transient and attempt < self.max_retries:
                retry_after = {k.lower(): v for k, v in (rh or {}).items()}.get("retry-after")
                delay = float(retry_after) if retry_after and str(retry_after).isdigit() else min(2 ** attempt, 30)
                attempt += 1
                self.sleep(delay)
                continue
            break
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        fault = _fault_message(data) if isinstance(data, dict) else None
        if fault:
            raise QBOError(fault[0], status, fault[1])
        if status >= 400:
            raise QBOError(f"QuickBooks returned HTTP {status} for {method} /{endpoint}", status)
        return data

    def query(self, select: str) -> list[dict]:
        """Run a select and follow STARTPOSITION/MAXRESULTS pages until a short page comes back."""
        entity = select.split()[3] if select.lower().startswith("select * from") else None
        out, start = [], 1
        while True:
            stmt = f"{select} STARTPOSITION {start} MAXRESULTS {PAGE_SIZE}"
            qr = self.request("GET", "query", {"query": stmt}).get("QueryResponse", {})
            rows = next((v for k, v in qr.items() if isinstance(v, list) and (entity is None or k.lower() == entity.lower())), [])
            out.extend(rows)
            if len(rows) < PAGE_SIZE:
                return out
            start += PAGE_SIZE


def q(value: str) -> str:
    """Quote a value for a QBO query: single quotes, backslash-escaped (per the query syntax doc)."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


# ------------------------------------------------------------------------------------------ tenant mapping
@dataclass
class TenantQBOConfig:
    """Per-tenant QuickBooks mapping (not secret; lives next to the tokens as <tenant>.mapping.json)."""
    default_expense_account: str | None = None              # Account.Id used on every expense line
    vendor_expense_accounts: dict[str, str] = field(default_factory=dict)  # our vendor_id -> Account.Id
    vendor_map: dict[str, str] = field(default_factory=dict)                # our vendor_id -> Vendor.Id
    ap_account: str | None = None                            # optional APAccountRef (recommended by Intuit)
    multicurrency: bool = False                               # send CurrencyRef (required if enabled)

    @classmethod
    def load(cls, tenant_id: str, token_dir: Path) -> "TenantQBOConfig":
        p = Path(token_dir) / f"{tenant_id}.mapping.json"
        if not p.exists():
            return cls()
        d = json.loads(p.read_text())
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    def account_for(self, vendor_id: str) -> str:
        acct = self.vendor_expense_accounts.get(vendor_id) or self.default_expense_account
        if not acct:
            raise QBOError("No expense account configured for this tenant. Set default_expense_account in "
                           "<tenant>.mapping.json (find Ids with: python -m ap.qbo_auth --tenant <id> --show).")
        return str(acct)


def _money(d: Decimal | None) -> float:
    return float(Decimal(d).quantize(Decimal("0.01")))


# ------------------------------------------------------------------------------------------ RealQuickBooks
class RealQuickBooks:
    """Bills and vendor credits in QuickBooks Online. Same interface as FakeQuickBooks.

    QuickBooks has no draft state: a created Bill is immediately an open payable on the books. So the
    pipeline never calls this at processing time; the approval store calls it when a person approves.
    """

    creates_on_approval = True

    def __init__(self, client: QBOClient, config: TenantQBOConfig, vendor_names: dict[str, str] | None = None):
        self.c, self.cfg = client, config
        self.vendor_names = vendor_names or {}  # our vendor_id -> name in our vendor master (for DisplayName lookup)
        self._vendor_cache: dict[str, str] = {}

    # ---- protocol
    def create_bill(self, tenant_id: str, vendor_id: str, ex: Extracted, attachment: Path) -> str:
        return self._create("Bill", vendor_id, ex, attachment)

    def create_vendor_credit(self, tenant_id: str, vendor_id: str, ex: Extracted, attachment: Path) -> str:
        return self._create("VendorCredit", vendor_id, ex, attachment)

    # ---- internals
    def qbo_vendor_id(self, vendor_id: str) -> str:
        if vendor_id.startswith("qbo:"):
            return vendor_id[4:]
        if vendor_id in self.cfg.vendor_map:
            return str(self.cfg.vendor_map[vendor_id])
        if vendor_id in self._vendor_cache:
            return self._vendor_cache[vendor_id]
        name = self.vendor_names.get(vendor_id)
        if not name:
            raise QBOError(f"Vendor {vendor_id} has no QuickBooks mapping and no name to look up.")
        rows = self.c.query(f"select * from Vendor where DisplayName = {q(name)}")
        if len(rows) != 1:
            raise QBOError(f"Expected one QuickBooks vendor named {name!r}, found {len(rows)}. "
                           f"Add {vendor_id} to vendor_map in the tenant's mapping file.")
        self._vendor_cache[vendor_id] = rows[0]["Id"]
        return rows[0]["Id"]

    def payload(self, entity: str, vendor_id: str, ex: Extracted) -> dict:
        """Build the Bill/VendorCredit JSON. Lines are AccountBasedExpenseLineDetail; QuickBooks computes
        TotalAmt from the lines (TotalAmt is read-only), so the lines must add up to the document total."""
        acct = self.cfg.account_for(vendor_id)

        def line(amount: Decimal, desc: str) -> dict:
            return {"DetailType": "AccountBasedExpenseLineDetail", "Amount": _money(abs(amount)),  # credit notes may print negatives
                    "Description": desc[:4000],
                    "AccountBasedExpenseLineDetail": {"AccountRef": {"value": acct}}}

        items = [li for li in ex.line_items if li.amount is not None]
        lines = [line(li.amount, li.description or "") for li in items]
        if ex.tax:
            lines.append(line(ex.tax, "Tax"))
        if not lines and ex.total is not None:
            lines = [line(ex.total, f"Invoice {ex.invoice_number or ''}".strip())]
        if not lines:
            raise QBOError("Document has no amounts; nothing to send to QuickBooks.")
        total = sum((Decimal(str(l["Amount"])) for l in lines), Decimal(0))
        if ex.total is not None and abs(total - abs(Decimal(ex.total))) > Decimal("0.005"):
            raise QBOError(f"Lines add up to {total} but the document total is {ex.total}; not creating {entity}.")

        body: dict = {"VendorRef": {"value": self.qbo_vendor_id(vendor_id)}, "Line": lines}
        if ex.invoice_date:
            body["TxnDate"] = ex.invoice_date
        if entity == "Bill" and ex.due_date:
            body["DueDate"] = ex.due_date
        if ex.invoice_number:
            body["DocNumber"] = ex.invoice_number[:DOC_NUMBER_MAX]
        note = "Created by AP automation; pending approval in the AP queue."
        if ex.invoice_number and len(ex.invoice_number) > DOC_NUMBER_MAX:
            note += f" Full invoice number: {ex.invoice_number}."
        if ex.po_number:
            note += f" PO: {ex.po_number}."
        body["PrivateNote"] = note
        if self.cfg.ap_account:
            body["APAccountRef"] = {"value": str(self.cfg.ap_account)}
        if self.cfg.multicurrency and ex.currency:
            body["CurrencyRef"] = {"value": ex.currency}
        return body

    def find_existing(self, entity: str, qbo_vendor: str, doc_number: str) -> str | None:
        """Idempotency: return the Id of an existing Bill/VendorCredit with this vendor + DocNumber.
        DocNumber is filterable on both; VendorRef is filterable on Bill only, so we also check it in code."""
        stmt = f"select * from {entity} where DocNumber = {q(doc_number)}"
        if entity == "Bill":
            stmt += f" and VendorRef = {q(qbo_vendor)}"
        for row in self.c.query(stmt):
            if str(row.get("VendorRef", {}).get("value")) == str(qbo_vendor):
                return row["Id"]
        return None

    def _create(self, entity: str, vendor_id: str, ex: Extracted, attachment: Path) -> str:
        body = self.payload(entity, vendor_id, ex)
        prefix = "qbo:bill:" if entity == "Bill" else "qbo:vendorcredit:"
        if body.get("DocNumber"):
            existing = self.find_existing(entity, body["VendorRef"]["value"], body["DocNumber"])
            if existing:
                log.info("%s %s already exists for this vendor (Id %s); not creating another", entity,
                         body["DocNumber"], existing)
                return prefix + existing
        # Another vendor may legitimately use the same invoice number; we already checked this vendor above.
        params = {"include": "allowduplicatedocnum"} if body.get("DocNumber") else None
        endpoint = entity.lower()
        resp = self.c.request("POST", endpoint, params, json.dumps(body).encode(), "application/json")
        new_id = resp[entity]["Id"]
        if attachment and Path(attachment).is_file():
            try:
                self.attach(entity, new_id, Path(attachment))
            except (QBOError, OSError) as e:  # the bill exists; the approver will see it without the PDF
                log.warning("%s %s created but attaching %s failed: %s", entity, new_id, Path(attachment).name, e)
        return prefix + new_id

    def attach(self, entity: str, entity_id: str, pdf: Path) -> str:
        """Upload the PDF and link it to the entity in one multipart request (file_metadata_01 +
        file_content_01, base64 content), as in Intuit's 'Attach images and notes' guide."""
        meta = {"AttachableRef": [{"EntityRef": {"type": entity, "value": str(entity_id)}}],
                "FileName": pdf.name, "ContentType": "application/pdf"}
        b = "----apqbo" + secrets.token_hex(12)
        body = (
            f"--{b}\r\n"
            f'Content-Disposition: form-data; name="file_metadata_01"; filename="attachment.json"\r\n'
            f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(meta)}\r\n"
            f"--{b}\r\n"
            f'Content-Disposition: form-data; name="file_content_01"; filename="{pdf.name}"\r\n'
            f"Content-Type: application/pdf\r\n"
            f"Content-Transfer-Encoding: base64\r\n\r\n"
        ).encode() + base64.b64encode(pdf.read_bytes()) + f"\r\n--{b}--\r\n".encode()
        resp = self.c.request("POST", "upload", None, body, f"multipart/form-data; boundary={b}")
        items = resp.get("AttachableResponse") or []
        for it in items:
            f = _fault_message(it)
            if f:
                raise QBOError(f[0], None, f[1])
        if not items:
            raise QBOError("Upload returned no AttachableResponse")
        return items[0]["Attachable"]["Id"]


# ------------------------------------------------------------------------------------------ reference data
def fetch_vendors(c: QBOClient) -> list[dict]:
    """Vendors with the fields the API actually exposes. Bank details: Vendor.VendorPaymentBankDetail
    exists (BankAccountName, BankBranchIdentifier in xxx-xxx form, BankAccountNumber, StatementText), but
    the account number comes back masked to the last four digits, and the field appears to be locale-specific
    (the branch format is Australian). So QuickBooks cannot serve as the source of truth for full bank
    details: keep them in our own vendor master and use QBO's last four only as a cross-check."""
    out = []
    for v in c.query("select * from Vendor"):
        bank = v.get("VendorPaymentBankDetail") or {}
        acct = str(bank.get("BankAccountNumber") or "")
        out.append({
            "qbo_id": str(v["Id"]), "name": v.get("DisplayName") or v.get("CompanyName") or "",
            "email": (v.get("PrimaryEmailAddr") or {}).get("Address", ""),
            "active": v.get("Active", True),
            "bank_last4": acct[-4:] if acct else "",
            "bank_account_name": bank.get("BankAccountName", ""),
            "terms_ref": (v.get("TermRef") or {}).get("value"),
        })
    return out


def fetch_open_pos(c: QBOClient) -> list[dict]:
    """All PurchaseOrders, with status open/closed, so an invoice citing a closed PO is flagged PO_CLOSED
    rather than PO_NOT_FOUND. The memo is kept: it may state contract prices ("... at $38.50/bag")."""
    out = []
    for p in c.query("select * from PurchaseOrder"):
        out.append({"po_number": p.get("DocNumber") or str(p["Id"]),
                    "qbo_vendor_id": str((p.get("VendorRef") or {}).get("value", "")),
                    "amount": str(p.get("TotalAmt", "0")), "issued_date": p.get("TxnDate", ""),
                    "status": str(p.get("POStatus", "Open")).lower(),
                    "description": p.get("Memo") or p.get("PrivateNote") or "",
                    "lines": _po_lines(p)})
    return out


def _po_lines(p: dict) -> list[dict]:
    """Item lines of a QuickBooks PurchaseOrder: ordered quantity and unit price per item."""
    out = []
    for ln in p.get("Line") or []:
        d = ln.get("ItemBasedExpenseLineDetail")
        if not d:
            continue
        name = (d.get("ItemRef") or {}).get("name", "")
        out.append({"description": ln.get("Description") or name, "qty": d.get("Qty"),
                    "unit_price": d.get("UnitPrice"), "until": None})
    return out


def fetch_recent_bills(c: QBOClient, since: date) -> list[dict]:
    """Bills on or after `since` (TxnDate is filterable)."""
    return [{"qbo_vendor_id": str((b.get("VendorRef") or {}).get("value", "")), "doc_number": b.get("DocNumber") or "",
             "txn_date": b.get("TxnDate", ""), "total": str(b.get("TotalAmt", "0"))}
            for b in c.query(f"select * from Bill where TxnDate >= {q(since.isoformat())}")]


def load_tenant_from_qbo(tenant_id: str, c: QBOClient, vendor_map: dict[str, str] | None = None,
                         vendor_master: Path | None = None, bills_since_days: int = 400):
    """Build TenantData from QuickBooks. Vendor ids are ours where `vendor_map` maps them, else 'qbo:<Id>'.
    Bank account and requires_po come from our own vendor master CSV (same columns as testset vendors.csv),
    because QBO doesn't expose full bank details. A vendor with no bank account on file fails closed: any
    remit-to account on an invoice will be flagged BANK_DETAILS_CHANGED."""
    from .tenant import Bill, TenantData, Vendor

    back = {str(q_id): ours for ours, q_id in (vendor_map or {}).items()}
    local: dict[str, dict] = {}
    if vendor_master and Path(vendor_master).exists():
        with Path(vendor_master).open() as f:
            local = {r["vendor_id"]: r for r in csv.DictReader(f) if r.get("tenant_id", tenant_id) == tenant_id}

    def ours(qbo_id: str) -> str:
        return back.get(qbo_id, f"qbo:{qbo_id}")

    vendors = {}
    for v in fetch_vendors(c):
        if not v["active"]:
            continue
        vid = ours(v["qbo_id"])
        m = local.get(vid, {})
        vendors[vid] = Vendor(vid, v["name"], v["email"] or m.get("email", ""), m.get("bank_account", ""),
                              str(m.get("requires_po", "")).strip().lower() in ("true", "yes", "1", "y"),
                              m.get("address", ""), m.get("phone", ""))
    pos = {p["po_number"]: {"po_number": p["po_number"], "tenant_id": tenant_id,
                            "vendor_id": ours(p["qbo_vendor_id"]), "amount": p["amount"],
                            "issued_date": p["issued_date"], "status": p["status"],
                            "description": p.get("description", ""), "lines": p.get("lines", [])}
            for p in fetch_open_pos(c)}
    bills = [Bill(ours(b["qbo_vendor_id"]), b["doc_number"], b["txn_date"], Decimal(b["total"]), "history")
             for b in fetch_recent_bills(c, date.today() - timedelta(days=bills_since_days))]
    return TenantData(tenant_id, vendors, pos, bills)
