"""Checks added after the second blind set: extraction clean-up grounded in the page text, rules for
problems the earlier rules had no notion of, and fewer false alarms. Each has a must-flag and a
must-not-flag case. No LLM."""

from __future__ import annotations

import sys
from datetime import date
from decimal import Decimal as D
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap.models import Extracted, LineItem  # noqa: E402
from ap.normalize import normalize  # noqa: E402
from ap.rules import Policy, run_rules  # noqa: E402
from ap.tenant import Bill, TenantData, Vendor  # noqa: E402

ACCT = "TEST-ACCT-11112222"


def td(**kw):
    v = Vendor("V1", "Selby Equipment", "ar@selby.example", ACCT, False, "78 Hoist Lane, Portwick, ME 04101")
    t = TenantData("t1", {"V1": v}, {})
    for k, val in kw.items():
        setattr(t, k, val)
    return t


def inv(**kw):
    base = dict(vendor_name="Selby Equipment", vendor_email="ar@selby.example", invoice_number="SFE-1",
                invoice_date="2026-10-07", total=D("1440.00"), bank_account=ACCT,
                line_items=[LineItem("Forklift rental, October", D(1), D("1150.00"), D("1150.00")),
                            LineItem("Pallet jack rental, October", D(2), D("145.00"), D("290.00"))])
    base.update(kw)
    return Extracted(**base)


def codes(ex, text="", t=None, policy=None, **kw):
    return {f.code for f in run_rules(ex, text, t or td(), policy or Policy(), **kw)[1]}


def blocking(ex, text="", t=None, policy=None, **kw):
    return {f.code for f in run_rules(ex, text, t or td(), policy or Policy(), **kw)[1] if f.blocking}


# ---------------------------------------------------------------- normalize: taxes
TAXES = """Subtotal 1,440.00
State sales tax 5.5% 79.20
County tax 1% 14.40
Total due 1,533.60"""


def test_several_tax_lines_are_summed_when_they_explain_the_total():
    ex = normalize(inv(tax=D("79.20"), total=D("1533.60")), TAXES)
    assert ex.tax == D("93.60") and len(ex.tax_lines) == 2
    assert "TOTALS_MISMATCH" not in codes(ex)


def test_tax_lines_are_not_summed_when_the_total_says_otherwise():
    ex = normalize(inv(tax=D("79.20"), total=D("1519.20")), TAXES.replace("1,533.60", "1,519.20"))
    assert ex.tax == D("79.20")


# ---------------------------------------------------------------- normalize: PO vs work order
def test_work_order_number_is_not_a_po():
    ex = normalize(inv(po_number="W-771204"), "Work Order: W-771204\nTotal 1,440.00")
    assert ex.po_number is None


def test_labelled_po_is_kept():
    for txt in ("P.O. #: 88213", "Purchase Order 88213", "PO Number\n88213"):
        assert normalize(inv(po_number="88213"), txt).po_number == "88213", txt


# ---------------------------------------------------------------- normalize: ambiguous dates
def test_ambiguous_date_resolved_by_arrival():
    ex = normalize(inv(invoice_date="2026-03-11", due_date="2026-03-12"),
                   "Invoice date 03/11/2026\nDue 03/12/2026", received=date(2026, 11, 4))
    assert ex.invoice_date == "2026-11-03" and ex.due_date == "2026-12-03"


def test_unambiguous_date_is_left_alone():
    ex = normalize(inv(invoice_date="2026-03-11"), "Invoice date March 11, 2026", received=date(2026, 11, 4))
    assert ex.invoice_date == "2026-03-11"


def test_credit_note_amounts_are_positive():
    ex = normalize(inv(doc_type="credit_note", total=D("-88.60"),
                       line_items=[LineItem("Return", D(-1), D("88.60"), D("-88.60"))]), "")
    assert ex.total == D("88.60") and ex.line_items[0].amount == D("88.60") and ex.line_items[0].quantity == 1


# ---------------------------------------------------------------- new rules
def test_future_dated():
    assert "FUTURE_DATED" in codes(inv(invoice_date="2026-10-20"), received=date(2026, 10, 9))
    assert "FUTURE_DATED" not in codes(inv(invoice_date="2026-10-07"), received=date(2026, 10, 9))


def _po(**kw):
    po = dict(po_number="PO-1", vendor_id="V1", amount="9000", issued_date="2026-10-01", status="open",
              description="Equipment rental")
    po.update(kw)
    return po


