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
