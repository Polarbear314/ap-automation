"""Client onboarding kit: scaffold, import, and the go/no-go check."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap import onboard  # noqa: E402
from ap.auth import UserStore  # noqa: E402
from ap.config import tenant_dir  # noqa: E402

T = "acme-test-co"
PW = "correct horse battery 42"


def _write(p: Path, cols, rows):
    with p.open("w", newline="") as f:
        w = csv.DictWriter(f, cols)
        w.writeheader()
        w.writerows(rows)


def _export(folder: Path, phone="(207) 555-0101"):
    folder.mkdir(parents=True, exist_ok=True)
    _write(folder / "vendors.csv", ["vendor_id", "name", "address", "email", "phone", "bank_name", "bank_account",
                                    "terms_days", "requires_po"],
           [{"vendor_id": "V1", "name": "Selby Lumber", "address": "1 Mill Rd, Portwick, ME 04101",
             "email": "ar@selby.example", "phone": phone, "bank_name": "Bank", "bank_account": "TEST-ACCT-11112222",
             "terms_days": "30", "requires_po": "true"}])
    _write(folder / "purchase_orders.csv", ["po_number", "vendor_id", "amount", "issued_date", "status", "description"],
           [{"po_number": "P-1", "vendor_id": "V1", "amount": "5000.00", "issued_date": "2026-01-05",
             "status": "open", "description": "Lumber"}])
    _write(folder / "bill_history.csv", ["vendor_id", "invoice_number", "invoice_date", "total", "po_number"],
           [{"vendor_id": "V1", "invoice_number": f"S-{i}", "invoice_date": f"2026-0{i}-10", "total": "800.00",
             "po_number": "P-1"} for i in range(1, 9)])


def test_init_import_check_until_ready(tmp_path, monkeypatch):
    monkeypatch.setenv("AP_DATA_DIR", str(tmp_path / "data"))
    made = onboard.init(T, "Acme Test Co, LLC", "10000")
    assert all(str(m).startswith(str(tmp_path / "data")) for m in made)  # nothing written to the repo
    assert tenant_dir(T) == tmp_path / "data" / "tenants" / T
    _export(tmp_path / "export")
    onboard.import_csvs(T, tmp_path / "export")
    with (tmp_path / "data" / "clients" / T / "vendors.csv").open() as f:
        assert next(csv.DictReader(f))["tenant_id"] == T
    rep = onboard.check(T)
    fails = [w for lvl, w, _ in rep.rows if lvl == "FAIL"]
    assert rep.failed and any("placeholders" in w for w in fails) and any("approver" in w for w in fails)
    # fill in the facts and add two approvers -> ready
    facts = tmp_path / "data" / "tenants" / T / "facts.json"
    facts.write_text(json.dumps({"client_addresses": [{"name": "Office", "address": "5 Oak Lane, Portwick",
                                                       "county": "Cumber"}],
                                 "sales_tax": {"rates": {"Cumber": "5.5"}}}))
    users = UserStore(T)
    users.add_user("dana", PW)
    users.add_user("lee", PW)
    rep = onboard.check(T)
    assert not rep.failed, rep.rows


def test_missing_phone_and_unknown_vendor_in_facts_fail(tmp_path, monkeypatch):
    monkeypatch.setenv("AP_DATA_DIR", str(tmp_path / "data"))
    onboard.init(T, "Acme Test Co, LLC", "10000")
    _export(tmp_path / "export", phone="")
    onboard.import_csvs(T, tmp_path / "export")
    (tmp_path / "data" / "tenants" / T / "facts.json").write_text(json.dumps({"vendor_categories": {"V9": "materials"}}))
    fails = " | ".join(w for lvl, w, _ in onboard.check(T).rows if lvl == "FAIL")
    assert "phone" in fails and "V9" in fails
