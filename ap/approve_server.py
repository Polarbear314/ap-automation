"""Local approval page for the queue.

    .venv/bin/python -m ap.auth --tenant cobalt-ridge add-user dana        # once per approver (see ap/auth.py)
    .venv/bin/python -m ap.approve_server --tenant cobalt-ridge          # http://127.0.0.1:8787
    # on an office server, reachable by other machines (TLS required):
    .venv/bin/python -m ap.approve_server --tenant cobalt-ridge --host 0.0.0.0 --public-host ap.office.lan:8443 \
        --port 8443 --tls-cert cert.pem --tls-key key.pem

Security:
  * every approver signs in with their own account: password + authenticator code (ap/auth.py), with lockout;
    the name recorded on each decision is the signed-in account, so the two-person rule is two real people;
  * sessions are server-side (HttpOnly, SameSite=Strict cookie; Secure under TLS), 30 min idle, 12 h maximum;
  * binds to 127.0.0.1 by default; any other address needs TLS and an explicit --public-host. Requests whose
    Host header isn't an allowed host are refused (blocks DNS-rebinding);
  * POSTs need the session's CSRF token, plus a same-origin Origin header when present; viewers can't decide;
  * every value shown is passed through html.escape (invoice text is untrusted); a strict
    Content-Security-Policy forbids scripts entirely;
  * PDFs are served only by item id, from the path recorded in the store, and only if that path is
    inside an allowed folder (the data directory or the test set).

Approving NEVER pays anyone. It marks the draft approved in the store and the QuickBooks boundary.
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import secrets
import ssl
import sys
from html import escape
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .approvals import ApprovalStore, DecisionError, Item
from .auth import AuthError, Session, UserStore
from .config import ROOT, check_tenant, data_dir

COOKIE = "ap_session"
MAX_BODY = 16 * 1024

CSS = """
*{box-sizing:border-box}
body{font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;margin:0;background:#f5f6f8;color:#1d2330}
header{background:#1d2330;color:#fff;padding:14px 24px;display:flex;justify-content:space-between;align-items:baseline}
header h1{font-size:18px;margin:0}
main{max-width:980px;margin:20px auto;padding:0 16px}
.card{background:#fff;border:1px solid #dfe3ea;border-radius:8px;padding:14px 16px;margin-bottom:14px}
.card.hold{border-left:5px solid #c0392b}
.card.draft{border-left:5px solid #2e7d4f}
.row{display:flex;flex-wrap:wrap;gap:18px;align-items:baseline}
.vendor{font-weight:600;font-size:16px}
.muted{color:#667085;font-size:13px}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;font-weight:600}
.badge.hold{background:#fde8e6;color:#a02a1e}.badge.draft{background:#e5f4ea;color:#1f6b40}
.total{font-variant-numeric:tabular-nums;font-weight:600}
ul.flags{margin:8px 0 4px;padding-left:18px}
ul.flags li{margin:2px 0}
.code{font-family:ui-monospace,Menlo,monospace;font-size:12px;font-weight:600}
.warn{color:#9a6700}.block{color:#a02a1e}
form.decide{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
form.decide input[type=text]{flex:1;min-width:240px;padding:6px 8px;border:1px solid #c9ced8;border-radius:6px}
button{padding:6px 14px;border-radius:6px;border:1px solid transparent;font-weight:600;cursor:pointer}
button.approve{background:#2e7d4f;color:#fff}button.reject{background:#fff;color:#a02a1e;border-color:#a02a1e}
.msg{padding:10px 14px;border-radius:6px;margin-bottom:14px;background:#e8f0fe}
.msg.err{background:#fde8e6}
table{width:100%;border-collapse:collapse;font-size:13px}
td,th{padding:5px 6px;border-bottom:1px solid #eceff3;text-align:left}
a{color:#1d4ed8}
form.inline{display:inline;margin-left:8px}
button.link{background:none;border:none;color:#cfd6e4;text-decoration:underline;padding:0;font-weight:400}
.login{max-width:380px;margin:40px auto}
.login label{display:block;margin:10px 0;font-size:13px;color:#475467}
.login input{display:block;width:100%;padding:7px 9px;margin-top:4px;border:1px solid #c9ced8;border-radius:6px}
"""


class App:
    """State shared by all request handlers of one server run."""

    def __init__(self, store: ApprovalStore, users: UserStore, pdf_roots: list[Path], tls: bool = False,
                 phones: dict[str, str] | None = None):
        self.store, self.users = store, users
        self.phones = phones or {}  # vendor_id -> phone number ON FILE (vendor master), for call-backs
        self.pdf_roots = [p.resolve() for p in pdf_roots]
        self.login_csrf = secrets.token_urlsafe(24)  # the sign-in form, before there is a session
        self.tls = tls
        self.allowed_hosts: set[str] = set()

    @staticmethod
    def same(a: str | None, b: str | None) -> bool:
        return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())

    def cookie(self, sid: str, max_age: int | None = None) -> str:
        c = f"{COOKIE}={sid}; HttpOnly; SameSite=Strict; Path=/"
        if max_age is not None:
            c += f"; Max-Age={max_age}"
        return c + ("; Secure" if self.tls else "")

    def pdf_file(self, item: Item) -> Path | None:
        if not item.pdf_path:
            return None
        p = Path(item.pdf_path).resolve()
        if p.suffix.lower() != ".pdf" or not p.is_file():
            return None
        if not any(p.is_relative_to(root) for root in self.pdf_roots):
            return None
        with p.open("rb") as f:
            if f.read(5) != b"%PDF-":
                return None
        return p


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ap-approve"
        sys_version = ""

        def log_message(self, fmt, *a):  # keep tokens out of the terminal log
            sys.stderr.write(f"{self.command} {urlsplit(self.path).path} -> {a[1] if len(a) > 1 else ''}\n")

        # ------------------------------------------------------------ helpers
        def _send(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8", headers=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")  # no-referrer makes browsers send Origin: null
            self.send_header("Cache-Control", "no-store")
            if ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy",
                                 f"default-src 'none'; style-src 'nonce-{self._nonce}'; frame-src 'self'; "
                                 "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
                self.send_header("X-Frame-Options", "DENY")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _error(self, code: int, msg: str):
            self._send(code, self._page("Error", f'<div class="msg err">{escape(msg)}</div>'
                                                 f'<p><a href="/">Back</a></p>').encode())

        def _redirect(self, to: str, headers=None):
            self._send(303, b"", "text/plain", {"Location": to, **(headers or {})})

        def _host_ok(self) -> bool:
            return (self.headers.get("Host") or "").lower() in app.allowed_hosts

        def _sid(self) -> str | None:
            c = SimpleCookie()
            try:
                c.load(self.headers.get("Cookie") or "")
            except Exception:
                return None
            cookie = c.get(COOKIE)
            return cookie.value if cookie else None

        def _session(self) -> Session | None:
            return app.users.session(self._sid())

        def _page(self, title: str, body: str, who: Session | None = None) -> str:
            if who:
                right = (f'signed in as {escape(who.name)} ({escape(who.role)}) &middot; approving never pays anyone '
                         f'<form class="inline" method="post" action="/logout">'
                         f'<input type="hidden" name="csrf" value="{escape(who.csrf)}">'
                         f'<button class="link">Sign out</button></form>')
            else:
                right = "approving never pays anyone"
            return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
                    f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                    f'<title>{escape(title)}</title><style nonce="{self._nonce}">{CSS}</style></head>'
                    f'<body><header><h1>AP approvals &middot; {escape(app.store.tenant)}</h1>'
                    f'<span class="muted">{right}</span></header><main>{body}</main></body></html>')

        def _login_page(self, msg: str = "", code: int = 200):
            err = f'<div class="msg err">{escape(msg)}</div>' if msg else ""
            body = (f'{err}<div class="card login"><h3>Sign in</h3>'
                    f'<form method="post" action="/login">'
                    f'<input type="hidden" name="csrf" value="{escape(app.login_csrf)}">'
                    f'<label>User name<input type="text" name="name" autocomplete="username" required></label>'
                    f'<label>Password<input type="password" name="password" autocomplete="current-password" '
                    f'required></label>'
                    f'<label>Authenticator code<input type="text" name="code" inputmode="numeric" '
                    f'autocomplete="one-time-code" pattern="[0-9 ]{{6,7}}" required></label>'
                    f'<button class="approve">Sign in</button></form></div>')
            return self._send(code, self._page("Sign in", body).encode())

        # ------------------------------------------------------------ routes
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            self._nonce = secrets.token_urlsafe(12)
            if not self._host_ok():
                return self._error(421, "Unexpected Host header.")
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            if u.path == "/login":
                return self._login_page()
            who = self._session()
            if who is None:
                if u.path == "/":
                    return self._redirect("/login")
                return self._error(401, "Not signed in.")
            self._who = who
            if u.path == "/":
                return self._send(200, self._index(q).encode())
            if u.path.startswith("/pdf/"):
                return self._pdf(u.path[len("/pdf/"):])
            return self._error(404, "Not found.")

        def do_POST(self):
            self._nonce = secrets.token_urlsafe(12)
            if not self._host_ok():
                return self._error(421, "Unexpected Host header.")
            u = urlsplit(self.path)
            origin = self.headers.get("Origin")
            fetch_site = (self.headers.get("Sec-Fetch-Site") or "").lower()
            if fetch_site and fetch_site not in ("same-origin", "none"):
                return self._error(403, "Cross-origin request refused.")
            if origin == "null":  # privacy-mode browsers; trusted only if the browser says same-origin
                if fetch_site != "same-origin":
                    return self._error(403, "Cross-origin request refused.")
            elif origin and urlsplit(origin).netloc.lower() not in app.allowed_hosts:
                return self._error(403, "Cross-origin request refused.")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0 or n > MAX_BODY:
                return self._error(413, "Request too large.")
            form = parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True)
            f = {k: v[0] for k, v in form.items()}
            if u.path == "/login":
                if not app.same(f.get("csrf"), app.login_csrf):
                    return self._error(403, "Missing or invalid CSRF token. Reload the page and try again.")
                try:
                    sid = app.users.login(f.get("name", ""), f.get("password", ""), f.get("code", ""))
                except AuthError as e:
                    return self._login_page(str(e), 401)
                return self._redirect("/", {"Set-Cookie": app.cookie(sid)})
            who = self._session()
            if who is None:
                return self._error(401, "Not signed in.")
            self._who = who
            if not app.same(f.get("csrf"), who.csrf):
                return self._error(403, "Missing or invalid CSRF token. Reload the page and try again.")
            if u.path == "/logout":
                app.users.logout(self._sid())
                return self._redirect("/login", {"Set-Cookie": app.cookie("", 0)})
            if u.path != "/decide":
                return self._error(404, "Not found.")
            if not who.can_decide:
                return self._error(403, "Your account can view the queue but not approve or reject.")
            decision = {"approve": "approved", "reject": "rejected"}.get(f.get("decision", ""))
            try:
                item_id = int(f.get("id", ""))
            except ValueError:
                return self._error(400, "Bad item id.")
            if decision is None:
                return self._error(400, "Unknown decision.")
            pending = app.store.get(item_id)
            if (decision == "approved" and pending is not None and app.store.needs_callback(pending)
                    and not app.phones.get(pending.vendor_id or "")):
                return self._redirect("/?" + urlencode({
                    "err": "no phone number on file for this vendor, so the change cannot be verified by "
                           "call-back: add the number from the vendor's records to the vendor master first",
                    "id": item_id}))
            try:
                item = app.store.decide(item_id, decision, who.name, f.get("note", ""),
                                        verified_callback=f.get("verified_callback") == "on")
            except DecisionError as e:
                return self._redirect("/?" + urlencode({"err": str(e), "id": item_id}))
            done = item.status
            if item.status == "pending" and item.first_by:
                done = "first approval recorded; a second person must approve"
            return self._redirect("/?" + urlencode({"done": done, "id": item.id}))

        # ------------------------------------------------------------ views
        def _pdf(self, raw_id: str):
            try:
                item = app.store.get(int(raw_id))
            except ValueError:
                return self._error(404, "Not found.")
            p = app.pdf_file(item) if item else None
            if p is None:
                return self._error(404, "PDF not available.")
            data = p.read_bytes()
            self._send(200, data, "application/pdf",
                       {"Content-Disposition": f'inline; filename="item-{item.id}.pdf"'})

        def _index(self, q: dict) -> str:
            parts = []
            if "done" in q:
                parts.append(f'<div class="msg">Item {escape(q.get("id", ["?"])[0])} '
                             f'{escape(q["done"][0])}.</div>')
            if "err" in q:
                parts.append(f'<div class="msg err">Item {escape(q.get("id", ["?"])[0])}: '
                             f'{escape(q["err"][0])}</div>')
            pending = app.store.pending()
            held = sum(1 for i in pending if i.action == "hold")
            parts.append(f'<p class="muted">{len(pending)} pending &middot; {held} held &middot; '
                         f'{len(pending) - held} drafts</p>')
            if not pending:
                parts.append('<div class="card">Nothing waiting for approval.</div>')
            for it in pending:
                parts.append(self._card(it))
            done = app.store.decided()
            if done:
                rows = "".join(
                    f"<tr><td>{it.id}</td><td>{escape(it.vendor or '')}</td><td>{escape(it.invoice_number or '')}</td>"
                    f"<td>{escape(it.status)}</td><td>{escape(it.decided_by or '')}</td>"
                    f"<td>{escape(it.decided_at or '')}</td><td>{escape(it.note or '')}</td></tr>" for it in done)
                parts.append('<h3>Recent decisions</h3><div class="card"><table><tr><th>#</th><th>Vendor</th>'
                             '<th>Invoice</th><th>Decision</th><th>By</th><th>When (UTC)</th><th>Note</th></tr>'
                             f'{rows}</table></div>')
            return self._page("AP approvals", "".join(parts), self._who)

        def _card(self, it: Item) -> str:
            kind = "hold" if it.action == "hold" else "draft"
            flags = "".join(
                f'<li class="{"block" if fl.get("blocking", True) else "warn"}">'
                f'<span class="code">{escape(str(fl.get("code", "")))}</span> '
                f'{escape(str(fl.get("reason", "")))}{"" if fl.get("blocking", True) else " (warning)"}</li>'
                for fl in it.flags)
            flags_html = f'<ul class="flags">{flags}</ul>' if flags else '<p class="muted">No flags.</p>'
            pdf = (f'<a href="/pdf/{it.id}" target="_blank" rel="noopener">View PDF</a>'
                   if app.pdf_file(it) else '<span class="muted">PDF unavailable</span>')
            note_ph = ("Required: why are you overriding the flags?" if kind == "hold" else "Note (optional)")
            req = " required" if kind == "hold" else ""  # browser hint; enforced server-side in store.decide
            sender = f' &middot; from {escape(it.sender)}' if it.sender else ""
            phone = app.phones.get(it.vendor_id or "")
            dial = (f' <b>{escape(phone)}</b>' if phone else
                    ' <b class="block">(no number on file: add one to the vendor master first)</b>')
            callback = ('<label class="callback"><input type="checkbox" name="verified_callback"> '
                        f'Verified by call-back to the vendor at the phone number <b>on file</b>{dial} (never one '
                        'on the invoice or email)</label>') if app.store.needs_callback(it) else ""
            two = ""
            if app.store.needs_two(it):
                two = (f'<p class="warn">First approval by {escape(it.first_by)} ({escape(it.first_at or "")}): '
                       f'{escape(it.first_note or "")}. Needs a second, different approver.</p>' if it.first_by
                       else '<p class="muted">Needs two different approvers (over the approval limit or '
                            'overriding a fraud flag).</p>')
            return (
                f'<div class="card {kind}"><div class="row">'
                f'<span class="vendor">{escape(it.vendor or "(no vendor name)")}</span>'
                f'<span>Invoice <b>{escape(it.invoice_number or "?")}</b></span>'
                f'<span class="total">{escape(it.total or "?")}</span>'
                f'<span class="badge {kind}">{escape(it.action)}</span>{pdf}</div>'
                f'<div class="muted">#{it.id} &middot; {escape(it.doc_id)}'
                f'{" &middot; QBO " + escape(it.qbo_ref) if it.qbo_ref else ""}{sender}</div>'
                f'{flags_html}{two}'
                f'<form class="decide" method="post" action="/decide">'
                f'<input type="hidden" name="csrf" value="{escape(self._who.csrf)}">'
                f'<input type="hidden" name="id" value="{it.id}">'
                f'<input type="text" name="note" maxlength="2000" placeholder="{note_ph}" aria-label="note"{req}>'
                f'{callback}'
                f'<button class="approve" name="decision" value="approve">Approve</button>'
                f'<button class="reject" name="decision" value="reject" formnovalidate>Reject</button>'
                f'</form></div>')

    return Handler


def make_server(app: App, port: int = 8787, host: str = "127.0.0.1", public_host: str | None = None,
                tls_cert: Path | None = None, tls_key: Path | None = None) -> ThreadingHTTPServer:
    loopback = host in ("localhost",) or ipaddress.ip_address(host).is_loopback
    if not loopback and not (tls_cert and tls_key and public_host):
        raise SystemExit("Serving beyond this machine needs --tls-cert, --tls-key and --public-host "
                         "(passwords and session cookies must never cross the network unencrypted).")
    srv = ThreadingHTTPServer((host, port), make_handler(app))
    if tls_cert and tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(tls_cert), str(tls_key))
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        app.tls = True
    real = srv.server_address[1]
    app.allowed_hosts = {f"127.0.0.1:{real}", f"localhost:{real}"} if loopback else set()
    if public_host:
        app.allowed_hosts.add(public_host.lower())
    return srv


def main(argv=None):
    p = argparse.ArgumentParser(description="Local approval page for the AP queue.")
    p.add_argument("--tenant", required=True)
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--host", default="127.0.0.1", help="address to listen on; non-loopback needs TLS")
    p.add_argument("--public-host", help="host:port approvers type in the browser (required off this machine)")
    p.add_argument("--tls-cert", type=Path)
    p.add_argument("--tls-key", type=Path)
    p.add_argument("--qbo", choices=["fake", "sandbox", "simulator"], default="fake",
                   help="sandbox: approving creates the Bill / Vendor Credit in the Intuit sandbox (never pays)")
    p.add_argument("--vendors", type=Path, default=None,
                   help="vendor master CSV (phone numbers for call-backs; QuickBooks vendor names). Default: the "
                        "client's private folder, else testset/data/vendors.csv")
    p.add_argument("--pdf-root", type=Path, action="append", default=[],
                   help="extra folder PDFs may be served from (default: data dir and test set)")
    args = p.parse_args(argv)
    import csv
    from .config import client_data_dir
    if args.vendors is None:
        private = client_data_dir(args.tenant) / "vendors.csv"
        args.vendors = private if private.exists() else ROOT / "testset" / "data" / "vendors.csv"
    with args.vendors.open() as f:
        vrows = [r for r in csv.DictReader(f) if r.get("tenant_id", args.tenant) == args.tenant]
    phones = {r["vendor_id"]: (r.get("phone") or "").strip() for r in vrows if (r.get("phone") or "").strip()}
    qbo = None
    if args.qbo in ("sandbox", "simulator"):
        from .qbo_auth import Settings, TokenStore, load_dotenv
        from .qbo_client import QBOClient, RealQuickBooks, TenantQBOConfig
        load_dotenv()
        settings = Settings.from_env(force_env=args.qbo)
        client = QBOClient(settings, TokenStore(args.tenant, settings.token_dir))
        names = {r["vendor_id"]: r["name"] for r in vrows}
        qbo = RealQuickBooks(client, TenantQBOConfig.load(args.tenant, settings.token_dir), names)
    from .rules import Policy
    store = ApprovalStore(check_tenant(args.tenant), qbo=qbo,
                          approval_limit=Policy.for_tenant(args.tenant, ROOT).approval_limit)
    users = UserStore(args.tenant)
    if not users.users():
        raise SystemExit(f"No approver accounts for {args.tenant}. Add one first:\n"
                         f"  .venv/bin/python -m ap.auth --tenant {args.tenant} add-user <name> --role approver")
    app = App(store, users, [data_dir(), ROOT / "testset" / "data" / "invoices", *args.pdf_root], phones=phones)
    srv = make_server(app, args.port, args.host, args.public_host, args.tls_cert, args.tls_key)
    port = srv.server_address[1]
    scheme = "https" if app.tls else "http"
    where = args.public_host or f"127.0.0.1:{port}"
    print(f"Approval queue for {args.tenant}: {store.path}")
    print(f"Sign in at {scheme}://{where}/  (accounts: python -m ap.auth --tenant {args.tenant} list)\n"
          f"Ctrl-C to stop.", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
