"""QuickBooks Online OAuth 2.0 (authorization-code flow) for one tenant, plus token storage.

    python -m ap.qbo_auth --tenant cobalt-ridge          # connect a sandbox company, store tokens
    python -m ap.qbo_auth --tenant cobalt-ridge --show   # list expense accounts + vendors (for the mapping file)

Settings come from environment variables (a `.env` file in the repo root is read at runtime if present;
real environment variables win):

    AP_QBO_CLIENT_ID, AP_QBO_CLIENT_SECRET   app keys from developer.intuit.com (Keys & credentials)
    AP_QBO_REDIRECT_URI                      must match a redirect URI registered on the app exactly
                                             (default http://localhost:8765/callback)
    AP_QBO_ENV                               sandbox | production | simulator (default sandbox)
    AP_QBO_SIM_URL                           simulator only: the local stand-in (python -m ap.qbo_sim serve),
                                             default http://127.0.0.1:8790; must be a loopback address
    AP_QBO_TOKEN_DIR                         where tokens live (default ~/.cache/ap_automation/qbo)

Endpoints were checked against Intuit's docs (Dec 2026):
- Discovery documents (authorization, token, revocation endpoints):
  https://developer.api.intuit.com/.well-known/openid_sandbox_configuration
  https://developer.api.intuit.com/.well-known/openid_configuration
- Flow, scope, callback params (code, state, realmId), token request/response, refresh:
  https://developer.intuit.com/app/developer/qbo/docs/develop/authentication-and-authorization/oauth-2.0

Tokens and secrets are never logged or printed.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable

log = logging.getLogger("ap.qbo")

ROOT = Path(__file__).resolve().parent.parent

# Same for sandbox and production per both discovery documents.
AUTHORIZE_URL = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
SCOPE = "com.intuit.quickbooks.accounting"
# Accounting API base URLs, from every entity page's "Request URL" box, e.g.
# https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/bill
API_BASE = {
    "sandbox": "https://sandbox-quickbooks.api.intuit.com",
    "production": "https://quickbooks.api.intuit.com",
}
DEFAULT_REDIRECT = "http://localhost:8765/callback"
SIM_URL = "http://127.0.0.1:8790"
SIM_CLIENT = ("ap-simulator-client", "ap-simulator-secret")  # the stand-in's fixed, non-secret app keys


def sim_url(env: dict | None = None) -> str:
    """The QuickBooks stand-in's address. Loopback http only, so 'simulator' can never reach a real company."""
    url = ((os.environ if env is None else env).get("AP_QBO_SIM_URL") or SIM_URL).rstrip("/")
    u = urllib.parse.urlparse(url)
    if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost"):
        raise SystemExit(f"AP_QBO_SIM_URL must be http://127.0.0.1:<port>, not {url!r}")
    return url

# transport(method, url, headers, body) -> (status, response_headers, body_bytes)
Transport = Callable[[str, str, dict, bytes | None], tuple[int, dict, bytes]]


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()


