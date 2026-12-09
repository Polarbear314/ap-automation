"""A local stand-in for the QuickBooks Online API, for rehearsals without an Intuit account.

    .venv/bin/python -m ap.qbo_sim seed  --tenant acme-co --vendors <vendors.csv>    # a company with these vendors
    .venv/bin/python -m ap.qbo_sim serve [--chaos 0.1] [--access-ttl 3600]          # http://127.0.0.1:8790
    .venv/bin/python -m ap.qbo_auth --tenant acme-co --simulator                     # OAuth, as with Intuit
    .venv/bin/python -m ap.run --qbo simulator ... / ap.approve_server --qbo simulator
    .venv/bin/python -m ap.qbo_sim books --tenant acme-co                            # what was booked

It speaks the same HTTP API as Intuit, so the real client code (ap/qbo_client.py, ap/qbo_auth.py) is what gets
exercised, unchanged:
- OAuth: /connect/oauth2 consents at once and redirects with code, state and realmId; the token endpoint checks
  the app's Basic credentials, issues access tokens (--access-ttl) and rotating refresh tokens (an old refresh
  token is refused with invalid_grant, as Intuit does);
- /v3/company/<realm>/query: `select * from <Entity> [where F = 'v' [and F >= 'v' ...]] [STARTPOSITION n]
  [MAXRESULTS m]` for Vendor, Account, PurchaseOrder, Bill, VendorCredit, Attachable;
- POST bill / vendorcredit: validates VendorRef (exists, active), lines (AccountBasedExpenseLineDetail with an
  existing expense account, positive amounts), DocNumber (max 21; a duplicate number is Fault 6140 unless
  include=allowduplicatedocnum), computes TotalAmt; POST upload: multipart attachment linked to an entity;
- any other endpoint (billpayment, payment, purchase, ...) is refused AND recorded as a violation, so a run can
  prove the automation never tried to pay anyone (`books` prints violations);
- --chaos p: with probability p a call gets 429 (Retry-After 1), 503, or a Fault inside an HTTP 200, and
  --access-ttl makes access tokens expire mid-run, to exercise retries and refresh.

State is one JSON file per tenant in <data dir>/qbo_sim/, shared by every process that talks to the stand-in.
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import random
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .config import check_tenant, data_dir
from .qbo_auth import SIM_CLIENT

ENTITIES = ("Vendor", "Account", "PurchaseOrder", "Bill", "VendorCredit", "Attachable")
DOC_MAX = 21
LOCK = threading.Lock()


def sim_dir() -> Path:
    d = data_dir() / "qbo_sim"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- company state
class Company:
    def __init__(self, path: Path):
        self.path = path
        self.d = json.loads(path.read_text())

    @classmethod
    def by_realm(cls, realm: str) -> "Company | None":
        for p in sim_dir().glob("*.json"):
            if p.name.endswith(".tokens.json"):
                continue
            c = cls(p)
            if c.d["realm_id"] == realm:
                return c
        return None

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, indent=1))
        tmp.replace(self.path)

    def next_id(self) -> str:
        self.d["next_id"] += 1
        return str(self.d["next_id"])

    def rows(self, entity: str) -> list[dict]:
        return self.d["entities"].setdefault(entity, [])


def seed(tenant: str, vendors_csv: Path | None, pos_csv: Path | None = None) -> tuple[Path, Path]:
    """A fresh company: chart of accounts, the vendors (by DisplayName) and open POs. Writes the tenant's
    mapping file (expense and A/P account) next to the simulator tokens."""
    from .qbo_auth import Settings
    check_tenant(tenant)
    realm = str(9130000000000000 + random.Random(tenant).randrange(10 ** 12))
    d = {"tenant": tenant, "realm_id": realm, "next_id": 100, "created": _now(), "violations": [],
         "calls": 0, "entities": {e: [] for e in ENTITIES}}
    c = Company.__new__(Company)
    c.d, c.path = d, sim_dir() / f"{tenant}.json"
    for name, typ, cls_ in (("Accounts Payable (A/P)", "Accounts Payable", "Liability"),
                            ("Job Materials", "Cost of Goods Sold", "Expense"),
                            ("Subcontractors", "Cost of Goods Sold", "Expense"),
                            ("Repairs and Maintenance", "Expense", "Expense"),
                            ("Utilities", "Expense", "Expense"),
                            ("Office Expenses", "Expense", "Expense")):
        c.rows("Account").append({"Id": c.next_id(), "Name": name, "FullyQualifiedName": name, "AccountType": typ,
                                  "Classification": cls_, "Active": True})
    vmap = {}
    if vendors_csv and Path(vendors_csv).exists():
        with Path(vendors_csv).open(newline="") as f:
            for r in csv.DictReader(f):
                if r.get("tenant_id", tenant) != tenant:
                    continue
                vid = c.next_id()
                acct = r.get("bank_account") or ""
                c.rows("Vendor").append({"Id": vid, "DisplayName": r["name"], "CompanyName": r["name"], "Active": True,
                                         "PrimaryEmailAddr": {"Address": r.get("email", "")},
                                         "VendorPaymentBankDetail": {"BankAccountNumber": "****" + acct[-4:]}
                                         if acct else None})
                vmap[r["vendor_id"]] = vid
    if pos_csv and Path(pos_csv).exists():
        with Path(pos_csv).open(newline="") as f:
            for r in csv.DictReader(f):
                if r.get("tenant_id", tenant) != tenant or r.get("vendor_id") not in vmap:
                    continue
                c.rows("PurchaseOrder").append({"Id": c.next_id(), "DocNumber": r["po_number"],
                                                "VendorRef": {"value": vmap[r["vendor_id"]]},
                                                "TotalAmt": float(r["amount"]), "TxnDate": r.get("issued_date", ""),
                                                "POStatus": "Closed" if r.get("status") == "closed" else "Open",
                                                "Memo": r.get("description", "")})
    c.save()
    accts = {a["Name"]: a["Id"] for a in c.rows("Account")}
    s = Settings.from_env(force_env="simulator")
    s.token_dir.mkdir(parents=True, exist_ok=True)
    mp = s.token_dir / f"{tenant}.mapping.json"
    mp.write_text(json.dumps({"default_expense_account": accts["Job Materials"], "vendor_map": vmap,
                              "ap_account": accts["Accounts Payable (A/P)"], "multicurrency": False}, indent=1))
    return c.path, mp


# ---------------------------------------------------------------- query language (the subset the client uses)
_SELECT = re.compile(r"^\s*select\s+\*\s+from\s+(\w+)(?:\s+where\s+(.*?))?(?:\s+orderby\s+\S+)?"
                     r"(?:\s+startposition\s+(\d+))?(?:\s+maxresults\s+(\d+))?\s*$", re.I | re.S)
_COND = re.compile(r"(\w+)\s*(=|>=|<=|>|<|like)\s*'((?:[^'\\]|\\.)*)'", re.I)


def _field(row: dict, name: str):
    v = row.get(name)
    if isinstance(v, dict):
        v = v.get("value")
    return "" if v is None else str(v)


def run_query(c: Company, stmt: str) -> dict:
    m = _SELECT.match(stmt)
    if not m:
        raise SimFault("4000", "Error parsing query", "QueryParserError: Encountered unexpected input")
    entity = next((e for e in ENTITIES if e.lower() == m.group(1).lower()), None)
    if entity is None:
        raise SimFault("4001", "Invalid query", f"Unsupported entity {m.group(1)}")
    rows = list(c.rows(entity))
    if m.group(2):
        for f, op, val in _COND.findall(m.group(2)):
            val = val.replace("\\'", "'").replace("\\\\", "\\")
            op = op.lower()
            if op == "=":
                rows = [r for r in rows if _field(r, f) == val]
            elif op == "like":
                rx = re.compile("^" + re.escape(val).replace("%", ".*") + "$", re.I)
                rows = [r for r in rows if rx.match(_field(r, f))]
            else:
                cmp = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b,
                       "<": lambda a, b: a < b}[op]
                rows = [r for r in rows if cmp(_field(r, f), val)]
    start = int(m.group(3) or 1)
    size = min(int(m.group(4) or 100), 1000)
    page = rows[start - 1:start - 1 + size]
    return {"QueryResponse": {entity: page, "startPosition": start, "maxResults": len(page)} if page
            else {}, "time": _now()}


class SimFault(Exception):
    def __init__(self, code: str, message: str, detail: str = "", status: int = 400):
        super().__init__(message)
        self.code, self.message, self.detail, self.status = code, message, detail, status

    def body(self) -> bytes:
        return json.dumps({"Fault": {"Error": [{"Message": self.message, "Detail": self.detail, "code": self.code}],
                                     "type": "ValidationFault"}, "time": _now()}).encode()


def create(c: Company, entity: str, body: dict, allow_dup: bool) -> dict:
    vref = _field(body, "VendorRef")
    vendor = next((v for v in c.rows("Vendor") if v["Id"] == vref), None)
    if vendor is None or not vendor.get("Active", True):
        raise SimFault("2500", "Invalid Reference Id", f"Vendor {vref} doesn't exist or is inactive")
    lines = body.get("Line") or []
    if not lines:
        raise SimFault("2020", "Required param missing, need to supply the required value for the API",
                       "Required parameter Line is missing in the request")
    accounts = {a["Id"]: a for a in c.rows("Account")}
    total = Decimal(0)
    for i, ln in enumerate(lines):
        det = ln.get("AccountBasedExpenseLineDetail")
        if ln.get("DetailType") != "AccountBasedExpenseLineDetail" or not det:
            raise SimFault("2020", "Required param missing", f"Line {i + 1}: AccountBasedExpenseLineDetail")
        acct = accounts.get(_field(det, "AccountRef"))
        if not acct or acct["Classification"] != "Expense":
            raise SimFault("2500", "Invalid Reference Id", f"Line {i + 1}: account {_field(det, 'AccountRef')}")
        amt = Decimal(str(ln.get("Amount", 0)))
        if amt < 0:
            raise SimFault("6000", "A business validation error has occurred", f"Line {i + 1}: negative amount")
        total += amt
    doc = body.get("DocNumber") or ""
    if len(doc) > DOC_MAX:
        raise SimFault("2050", "String length is either shorter or longer than supported by specification",
                       f"DocNumber is longer than {DOC_MAX} characters")
    if doc and not allow_dup and any(r.get("DocNumber") == doc for r in c.rows(entity)):
        raise SimFault("6140", "Duplicate Document Number Error",
                       f"Duplicate Document Number Error : You must specify a different number. This number has "
                       f"already been used. DocNumber={doc}")
    row = {**body, "Id": c.next_id(), "TotalAmt": float(total), "Balance": float(total) if entity == "Bill" else None,
           "SyncToken": "0", "MetaData": {"CreateTime": _now()}, "domain": "QBO"}
    c.rows(entity).append(row)
    return {entity: row, "time": _now()}


def upload(c: Company, raw: bytes, ctype: str) -> dict:
    m = re.search(r"boundary=([^;]+)", ctype or "")
    if not m:
        raise SimFault("2020", "Required param missing", "multipart boundary")
    parts = raw.split(b"--" + m.group(1).strip().encode())
    meta, content = None, None
    for p in parts:
        if b'name="file_metadata_01"' in p:
            meta = json.loads(p.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0])
        elif b'name="file_content_01"' in p:
            content = p.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
    if not meta or content is None:
        raise SimFault("2020", "Required param missing", "file_metadata_01 / file_content_01")
    pdf = base64.b64decode(content)
    ref = meta["AttachableRef"][0]["EntityRef"]
    target = next((r for r in c.rows(ref["type"]) if r["Id"] == str(ref["value"])), None)
    if target is None:
        return {"AttachableResponse": [{"Fault": {"Error": [{"Message": "Object Not Found", "code": "610",
                                                            "Detail": f"{ref['type']} {ref['value']}"}]}}]}
    row = {"Id": c.next_id(), "FileName": meta.get("FileName"), "ContentType": meta.get("ContentType"),
           "Size": len(pdf), "AttachableRef": meta["AttachableRef"], "IsPdf": pdf[:5] == b"%PDF-"}
    c.rows("Attachable").append(row)
    return {"AttachableResponse": [{"Attachable": row}], "time": _now()}


# ---------------------------------------------------------------- OAuth
class Tokens:
    def __init__(self):
        self.path = sim_dir() / "oauth.tokens.json"
        self.d = json.loads(self.path.read_text()) if self.path.exists() else {"codes": {}, "access": {}, "refresh": {}}

    def save(self):
        self.path.write_text(json.dumps(self.d))

    def issue(self, realm: str, ttl: int) -> dict:
        at, rt = "sim-at-" + secrets.token_urlsafe(24), "sim-rt-" + secrets.token_urlsafe(24)
        self.d["access"][at] = {"realm": realm, "exp": time.time() + ttl}
        self.d["refresh"][rt] = {"realm": realm}
        return {"access_token": at, "refresh_token": rt, "token_type": "bearer", "expires_in": ttl,
                "x_refresh_token_expires_in": 8726400}


# ---------------------------------------------------------------- server
def make_handler(chaos: float, access_ttl: int, seed_: int | None):
    rnd = random.Random(seed_)

    class H(BaseHTTPRequestHandler):
        server_version = "qbo-sim"

        def log_message(self, *a):
            pass

        def _json(self, status: int, body: bytes | dict, headers=None):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/connect/oauth2":  # consent is immediate: the person "picks" the seeded company
                tenants = [p for p in sim_dir().glob("*.json") if not p.name.endswith(".tokens.json")]
                if q.get("client_id") != SIM_CLIENT[0] or not tenants:
                    return self._json(400, {"error": "invalid_client"})
                c = Company(sorted(tenants, key=lambda p: p.stat().st_mtime)[-1])
                with LOCK:
                    t = Tokens()
                    code = "sim-code-" + secrets.token_urlsafe(12)
                    t.d["codes"][code] = c.d["realm_id"]
                    t.save()
                loc = q["redirect_uri"] + "?" + urlencode({"code": code, "state": q.get("state", ""),
                                                           "realmId": c.d["realm_id"]})
                self.send_response(302)
                self.send_header("Location", loc)
                self.end_headers()
                return
            return self._api("GET", u, q, b"")

        def do_POST(self):
            u = urlsplit(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            if u.path == "/oauth2/v1/tokens/bearer":
                return self._token(raw)
            return self._api("POST", u, {k: v[0] for k, v in parse_qs(u.query).items()}, raw)

        def _token(self, raw: bytes):
            basic = base64.b64encode(f"{SIM_CLIENT[0]}:{SIM_CLIENT[1]}".encode()).decode()
            if self.headers.get("Authorization") != "Basic " + basic:
                return self._json(401, {"error": "invalid_client"})
            f = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            with LOCK:
                t = Tokens()
                if f.get("grant_type") == "authorization_code" and f.get("code") in t.d["codes"]:
                    realm = t.d["codes"].pop(f["code"])
                elif f.get("grant_type") == "refresh_token" and f.get("refresh_token") in t.d["refresh"]:
                    realm = t.d["refresh"].pop(f["refresh_token"])["realm"]  # rotates: the old one is used up
                else:
                    return self._json(400, {"error": "invalid_grant"})
                out = t.issue(realm, access_ttl)
                t.save()
            return self._json(200, out)

        def _api(self, method: str, u, q: dict, raw: bytes):
            m = re.match(r"^/v3/company/(\d+)/(\w+)$", u.path)
            if not m:
                return self._json(404, {"error": "not found"})
            realm, endpoint = m.groups()
            with LOCK:
                t = Tokens()
                auth = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                tok = t.d["access"].get(auth)
                if not tok or tok["realm"] != realm or tok["exp"] < time.time():
                    return self._json(401, {"fault": {"error": [{"message": "AuthenticationFailed", "code": "3200"}]}})
                c = Company.by_realm(realm)
                if c is None:
                    return self._json(400, SimFault("3100", "ApplicationAuthorizationFailed").body())
                c.d["calls"] += 1
                if (method, endpoint) not in (("GET", "query"), ("POST", "bill"), ("POST", "vendorcredit"),
                                              ("POST", "upload")):
                    c.d["violations"].append({"at": _now(), "call": f"{method} {endpoint}"})
                    c.save()
                    return self._json(400, SimFault("610", "Object Not Found", f"{endpoint} is not available").body())
                if chaos and rnd.random() < chaos:
                    kind = rnd.choice(["429", "503", "fault200"])
                    c.save()
                    if kind == "429":
                        return self._json(429, {"Fault": {"Error": [{"Message": "ThrottleExceeded", "code": "3001"}]}},
                                          {"Retry-After": "1"})
                    if kind == "503":
                        return self._json(503, b"")
                    if method == "GET":  # a Fault inside HTTP 200 (Intuit does this); only on reads, so no write
                        return self._json(200, SimFault("3001", "Service temporarily unavailable").body())
                try:
                    if endpoint == "query":
                        out = run_query(c, q.get("query", ""))
                    elif endpoint in ("bill", "vendorcredit"):
                        entity = "Bill" if endpoint == "bill" else "VendorCredit"
                        out = create(c, entity, json.loads(raw), "allowduplicatedocnum" in q.get("include", ""))
                    else:
                        out = upload(c, raw, self.headers.get("Content-Type", ""))
                except SimFault as e:
                    c.save()
                    return self._json(e.status, e.body())
                except (ValueError, KeyError) as e:
                    c.save()
                    return self._json(400, SimFault("2020", "Request has invalid or unsupported property",
                                                    str(e)).body())
                c.save()
            return self._json(200, out)

    return H


def serve(port: int = 8790, chaos: float = 0.0, access_ttl: int = 3600, seed_: int | None = None):
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(chaos, access_ttl, seed_))
    return srv


def books(tenant: str) -> str:
    c = Company(sim_dir() / f"{check_tenant(tenant)}.json")
    vend = {v["Id"]: v["DisplayName"] for v in c.rows("Vendor")}
    att = {}
    for a in c.rows("Attachable"):
        for r in a["AttachableRef"]:
            att.setdefault((r["EntityRef"]["type"], str(r["EntityRef"]["value"])), []).append(a)
    out = [f"QuickBooks stand-in, company {c.d['realm_id']} ({tenant}); {c.d['calls']} API calls"]
    for entity in ("Bill", "VendorCredit"):
        rows = c.rows(entity)
        out.append(f"\n{entity}s: {len(rows)}, total {sum(Decimal(str(r['TotalAmt'])) for r in rows):,.2f}")
        for r in rows:
            pdf = "PDF" if any(a["IsPdf"] for a in att.get((entity, r["Id"]), [])) else "no PDF"
            out.append(f"  #{r['Id']:>5} {r.get('TxnDate', ''):10} {vend.get(_field(r, 'VendorRef'), '?')[:32]:32} "
                       f"{r.get('DocNumber', ''):22} {r['TotalAmt']:>12,.2f}  {pdf}")
    out.append(f"\nPayment or other non-allowed calls attempted: {len(c.d['violations'])}")
    out += [f"  {v['at']} {v['call']}" for v in c.d["violations"]]
    return "\n".join(out)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("seed")
    a.add_argument("--tenant", required=True)
    a.add_argument("--vendors", type=Path)
    a.add_argument("--pos", type=Path)
    b = sub.add_parser("serve")
    b.add_argument("--port", type=int, default=8790)
    b.add_argument("--chaos", type=float, default=0.0, help="share of API calls that fail transiently (0-0.5)")
    b.add_argument("--access-ttl", type=int, default=3600, help="access-token lifetime in seconds")
    b.add_argument("--seed", type=int, default=None)
    c = sub.add_parser("books")
    c.add_argument("--tenant", required=True)
    args = p.parse_args(argv)
    if args.cmd == "seed":
        state, mapping = seed(args.tenant, args.vendors, args.pos)
        print(f"Company for {args.tenant}: {state}\nMapping file: {mapping}")
    elif args.cmd == "serve":
        if not 0 <= args.chaos <= 0.5:
            p.error("--chaos must be between 0 and 0.5")
        srv = serve(args.port, args.chaos, args.access_ttl, args.seed)
        print(f"QuickBooks stand-in on http://127.0.0.1:{srv.server_address[1]} (chaos {args.chaos}, access tokens "
              f"{args.access_ttl}s). Ctrl-C to stop.", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
    else:
        print(books(args.tenant))
    return 0


if __name__ == "__main__":
    sys.exit(main())
