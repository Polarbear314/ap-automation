"""Orchestrate one document through intake -> extract -> rules -> QuickBooks draft -> approval queue."""

from __future__ import annotations

import json
import time
from datetime import date
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path

from .costlog import CostLog
from .extract import PipelineExtractor
from .intake import pdf_text
from .models import Result
from .normalize import normalize
from .qbo import QuickBooks
from .rules import Policy, run_rules
from .templates import learn
from .tenant import Bill, TenantData


class Pipeline:
    def __init__(self, td: TenantData, extractor: PipelineExtractor, qbo: QuickBooks, cost: CostLog,
                 approvals: Path, policy: Policy | None = None, store=None, post_checks=()):
        self.td, self.extractor, self.qbo, self.cost = td, extractor, qbo, cost
        self.approvals, self.policy = approvals, policy or Policy()
        # Optional sqlite approval queue (ap.approvals.ApprovalStore); approvals.jsonl is always written too.
        self.store = store
        # Extra checks run after the rules: f(ex, vendor_id, td, meta) -> list[Flag]. Kept outside rules.py.
        self.post_checks = list(post_checks)

    def process(self, doc_id: str, path: Path, meta: dict | None = None, source_key: str | None = None,
                received: date | None = None) -> Result:
        """meta: source info (e.g. email from/subject/date); source_key: dedupe key for the approval store;
        received: when the document arrived (defaults to the email's Date header, else today)."""
        meta = meta or {}
        received = received or _email_date(meta.get("date")) or date.today()
        tid = self.td.tenant_id
        t0 = time.perf_counter()
        text, text_method = pdf_text(path)
        self.cost.log(tid, doc_id, "intake", text_method, ms=_ms(t0))

        ex, method = self.extractor.extract(text, doc_id, tid, text_method)
        ex = normalize(ex, text, received)

        t0 = time.perf_counter()
        vendor_id, flags = run_rules(ex, text, self.td, self.policy, received=received, text_method=text_method)
        for check in self.post_checks:
            flags += check(ex, vendor_id, self.td, meta)
        self.cost.log(tid, doc_id, "rules", "deterministic", ms=_ms(t0))

        blocking = [f for f in flags if f.blocking]
        if ex.doc_type in ("statement", "quote", "other"):
            action = "review"  # statements and unreadable documents still go to a person
        elif blocking or not vendor_id:
            action = "hold"
        elif ex.doc_type == "credit_note":
            action = "draft_vendor_credit"
        else:
            action = "draft_bill"

        ref = None
        deferred = getattr(self.qbo, "creates_on_approval", False)
        if deferred and self.store is None:
            raise RuntimeError("This QuickBooks client creates entries only on approval; pass an approval store.")
        if deferred:
            pass  # real QuickBooks: the approval store creates the bill/credit when a person approves
        elif action == "draft_bill":
            ref = self.qbo.create_bill(tid, vendor_id, ex, path)
        elif action == "draft_vendor_credit":
            ref = self.qbo.create_vendor_credit(tid, vendor_id, ex, path)

        # Remember every invoice we've seen (held or not) so later duplicates are caught.
        if ex.doc_type == "invoice" and vendor_id and ex.invoice_number and ex.total is not None:
            # Keep line items for PRICE_CREEP / DUPLICATE_ALTERED; held bills never set a price baseline.
            self.td.bills.append(Bill(vendor_id, ex.invoice_number, ex.invoice_date or "", Decimal(ex.total),
                                      "processed", lines=list(ex.line_items), held=action == "hold",
                                      po_number=(ex.po_number or "").strip() or None))

        # Remember the remit-to address of accepted invoices: a later change from it is REMIT_ADDRESS_CHANGED.
        if vendor_id and action in ("draft_bill", "draft_vendor_credit"):
            from .rules import remit_numbers
            nums = remit_numbers(text)
            if nums:
                self.td.remit_seen.setdefault(vendor_id, set()).add(nums)

        # Learn a parser from clean LLM extractions so this vendor's next invoice costs 0 tokens.
        # Only from invoices with no flags at all, so a suspicious document never becomes a template.
        store = self.extractor.templates
        if store is not None and not method.startswith("parser:") and vendor_id and not flags:
            tpl = learn(text, ex, vendor_id, self.td.vendors[vendor_id].name, text_method, doc_id)
            if tpl:
                store.add(tpl)
                self.cost.log(tid, doc_id, "learn_template", f"template:{vendor_id}")

        result = Result(doc_id, tid, str(path), text_method, method, ex, vendor_id, flags, action, ref, meta)
        self._queue_for_person(result, source_key)  # nothing is dropped silently
        return result

    def _queue_for_person(self, r: Result, source_key: str | None = None):
        """Every draft and every hold goes to a person. Nothing is paid automatically."""
        item = {"doc_id": r.doc_id, "tenant_id": r.tenant_id, "action": r.action, "qbo_ref": r.qbo_ref,
                "vendor": r.extracted.vendor_name, "invoice_number": r.extracted.invoice_number,
                "total": str(r.extracted.total), "flags": [f"{f.code}: {f.reason}" for f in r.flags],
                "decision": None}
        self.approvals.parent.mkdir(parents=True, exist_ok=True)
        with self.approvals.open("a") as f:
            f.write(json.dumps(item) + "\n")
        if self.store is not None:
            ledger = getattr(self.qbo, "out", None)  # FakeQuickBooks ledger, so decisions are recorded there
            self.store.add(r, source_key=source_key, qbo_ledger=str(ledger) if ledger else None)


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def _email_date(v) -> date | None:
    if not v:
        return None
    try:
        return parsedate_to_datetime(str(v)).date()
    except (TypeError, ValueError):
        try:
            return date.fromisoformat(str(v)[:10])
        except ValueError:
            return None
