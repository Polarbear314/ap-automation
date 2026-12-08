"""Regression tests for gaps found by the blind holdout set: shipping/discount arithmetic,
statements that are really invoices, and parser learning on more layouts. No LLM."""

from __future__ import annotations

import sys
from decimal import Decimal as D
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap.models import Extracted, LineItem  # noqa: E402
from ap.rules import Policy, charges_like_invoice, run_rules  # noqa: E402
from ap.templates import learn  # noqa: E402
from ap.tenant import TenantData, Vendor  # noqa: E402


def td():
    v = Vendor("V1", "Selby Equipment", "ar@selby.example", "TEST-ACCT-11112222", False)
    return TenantData("t1", {"V1": v}, {})


def inv(**kw):
    base = dict(vendor_name="Selby Equipment", vendor_email="ar@selby.example", invoice_number="SFE-1",
                invoice_date="2026-10-07", total=D("1710.00"), subtotal=D("1440.00"), tax=D("90.00"),
                bank_account="TEST-ACCT-11112222",
                line_items=[LineItem("Forklift", D(1), D("1150.00"), D("1150.00")),
                            LineItem("Pallet jack", D(2), D("145.00"), D("290.00"))])
    base.update(kw)
    return Extracted(**base)


def codes(ex, text=""):
    return {f.code for f in run_rules(ex, text, td(), Policy())[1]}


def test_shipping_is_part_of_the_arithmetic():
    assert "TOTALS_MISMATCH" in codes(inv())  # without shipping the total can't be explained
    assert "TOTALS_MISMATCH" not in codes(inv(shipping=D("180.00")))


def test_discount_is_subtracted():
    assert "TOTALS_MISMATCH" not in codes(inv(total=D("1386.00"), tax=D("90.00"), discount=D("144.00")))


def test_wrong_total_with_shipping_still_flags():
    assert "TOTALS_MISMATCH" in codes(inv(shipping=D("180.00"), total=D("1750.00")))


def test_statement_heading_on_a_real_invoice_is_held_as_invoice():
    ex = inv(doc_type="statement", shipping=D("180.00"))
    c = codes(ex)
    assert "DOC_TYPE_UNCERTAIN" in c and ex.doc_type == "invoice"


def test_true_statement_stays_a_statement():
    ex = Extracted(doc_type="statement", vendor_name="Selby Equipment", invoice_number=None, total=D("900"),
                   line_items=[LineItem("Invoice SFE-1 dated 2026-10-07", D(1), D("600"), D("600")),
                               LineItem("Invoice SFE-2 dated 2026-10-21", D(1), D("300"), D("300"))])
    assert not charges_like_invoice(ex)
    ex.invoice_number = "STMT-1031"
    assert not charges_like_invoice(ex)  # its lines reference earlier invoices


TEXT = """Selby Equipment
78 Hoist Lane
RENTAL INVOICE
Invoice No.: SFE 10 291
Invoice Date: 7-Oct-2026
Payment due by 6 November 2026
Description Qty Rate Amount
Forklift 1 1,150.00 1,150.00
Pallet jack 2 145.00 290.00
Subtotal USD 1,440.00
Delivery / pickup USD 180.00
Sales Tax USD 90.00
Balance Due USD 1,710.00
Acct: TEST-ACCT-11112222"""


def test_parser_learns_new_date_formats_spaced_numbers_and_shipping():
    ex = inv(invoice_number="SFE 10 291", due_date="2026-11-06", shipping=D("180.00"))
    t = learn(TEXT, ex, "V1", "Selby Equipment", "text")
    assert t is not None
    nxt = (TEXT.replace("SFE 10 291", "SFE 10 305").replace("7-Oct-2026", "21-Oct-2026")
               .replace("6 November 2026", "20 November 2026"))
    got = t.apply(nxt)
    assert got.invoice_number == "SFE 10 305" and got.invoice_date == "2026-10-21"
    assert got.due_date == "2026-11-20" and got.shipping == D("180.00") and got.total == D("1710.00")