# ------------------------------------------------------------------------------------------ settings
def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env reader: KEY=VALUE lines, '#' comments, optional quotes. Never overrides real env vars."""
    path = path or ROOT / ".env"
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip().removeprefix("export ").strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        os.environ.setdefault(k, v)


@dataclass(frozen=True)
class Settings:
    client_id: str
    client_secret: str
    redirect_uri: str = DEFAULT_REDIRECT
    env: str = "sandbox"
    token_dir: Path = Path.home() / ".cache" / "ap_automation" / "qbo"

    def __repr__(self) -> str:  # keep the secret out of tracebacks and logs
        return f"Settings(client_id=<set>, client_secret=<hidden>, redirect_uri={self.redirect_uri!r}, env={self.env!r})"

    sim: str = SIM_URL  # simulator env only

    @property
    def api_base(self) -> str:
        return self.sim if self.env == "simulator" else API_BASE[self.env]

    @property
    def token_url(self) -> str:
        return self.sim + "/oauth2/v1/tokens/bearer" if self.env == "simulator" else TOKEN_URL

    @property
    def authorize_base(self) -> str:
        return self.sim + "/connect/oauth2" if self.env == "simulator" else AUTHORIZE_URL

    @classmethod
    def from_env(cls, env: dict | None = None, force_env: str | None = None) -> "Settings":
        e = os.environ if env is None else env
        qenv = force_env or e.get("AP_QBO_ENV", "sandbox").strip().lower()
        if qenv == "simulator":  # the local stand-in: fixed keys, its own token folder, loopback only
            tdir = Path(e.get("AP_QBO_TOKEN_DIR") or cls.token_dir).expanduser() / "simulator"
            return cls(SIM_CLIENT[0], SIM_CLIENT[1], e.get("AP_QBO_REDIRECT_URI") or DEFAULT_REDIRECT,
                       "simulator", tdir, sim_url(e))
        missing = [k for k in ("AP_QBO_CLIENT_ID", "AP_QBO_CLIENT_SECRET") if not e.get(k)]
        if missing:
            raise SystemExit(f"Missing {', '.join(missing)}. Set them in the environment or in the repo's .env "
                             "(see README, 'Connecting QuickBooks').")
        if qenv not in API_BASE:
            raise SystemExit(f"AP_QBO_ENV must be sandbox or production, not {qenv!r}")
        tdir = e.get("AP_QBO_TOKEN_DIR")
        return cls(e["AP_QBO_CLIENT_ID"], e["AP_QBO_CLIENT_SECRET"], e.get("AP_QBO_REDIRECT_URI") or DEFAULT_REDIRECT,
                   qenv, Path(tdir).expanduser() if tdir else cls.token_dir)


# ------------------------------------------------------------------------------------------ token store
class TokenStore:
    """One JSON file per tenant, outside the repo, mode 600: realm_id, env, tokens and their expiry times."""

    def __init__(self, tenant_id: str, token_dir: Path):
        self.path = Path(token_dir) / f"{tenant_id}.json"

    def load(self) -> dict:
        if not self.path.exists():
            raise SystemExit(f"No QuickBooks tokens for this tenant at {self.path}. "
                             "Run: python -m ap.qbo_auth --tenant <id>")
        return json.loads(self.path.read_text())

    def save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)


def _token_record(resp: dict, realm_id: str, env: str, now: float) -> dict:
    # Response fields per the OAuth doc: access_token, expires_in (3600), refresh_token,
    # x_refresh_token_expires_in (rolling 100 days). Always keep the newest refresh_token.
    return {
        "realm_id": realm_id, "env": env,
        "access_token": resp["access_token"], "refresh_token": resp["refresh_token"],
        "access_expires_at": now + int(resp.get("expires_in", 3600)),
        "refresh_expires_at": now + int(resp.get("x_refresh_token_expires_in", 8640000)),
        "updated_at": now,
    }


# ------------------------------------------------------------------------------------------ OAuth calls
def authorize_url(s: Settings, state: str) -> str:
    q = {"client_id": s.client_id, "response_type": "code", "scope": SCOPE,
         "redirect_uri": s.redirect_uri, "state": state}
    return s.authorize_base + "?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)


def _token_post(s: Settings, form: dict, transport: Transport) -> dict:
    basic = base64.b64encode(f"{s.client_id}:{s.client_secret}".encode()).decode()
    headers = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded",
               "Authorization": "Basic " + basic}
    status, _, body = transport("POST", s.token_url, headers, urllib.parse.urlencode(form).encode())
    if status != 200:
        try:
            err = json.loads(body).get("error", "unknown_error")
        except ValueError:
            err = "unreadable response"
        # Only the OAuth error code is shown; the body may echo request data.
        raise RuntimeError(f"Intuit token endpoint returned HTTP {status} ({err}). "
                           "If this is invalid_grant, reconnect with: python -m ap.qbo_auth --tenant <id>")
    return json.loads(body)


def exchange_code(s: Settings, code: str, realm_id: str, transport: Transport = urllib_transport,
                  now: Callable[[], float] = time.time) -> dict:
    resp = _token_post(s, {"grant_type": "authorization_code", "code": code, "redirect_uri": s.redirect_uri},
                       transport)
    return _token_record(resp, realm_id, s.env, now())


def refresh_tokens(s: Settings, record: dict, transport: Transport = urllib_transport,
                   now: Callable[[], float] = time.time) -> dict:
    resp = _token_post(s, {"grant_type": "refresh_token", "refresh_token": record["refresh_token"]}, transport)
    return _token_record(resp, record["realm_id"], record.get("env", s.env), now())


# ------------------------------------------------------------------------------------------ callback server
def wait_for_callback(redirect_uri: str, expected_state: str, timeout: float = 300) -> tuple[str, str]:
    """Serve one request on the redirect URI's host/port; return (code, realm_id). Validates `state`."""
    u = urllib.parse.urlparse(redirect_uri)
    if u.hostname not in ("localhost", "127.0.0.1"):
        raise SystemExit("The callback server only listens on localhost; set AP_QBO_REDIRECT_URI to "
                         "http://localhost:<port>/<path> (and register that exact URI on your Intuit app).")
    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            p = urllib.parse.urlparse(self.path)
            if p.path != (u.path or "/"):
                self.send_response(404)
                self.end_headers()
                return
            q = urllib.parse.parse_qs(p.query)
            if q.get("state", [""])[0] != expected_state:
                result["error"] = "state mismatch (possible CSRF); start again"
            elif "error" in q:
                result["error"] = q["error"][0]
            else:
                result["code"], result["realm_id"] = q.get("code", [""])[0], q.get("realmId", [""])[0]
            ok = "code" in result
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"QuickBooks connected. You can close this tab." if ok
                             else f"Authorization failed: {result.get('error')}".encode())

        def log_message(self, *a):  # the request line contains the auth code; keep it out of the console
            pass

    srv = HTTPServer((u.hostname, u.port or 80), Handler)
    srv.timeout = 1
    deadline = time.time() + timeout
    try:
        while not result and time.time() < deadline:
            srv.handle_request()
    finally:
        srv.server_close()
    if "code" not in result or not result.get("realm_id"):
        raise SystemExit(f"No authorization received: {result.get('error', 'timed out')}")
    return result["code"], result["realm_id"]


