"""Rules-only check: feed the answer key's *correct* fields through the rules, in arrival order.

If this fails, the bug is in the rules, not in extraction. No LLM needed; runs in about a second.
    .venv/bin/python -m pytest tests/ -q      (or: .venv/bin/python tests/test_rules_oracle.py)
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap.extract import from_json  # noqa: E402
from ap.intake import pdf_text  # noqa: E402
from ap.rules import Policy, run_rules  # noqa: E402
from ap.tenant import Bill, TenantData  # noqa: E402

DATA = ROOT / "testset" / "data"


def oracle_results():
    td = TenantData.from_csvs("cobalt-ridge", DATA)
    keys = sorted(map(json.loads, (DATA / "answer_key.jsonl").open()), key=lambda a: a["received_at"])
    out = []
    for a in keys:
        e = dict(a["expected"], doc_type=a["doc_type"], total=a["expected"]["printed_total"])
        ex = from_json(e)
        text, _ = pdf_text(DATA / a["file"])
        vid, flags = run_rules(ex, text, td, Policy())
        if ex.doc_type == "invoice" and vid and ex.invoice_number:
            td.bills.append(Bill(vid, ex.invoice_number, ex.invoice_date or "", Decimal(ex.total), "processed"))
        out.append((a, {f.code for f in flags}))
    return out


def test_rules_match_answer_key():
    bad = [(a["doc_id"], a["case"], sorted(a["expected_flags"]), sorted(got))
           for a, got in oracle_results() if set(a["expected_flags"]) != got]
    assert not bad, "\n".join(map(str, bad))


if __name__ == "__main__":
    res = oracle_results()
    bad = [(a["doc_id"], a["case"], sorted(a["expected_flags"]), sorted(got))
           for a, got in res if set(a["expected_flags"]) != got]
    for b in bad:
        print("MISMATCH", *b)
    print(f"{len(res) - len(bad)}/{len(res)} documents get exactly the expected flags")