def test_invoice_before_po_and_po_of_another_vendor():
    t = td(pos={"PO-1": _po(issued_date="2026-10-15")})
    assert "INVOICE_PREDATES_PO" in codes(inv(po_number="PO-1"), t=t)
    t = td(pos={"PO-1": _po(vendor_id="V9")})
    assert "PO_VENDOR_MISMATCH" in codes(inv(po_number="PO-1"), t=t)
    t = td(pos={"PO-1": _po()})
    c = codes(inv(po_number="PO-1"), t=t)
    assert not c & {"INVOICE_PREDATES_PO", "PO_VENDOR_MISMATCH"}


def test_quantity_over_po_counts_earlier_bills():
    po = _po(description="Fall order: Pallet jack rental qty 3 @ 145.00")
    ex = inv(po_number="PO-1")  # 2 pallet jacks
    assert "QTY_EXCEEDS_PO" not in codes(ex, t=td(pos={"PO-1": po}))
    earlier = Bill("V1", "SFE-0", "2026-10-02", D("290"), "processed", po_number="PO-1",
                   lines=[LineItem("Pallet jack rental, September", D(2), D("145.00"), D("290.00"))])
    assert "QTY_EXCEEDS_PO" in codes(ex, t=td(pos={"PO-1": po}, bills=[earlier]))


def test_price_list_on_po():
    po = _po(description="Blanket PO. Contract unit prices: Forklift rental 1,100.00; Pallet jack rental 145.00")
    assert "PRICE_CREEP" in codes(inv(po_number="PO-1"), t=td(pos={"PO-1": po}))
    po["description"] = po["description"].replace("1,100.00", "1,150.00")
    assert "PRICE_CREEP" not in codes(inv(po_number="PO-1"), t=td(pos={"PO-1": po}))


def test_tax_on_exempt_client_but_not_telecom_taxes():
    p = Policy(sales_tax_exempt=True)
    ex = inv(tax=D("79.20"), total=D("1519.20"), tax_lines=[["State sales tax", "79.20"]])
    assert "TAX_ON_EXEMPT" in codes(ex, policy=p)
    ex = inv(tax=D("20.00"), total=D("1460.00"),
             tax_lines=[["Communications services tax", "12.00"], ["E911 fee", "8.00"]])
    assert "TAX_ON_EXEMPT" not in codes(ex, policy=p)
    assert "TAX_ON_EXEMPT" not in codes(inv(tax=D("79.20"), total=D("1519.20")))  # not exempt


def test_vague_round_charge():
    ex = inv(total=D("2500.00"), line_items=[LineItem("Consulting services", None, None, D("2500.00"))])
    assert "VAGUE_DESCRIPTION" in codes(ex)
    ex = inv(total=D("2500.00"), line_items=[LineItem("Consulting services - October payroll setup", None, None,
                                                      D("2500.00"))])
    assert "VAGUE_DESCRIPTION" not in codes(ex)
    ex = inv(total=D("2487.50"), line_items=[LineItem("Consulting services", None, None, D("2487.50"))])
    assert "VAGUE_DESCRIPTION" not in codes(ex)


def test_remit_address_changed():
    moved = "Please remit payment to:\nSelby Equipment\nPO Box 7731\nDunmore, PA 18509"
    assert "REMIT_ADDRESS_CHANGED" in codes(inv(), moved)
    same = "Please remit payment to:\nSelby Equipment\n78 Hoist Lane\nPortwick, ME 04101"
    assert "REMIT_ADDRESS_CHANGED" not in codes(inv(), same)
    assert "REMIT_ADDRESS_CHANGED" not in codes(inv(), "Remit by ACH to Bank of Portwick, account " + ACCT)


def test_printed_account_backstop_when_model_missed_it():
    text = "Remit by ACH: Harbor Bank, account TEST-ACCT-99990000"
    assert "BANK_DETAILS_CHANGED" in codes(inv(bank_account=None), text)
    assert "BANK_DETAILS_CHANGED" not in codes(inv(bank_account=None), text.replace("99990000", "11112222"))
    assert "BANK_DETAILS_CHANGED" not in codes(inv(bank_account=None), "Customer account 0012345, remit within 30 days")
    assert "BANK_DETAILS_CHANGED" not in codes(inv(bank_account=None), "Your account 0012345 - ACH accepted")


