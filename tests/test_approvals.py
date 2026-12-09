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
from ap.auth import UserStore, totp_now  # noqa: E402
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
    users = UserStore(TENANT, tmp_path / "auth.sqlite")
    secrets_ = {n: users.add_user(n, PASSWORD, role) for n, role in
                (("tester", "approver"), ("second", "approver"), ("viewer1", "viewer"))}
    app = App(store, users, [tmp_path / "data"], phones={"V001": "207-555-0100"})
    srv = make_server(app, port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    s = {"app": app, "port": srv.server_address[1], "ids": ids, "ledger": ledger, "store": store,
         "users": users, "totp": secrets_}
    s["sid"], s["csrf"] = login(s, "tester")
    yield s
    srv.shutdown()
    srv.server_close()


PASSWORD = "correct horse battery 42"


def login(s, name, password=PASSWORD, code=None):
    """Sign in through the page; returns (session id, the session's CSRF token)."""
    # each sign-in needs a fresh authenticator code (codes can't be reused): move the user's clock step back
    with s["users"]._db() as db:
        db.execute("UPDATE users SET totp_last=0 WHERE name=?", (name,))
    r, _ = req(s, "POST", "/login", {"name": name, "password": password, "csrf": s["app"].login_csrf,
                                      "code": code or totp_now(s["totp"][name])}, cookie=False)
    assert r.status == 303, r.status
    sid = re.search(r"ap_session=([^;]+)", r.getheader("Set-Cookie")).group(1)
    return sid, s["users"].session(sid).csrf


def req(s, method, path, body=None, cookie=True, headers=None, sid=None):
    c = http.client.HTTPConnection("127.0.0.1", s["port"], timeout=5)
    h = {"Host": f"127.0.0.1:{s['port']}", **(headers or {})}
    if cookie:
        h["Cookie"] = f"ap_session={sid or s['sid']}"
    if body is not None:
        body = urlencode(body)
        h["Content-Type"] = "application/x-www-form-urlencoded"
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r, data


def decide(s, item_id, decision, note="", csrf=True, sid=None, token=None, **extra):
    form = {"id": item_id, "decision": decision, "note": note, **extra}
    if csrf:
        form["csrf"] = token or s["csrf"]
    return req(s, "POST", "/decide", form, sid=sid)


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
def test_sign_in_required(server):
    r, _ = req(server, "GET", "/", cookie=False)
    assert r.status == 303 and r.getheader("Location") == "/login"
    r, _ = req(server, "GET", "/", sid="forged-session")
    assert r.status == 303
    r, body = req(server, "GET", "/login", cookie=False)
    assert r.status == 200 and 'type="password"' in body.decode()
    r, _ = req(server, "GET", "/")
    assert r.status == 200 and "signed in as tester" in _.decode()
    r, _ = req(server, "POST", "/decide", {"id": 1, "decision": "approve", "csrf": server["csrf"]}, cookie=False)
    assert r.status == 401
    r, _ = req(server, "GET", f"/pdf/{server['ids']['draft']}", cookie=False)
    assert r.status == 401


def test_session_cookie_flags_and_logout(server):
    r, _ = req(server, "POST", "/login", {"name": "second", "password": PASSWORD, "csrf": server["app"].login_csrf,
                                           "code": totp_now(server["totp"]["second"])}, cookie=False)
    sc = r.getheader("Set-Cookie")
    assert "HttpOnly" in sc and "SameSite=Strict" in sc and "Secure" not in sc  # plain http on loopback only
    sid = re.search(r"ap_session=([^;]+)", sc).group(1)
    csrf = server["users"].session(sid).csrf
    r, _ = req(server, "POST", "/logout", {"csrf": csrf}, sid=sid)
    assert r.status == 303
    r, _ = req(server, "GET", "/", sid=sid)
    assert r.status == 303 and r.getheader("Location") == "/login"


def test_wrong_password_or_code_fails_and_locks(server):
    good = totp_now(server["totp"]["second"])
    for pw, code in (("wrong password 123", good), (PASSWORD, "000000")):
        r, body = req(server, "POST", "/login", {"name": "second", "password": pw, "code": code,
                                                  "csrf": server["app"].login_csrf}, cookie=False)
        assert r.status == 401 and "Sign-in failed" in body.decode() and not r.getheader("Set-Cookie")
    for _ in range(3):
        req(server, "POST", "/login", {"name": "second", "password": "nope nope nope", "code": good,
                                        "csrf": server["app"].login_csrf}, cookie=False)
    r, body = req(server, "POST", "/login", {"name": "second", "password": PASSWORD, "code": good,
                                              "csrf": server["app"].login_csrf}, cookie=False)
    assert r.status == 401 and "locked" in body.decode()  # even the right password, until unlocked
    server["users"].unlock("second")
    login(server, "second")


def test_login_form_needs_csrf(server):
    r, _ = req(server, "POST", "/login", {"name": "tester", "password": PASSWORD,
                                           "code": totp_now(server["totp"]["tester"]), "csrf": "x"}, cookie=False)
    assert r.status == 403


def test_viewer_cannot_decide(server):
    sid, csrf = login(server, "viewer1")
    r, _ = decide(server, server["ids"]["draft"], "approve", sid=sid, token=csrf)
    assert r.status == 403 and server["store"].get(server["ids"]["draft"]).status == "pending"


def test_another_sessions_csrf_is_refused(server):
    sid, _ = login(server, "second")
    r, _ = decide(server, server["ids"]["draft"], "approve", sid=sid, token=server["csrf"])
    assert r.status == 403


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
                                           "csrf": server["csrf"]}, headers={"Origin": "http://evil.example"})
    assert r.status == 403
    assert server["store"].get(server["ids"]["draft"]).status == "pending"


def test_origin_null_only_when_browser_says_same_origin(server):
    """Real browsers send Origin: null on same-site form posts under some referrer policies."""
    i = server["ids"]["draft"]
    form = {"id": i, "decision": "approve", "csrf": server["csrf"]}
    r, _ = req(server, "POST", "/decide", form, headers={"Origin": "null"})
    assert r.status == 403  # no Sec-Fetch-Site: not trusted
    r, _ = req(server, "POST", "/decide", form, headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"})
    assert r.status == 403
    r, _ = req(server, "POST", "/decide", form, headers={"Origin": "http://127.0.0.1", "Sec-Fetch-Site": "same-site"})
    assert r.status == 403
    assert server["store"].get(i).status == "pending"
    r, _ = req(server, "POST", "/decide", form, headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"})
    assert r.status in (200, 303)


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
    # the same person again is refused; a second account can complete it
    r, _ = decide(server, hid, "approve", note="Me again", verified_callback="on")
    assert "err=" in r.getheader("Location") and server["store"].get(hid).status == "pending"
    sid, csrf = login(server, "second")
    r, _ = decide(server, hid, "approve", note="Agreed", verified_callback="on", sid=sid, token=csrf)
    item = server["store"].get(hid)
    assert item.status == "approved" and item.decided_by == "second" and item.first_by == "tester"


def test_callback_refused_without_a_phone_on_file(server):
    hid = server["ids"]["hold"]
    server["app"].phones.clear()
    r, _ = decide(server, hid, "approve", note="Called them", verified_callback="on")
    loc = unquote_plus(r.getheader("Location"))
    assert "no phone number on file" in loc and server["store"].get(hid).first_by is None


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
    assert html.count(f'name="csrf" value="{server["csrf"]}"') == 4  # 3 decision forms + sign out
    hold_card = re.search(r'<div class="card hold">.*?</form>', html, re.S).group(0)
    assert 'name="note"' in hold_card and " required" in hold_card