# ------------------------------------------------------------------------------------------ CLI
def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Connect a QuickBooks Online company (sandbox by default).")
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--no-browser", action="store_true", help="print the URL only; don't open a browser")
    ap.add_argument("--show", action="store_true",
                    help="with existing tokens: list expense accounts and vendors (Id, name) for the mapping file")
    ap.add_argument("--simulator", action="store_true", help="connect to the local QuickBooks stand-in (ap.qbo_sim)")
    args = ap.parse_args(argv)
    load_dotenv()
    s = Settings.from_env(force_env="simulator" if args.simulator else None)
    store = TokenStore(args.tenant, s.token_dir)

    if args.show:
        from .qbo_client import QBOClient  # local import: qbo_client imports this module
        c = QBOClient(s, store)
        print("Expense accounts (Id  Name):")
        for a in c.query("select * from Account"):
            if a.get("Classification") == "Expense" or a.get("AccountType") in ("Expense", "Other Expense"):
                print(f"  {a['Id']:>6}  {a.get('FullyQualifiedName') or a.get('Name')}")
        print("Vendors (Id  DisplayName):")
        for v in c.query("select * from Vendor"):
            print(f"  {v['Id']:>6}  {v.get('DisplayName')}")
        return

    state = secrets.token_urlsafe(24)
    url = authorize_url(s, state)
    print(f"Environment: {s.env}\nOpen this URL, sign in, and pick your {s.env} company:\n\n{url}\n")
    if not args.no_browser:
        import webbrowser
        webbrowser.open(url)
    print(f"Waiting for the redirect to {s.redirect_uri} ...")
    code, realm_id = wait_for_callback(s.redirect_uri, state)
    store.save(exchange_code(s, code, realm_id))
    print(f"Connected realm {realm_id} ({s.env}). Tokens saved to {store.path} (mode 600).")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main(sys.argv[1:])
