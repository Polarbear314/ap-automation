"""RealQuickBooks / OAuth tests against an in-process fake of the QBO API. No real network calls.

Response shapes follow the samples on Intuit's API reference pages (Bill, VendorCredit, Attachable, query).
"""

import base64
import json
import stat
import threading
import time
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path

import pytest

from ap.models import Extracted, LineItem
from ap.qbo_auth import (TOKEN_URL, Settings, TokenStore, authorize_url, exchange_code, wait_for_callback)
from ap.qbo_client import (PAGE_SIZE, QBOClient, QBOError, RealQuickBooks, TenantQBOConfig, fetch_vendors)
from ap.tenant import TenantData

REALM = "9341450000000001"
BASE = f"https://sandbox-quickbooks.api.intuit.com/v3/company/{REALM}/"


class FakeQBO:
    """Records every request; answers like QBO. Routes: token, query, bill, vendorcredit, upload."""

    def __init__(self):
        self.calls: list[dict] = []
        self.bills: list[dict] = []
        self.vendor_credits: list[dict] = []
        self.vendors = [{"Id": "56", "DisplayName": "Harborline Office Supply",
                         "PrimaryEmailAddr": {"Address": "billing@harborline-supply.example"}, "Active": True,
                         "VendorPaymentBankDetail": {"BankAccountName": "Harborline", "BankBranchIdentifier": "123-456",
                                                     "BankAccountNumber": "XXXXXX7735"}}]
        self.pos: list[dict] = []
        self.fail_next: list[int] = []      # statuses to return before succeeding
        self.expired_tokens = set()
        self.token_n = 0

    def __call__(self, method, url, headers, body):
        call = {"method": method, "url": url, "headers": headers, "body": body}
        self.calls.append(call)
        if url == TOKEN_URL:
            return self._token(headers, body)
        assert url.startswith(BASE), url
        if headers.get("Authorization", "").removeprefix("Bearer ") in self.expired_tokens:
            return 401, {}, json.dumps({"fault": {"error": [{"message": "message=AuthenticationFailed",
                                                              "detail": "Token expired", "code": "3200"}],
                                                   "type": "AUTHENTICATION"}}).encode()
        if self.fail_next:
            st = self.fail_next.pop(0)
            return st, {"Retry-After": "0"}, b""
        path, _, qs = url[len(BASE):].partition("?")
        params = urllib.parse.parse_qs(qs)
        assert params["minorversion"] == ["75"]
        if path == "query":
            return 200, {}, json.dumps(self._query(params["query"][0])).encode()
        if path in ("bill", "vendorcredit"):
            obj = json.loads(body)
            if not obj.get("Line"):
                return 400, {}, json.dumps({"Fault": {"Error": [{"Message": "Required param missing, need to supply the required value for the API",
                                                                 "Detail": "Required parameter Line is missing in the request",
                                                                 "code": "2020"}], "type": "ValidationFault"}}).encode()
            store = self.bills if path == "bill" else self.vendor_credits
            obj = {**obj, "Id": str(100 + len(store)), "SyncToken": "0",
                   "TotalAmt": round(sum(l["Amount"] for l in obj["Line"]), 2)}
            store.append(obj)
            key = "Bill" if path == "bill" else "VendorCredit"
            return 200, {}, json.dumps({key: obj, "time": "2026-12-08T10:00:00-08:00"}).encode()
        if path == "upload":
            return 200, {}, json.dumps({"AttachableResponse": [{"Attachable": {"Id": "5000000000000001",
                                                                               "FileName": "x.pdf"}}]}).encode()
        return 404, {}, b""

    def _token(self, headers, body):
        form = urllib.parse.parse_qs(body.decode())
        assert headers["Authorization"] == "Basic " + base64.b64encode(b"cid:csecret").decode()
        assert headers["Content-Type"] == "application/x-www-form-urlencoded"
        self.token_n += 1
        return 200, {}, json.dumps({"token_type": "bearer", "expires_in": 3600,
                                    "refresh_token": f"rt-{self.token_n}", "x_refresh_token_expires_in": 8640000,
                                    "access_token": f"at-{self.token_n}", "grant": form["grant_type"][0]}).encode()

    def _query(self, stmt):
        low = stmt.lower()
        start = int(low.split("startposition")[1].split()[0])
        maxr = int(low.split("maxresults")[1].split()[0])
        if " from vendor" in low:
            rows, key = self.vendors, "Vendor"
            if "displayname =" in low:
                name = stmt.split("DisplayName = '")[1].split("' STARTPOSITION")[0].replace("\\'", "'")
                rows = [v for v in rows if v["DisplayName"] == name]
        elif " from bill" in low:
            rows, key = self.bills, "Bill"
            if "docnumber =" in low:
                doc = stmt.split("DocNumber = '")[1].split("'")[0]
                rows = [b for b in rows if b.get("DocNumber") == doc]
        elif " from vendorcredit" in low:
            rows, key = self.vendor_credits, "VendorCredit"
            if "docnumber =" in low:
                doc = stmt.split("DocNumber = '")[1].split("'")[0]
                rows = [b for b in rows if b.get("DocNumber") == doc]
        elif " from purchaseorder" in low:
            rows, key = self.pos, "PurchaseOrder"
        else:
            rows, key = [], "Account"
        page = rows[start - 1: start - 1 + maxr]
        qr = {"startPosition": start, "maxResults": len(page)}
        if page:
            qr[key] = page
        return {"QueryResponse": qr, "time": "2026-12-08T10:00:00-08:00"}

    def paths(self):
        return [c["url"].split("?")[0].rsplit("/", 1)[-1] for c in self.calls]


