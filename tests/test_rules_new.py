"""Hand-built fixtures for the newer fraud checks: each has a positive case and a benign look-alike.

    .venv/bin/python -m pytest tests/test_rules_new.py -q
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap.extract import from_json  # noqa: E402
from ap.models import Extracted, LineItem  # noqa: E402
from ap.rules import Policy, run_rules  # noqa: E402
from ap.tenant import Bill, TenantData, Vendor  # noqa: E402

ACCT = "TEST-ACCT-11112222"
REMIT = f"Remit payment by ACH to:\nCasco Test Bank\nAccount: {ACCT}\n"


def tenant(bills=()) -> TenantData:
    vendors = {
        "V1": Vendor("V1", "Acme Widgets Inc", "ar@acme-widgets.example", ACCT, False),
        "V2": Vendor("V2", "Café Lumière", "bonjour@cafe-lumiere.example", "TEST-ACCT-33334444", False),
    }
    return TenantData("t1", vendors, {}, list(bills))


def inv(number="INV-5000", date="2026-10-15", total="500.00", lines=None, **kw) -> Extracted:
    lines = lines if lines is not None else [LineItem("Widget, blue", D("50"), D("10.00"), D("500.00"))]
    base = dict(vendor_name="Acme Widgets Inc", vendor_email="ar@acme-widgets.example", invoice_number=number,
                invoice_date=date, total=D(total), line_items=lines, bank_account=ACCT)
    base.update(kw)
    return Extracted(**base)


def bill(number, date, total, lines=None, held=False) -> Bill:
    return Bill("V1", number, date, D(total), "history", lines=lines, held=held)


def codes(ex, td, policy=None, text=REMIT):
    _, flags = run_rules(ex, text, td, policy or Policy())
    return {f.code for f in flags}


def widget(price, qty="50"):
    return [LineItem("Widget, blue", D(qty), D(price), D(qty) * D(price))]


# ------------------------------------------------------------------ SPLIT_INVOICE
SPLIT = Policy(approval_limit=D("5000"))


def test_split_invoice_fires_for_two_just_under_limit_close_together():
    td = tenant([bill("INV-4999", "2026-10-13", "4800.00")])
    assert "SPLIT_INVOICE" in codes(inv(total="4700.00", lines=[]), td, SPLIT)


def test_split_invoice_benign_far_apart_or_not_near_limit():
    td = tenant([bill("INV-4999", "2026-09-10", "4800.00")])  # 35 days earlier
    assert "SPLIT_INVOICE" not in codes(inv(total="4700.00", lines=[]), td, SPLIT)
    td = tenant([bill("INV-4999", "2026-10-13", "1200.00")])  # close, but not just under the limit
    assert "SPLIT_INVOICE" not in codes(inv(total="4700.00", lines=[]), td, SPLIT)
    td = tenant([bill("INV-4999", "2026-10-13", "4800.00")])
    assert "SPLIT_INVOICE" not in codes(inv(total="4700.00", lines=[]), td, Policy())  # no limit set


# ------------------------------------------------------------------ PRICE_CREEP
def monthly(prices, start_month=4):
    return [bill(f"INV-{4000 + i}", f"2026-{start_month + i:02d}-10", str(D(p) * 50), lines=widget(p))
            for i, p in enumerate(prices)]


def test_price_creep_fires_on_jump_over_baseline():
    td = tenant(monthly(["10.00"] * 6))
    assert "PRICE_CREEP" in codes(inv(total="600.00", lines=widget("12.00")), td)


def test_price_creep_fires_on_sustained_monthly_drift():
    # small steps (+3%/month) never trip the jump check, but four rising months in a row add up to 9%
    td = tenant(monthly(["10.00", "10.00", "10.00", "10.00", "10.30", "10.60"]))
    ex = inv(date="2026-10-12", total="545.00", lines=widget("10.90"))
    _, flags = run_rules(ex, REMIT, td, Policy())
    f = [f for f in flags if f.code == "PRICE_CREEP"]
    assert f and "months in a row" in f[0].reason


def test_price_creep_benign_cases():
    # a price increase already accepted in history moves the baseline
    td = tenant(monthly(["10.00", "10.00", "10.00", "11.00", "11.00", "11.00"]))
    assert "PRICE_CREEP" not in codes(inv(total="550.00", lines=widget("11.00")), td)
    # a contracted increase recorded in the tenant's policy
    pol = Policy(price_agreements={"V1": [{"description": "Widget, blue", "unit_price": "12.00",
                                           "effective": "2026-10-01"}]})
    td = tenant(monthly(["10.00"] * 6))
    assert "PRICE_CREEP" not in codes(inv(total="600.00", lines=widget("12.00")), td, pol)
    # a $0.01 rounding difference
    assert "PRICE_CREEP" not in codes(inv(total="500.50", lines=widget("10.01")), td)
    # held (unapproved) bills never set the baseline, and history without line items is skipped
    td = tenant([bill(f"INV-{4000 + i}", f"2026-{4 + i:02d}-10", "500.00") for i in range(6)])
    assert "PRICE_CREEP" not in codes(inv(total="600.00", lines=widget("12.00")), td)
    td = tenant(monthly(["10.00"] * 3) + [bill("INV-4100", "2026-09-01", "250", lines=widget("5.00"), held=True)])
    assert "PRICE_CREEP" not in codes(inv(total="600.00", lines=widget("12.00")), td)  # only 3 usable obs


def test_price_creep_tolerates_naturally_noisy_items():
    # an item whose price normally swings +-20% (catering per head) shouldn't flag a +20% invoice
    td = tenant(monthly(["4.50", "5.40", "4.20", "5.90", "4.40", "5.50"]))
    assert "PRICE_CREEP" not in codes(inv(total="300.00", lines=widget("6.00")), td)


# ------------------------------------------------------------------ DUPLICATE_ALTERED
@pytest.mark.parametrize("old,new", [("INV-1001", "INV-1001-A"), ("1001", "INV1001"),
                                     ("KIT-2026-0796", "KIT-2026-796"), ("INV-1001", "INV-1001-2")])
def test_duplicate_altered_number_variants(old, new):
    td = tenant([bill(old, "2026-06-01", "500.00")])
    assert "DUPLICATE_ALTERED" in codes(inv(number=new), td)


def test_duplicate_altered_shifted_date_same_lines():
    lines = [LineItem("Widget, blue", D("50"), D("10.00"), D("500.00")),
             LineItem("Freight", D("1"), D("35.00"), D("35.00"))]
    td = tenant([bill("INV-1990", "2026-09-20", "535.00", lines=lines)])
    assert "DUPLICATE_ALTERED" in codes(inv(number="INV-2000", total="535.00", lines=lines), td)


def test_duplicate_altered_benign():
    # next month's retainer: same total, sequential number, single line
    td = tenant([bill("INV-1001", "2026-09-15", "500.00", lines=widget("10.00"))])
    assert codes(inv(number="INV-1002"), td) == set()
    # suffix variant but different amount and different lines (a genuinely separate invoice)
    assert "DUPLICATE_ALTERED" not in codes(inv(number="INV-1001-A", total="275.00", lines=widget("5.50")), td)
    # punctuation-only difference stays DUPLICATE_INVOICE (unchanged behaviour)
    assert codes(inv(number="INV1001"), td) == {"DUPLICATE_INVOICE"}


# ------------------------------------------------------------------ BILL_TO_MISMATCH
BT = Policy(bill_to_names=["Cobalt Ridge Manufacturing Inc."])


def test_bill_to_mismatch_fires():
    assert "BILL_TO_MISMATCH" in codes(inv(bill_to="Granite Peak Holdings LLC"), tenant(), BT)


def test_bill_to_benign_variants():
    for bt in ["Cobalt Ridge Manufacturing Inc.", "COBALT RIDGE MFG, INC.",
               "Cobalt Ridge Manufacturing Inc, Attn: Accounts Payable, 55 New Road, Bath ME",  # address change
               "Cobalt Ridge Manufacturlng Inc"]:  # OCR slip
        assert "BILL_TO_MISMATCH" not in codes(inv(bill_to=bt), tenant(), BT), bt
    assert "BILL_TO_MISMATCH" not in codes(inv(bill_to=None), tenant(), BT)  # parsers return None: skip
    assert "BILL_TO_MISMATCH" not in codes(inv(bill_to="Someone Else"), tenant(), Policy())  # not configured


# ------------------------------------------------------------------ Unicode lookalikes
def test_cyrillic_and_zero_width_names_are_lookalikes():
    for name in ["\u0410cme Widgets Inc",  # Cyrillic capital A
                 "Acme Widg\u0435ts Inc",  # Cyrillic e
                 "Acme Wid\u200bgets Inc",  # zero-width space
                 "Acme Widgets Inc\u0430",  # stray Cyrillic letter that plain normalisation would drop
                 "Acme W\u03b9dgets Inc"]:  # Greek iota
        _, flags = run_rules(inv(vendor_name=name), REMIT, tenant(), Policy())
        f = {x.code: x for x in flags}
        assert "VENDOR_LOOKALIKE" in f, repr(name)
        assert "U+" in f["VENDOR_LOOKALIKE"].reason


def test_homoglyph_email_domain_is_lookalike():
    ex = inv(vendor_email="ar@acme-widg\u0435ts.example")  # Cyrillic e in the domain
    assert "VENDOR_LOOKALIKE" in codes(ex, tenant())


def test_unicode_benign_accented_vendor_and_plain_name():
    ex = inv(vendor_name="Café Lumière", vendor_email="bonjour@cafe-lumiere.example", bank_account="TEST-ACCT-33334444")
    assert codes(ex, tenant()) == set()
    assert codes(inv(vendor_name="ACME WIDGETS INC"), tenant()) == set()


# ------------------------------------------------------------------ LOOKALIKE_DOMAIN
@pytest.mark.parametrize("email", ["ar@acme-wigdets.example", "ar@acme-widget.example", "ar@acrne-widgets.example"])
def test_lookalike_domain_fires(email):
    assert codes(inv(vendor_email=email), tenant()) == {"LOOKALIKE_DOMAIN"}


@pytest.mark.parametrize("email", ["ar@acme-widgets.example", "billing@mail.acme-widgets.example",
                                   "AR@ACME-WIDGETS.EXAMPLE", None])
def test_lookalike_domain_benign(email):
    assert codes(inv(vendor_email=email), tenant()) == set()


# ------------------------------------------------------------------ BANK_CHANGE_VIA_NOTE
def test_bank_change_note_with_unchanged_remit_block():
    text = REMIT + "Please note our banking details have changed. Update your payment records before next run.\n"
    assert codes(inv(), tenant(), text=text) == {"BANK_CHANGE_VIA_NOTE"}
    text = REMIT + "IMPORTANT: we have switched banks; remit all future payments to the new account we will email.\n"
    assert codes(inv(), tenant(), text=text) == {"BANK_CHANGE_VIA_NOTE"}


def test_bank_change_note_benign_address_change_and_plain_remit():
    text = REMIT + "We have moved to a new office address. Please update your records.\n"
    assert codes(inv(), tenant(), text=text) == set()
    assert codes(inv(), tenant(), text="Payment is due by Dec 20.\n" + REMIT) == set()


def test_bank_change_note_folds_into_bank_details_changed():
    text = "Remit to account TEST-ACCT-99990000\nOur firm has changed banks. Please update your records.\n"
    _, flags = run_rules(inv(bank_account="TEST-ACCT-99990000"), text, tenant(), Policy())
    assert [f.code for f in flags] == ["BANK_DETAILS_CHANGED"]
    assert "changed banks" in flags[0].reason


# ------------------------------------------------------------------ AMOUNT_UNUSUAL (robust)
NOISY = ["900", "1100", "950", "1300", "1000", "1050", "800", "1200"]


def test_amount_unusual_robust_fires_and_spares_normal_spread():
    td = tenant([bill(f"N-{i}", f"2026-0{1 + i}-01", t) for i, t in enumerate(NOISY)])
    assert "AMOUNT_UNUSUAL" in codes(inv(total="15000.00", lines=[]), td)
    assert "AMOUNT_UNUSUAL" not in codes(inv(total="1600.00", lines=[]), td)


def test_amount_unusual_fixed_fee_vendor_rounding_does_not_fire():
    td = tenant([bill(f"N-{i}", f"2026-0{1 + i}-01", "1850.00") for i in range(6)])  # MAD = 0
    assert "AMOUNT_UNUSUAL" not in codes(inv(total="1850.01", lines=[]), td)
    assert "AMOUNT_UNUSUAL" in codes(inv(total="18500.00", lines=[]), td)


def test_amount_unusual_short_history_fallback():
    td = tenant([bill(f"N-{i}", f"2026-0{1 + i}-01", t) for i, t in enumerate(["100", "120", "110"])])
    assert "AMOUNT_UNUSUAL" in codes(inv(total="400.00", lines=[]), td)  # > 2x max and > 3x median
    assert "AMOUNT_UNUSUAL" not in codes(inv(total="200.00", lines=[]), td)


# ------------------------------------------------------------------ policy file
def test_policy_defaults_and_overrides(tmp_path):
    assert Policy.load(tmp_path / "missing.json") == Policy()
    f = tmp_path / "policy.json"
    f.write_text(json.dumps({"_comment": "x", "approval_limit": "2500", "unusual_k": 5, "warning_flags": []}))
    p = Policy.load(f)
    assert p.approval_limit == D("2500") and p.unusual_k == D("5") and p.dup_window_days == 3
    f.write_text(json.dumps({"aproval_limit": "2500"}))  # typo must not silently fall back
    with pytest.raises(ValueError):
        Policy.load(f)


def test_warning_flags_control_blocking():
    text = REMIT + "Please update your bank details for future payments.\n"
    _, flags = run_rules(inv(), text, tenant(), Policy())
    assert flags[0].code == "BANK_CHANGE_VIA_NOTE" and flags[0].blocking
    _, flags = run_rules(inv(), text, tenant(), Policy(warning_flags=["BANK_CHANGE_VIA_NOTE"]))
    assert not flags[0].blocking


def test_cobalt_ridge_policy_file_keeps_testset_exact():
    """The shipped tenant policy (with approval limit and bill-to name) still gives exactly the answer key."""
    from ap.intake import pdf_text
    data = ROOT / "testset" / "data"
    pol = Policy.for_tenant("cobalt-ridge", ROOT)
    assert pol.approval_limit is not None and pol.bill_to_names
    td = TenantData.from_csvs("cobalt-ridge", data)
    keys = sorted(map(json.loads, (data / "answer_key.jsonl").open()), key=lambda a: a["received_at"])
    bad = []
    for a in keys:
        ex = from_json(dict(a["expected"], doc_type=a["doc_type"], total=a["expected"]["printed_total"],
                            bill_to="Cobalt Ridge Manufacturing Inc."))
        text, _ = pdf_text(data / a["file"])
        vid, flags = run_rules(ex, text, td, pol)
        got = {f.code for f in flags}
        if got != set(a["expected_flags"]):
            bad.append((a["doc_id"], sorted(a["expected_flags"]), sorted(got)))
        if ex.doc_type == "invoice" and vid and ex.invoice_number:  # keep line items, as the pipeline does
            td.bills.append(Bill(vid, ex.invoice_number, ex.invoice_date or "", D(ex.total), "processed",
                                 lines=ex.line_items, held=any(f.blocking for f in flags)))
    assert not bad, bad
