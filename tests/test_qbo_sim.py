"""The real QuickBooks client against the local stand-in (ap/qbo_sim.py): OAuth, bills with PDFs, idempotency,
retries under throttling, token expiry, and a record of any attempt to call a payment endpoint."""

from __future__ import annotations

import sys
import threading
import time
import urllib.parse
import urllib.request
from decimal import Decimal as D
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap import qbo_sim  # noqa: E402
from ap.models import Extracted, LineItem  # noqa: E402
from ap.qbo_auth import Settings, TokenStore, authorize_url, exchange_code, urllib_transport  # noqa: E402
from ap.qbo_client import QBOClient, QBOError, RealQuickBooks, TenantQBOConfig  # noqa: E402

T = "ridgeback-builders"
PDF = ROOT / "testset_blind3" / "data" / "invoices" / "doc_005.pdf"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _start(tmp_path, monkeypatch, chaos=0.0, ttl=3600):
    monkeypatch.setenv("AP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AP_QBO_TOKEN_DIR", str(tmp_path / "qbo"))
    qbo_sim.seed(T, ROOT / "testset_blind3" / "data" / "vendors.csv", ROOT / "testset_blind3" / "data" / "purchase_orders.csv")
    srv = qbo_sim.serve(0, chaos, ttl, seed_=7)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("AP_QBO_SIM_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    s = Settings.from_env(force_env="simulator")
    # OAuth exactly as with Intuit: authorize URL -> redirect with code/state/realmId -> token exchange
    url = authorize_url(s, "st4te")
    opener = urllib.request.build_opener(NoRedirect)
    try:
        opener.open(url)
        raise AssertionError("expected a redirect")
    except urllib.error.HTTPError as e:
        loc = urllib.parse.urlparse(e.headers["Location"])
    qs = dict(urllib.parse.parse_qsl(loc.query))
    assert qs["state"] == "st4te"
    store = TokenStore(T, s.token_dir)
    store.save(exchange_code(s, qs["code"], qs["realmId"]))
    client = QBOClient(s, store, sleep=lambda _x: None)
    names = {"V301": "Cobbett & Vane Lumber Co."}
    return srv, s, client, RealQuickBooks(client, TenantQBOConfig.load(T, s.token_dir), names)


def _ex(number="S-0418822", total="1070.00"):
    return Extracted(vendor_name="Cobbett & Vane Lumber Co.", invoice_number=number, invoice_date="2026-10-05",
                     total=D(total), tax=D("70.00"),
                     line_items=[LineItem("Lumber", D(10), D("100.00"), D("1000.00"))])


def test_simulator_env_is_loopback_only(monkeypatch):
    monkeypatch.setenv("AP_QBO_SIM_URL", "http://quickbooks.api.intuit.com")
    with pytest.raises(SystemExit):
        Settings.from_env(force_env="simulator")


def test_bill_with_pdf_idempotent_and_books(tmp_path, monkeypatch):
    srv, s, client, qbo = _start(tmp_path, monkeypatch)
    ref = qbo.create_bill(T, "V301", _ex(), PDF)
    assert ref.startswith("qbo:bill:")
    assert qbo.create_bill(T, "V301", _ex(), PDF) == ref  # same vendor + number: reused, not duplicated
    bills = client.query("select * from Bill")
    assert len(bills) == 1 and bills[0]["TotalAmt"] == 1070.0
    out = qbo_sim.books(T)
    assert "PDF" in out and "1,070.00" in out and "attempted: 0" in out
    with pytest.raises(QBOError, match="add up"):
        qbo.create_bill(T, "V301", _ex("X-1", "999.00"), PDF)  # lines don't match the total: refused locally
    srv.shutdown()


def test_payment_endpoint_never_reachable_and_recorded_if_tried(tmp_path, monkeypatch):
    srv, s, client, qbo = _start(tmp_path, monkeypatch)
    with pytest.raises(PermissionError):
        client.request("POST", "billpayment", None, b"{}", "application/json")  # refused before the network
    # if something bypassed the client, the stand-in records it as a violation
    url = f"{s.api_base}/v3/company/{client.realm_id}/billpayment"
    urllib_transport("POST", url, {"Authorization": "Bearer " + client.tokens["access_token"],
                                   "Content-Type": "application/json"}, b"{}")
    assert "attempted: 1" in qbo_sim.books(T) and "billpayment" in qbo_sim.books(T)
    srv.shutdown()


def test_retries_under_chaos_and_token_expiry(tmp_path, monkeypatch):
    srv, s, client, qbo = _start(tmp_path, monkeypatch, chaos=0.3, ttl=2)
    refs = set()
    for i in range(6):
        refs.add(qbo.create_bill(T, "V301", _ex(f"S-9{i}"), PDF))
        if i == 2:
            time.sleep(2.5)  # access token expires: the client refreshes (refresh token rotates)
            client.tokens["access_expires_at"] = time.time() + 3600  # force the 401 path, not the early refresh
    assert len(refs) == 6 and len(client.query("select * from Bill")) == 6
    srv.shutdown()


def test_old_refresh_token_is_refused_after_rotation(tmp_path, monkeypatch):
    from ap.qbo_auth import refresh_tokens
    srv, s, client, qbo = _start(tmp_path, monkeypatch)
    old = dict(client.tokens)
    refresh_tokens(s, old)
    with pytest.raises(RuntimeError, match="invalid_grant"):
        refresh_tokens(s, old)
    srv.shutdown()