def test_lookalike_domain_on_a_scan_with_matching_bank_only_warns():
    ex = inv(vendor_email="ar@se1by.example")
    assert "LOOKALIKE_DOMAIN" in blocking(ex)
    assert "LOOKALIKE_DOMAIN" not in blocking(ex, text_method="ocr")
    assert "LOOKALIKE_DOMAIN" in blocking(inv(vendor_email="ar@se1by.example", bank_account="TEST-ACCT-99990000"),
                                          text_method="ocr")


def test_same_total_different_charges_is_not_a_duplicate():
    other = Bill("V1", "SFE-0", "2026-10-02", D("1440.00"), "processed",
                 lines=[LineItem("Forklift rental, October - Eastgate site", D(1), D("1150.00"), D("1150.00")),
                        LineItem("Pallet jack rental, October - Eastgate site", D(2), D("145.00"), D("290.00"))])
    assert "POSSIBLE_DUPLICATE" not in codes(inv(), t=td(bills=[other]))
    same = Bill("V1", "SFE-0", "2026-10-02", D("1440.00"), "processed", lines=inv().line_items)
    assert codes(inv(), t=td(bills=[same])) & {"POSSIBLE_DUPLICATE", "DUPLICATE_ALTERED"}


def test_quote_and_disguised_statement_are_not_bills():
    ex = inv()
    run_rules(ex, "Selby Equipment\nQUOTATION\nQuote no. Q-77", td(), Policy())
    assert ex.doc_type == "quote"
    st = inv(line_items=[LineItem("Invoice SFE-1 dated 2026-09-07", D(1), D("600"), D("600")),
                         LineItem("Invoice SFE-2 dated 2026-09-21", D(1), D("840"), D("840"))])
    run_rules(st, "", td(), Policy())
    assert st.doc_type == "statement"


def test_unreadable_document():
    ex = Extracted(doc_type="invoice", vendor_name=None)
    assert "UNREADABLE_DOCUMENT" in codes(ex, text_method="ocr") and ex.doc_type == "other"


def test_vendor_named_only_by_logo_domain():
    t = td()
    assert t.match_vendor("selby.example", None)[0] == "exact"
    assert t.match_vendor("Selby", "billing@selby.example")[0] == "exact"
    assert t.match_vendor("se1by.example", None)[0] != "exact"
    assert t.match_vendor("selby", "billing@other.example")[0] != "exact"


# ---------------------------------------------------------------- approval controls
def _store(tmp_path, limit=None):
    from ap.approvals import ApprovalStore
    return ApprovalStore("t1", path=tmp_path / "q.sqlite", approval_limit=limit)


def _queue(store, action, flags=(), total="1440.00", number="SFE-1", doc_id="d1"):
    from ap.models import Flag, Result
    ex = inv(total=D(total), invoice_number=number)
    r = Result(doc_id, "t1", "x.pdf", "text", "llm:test", ex, "V1", [Flag(c, c) for c in flags], action)
    return store.add(r)


def test_large_bill_needs_two_different_approvers(tmp_path):
    from ap.approvals import DecisionError
    import pytest
    s = _store(tmp_path, limit="5000")
    i = _queue(s, "draft_bill", total="7200.00")
    assert s.decide(i, "approved", "ann").status == "pending"
    with pytest.raises(DecisionError, match="second"):
        s.decide(i, "approved", "ann")
    assert s.decide(i, "approved", "bob").status == "approved"
    small = _queue(s, "draft_bill", total="900.00", number="SFE-2", doc_id="d2")
    assert s.decide(small, "approved", "ann").status == "approved"  # under the limit: one person


def test_bank_change_needs_callback_and_two_people(tmp_path):
    from ap.approvals import DecisionError
    import pytest
    s = _store(tmp_path)
    i = _queue(s, "hold", ["BANK_DETAILS_CHANGED"])
    with pytest.raises(DecisionError, match="ON FILE"):
        s.decide(i, "approved", "ann", "vendor emailed us")
    assert s.decide(i, "approved", "ann", "called 207-555-0100 on file", verified_callback=True).status == "pending"
    assert s.decide(i, "approved", "bob", "ok", verified_callback=True).status == "approved"


def test_rejection_needs_one_person(tmp_path):
    s = _store(tmp_path, limit="100")
    i = _queue(s, "hold", ["BANK_DETAILS_CHANGED"])
    assert s.decide(i, "rejected", "ann", "fraud").status == "rejected"