SETTINGS = Settings("cid", "csecret", "http://localhost:8765/callback", "sandbox")


@pytest.fixture
def env(tmp_path):
    fake = FakeQBO()
    store = TokenStore("t1", tmp_path)
    store.save({"realm_id": REALM, "env": "sandbox", "access_token": "at-0", "refresh_token": "rt-0",
                "access_expires_at": time.time() + 3000, "refresh_expires_at": time.time() + 8000000})
    client = QBOClient(SETTINGS, store, transport=fake, sleep=lambda s: None)
    cfg = TenantQBOConfig(default_expense_account="7")
    qb = RealQuickBooks(client, cfg, {"V001": "Harborline Office Supply"})
    pdf = tmp_path / "doc_001.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    return fake, store, client, qb, pdf


def invoice(**kw):
    d = dict(vendor_name="Harborline Office Supply", invoice_number="HOS-00600", invoice_date="2026-11-02",
             due_date="2026-12-02", line_items=[LineItem("Copy paper", Decimal(2), Decimal("40.00"), Decimal("80.00")),
                                                LineItem("Toner", Decimal(1), Decimal("20.50"), Decimal("20.50"))],
             subtotal=Decimal("100.50"), tax=Decimal("5.50"), total=Decimal("106.00"))
    d.update(kw)
    return Extracted(**d)


# ------------------------------------------------------------------ OAuth
def test_authorize_url_has_documented_params():
    u = urllib.parse.urlparse(authorize_url(SETTINGS, "st8"))
    assert f"{u.scheme}://{u.netloc}{u.path}" == "https://appcenter.intuit.com/connect/oauth2"
    q = urllib.parse.parse_qs(u.query)
    assert q == {"client_id": ["cid"], "response_type": ["code"], "scope": ["com.intuit.quickbooks.accounting"],
                 "redirect_uri": ["http://localhost:8765/callback"], "state": ["st8"]}


def test_exchange_code_and_token_file_is_private(tmp_path):
    fake = FakeQBO()
    rec = exchange_code(SETTINGS, "authcode", REALM, transport=fake, now=lambda: 1000.0)
    form = urllib.parse.parse_qs(fake.calls[0]["body"].decode())
    assert form == {"grant_type": ["authorization_code"], "code": ["authcode"],
                    "redirect_uri": ["http://localhost:8765/callback"]}
    assert rec["access_expires_at"] == 4600 and rec["realm_id"] == REALM
    store = TokenStore("t1", tmp_path / "qbo")
    store.save(rec)
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700


def test_settings_repr_hides_secret():
    assert "csecret" not in repr(SETTINGS) and "csecret" not in str(SETTINGS)


def test_callback_server_captures_code_and_checks_state():
    port = 18765 + int(time.time()) % 1000
    got = {}
    t = threading.Thread(target=lambda: got.update(r=wait_for_callback(f"http://localhost:{port}/cb", "good", 10)))
    t.start()
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://localhost:{port}/cb?code=abc&state=good&realmId={REALM}", timeout=2).read()
            break
        except OSError:
            time.sleep(0.05)
    t.join(5)
    assert got["r"] == ("abc", REALM)


