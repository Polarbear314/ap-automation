"""Shadow-mode scorecard: pipeline intake decisions vs the AP team's own record."""

import json
from datetime import date
from types import SimpleNamespace

from ap.shadow import report, team_from_key, verdict


def item(vid, num, action, total="100.00", day="2026-11-02"):
    return SimpleNamespace(vendor_id=vid, invoice_number=num, action=action, total=total,
                           extracted={"total": total, "invoice_date": day})


def row(vid, num, decision, problem="", total="100.00", day="2026-11-02", received="2026-11-03"):
    return {"vendor_id": vid, "invoice_number": num, "received": received, "team_decision": decision,
            "problem": problem, "booked_total": total if decision == "booked" else "",
            "booked_date": day if decision == "booked" else ""}


def test_scorecard_counts_each_bar():
    items = [item("V1", "A-1", "draft_bill"),
             item("V1", "A-2", "hold"),                       # clean but held
             item("V2", "B-1", "draft_bill"),                 # bank fraud let through
             item(None, "Z-9", "hold"),                       # unknown vendor, held (good)
             item("V3", "C-1", "draft_bill", total="110.00")]  # amount differs from the team's booking
    team = [row("V1", "A-1", "booked"), row("V1", "A 2", "booked"), row("V2", "B-1", "held", "bank"),
            row("", "Z-9", "rejected", "vendor"), row("V3", "C-1", "booked"),
            row("V4", "D-1", "booked", received="2026-11-10")]  # never reached the pipeline
    weeks = report(items, team)
    assert list(weeks) == [date(2026, 11, 2), date(2026, 11, 9)]
    w = weeks[date(2026, 11, 2)]
    assert w.let_through == [("V2/B-1", "bank")]
    assert w.clean_held == ["V1/A 2"]
    assert [(f[0], f[1]) for f in w.field_errors] == [("V3/C-1", "amount")]
    assert weeks[date(2026, 11, 9)].unmatched_team == ["V4/D-1"]
    v = {m: ok for m, _, ok in verdict(weeks)}
    assert not v["Fraud let through (bank, vendor, duplicate)"]
    assert not v["Field errors in amount or vendor (none)"]
    assert not v["Team invoices not matched to a pipeline item (check each)"]


def test_perfect_week_meets_every_bar():
    items = [item("V1", f"A-{i}", "draft_bill") for i in range(20)] + [item("V2", "X", "hold")]
    team = [row("V1", f"A-{i}", "booked") for i in range(20)] + [row("V2", "X", "held", "duplicate")]
    assert all(ok is not False for _, _, ok in verdict(report(items, team)))


def test_team_from_key(tmp_path):
    key = tmp_path / "k.jsonl"
    recs = [{"doc_id": "d1", "doc_type": "invoice", "case": "bank_changed", "should_create_bill": False,
             "received_at": "2026-11-02T09:00", "expected": {"vendor_id": "V1", "invoice_number": "N1"}},
            {"doc_id": "d2", "doc_type": "statement", "case": "statement", "should_create_bill": False,
             "received_at": "2026-11-02T09:00", "expected": {"vendor_id": "V1", "invoice_number": None}}]
    key.write_text("\n".join(json.dumps(r) for r in recs))
    out = tmp_path / "team.csv"
    assert team_from_key(key, out) == 2
    text = out.read_text()
    assert "held,bank" in text and "not_a_bill" in text
