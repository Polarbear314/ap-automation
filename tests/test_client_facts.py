"""Line math and rules that use a tenant's onboarding facts (tenants/<id>/facts.json). Each has a must-flag
and a must-not-flag case. No LLM."""

from __future__ import annotations

import sys
from decimal import Decimal as D
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap.models import Extracted, LineItem  # noqa: E402
from ap.rules import Policy, run_rules  # noqa: E402
from ap.tenant import TenantData, Vendor  # noqa: E402

ACCT = "TEST-ACCT-11112222"


def td(**kw):
    v = Vendor("V1", "Selby Lumber", "ar@selby.example", ACCT, False, "78 Hoist Lane, Portwick, ME 04101")
    t = TenantData("t1", {"V1": v}, {})
    for k, val in kw.items():
        setattr(t, k, val)
    return t


def inv(lines, total, **kw):
    base = dict(vendor_name="Selby Lumber", vendor_email="ar@selby.example", invoice_number="SL-1",
                invoice_date="2026-10-07", total=D(total), bank_account=ACCT, line_items=lines)
    base.update(kw)
    return Extracted(**base)


def codes(ex, text="", t=None, policy=None, **kw):
    return {f.code for f in run_rules(ex, text, t or td(), policy or Policy(), **kw)[1]}


# ---------------------------------------------------------------- line math
def test_line_extension_error_is_flagged():
    text = "QTY ITEM PRICE EXT\n7 EA BKR212 Bracing strap 12 ft 8.65 87.55\n10 EA Fire blocking 2x6 5.20 52.00\n"
    ex = inv([LineItem("Bracing strap 12 ft", D(7), D("8.65"), D("87.55")),
              LineItem("Fire blocking 2x6", D(10), D("5.20"), D("52.00"))], "139.55")
    assert "TOTALS_MISMATCH" in codes(ex, text)


def test_wrong_quantity_column_is_not_a_line_error():
    # delivered 17, returned 2, billable 15: the model took the delivered column
    text = "Description Delivered Returned Billable Rate Amount\nE-size cylinder rental 17 2 15 6.50 97.50\n"
    ex = inv([LineItem("E-size cylinder rental", D(17), D("6.50"), D("97.50"))], "97.50")
    assert "TOTALS_MISMATCH" not in codes(ex, text)


def test_three_decimal_price_rounding_is_not_a_line_error():
    text = "Diesel 812.4 gal 3.459 2810.09\n"
    ex = inv([LineItem("Diesel", D("812.4"), D("3.459"), D("2810.09"))], "2810.09")
    assert "TOTALS_MISMATCH" not in codes(ex, text)


def test_line_not_printed_as_read_is_not_flagged():
    # quantity/price/amount not found together on one printed line (e.g. an OCR misread): no line-math claim
    ex = inv([LineItem("Docking station", D(1), D("189.00"), D("756.00"))], "756.00")
    assert "TOTALS_MISMATCH" not in codes(ex, "Docking station 4 189.00 756.00\n")


# ---------------------------------------------------------------- contract terms written on the PO
CONCRETE_PO = {"po_number": "P-1", "vendor_id": "V1", "amount": "50000.00", "issued_date": "2026-09-01",
               "status": "open",
               "description": "Footings. Contract pricing firm through 12/31/2026: 3000 PSI mix 168.00/cu yd; "
                              "4000 PSI mix 176.50/cu yd; pump truck 185.00/hr; short-load fee 65.00 per load "
                              "under 4 cu yd. No fuel, energy or environmental surcharges."}


def test_contract_price_list_on_po_with_end_date():
    from ap.po import po_lines
    lines = po_lines(CONCRETE_PO)
    assert [l["unit_price"] for l in lines] == [D("168.00"), D("176.50"), D("185.00"), D("65.00")]
    assert str(lines[0]["until"]) == "2026-12-31"
    over = inv([LineItem("3000 PSI mix, 3/4 in stone", D("20"), D("174.00"), D("3480.00"))], "3480.00",
               po_number="P-1")
    assert "PRICE_CREEP" in codes(over, t=td(pos={"P-1": CONCRETE_PO}))


