"""Approval queue: one sqlite file per tenant in the data directory (outside OneDrive).

Every draft and every hold becomes a row with status "pending". A person approves or rejects it on
the approval page (`ap.approve_server`). Approving NEVER pays anyone: it only marks the draft as
approved, in this store and in the QuickBooks boundary (see `record_decision_in_qbo`).
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .config import check_tenant, data_dir
from .models import Result

ACTIONS = ("draft_bill", "draft_vendor_credit", "hold", "review")

# Changes to where money goes: approving needs a call-back to the vendor at the number ON FILE.
VERIFY_FLAGS = {"BANK_DETAILS_CHANGED", "BANK_CHANGE_VIA_NOTE", "REMIT_ADDRESS_CHANGED"}
# Overriding these fraud holds needs a second, different approver (as does anything over the limit).
TWO_PERSON_FLAGS = VERIFY_FLAGS | {"VENDOR_LOOKALIKE", "LOOKALIKE_DOMAIN", "DUPLICATE_INVOICE", "POSSIBLE_DUPLICATE",
                                   "DUPLICATE_ALTERED", "SUSPICIOUS_INSTRUCTIONS", "SPLIT_INVOICE"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id      TEXT NOT NULL,
    doc_id         TEXT NOT NULL,
    source_key     TEXT UNIQUE,          -- dedupe key (e.g. message-id + attachment index)
    vendor         TEXT,
    vendor_id      TEXT,
    invoice_number TEXT,
    total          TEXT,
    action         TEXT NOT NULL,        -- draft_bill | draft_vendor_credit | hold
    flags_json     TEXT NOT NULL,        -- [{"code","reason","blocking"}]
    qbo_ref        TEXT,
    qbo_ledger     TEXT,                 -- fake ledger path, when the fake QuickBooks client is used
    pdf_path       TEXT,
    sender         TEXT,
    status         TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | rejected
    decided_by     TEXT,
    decided_at     TEXT,
    note           TEXT,
    created_at     TEXT NOT NULL,
    doc_type       TEXT,
    extracted_json TEXT,                 -- extracted fields, so approval can create the QuickBooks entry
    first_by       TEXT,                 -- first of two approvers, when two are required
    first_at       TEXT,
    first_note     TEXT
);
CREATE INDEX IF NOT EXISTS items_status ON items(status);
"""


class DecisionError(ValueError):
    """A decision that is not allowed (unknown item, already decided, hold approved without a note)."""


@dataclass
class Item:
    id: int
    tenant_id: str
    doc_id: str
    vendor: str | None
    vendor_id: str | None
    invoice_number: str | None
    total: str | None
    action: str
    flags: list[dict]
    qbo_ref: str | None
    qbo_ledger: str | None
    pdf_path: str | None
    sender: str | None
    status: str
    decided_by: str | None
    decided_at: str | None
    note: str | None
    created_at: str
    doc_type: str | None = None
    extracted: dict | None = None
    first_by: str | None = None
    first_at: str | None = None
    first_note: str | None = None

    def blocking_codes(self) -> set[str]:
        return {f.get("code") for f in self.flags if f.get("blocking", True)}

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Item":
        d = dict(r)
        d["flags"] = json.loads(d.pop("flags_json") or "[]")
        raw = d.pop("extracted_json", None)
        d["extracted"] = json.loads(raw) if raw else None
        d.pop("source_key", None)
        return cls(**d)


def default_path(tenant: str) -> Path:
    return data_dir() / "approvals" / f"{check_tenant(tenant)}.sqlite"