def test_401_refreshes_once_and_saves_new_tokens(env):
    fake, store, client, qb, _ = env
    fake.expired_tokens.add("at-0")
    client.query("select * from Vendor")
    assert fake.paths().count("bearer") == 1
    form = urllib.parse.parse_qs(next(c for c in fake.calls if c["url"] == TOKEN_URL)["body"].decode())
    assert form == {"grant_type": ["refresh_token"], "refresh_token": ["rt-0"]}
    saved = json.loads(store.path.read_text())
    assert saved["access_token"] == "at-1" and saved["refresh_token"] == "rt-1"
    assert fake.calls[-1]["headers"]["Authorization"] == "Bearer at-1"


def test_expired_access_token_refreshed_before_call(env):
    fake, store, client, *_ = env
    client.tokens["access_expires_at"] = time.time() - 10
    client.query("select * from Vendor")
    assert fake.paths()[0] == "bearer"


def test_429_and_5xx_retry_with_backoff_then_give_up(env):
    fake, _, client, *_ = env
    fake.fail_next = [429, 503]
    assert client.query("select * from Vendor")
    fake.fail_next = [500] * 10
    with pytest.raises(QBOError) as e:
        client.query("select * from Vendor")
    assert e.value.status == 500
    assert len([p for p in fake.paths() if p == "query"]) == 3 + 5  # 2 retries + ok; then 1 + 4 retries


def test_validation_fault_message_surfaces(env):
    fake, _, client, *_ = env
    with pytest.raises(QBOError) as e:
        client.request("POST", "bill", None, json.dumps({"VendorRef": {"value": "56"}}).encode(), "application/json")
    assert "ValidationFault" in str(e.value) and "Required parameter Line is missing" in str(e.value)
    assert e.value.code == "2020"


def test_fault_in_http_200_is_an_error(env):
    _, _, client, *_ = env
    client.transport = lambda *a: (200, {}, json.dumps({"Fault": {"Error": [{"Message": "Duplicate Document Number Error",
                                                                              "code": "6140"}], "type": "ValidationFault"}}).encode())
    with pytest.raises(QBOError, match="6140"):
        client.query("select * from Bill")


def test_no_tokens_in_logs(env, caplog):
    fake, _, client, *_ = env
    fake.expired_tokens.add("at-0")
    with caplog.at_level("DEBUG"):
        client.query("select * from Vendor")
    text = caplog.text
    assert "at-0" not in text and "at-1" not in text and "rt-" not in text and "csecret" not in text


# ------------------------------------------------------------------ Bill / VendorCredit
def test_bill_payload_shape(env):
    fake, _, _, qb, pdf = env
    ref = qb.create_bill("t1", "V001", invoice(), pdf)
    assert ref == "qbo:bill:100"
    post = next(c for c in fake.calls if c["method"] == "POST" and "/bill?" in c["url"])
    assert post["headers"]["Content-Type"] == "application/json"
    assert "include=allowduplicatedocnum" in post["url"]
    b = json.loads(post["body"])
    assert b["VendorRef"] == {"value": "56"}       # looked up by DisplayName
    assert b["TxnDate"] == "2026-11-02" and b["DueDate"] == "2026-12-02" and b["DocNumber"] == "HOS-00600"
    assert [l["Amount"] for l in b["Line"]] == [80.0, 20.5, 5.5]
    for l in b["Line"]:
        assert l["DetailType"] == "AccountBasedExpenseLineDetail"
        assert l["AccountBasedExpenseLineDetail"] == {"AccountRef": {"value": "7"}}
    assert "TotalAmt" not in b and "Balance" not in b  # read-only in QBO
    assert fake.bills[0]["TotalAmt"] == 106.0


def test_vendor_specific_account_and_mapping(env):
    fake, _, client, _, pdf = env
    cfg = TenantQBOConfig(default_expense_account="7", vendor_expense_accounts={"V002": "64"},
                          vendor_map={"V002": "81"}, ap_account="33")
    qb = RealQuickBooks(client, cfg)
    qb.create_bill("t1", "V002", invoice(vendor_name="Kestrel IT Services"), pdf)
    b = fake.bills[0]
    assert b["VendorRef"] == {"value": "81"} and b["APAccountRef"] == {"value": "33"}
    assert {l["AccountBasedExpenseLineDetail"]["AccountRef"]["value"] for l in b["Line"]} == {"64"}
    assert not any("from vendor" in c["url"].lower() for c in fake.calls if "query" in c["url"])


