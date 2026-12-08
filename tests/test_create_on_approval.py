"""Real QuickBooks has no draft bills, so entries must be created only when a person approves.

Uses a stub QuickBooks client (no network) and the real pipeline, rules and approval store.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap.approvals import ApprovalStore, DecisionError  # noqa: E402
from ap.costlog import CostLog  # noqa: E402
from ap.extract import PipelineExtractor  # noqa: E402
from ap.pipeline import Pipeline  # noqa: E402
from ap.tenant import TenantData  # noqa: E402

DATA = ROOT / "testset" / "data"
KEYS = {a["doc_id"]: a for a in map(json.loads, (DATA / "answer_key.jsonl").open())}


class StubQBO:
    creates_on_approval = True

    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def create_bill(self, tenant_id, vendor_id, ex, attachment):
        if self.fail:
            raise RuntimeError("Fault: ValidationFault")
        self.calls.append(("bill", vendor_id, ex.invoice_number))
        return f"QBO-BILL-{len(self.calls)}"

    def create_vendor_credit(self, tenant_id, vendor_id, ex, attachment):
        self.calls.append(("credit", vendor_id, ex.invoice_number))
        return f"QBO-VC-{len(self.calls)}"


class AnswerKeyLLM:
    """Stands in for the model: returns the answer key's fields for the document being read."""
    model, provider = "answer-key", "test"

    def __init__(self):
        self.next = None

    def complete(self, system, user, schema):
        a = self.next
        return dict(a["expected"], doc_type=a["doc_type"], total=a["expected"]["printed_total"]), 0, 0


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AP_DATA_DIR", str(tmp_path))
    qbo = StubQBO()
    store = ApprovalStore("cobalt-ridge", path=tmp_path / "q.sqlite", qbo=qbo)
    llm = AnswerKeyLLM()
    td = TenantData.from_csvs("cobalt-ridge", DATA)
    cost = CostLog(tmp_path / "cost.jsonl")
    ex = PipelineExtractor(llm, cost, tmp_path / "cache", templates=None, identify=td.identify)
    pipe = Pipeline(td, ex, qbo, cost, tmp_path / "approvals.jsonl", store=store)

    def run(doc_id):
        llm.next = KEYS[doc_id]
        return pipe.process(doc_id, DATA / KEYS[doc_id]["file"])
    return qbo, store, run


def find(store, doc_id):
    return next(i for i in store.all() if i.doc_id == doc_id)


def clean_doc():
    return next(d for d, a in sorted(KEYS.items()) if a["case"] == "clean" and not a["scanned"])


def test_processing_creates_nothing_in_quickbooks(env):
    qbo, store, run = env
    r = run(clean_doc())
    assert r.action == "draft_bill" and r.qbo_ref is None
    assert qbo.calls == []
    assert find(store, r.doc_id).status == "pending"


def test_approval_creates_the_bill_once(env):
    qbo, store, run = env
    r = run(clean_doc())
    item = store.decide(find(store, r.doc_id).id, "approved", "tester")
    assert item.status == "approved" and item.qbo_ref == "QBO-BILL-1"
    assert qbo.calls == [("bill", r.vendor_id, r.extracted.invoice_number)]


def test_rejection_creates_nothing(env):
    qbo, store, run = env
    r = run(clean_doc())
    store.decide(find(store, r.doc_id).id, "rejected", "tester", "not ours")
    assert qbo.calls == []


def test_quickbooks_error_leaves_item_pending(env, tmp_path):
    _, store, run = env
    r = run(clean_doc())
    store.qbo = StubQBO(fail=True)
    with pytest.raises(DecisionError, match="left pending"):
        store.decide(find(store, r.doc_id).id, "approved", "tester")
    assert find(store, r.doc_id).status == "pending"


def test_overridden_hold_for_unknown_vendor_is_refused(env):
    qbo, store, run = env
    doc = next(d for d, a in KEYS.items() if a["case"] == "vendor_unknown")
    run(doc)
    with pytest.raises(DecisionError, match="vendor master"):
        store.decide(find(store, doc).id, "approved", "tester", "looks fine")
    assert qbo.calls == [] and find(store, doc).status == "pending"


def test_credit_note_becomes_vendor_credit_on_approval(env):
    qbo, store, run = env
    doc = next(d for d, a in KEYS.items() if a["case"] == "credit_note")
    run(doc)
    item = store.decide(find(store, doc).id, "approved", "tester")
    assert qbo.calls[0][0] == "credit" and item.qbo_ref.startswith("QBO-VC-")


def test_pipeline_refuses_real_client_without_store(tmp_path):
    td = TenantData.from_csvs("cobalt-ridge", DATA)
    cost = CostLog(tmp_path / "c.jsonl")
    llm = AnswerKeyLLM()
    pipe = Pipeline(td, PipelineExtractor(llm, cost, tmp_path / "cache"), StubQBO(), cost, tmp_path / "a.jsonl")
    llm.next = KEYS[clean_doc()]
    with pytest.raises(RuntimeError, match="approval"):
        pipe.process(clean_doc(), DATA / KEYS[clean_doc()]["file"])