def test_numbers_in_a_product_name_keep_contract_items_apart():
    ok = inv([LineItem("4000 PSI mix, 3/4 in stone", D("20"), D("176.50"), D("3530.00"))], "3530.00",
             po_number="P-1")
    assert "PRICE_CREEP" not in codes(ok, t=td(pos={"P-1": CONCRETE_PO}))


def test_surcharge_the_po_excludes():
    lines = [LineItem("4000 PSI mix", D("10"), D("176.50"), D("1765.00")),
             LineItem("Fuel / energy recovery surcharge", D("2"), D("11.75"), D("23.50"))]
    assert "SURCHARGE_NOT_AGREED" in codes(inv(lines, "1788.50", po_number="P-1"), t=td(pos={"P-1": CONCRETE_PO}))
    lines[1] = LineItem("Short-load fee (under 4 cu yd)", D("1"), D("65.00"), D("65.00"))
    assert "SURCHARGE_NOT_AGREED" not in codes(inv(lines, "1830.00", po_number="P-1"),
                                               t=td(pos={"P-1": CONCRETE_PO}))


# ---------------------------------------------------------------- client facts (tenants/<id>/facts.json)
from ap.facts import ClientFacts  # noqa: E402
from ap.normalize import normalize  # noqa: E402

FACTS = ClientFacts.from_dict({
    "client_addresses": [{"name": "Office", "address": "10 Yard Road, Millton", "county": "North"}],
    "sites": [{"id": "101", "name": "Oak house", "address": "5 Oak Lane, Millton", "county": "North"},
              {"id": "102", "name": "Elm barn", "address": "77 Elm Spur, Fenby", "county": "South"}],
    "sales_tax": {"rates": {"North": "7.00", "South": "7.50"},
                  "nontaxable_categories": ["professional_services", "subcontract"]},
    "vendor_categories": {"V1": "materials", "V2": "professional_services", "V3": "subcontract"},
    "subcontractors": {"V3": {"coi_expires": "2026-10-31"}},
    "retainage": {"percent": "10", "categories": ["subcontract"]},
    "lien_waiver": {"categories": ["subcontract"]},
    "rental": {"billing_stops_at_off_rent": True},
})


def ftd(**kw):
    t = td(**kw)
    t.vendors["V2"] = Vendor("V2", "Dorr Engineering", "ap@dorr.example", "TEST-ACCT-22223333", False)
    t.vendors["V3"] = Vendor("V3", "Kell Drywall", "ap@kell.example", "TEST-ACCT-33334444", False)
    t.facts = FACTS
    return t


LUMBER = """INVOICE
SOLD TO SHIP TO
Acme Builders
10 Yard Road
Millton
{ship}
QTY ITEM PRICE EXT
10 EA Post 4x4 10.00 100.00
Merchandise 100.00
State sales tax 5.00% 5.00
{county} 2.00
TOTAL 107.00
"""


def _lumber(ship="5 Oak Lane\nMillton", county="North Co. tax 2.00%"):
    text = LUMBER.format(ship=ship, county=county)
    ex = inv([LineItem("Post 4x4", D(10), D("10.00"), D("100.00"))], "107.00", tax=D("7.00"))
    return normalize(ex, text), text


def test_ship_to_not_a_job_site():
    ex, text = _lumber(ship="31 Wicket Hill Road\nMillton")
    assert "SHIP_TO_NOT_JOBSITE" in codes(ex, text, t=ftd())
    ex, text = _lumber()
    assert "SHIP_TO_NOT_JOBSITE" not in codes(ex, text, t=ftd())


def test_tax_rate_of_the_wrong_county():
    ex, text = _lumber(county="South Co. tax 2.50%")
    assert "TAX_RATE_WRONG" in codes(ex, text, t=ftd())
    ex, text = _lumber()
    assert "TAX_RATE_WRONG" not in codes(ex, text, t=ftd())