def test_lines_must_match_total(env):
    fake, _, _, qb, pdf = env
    with pytest.raises(QBOError, match="add up"):
        qb.create_bill("t1", "V001", invoice(total=Decimal("999.00")), pdf)
    assert not fake.bills


def test_vendor_credit_payload(env):
    fake, _, _, qb, pdf = env
    ex = invoice(doc_type="credit_note", invoice_number="CN-0042", due_date=None, tax=None,
                 line_items=[LineItem("Returned toner", None, None, Decimal("-20.50"))], total=Decimal("-20.50"))
    ref = qb.create_vendor_credit("t1", "V001", ex, pdf)
    assert ref == "qbo:vendorcredit:100"
    vc = fake.vendor_credits[0]
    assert vc["VendorRef"] == {"value": "56"} and vc["DocNumber"] == "CN-0042" and vc["TxnDate"] == "2026-11-02"
    assert vc["Line"] == [{"DetailType": "AccountBasedExpenseLineDetail", "Amount": 20.5, "Description": "Returned toner",
                           "AccountBasedExpenseLineDetail": {"AccountRef": {"value": "7"}}}]
    assert "DueDate" not in vc
    assert any(c["url"].startswith(BASE + "vendorcredit?") for c in fake.calls)


def test_attachment_upload_request(env):
    fake, _, _, qb, pdf = env
    qb.create_bill("t1", "V001", invoice(), pdf)
    up = next(c for c in fake.calls if c["url"].startswith(BASE + "upload?"))
    ctype = up["headers"]["Content-Type"]
    assert ctype.startswith("multipart/form-data; boundary=")
    boundary = ctype.split("boundary=")[1]
    body = up["body"].decode()
    parts = [p for p in body.split(f"--{boundary}") if p.strip() not in ("", "--")]
    assert len(parts) == 2
    meta_head, meta_json = parts[0].split("\r\n\r\n", 1)
    assert 'name="file_metadata_01"' in meta_head and "application/json" in meta_head
    meta = json.loads(meta_json)
    assert meta == {"AttachableRef": [{"EntityRef": {"type": "Bill", "value": "100"}}],
                    "FileName": "doc_001.pdf", "ContentType": "application/pdf"}
    file_head, file_body = parts[1].split("\r\n\r\n", 1)
    assert 'name="file_content_01"; filename="doc_001.pdf"' in file_head
    assert "Content-Type: application/pdf" in file_head and "Content-Transfer-Encoding: base64" in file_head
    assert base64.b64decode(file_body.strip()) == pdf.read_bytes()
    assert body.rstrip().endswith(f"--{boundary}--")


def test_idempotent_bill_not_duplicated(env):
    fake, _, _, qb, pdf = env
    r1 = qb.create_bill("t1", "V001", invoice(), pdf)
    r2 = qb.create_bill("t1", "V001", invoice(), pdf)
    assert r1 == r2 and len(fake.bills) == 1
    queries = [urllib.parse.parse_qs(c["url"].split("?", 1)[1])["query"][0] for c in fake.calls if "/query?" in c["url"]]
    assert any("from Bill where DocNumber = 'HOS-00600' and VendorRef = '56'" in s for s in queries)
    assert sum(1 for c in fake.calls if c["url"].startswith(BASE + "upload?")) == 1


def test_same_number_other_vendor_still_created(env):
    fake, _, client, _, pdf = env
    fake.bills.append({"Id": "1", "DocNumber": "HOS-00600", "VendorRef": {"value": "99"}})
    qb = RealQuickBooks(client, TenantQBOConfig(default_expense_account="7"), {"V001": "Harborline Office Supply"})
    qb.create_bill("t1", "V001", invoice(), pdf)
    assert len(fake.bills) == 2


def test_long_invoice_number_truncated_with_full_number_in_note(env):
    fake, _, _, qb, pdf = env
    qb.create_bill("t1", "V001", invoice(invoice_number="INV-2026-0000000000012345"), pdf)
    b = fake.bills[0]
    assert len(b["DocNumber"]) == 21 and "INV-2026-0000000000012345" in b["PrivateNote"]