# ---------------------------------------------------------------- unit prices that weren't printed
FOLDED = """Tidy Box Co
Invoice No.: TB-100
Invoice Date: 2026-10-07
Item Qty Price Tax% Tax Amount
Shipper 12x10 10 31.40 6.25% 19.63 314.00
Tape case 4 52.80 6.25% 13.20 211.20
Subtotal 525.20
Total 525.20
Acct: TEST-ACCT-33334444"""


def test_parser_refuses_a_layout_that_hides_quantity_and_price():
    ex = Extracted(vendor_name="Tidy Box Co", invoice_number="TB-100", invoice_date="2026-10-07",
                   subtotal=D("525.20"), total=D("525.20"), bank_account="TEST-ACCT-33334444",
                   line_items=[LineItem("Shipper 12x10", D(10), D("31.40"), D("314.00")),
                               LineItem("Tape case", D(4), D("52.80"), D("211.20"))])
    assert learn(FOLDED, ex, "V9", "Tidy Box Co", "text") is None  # would read "1 x 314.00"


def test_desc_amount_rows_leave_quantity_unknown():
    ex = Extracted(vendor_name="Selby Equipment", invoice_number="SFE-1", invoice_date="2026-10-07",
                   total=D("300.00"), bank_account="TEST-ACCT-11112222",
                   line_items=[LineItem("Monthly service", None, None, D("300.00"))])
    text = "Selby Equipment\nInvoice No.: SFE-1\nDate: 2026-10-07\nDescription Amount\n" \
           "Monthly service 300.00\nTotal 300.00\nAcct: TEST-ACCT-11112222"
    t = learn(text, ex, "V1", "Selby Equipment", "text")
    assert t is not None
    li = t.apply(text).line_items[0]
    assert li.quantity is None and li.unit_price is None


def _hist(vendor_id, n, qty, price):
    from ap.tenant import Bill
    return [Bill(vendor_id, f"OLD-{i}", f"2026-0{1 + i}-15", qty * D(price), "processed",
                 lines=[LineItem("Coffee service, per person", D(qty), D(price), D(qty) * D(price))])
            for i in range(n)]


def test_lumped_line_is_not_compared_to_unit_prices():
    t = td()
    t.bills = _hist("V1", 6, 25, "5.40")
    lumped = inv(subtotal=None, tax=None, total=D("135.00"),
                 line_items=[LineItem("Coffee service, per person", D(1), D("135.00"), D("135.00"))])
    assert "PRICE_CREEP" not in {f.code for f in run_rules(lumped, "", t, Policy())[1]}
    real = inv(subtotal=None, tax=None, total=D("175.00"),
               line_items=[LineItem("Coffee service, per person", D(25), D("7.00"), D("175.00"))])
    assert "PRICE_CREEP" in {f.code for f in run_rules(real, "", t, Policy())[1]}


def test_different_skus_with_same_wording_are_not_pooled():
    from ap.rules import _desc_key, _similar
    a, b = _desc_key("CB-1210 Corrugated shipper 12x10x8, bundle of 25"), \
        _desc_key("CB-1812 Corrugated shipper 18x12x10, bundle of 25")
    assert not _similar(a, b, 0.5)
    assert _desc_key("Electric service - 48,985 kWh") == _desc_key("Electric service - 51,200 kWh")


# ---------------------------------------------------------------- several fields on a line, repeated values
LETTER = """Selby Equipment
INVOICE Invoice # SFE-311 Issued Nov 6, 2026
Due Dec 6, 2026
Description Qty Rate Amount
Forklift 1 1,150.00 1,150.00
Total Due $1,150.00
Please remit by ACH to account TEST-ACCT-11112222, quoting invoice SFE-311."""