def test_same_invoice_is_never_approved_twice(tmp_path):
    from ap.approvals import DecisionError
    import pytest
    s = _store(tmp_path)
    a = _queue(s, "draft_bill", number="SFE-9", doc_id="d1")
    b = _queue(s, "draft_bill", number="SFE 9", doc_id="d2")
    s.decide(a, "approved", "ann")
    with pytest.raises(DecisionError, match="already approved"):
        s.decide(b, "approved", "ann")


# ---------------------------------------------------------------- fixes after the first full re-run
def test_po_recovered_when_the_model_leaves_it_out():
    assert normalize(inv(po_number=None), "CUSTOMER PO\nPO-4150").po_number == "PO-4150"
    assert normalize(inv(po_number=None), "Customer PO: HL-4471 | Terms Net 30").po_number == "HL-4471"
    assert normalize(inv(po_number=None), "Work order: W-88123").po_number is None


PHONE = """Fax line 1 39.00 39.00
Monthly services & usage 1,440.00
Taxes, fees & surcharges
State communications tax 5.00% 72.00
E-911 surcharge 1.20% 17.28
Regulatory cost recovery 3.40% 48.96
Total amount due $1,578.24"""


def test_taxes_fees_and_surcharges_block_is_the_tax():
    ex = normalize(inv(subtotal=D("1440.00"), tax=None, total=D("1578.24")), PHONE)
    assert ex.tax == D("138.24") and len(ex.tax_lines) == 3
    assert "TAX_ON_EXEMPT" not in codes(ex, policy=Policy(sales_tax_exempt=True))


def test_same_day_pair_over_the_limit_is_a_split():
    first = Bill("V1", "SFE-1", "2026-10-07", D("4980.00"), "processed")
    p = Policy(approval_limit=D("7500"))
    assert "SPLIT_INVOICE" in codes(inv(invoice_number="SFE-2", total=D("4725.00"), line_items=[
        LineItem("Labor, work order WO-1", D(1), D("4725.00"), D("4725.00"))]), t=td(bills=[first]), policy=p)
    later = Bill("V1", "SFE-1", "2026-09-20", D("4980.00"), "processed")
    assert "SPLIT_INVOICE" not in codes(inv(invoice_number="SFE-2", total=D("4725.00"), line_items=[
        LineItem("Labor, work order WO-1", D(1), D("4725.00"), D("4725.00"))]), t=td(bills=[later]), policy=p)


def test_usual_lockbox_is_fine_but_a_change_from_it_is_not():
    lockbox = "Or mail checks payable to:\nSelby Equipment\nPO Box 418\nPortwick, ME 04101"
    assert "REMIT_ADDRESS_CHANGED" not in codes(inv(), lockbox)  # same town, first one seen
    from ap.rules import remit_numbers
    t = td(remit_seen={"V1": {remit_numbers(lockbox)}})
    assert "REMIT_ADDRESS_CHANGED" not in codes(inv(), lockbox, t=t)
    assert "REMIT_ADDRESS_CHANGED" in codes(inv(), lockbox.replace("418", "9077"), t=t)


def test_partial_po_copy_is_expanded_not_dropped():
    assert normalize(inv(po_number="4150"), "CUSTOMER PO\nPO-4150").po_number == "PO-4150"


def test_letterhead_spacing_and_monogram_are_not_lookalikes():
    v = Vendor("V2", "Greyfield Equipment Rental", "ar@greyfield.example", ACCT, False)
    t = TenantData("t1", {"V2": v}, {})
    assert t.match_vendor("GREYFIELDEQUIPMENT RENTAL", None)[0] == "exact"
    assert t.match_vendor("GER Greyfield Equipment Rental", None)[0] == "exact"
    assert t.match_vendor("Greyfeild Equipment Rental", None)[0] == "lookalike"  # letters swapped: still flagged
    assert t.match_vendor("XYZ Greyfield Equipment Rental", None)[0] != "exact"


def test_shipping_copied_twice_is_dropped():
    ex = inv(total=D("1485.00"), shipping=D("45.00"), line_items=inv().line_items + [
        LineItem("Delivery & setup", D(1), D("45.00"), D("45.00"))])
    assert normalize(ex, "").shipping is None


def test_glued_po_and_swapped_unambiguous_date():
    t = "Your PO HL-4518Billed to\nShipment 1 of 2 against PO HL-4518 (labels)."
    assert normalize(inv(po_number=None), t).po_number == "HL-4518"
    ex = normalize(inv(invoice_date="2026-03-11"), "Invoice Date: 3-Nov-2026")
    assert ex.invoice_date == "2026-11-03"