def test_tax_on_professional_services():
    text = "Oak house\nPrincipal engineer 4.0 185.00 740.00\nSales tax 7.00% 51.80\nTotal due 791.80\n"
    ex = inv([LineItem("Principal engineer", D(4), D("185.00"), D("740.00"))], "791.80", tax=D("51.80"),
             vendor_name="Dorr Engineering", vendor_email="ap@dorr.example", bank_account="TEST-ACCT-22223333")
    assert "TAX_ON_NONTAXABLE" in codes(normalize(ex, text), text, t=ftd())
    ex = inv([LineItem("Principal engineer", D(4), D("185.00"), D("740.00"))], "740.00",
             vendor_name="Dorr Engineering", vendor_email="ap@dorr.example", bank_account="TEST-ACCT-22223333")
    assert "TAX_ON_NONTAXABLE" not in codes(ex, "Principal engineer 4.0 185.00 740.00\n", t=ftd())


def _sub(text, total, lines):
    return inv(lines, total, vendor_name="Kell Drywall", vendor_email="ap@kell.example",
               bank_account="TEST-ACCT-33334444", invoice_date="2026-10-20")


SUB = """Invoice 77
Date 10/20/2026
Work dates {dates}
Jobsite
5 Oak Lane, Millton
Hang board 1000 1.00 1,000.00
Total work 1,000.00
Less retainage 10% -{ret}
Amount due {due}
Insurance: certificate on file - policy period 11/01/2025 - 10/31/2026.
{waiver}"""
WAIVER = """CONDITIONAL WAIVER AND RELEASE OF LIEN UPON PROGRESS PAYMENT
Claimant: Kell Drywall
Amount of this payment: ${due}
Signature - Ann Kell Date
Ann Kell 10/20/2026"""


def _sub_doc(dates="10/1/2026 - 10/16/2026", ret="100.00", due="900.00", waiver=True):
    text = SUB.format(dates=dates, ret=ret, due=due, waiver=WAIVER.format(due=due) if waiver else "")
    ex = _sub(text, due.replace(",", ""), [LineItem("Hang board", D(1000), D("1.00"), D("1000.00"))])
    ex.discount = D(ret)
    return normalize(ex, text), text


def test_clean_subcontractor_progress_invoice():
    ex, text = _sub_doc()
    got = codes(ex, text, t=ftd())
    assert not got & {"COI_EXPIRED", "RETAINAGE_NOT_WITHHELD", "LIEN_WAIVER_MISSING", "TOTALS_MISMATCH"}, got


def test_insurance_expired_before_the_work_dates():
    ex, text = _sub_doc(dates="11/2/2026 - 11/20/2026")
    assert "COI_EXPIRED" in codes(ex, text, t=ftd())


def test_retainage_not_withheld_and_waiver_missing():
    ex, text = _sub_doc(ret="0.00", due="1,000.00", waiver=False)
    got = codes(ex, text, t=ftd())
    assert {"RETAINAGE_NOT_WITHHELD", "LIEN_WAIVER_MISSING"} <= got


def test_billed_after_off_rent():
    text = "RENTAL INVOICE\nDate 11/02/26\nBilled from 10/05/26\nBilled through 11/01/26\nOff-rent called {off}\n" \
           "1 Mini excavator 4-week 2190.00 2,190.00\n"
    ex = inv([LineItem("Mini excavator", D(1), D("2190.00"), D("2190.00"))], "2190.00", invoice_date="2026-11-02")
    assert "BILLED_AFTER_OFF_RENT" in codes(ex, text.format(off="10/09/26 #OR-1"), t=ftd())
    assert "BILLED_AFTER_OFF_RENT" not in codes(ex, text.format(off="-"), t=ftd())