def test_query_escapes_quotes(env):
    fake, _, client, _, pdf = env
    fake.vendors.append({"Id": "57", "DisplayName": "Bob's Burger Joint", "Active": True})
    qb = RealQuickBooks(client, TenantQBOConfig(default_expense_account="7"), {"V009": "Bob's Burger Joint"})
    assert qb.qbo_vendor_id("V009") == "57"
    stmt = urllib.parse.parse_qs(fake.calls[-1]["url"].split("?", 1)[1])["query"][0]
    assert "DisplayName = 'Bob\\'s Burger Joint'" in stmt


def test_never_calls_payment_endpoints(env):
    fake, _, client, qb, pdf = env
    qb.create_bill("t1", "V001", invoice(), pdf)
    qb.create_vendor_credit("t1", "V001", invoice(doc_type="credit_note", invoice_number="CN-1"), pdf)
    used = set(fake.paths())
    assert used <= {"query", "bill", "vendorcredit", "upload", "bearer"}
    for forbidden in ("billpayment", "payment", "purchase"):
        with pytest.raises(PermissionError):
            client.request("POST", forbidden, None, b"{}", "application/json")
    assert not any(c["url"].split("?")[0].endswith(("/billpayment", "/payment", "/purchase")) for c in fake.calls)
    src = (Path(__file__).resolve().parent.parent / "ap" / "qbo_client.py").read_text()
    assert '"billpayment")' not in src and "BillPayment\"" not in src


# ------------------------------------------------------------------ reference data
def test_query_pagination(env):
    fake, _, client, *_ = env
    fake.vendors = [{"Id": str(i), "DisplayName": f"V{i}", "Active": True} for i in range(PAGE_SIZE + 5)]
    rows = client.query("select * from Vendor")
    assert len(rows) == PAGE_SIZE + 5
    stmts = [urllib.parse.parse_qs(c["url"].split("?", 1)[1])["query"][0] for c in fake.calls if "/query?" in c["url"]]
    assert stmts == [f"select * from Vendor STARTPOSITION 1 MAXRESULTS {PAGE_SIZE}",
                     f"select * from Vendor STARTPOSITION {PAGE_SIZE + 1} MAXRESULTS {PAGE_SIZE}"]


def test_vendor_bank_detail_is_masked_last4_only(env):
    fake, _, client, *_ = env
    v = fetch_vendors(client)[0]
    assert v["bank_last4"] == "7735" and v["email"] == "billing@harborline-supply.example"


def test_tenant_from_qbo(env, tmp_path):
    fake, _, client, *_ = env
    fake.pos = [{"Id": "1", "DocNumber": "PO-4101", "VendorRef": {"value": "56"}, "TotalAmt": 700.18,
                 "TxnDate": "2026-04-03", "POStatus": "Open"},
                {"Id": "2", "DocNumber": "PO-4000", "VendorRef": {"value": "56"}, "TotalAmt": 10, "POStatus": "Closed"}]
    fake.bills = [{"Id": "9", "DocNumber": "HOS-00578", "VendorRef": {"value": "56"}, "TxnDate": "2026-04-13",
                   "TotalAmt": 700.18}]
    master = tmp_path / "vendors.csv"
    master.write_text("tenant_id,vendor_id,name,email,bank_account,requires_po\n"
                      "t1,V001,Harborline Office Supply,x@y.example,TEST-ACCT-40917735,True\n")
    td = TenantData.from_qbo("t1", client, vendor_map={"V001": "56"}, vendor_master=master)
    v = td.vendors["V001"]
    assert v.name == "Harborline Office Supply" and v.bank_account == "TEST-ACCT-40917735" and v.requires_po
    assert list(td.pos) == ["PO-4101", "PO-4000"] and td.pos["PO-4101"]["vendor_id"] == "V001"
    assert td.pos["PO-4101"]["status"] == "open" and td.pos["PO-4000"]["status"] == "closed"  # kept → PO_CLOSED
    assert td.pos["PO-4101"]["amount"] == "700.18"
    assert td.bills[0].vendor_id == "V001" and td.bills[0].total == Decimal("700.18")
    assert td.match_vendor("Harborline Office Supply", None)[0] == "exact"
    # unmapped vendor -> qbo:<Id>, and no bank account on file (fails closed in the rules)
    td2 = TenantData.from_qbo("t1", client)
    assert td2.vendors["qbo:56"].bank_account == ""