class ApprovalStore:
    def __init__(self, tenant: str, path: Path | None = None, qbo=None, approval_limit=None):
        """qbo: a QuickBooks client with creates_on_approval=True (the real client). When given, approving
        a draft (or an overridden hold) creates the Bill / Vendor Credit in QuickBooks at that moment.
        approval_limit: totals above it need two different approvers (the tenant policy's approval_limit)."""
        self.tenant = check_tenant(tenant)
        self.path = path or default_path(tenant)
        self.qbo = qbo
        self.approval_limit = None if approval_limit in (None, "") else Decimal(str(approval_limit))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)
            cols = {r[1] for r in db.execute("PRAGMA table_info(items)")}
            for col in ("doc_type", "extracted_json", "first_by", "first_at", "first_note"):  # migrate old stores
                if col not in cols:
                    db.execute(f"ALTER TABLE items ADD COLUMN {col} TEXT")

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    # ------------------------------------------------------------------ writes
    def add(self, r: Result, *, source_key: str | None = None, qbo_ledger: str | None = None) -> int | None:
        """Queue a pipeline result. Returns the new id, or None if source_key was already queued."""
        if r.action not in ACTIONS:
            raise ValueError(f"not a queueable action: {r.action}")
        flags = [{"code": f.code, "reason": f.reason, "blocking": f.blocking} for f in r.flags]
        ex = r.extracted
        with self._db() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO items (tenant_id, doc_id, source_key, vendor, vendor_id, invoice_number,"
                " total, action, flags_json, qbo_ref, qbo_ledger, pdf_path, sender, created_at, doc_type,"
                " extracted_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r.tenant_id, r.doc_id, source_key, ex.vendor_name, r.vendor_id, ex.invoice_number,
                 None if ex.total is None else str(ex.total), r.action, json.dumps(flags), r.qbo_ref,
                 qbo_ledger, r.file, (r.meta or {}).get("from"), _now(), ex.doc_type,
                 json.dumps(ex.to_json())))
            return cur.lastrowid if cur.rowcount else None

    def needs_two(self, item: Item) -> bool:
        """Two different approvers: above the approval limit, or overriding a fraud hold."""
        total = None
        try:
            total = abs(Decimal(item.total)) if item.total else None
        except Exception:
            pass
        over = self.approval_limit is not None and total is not None and total > self.approval_limit
        return over or (item.action == "hold" and bool(item.blocking_codes() & TWO_PERSON_FLAGS))

    def needs_callback(self, item: Item) -> bool:
        return item.action == "hold" and bool(item.blocking_codes() & VERIFY_FLAGS)

    def decide(self, item_id: int, decision: str, decided_by: str, note: str = "",
               verified_callback: bool = False) -> Item:
        """Approve or reject a pending item. Approving a HOLD requires a note explaining the override; a
        change of bank/remit details also requires a call-back to the vendor at the number on file; and
        large or fraud-flagged approvals need a second, different approver. Rejecting needs one person."""
        if decision not in ("approved", "rejected"):
            raise DecisionError("decision must be 'approved' or 'rejected'")
        note = (note or "").strip()[:2000]
        item = self.get(item_id)
        if item is None:
            raise DecisionError("no such item")
        if item.status != "pending":
            raise DecisionError(f"item already {item.status}")
        if decision == "approved" and item.action == "hold" and not note:
            raise DecisionError("approving a held item requires a note explaining why the flags are overridden")
        if decision == "approved" and self.needs_callback(item) and not verified_callback:
            raise DecisionError("the payment details changed: call the vendor at the phone number ON FILE (never one "
                                "printed on the invoice or in the email), confirm the change, then tick "
                                "'verified by call-back'")
        if decision == "approved" and item.doc_type in (None, "invoice") and item.vendor_id and item.invoice_number:
            dup = self._approved_same_number(item)
            if dup:
                raise DecisionError(f"invoice {item.invoice_number} from this vendor was already approved "
                                    f"(item #{dup.id}, {dup.decided_at}); not booking it twice")
        if decision == "approved" and self.needs_two(item):
            if item.first_by is None:
                with self._db() as db:
                    cur = db.execute("UPDATE items SET first_by=?, first_at=?, first_note=? "
                                     "WHERE id=? AND status='pending' AND first_by IS NULL",
                                     (decided_by, _now(), note or None, item_id))
                    if cur.rowcount != 1:
                        raise DecisionError("item was decided concurrently")
                return self.get(item_id)  # still pending: waits for a second approver
            if item.first_by == decided_by:
                raise DecisionError(f"a second, different person must approve this (first approval by {decided_by})")
            note = f"{item.first_by}: {item.first_note or '-'} | {decided_by}: {note or '-'}"
        qbo_ref = item.qbo_ref
        if decision == "approved" and self.qbo is not None and qbo_ref is None and item.action != "review":
            qbo_ref = self._create_in_qbo(item)  # raises DecisionError and leaves the item pending on failure
        with self._db() as db:
            cur = db.execute("UPDATE items SET status=?, decided_by=?, decided_at=?, note=?, qbo_ref=? "
                             "WHERE id=? AND status='pending'",
                             (decision, decided_by, _now(), note or None, qbo_ref, item_id))
            if cur.rowcount != 1:
                raise DecisionError("item was decided concurrently")
        item = self.get(item_id)
        record_decision_in_qbo(item)
        return item

    def _create_in_qbo(self, item: "Item") -> str:
        """Create the QuickBooks entry for an approved item. Creating a Bill never pays anyone."""
        from .extract import from_json
        if not item.vendor_id:
            raise DecisionError("this vendor isn't in the vendor master; set it up in QuickBooks first")
        if not item.extracted:
            raise DecisionError("no extracted fields stored for this item; reprocess the document")
        ex = from_json(item.extracted)
        credit = item.action == "draft_vendor_credit" or (item.action == "hold" and ex.doc_type == "credit_note")
        if not credit and ex.doc_type != "invoice":
            raise DecisionError(f"nothing to create in QuickBooks for a {ex.doc_type}")
        try:
            make = self.qbo.create_vendor_credit if credit else self.qbo.create_bill
            return make(item.tenant_id, item.vendor_id, ex, Path(item.pdf_path or ""))
        except DecisionError:
            raise
        except Exception as e:  # QuickBooks error: keep the item pending so it can be retried
            raise DecisionError(f"QuickBooks rejected it, item left pending: {e}") from e

    def _approved_same_number(self, item: Item) -> Item | None:
        want = _invno(item.invoice_number)
        with self._db() as db:
            rows = db.execute("SELECT * FROM items WHERE status='approved' AND vendor_id=? AND id!=?",
                              (item.vendor_id, item.id)).fetchall()
        return next((Item.from_row(r) for r in rows if _invno(r["invoice_number"]) == want
                     and (r["doc_type"] or "invoice") == "invoice"), None)

    # ------------------------------------------------------------------ reads
    def get(self, item_id: int) -> Item | None:
        with self._db() as db:
            r = db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        return Item.from_row(r) if r else None

    def pending(self) -> list[Item]:
        """Held items first (they need the most attention), then drafts; oldest first within each."""
        with self._db() as db:
            rows = db.execute("SELECT * FROM items WHERE status='pending' "
                              "ORDER BY CASE action WHEN 'hold' THEN 0 WHEN 'review' THEN 2 ELSE 1 END, id").fetchall()
        return [Item.from_row(r) for r in rows]

    def decided(self, limit: int = 20) -> list[Item]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM items WHERE status!='pending' ORDER BY decided_at DESC, id DESC "
                              "LIMIT ?", (limit,)).fetchall()
        return [Item.from_row(r) for r in rows]

    def all(self) -> list[Item]:
        with self._db() as db:
            return [Item.from_row(r) for r in db.execute("SELECT * FROM items ORDER BY id").fetchall()]


def record_decision_in_qbo(item: Item) -> None:
    """Tell the QuickBooks boundary about a decision. This never pays anyone.

    Fake client: append a status event ("approved" / "rejected") for the draft's ref to the fake ledger.
    TODO(real QBO client): when the real QuickBooks client lands, call it here to mark the draft bill /
    vendor credit approved (e.g. a memo/custom field or moving it to the approved state), or to
    void/delete a rejected draft. For an approved HOLD (no draft exists yet) the real client should
    create the draft at this point. Payment stays a separate, manual step.
    """
    if not item.qbo_ledger:
        return
    ledger = Path(item.qbo_ledger)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    rec = {"event": "decision", "ref": item.qbo_ref, "tenant_id": item.tenant_id, "doc_id": item.doc_id,
           "status": item.status, "decided_by": item.decided_by, "decided_at": item.decided_at,
           "note": item.note, "paid": False}
    with ledger.open("a") as f:
        f.write(json.dumps(rec) + "\n")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _invno(s: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())