def test_quantity_above_meter_and_delivery_tickets():
    meter = "PRODUCT METER START-END QTY PRICE AMOUNT\nDiesel tank T-2 19,229.5-19,689.5 {q} 3.500 {a}\n"
    ex = inv([LineItem("Diesel tank T-2", D("640.0"), D("3.500"), D("2240.00"))], "2240.00")
    assert "QTY_EXCEEDS_DELIVERED" in codes(ex, meter.format(q="640.0", a="2,240.00"))
    ok = inv([LineItem("Diesel tank T-2", D("460.0"), D("3.500"), D("1610.00"))], "1610.00")
    assert "QTY_EXCEEDS_DELIVERED" not in codes(ok, meter.format(q="460.0", a="1,610.00"))
    tickets = "Delivery tickets\nTicket Date Mix Cu yd\nT1 11.12 4000 PSI 10.0\nT2 11.12 4000 PSI 8.0\n" \
              "Total delivered 18.0\n4000 PSI mix {q} cu yd 176.50 {a}\n"
    ex = inv([LineItem("4000 PSI mix", D("20.0"), D("176.50"), D("3530.00"))], "3530.00")
    assert "QTY_EXCEEDS_DELIVERED" in codes(ex, tickets.format(q="20.0", a="3,530.00"))
    ok = inv([LineItem("4000 PSI mix", D("18.0"), D("176.50"), D("3177.00"))], "3177.00")
    assert "QTY_EXCEEDS_DELIVERED" not in codes(ok, tickets.format(q="18.0", a="3,177.00"))


PAYAPP = """PROGRESS INVOICE
Invoice K-2
PO / subcontract P-9
Line Description Value Prev. billed This invoice % To date
1 Rough-in 5,000.00 {prev} 2,000.00 100 5,000.00
CO-0{co} Extra circuit 800.00 0.00 800.00 100 800.00
Contract value incl. change orders shown 5,800.00
Total this invoice 2,800.00
Less 10% retainage -280.00
AMOUNT DUE THIS INVOICE 2,520.00
""" + WAIVER.format(due="2,520.00")
SUB_PO = {"po_number": "P-9", "vendor_id": "V3", "amount": "5800.00", "issued_date": "2026-09-01", "status": "open",
          "description": "Electrical subcontract. Base 5,000.00 + approved CO-01 extra circuit 800.00. 10% retainage."}


def test_payment_application_lines_rebuilt_from_this_period_column():
    text = PAYAPP.format(prev="3,000.00", co=1)
    # the model copied contract values instead of this period's work
    ex = _sub(text, "2520.00", [LineItem("Rough-in", D(1), D("5000.00"), D("5000.00")),
                                LineItem("CO-01 Extra circuit", D(1), D("800.00"), D("800.00"))])
    ex = normalize(ex, text)
    assert [li.amount for li in ex.line_items] == [D("2000.00"), D("800.00")] and ex.discount == D("280.00")
    assert ex.po_number == "P-9"
    t = ftd(pos={"P-9": SUB_PO})
    from ap.tenant import Bill
    t.bills = [Bill("V3", "K-1", "2026-09-20", D("2700.00"), "history", po_number="P-9")]  # 3,000 less 10%
    got = codes(ex, text, t=t)
    assert not got & {"TOTALS_MISMATCH", "CHANGE_ORDER_UNAPPROVED", "PREVIOUS_BILLED_MISMATCH"}, got


def test_unapproved_change_order_and_previous_billing_mismatch():
    text = PAYAPP.format(prev="0.00", co=2)
    ex = normalize(_sub(text, "2520.00", []), text)
    t = ftd(pos={"P-9": SUB_PO})
    from ap.tenant import Bill
    t.bills = [Bill("V3", "K-1", "2026-09-20", D("2700.00"), "history", po_number="P-9")]
    got = codes(ex, text, t=t)
    assert {"CHANGE_ORDER_UNAPPROVED", "PREVIOUS_BILLED_MISMATCH"} <= got


def test_no_facts_file_means_no_fact_rules():
    ex, text = _lumber(ship="31 Wicket Hill Road\nMillton", county="South Co. tax 2.50%")
    assert not codes(ex, text) & {"SHIP_TO_NOT_JOBSITE", "TAX_RATE_WRONG"}
