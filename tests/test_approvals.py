"""Approval store and the local approval page. Server runs on 127.0.0.1 with an OS-picked port."""

from __future__ import annotations

import http.client
import json
import re
import sys
import threading
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote_plus, urlencode

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap.approvals import ApprovalStore, DecisionError  # noqa: E402
from ap.approve_server import App, make_server  # noqa: E402
from ap.models import Extracted, Flag, Result  # noqa: E402

TENANT = "cobalt-ridge"
PDF = ROOT / "testset" / "data" / "invoices" / "doc_002.pdf"
XSS = '<script>alert("x")</script><img src=x onerror=alert(1)>'


def result(doc_id, action, vendor="Harborline Office Supply", flags=(), qbo_ref=None, pdf=None):
    ex = Extracted(vendor_name=vendor, invoice_number=f"INV-{doc_id}", total=Decimal("998.48"))
    return Result(doc_id, TENANT, str(pdf or "/nowhere.pdf"), "text", "test", ex, "V001", list(flags),
                  action, qbo_ref, {"from": "billing@harborline-supply.example"})


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AP_DATA_DIR", str(tmp_path / "data"))
    return ApprovalStore(TENANT)


@pytest.fixture
def server(store, tmp_path):
    ledger = tmp_path / "qbo.jsonl"
    pdf_in_store = tmp_path / "data" / "inbox" / "a.pdf"
    pdf_in_store.parent.mkdir(parents=True)
    pdf_in_store.write_bytes(PDF.read_bytes())
    secret = tmp_path / "secret.pdf"  # exists, but outside any allowed folder
    secret.write_bytes(PDF.read_bytes())
    ids = {
        "draft": store.add(result("d1", "draft_bill", qbo_ref="FAKE-BILL-0001", pdf=pdf_in_store), qbo_ledger=str(ledger)),
        "hold": store.add(result("h1", "hold", vendor=XSS, pdf=pdf_in_store,
                                 flags=[Flag("BANK_DETAILS_CHANGED", f"Account changed {XSS}")]), qbo_ledger=str(ledger)),
        "outside": store.add(result("o1", "draft_bill", pdf=secret)),
    }
    app = App(store, "tester", [tmp_path / "data"])
    srv = make_server(app, port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield {"app": app, "port": srv.server_address[1], "ids": ids, "ledger": ledger, "store": store}
    srv.shutdown()
    srv.server_close()


def req(s, method, path, body=None, cookie=True, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", s["port"], timeout=5)
    h = {"Host": f"127.0.0.1:{s['port']}", **(headers or {})}
    if cookie:
        h["Cookie"] = f"ap_token={s['app'].token}"
    if body is not None:
        body = urlencode(body)
        h["Content-Type"] = "application/x-www-form-urlencoded"
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r, data


def decide(s, item_id, decision, note="", csrf=True, **extra):
    form = {"id": item_id, "decision": decision, "note": note, **extra}
    if csrf:
        form["csrf"] = s["app"].csrf
    return req(s, "POST", "/decide", form)


# ---------------------------------------------------------------------------- store
def test_store_ordering_and_dedupe(store):
    store.add(result("d1", "draft_bill"))
    store.add(result("h1", "hold"))
    assert store.add(result("x", "draft_bill"), source_key="k") is not None
    assert store.add(result("x", "draft_bill"), source_key="k") is None  # same source -> ignored
    assert [i.action for i in store.pending()] == ["hold", "draft_bill", "draft_bill"]
    with pytest.raises(ValueError):
        store.add(result("i", "ignore"))


def test_store_hold_needs_note_and_no_double_decision(store):
    hid = store.add(result("h1", "hold"))
    with pytest.raises(DecisionError):
        store.decide(hid, "approved", "me", "   ")
    item = store.decide(hid, "approved", "me", "Called vendor, confirmed new bank details")
    assert item.status == "approved" and item.decided_by == "me" and item.decided_at
    with pytest.raises(DecisionError):
        store.decide(hid, "rejected", "me")


# ---------------------------------------------------------------------------- server
def test_token_required(server):
    r, _ = req(server, "GET", "/", cookie=False)
    assert r.status == 401
    r, _ = req(server, "GET", "/?token=wrong", cookie=False)
    assert r.status == 401
    r, _ = req(server, "GET", f"/?token={server['app'].token}", cookie=False)
    assert r.status == 303 and r.getheader("Location") == "/"
    sc = r.getheader("Set-Cookie")
    assert "HttpOnly" in sc and "SameSite=Strict" in sc
    r, _ = req(server, "GET", "/")
    assert r.status == 200
    r, _ = req(server, "POST", "/decide", {"id": 1, "decision": "approve", "csrf": server["app"].csrf}, cookie=False)
    assert r.status == 401


def test_bad_host_header_rejected(server):
    r, _ = req(server, "GET", "/", headers={"Host": "attacker.example:8787"})
    assert r.status == 421


def test_csrf_required(server):
    r, _ = decide(server, server["ids"]["draft"], "approve", csrf=False)
    assert r.status == 403
    r, _ = req(server, "POST", "/decide", {"id": server["ids"]["draft"], "decision": "approve",
                                           "csrf": "forged"})
    assert r.status == 403
    r, _ = req(server, "POST", "/decide", {"id": server["ids"]["draft"], "decision": "approve",
                                           "csrf": server["app"].csrf}, headers={"Origin": "http://evil.example"})
    assert r.status == 403
    assert server["store"].get(server["ids"]["draft"]).status == "pending"


def test_xss_escaped_and_held_first(server):
    r, body = req(server, "GET", "/")
    html = body.decode()
    assert "<script>" not in html and "<img src=x" not in html
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in html
    assert "script-src" not in r.getheader("Content-Security-Policy")  # default-src 'none' -> no scripts
    assert "default-src 'none'" in r.getheader("Content-Security-Policy")
    assert html.index("BANK_DETAILS_CHANGED") < html.index("FAKE-BILL-0001")  # hold listed before drafts


def test_hold_approval_requires_note(server):
    hid = server["ids"]["hold"]
    r, _ = decide(server, hid, "approve", note="")
    assert r.status == 303 and "err=" in r.getheader("Location")
    assert server["store"].get(hid).status == "pending"
    # a bank change also needs a call-back to the number on file ...
    r, _ = decide(server, hid, "approve", note="Verified by phone with known contact")
    assert "err=" in r.getheader("Location") and server["store"].get(hid).status == "pending"
    # ... and two different people
    r, _ = decide(server, hid, "approve", note="Called the number on file", verified_callback="on")
    assert r.status == 303 and "second" in unquote_plus(r.getheader("Location"))
    item = server["store"].get(hid)
    assert item.status == "pending" and item.first_by
    item = server["store"].decide(hid, "approved", "second-approver", "Agreed", verified_callback=True)
    assert item.status == "approved" and "Called the number on file" in item.note


def test_decision_persisted_and_recorded_in_fake_ledger(server):
    did = server["ids"]["draft"]
    r, _ = decide(server, did, "approve")
    assert r.status == 303
    item = ApprovalStore(TENANT).get(did)  # fresh connection: really persisted
    assert item.status == "approved" and item.decided_by == "tester" and item.decided_at
    events = [json.loads(l) for l in server["ledger"].read_text().splitlines()]
    assert events[-1]["ref"] == "FAKE-BILL-0001" and events[-1]["status"] == "approved"
    assert events[-1]["paid"] is False
    r, body = req(server, "GET", "/")
    assert "FAKE-BILL-0001" not in body.decode().split("Recent decisions")[0]  # no longer pending


def test_reject(server):
    did = server["ids"]["draft"]
    decide(server, did, "reject", note="Not ours")
    assert server["store"].get(did).status == "rejected"


def test_pdf_served_only_from_allowed_store_paths(server):
    r, data = req(server, "GET", f"/pdf/{server['ids']['draft']}")
    assert r.status == 200 and r.getheader("Content-Type") == "application/pdf" and data.startswith(b"%PDF-")
    assert r.getheader("Content-Disposition").startswith("inline")
    r, _ = req(server, "GET", f"/pdf/{server['ids']['outside']}")
    assert r.status == 404
    for bad in ("/pdf/../../etc/passwd", "/pdf/999", "/pdf/abc"):
        r, _ = req(server, "GET", bad)
        assert r.status == 404
    r, _ = req(server, "GET", f"/pdf/{server['ids']['draft']}", cookie=False)
    assert r.status == 401


def test_form_has_csrf_and_required_note_for_hold(server):
    _, body = req(server, "GET", "/")
    html = body.decode()
    assert html.count(f'name="csrf" value="{server["app"].csrf}"') == 3
    hold_card = re.search(r'<div class="card hold">.*?</form>', html, re.S).group(0)
    assert 'name="note"' in hold_card and " required" in hold_card