def _letter_ex():
    return Extracted(vendor_name="Selby Equipment", invoice_number="SFE-311", invoice_date="2026-11-06",
                     due_date="2026-12-06", total=D("1150.00"), bank_account="TEST-ACCT-11112222",
                     line_items=[LineItem("Forklift", D(1), D("1150.00"), D("1150.00"))])


def test_parser_handles_several_fields_on_one_line_and_repeated_values():
    t = learn(LETTER, _letter_ex(), "V1", "Selby Equipment", "text")
    assert t is not None
    nxt = LETTER.replace("SFE-311", "SFE-342").replace("Nov 6", "Nov 20").replace("Dec 6", "Dec 20")
    got = t.apply(nxt)
    assert got is not None and got.invoice_number == "SFE-342" and got.invoice_date == "2026-11-20"
    assert got.due_date == "2026-12-20"


def test_repeated_value_that_disagrees_goes_to_the_llm():
    t = learn(LETTER, _letter_ex(), "V1", "Selby Equipment", "text")
    nxt = LETTER.replace("# SFE-311", "# SFE-342")  # remittance line still quotes SFE-311
    assert t.apply(nxt) is None


# ---------------------------------------------------------------- PO status, cumulative PO spend, contract prices
def _po_td(pos, bills=()):
    from ap.tenant import Bill  # noqa: F401
    t = td()
    t.pos = {p["po_number"]: p for p in pos}
    t.bills = list(bills)
    return t


def _po_codes(ex, t):
    return {f.code for f in run_rules(ex, "", t, Policy())[1]}


def test_closed_po_is_flagged():
    t = _po_td([dict(po_number="PO-9", vendor_id="V1", amount="5000", issued_date="2026-09-01", status="closed")])
    assert "PO_CLOSED" in _po_codes(inv(po_number="PO-9", shipping=D("180.00")), t)
    t.pos["PO-9"]["status"] = "open"
    assert "PO_CLOSED" not in _po_codes(inv(po_number="PO-9", shipping=D("180.00")), t)


def test_cumulative_bills_over_the_po_are_flagged():
    from ap.tenant import Bill
    po = dict(po_number="PO-7", vendor_id="V1", amount="3000", issued_date="2026-09-01", status="open")
    ex = inv(po_number="PO-7", shipping=D("180.00"))  # 1710 on its own: fine
    assert "AMOUNT_EXCEEDS_PO" not in _po_codes(ex, _po_td([po]))
    earlier = Bill("V1", "SFE-0", "2026-09-20", D("1600.00"), "history", po_number="PO-7")
    assert "AMOUNT_EXCEEDS_PO" in _po_codes(ex, _po_td([po], [earlier]))  # 3310 > 3000 + 5%
    small = Bill("V1", "SFE-0", "2026-09-20", D("1100.00"), "history", po_number="PO-7")
    assert "AMOUNT_EXCEEDS_PO" not in _po_codes(ex, _po_td([po], [small]))  # 2810: within


def test_unit_price_above_contract_price_on_po():
    from ap.rules import contract_prices
    po = dict(po_number="PO-5", vendor_id="V1", amount="60000", issued_date="2026-09-26", status="open",
              description="Blanket PO Q4 - forklift (FK-1) at contract price $1,100.00/month "
                          "fixed through 2026-12-31")
    assert contract_prices(po)[0]["unit_price"] == D("1100.00")
    assert "PRICE_CREEP" in _po_codes(inv(shipping=D("180.00")), _po_td([po]))  # forklift billed at 1150
    po["description"] = po["description"].replace("1,100.00", "1,150.00")
    assert "PRICE_CREEP" not in _po_codes(inv(shipping=D("180.00")), _po_td([po]))
    po["description"] = po["description"].replace("1,150.00", "1,100.00").replace("2026-12-31", "2026-09-30")
    assert "PRICE_CREEP" not in _po_codes(inv(shipping=D("180.00")), _po_td([po]))  # contract expired
