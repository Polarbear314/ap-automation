"""Local approval page for the queue.

    .venv/bin/python -m ap.approve_server --tenant cobalt-ridge          # http://127.0.0.1:8787

Security:
  * binds to 127.0.0.1 only, and rejects requests whose Host header is not 127.0.0.1/localhost
    (blocks DNS-rebinding);
  * a random login token is printed at startup; open the printed URL once and it is swapped for an
    HttpOnly, SameSite=Strict cookie. Every request needs the cookie (or ?token=);
  * POSTs need a CSRF token tied to this server run, plus a same-origin Origin header when present;
  * every value shown is passed through html.escape (invoice text is untrusted); a strict
    Content-Security-Policy forbids scripts entirely;
  * PDFs are served only by item id, from the path recorded in the store, and only if that path is
    inside an allowed folder (the data directory or the test set).

Approving NEVER pays anyone. It marks the draft approved in the store and the QuickBooks boundary.
"""

from __future__ import annotations

import argparse
import getpass
import hmac
import secrets
import sys
from html import escape
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .approvals import ApprovalStore, DecisionError, Item
from .config import ROOT, check_tenant, data_dir

COOKIE = "ap_token"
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
"""


class App:
    """State shared by all request handlers of one server run."""

    def __init__(self, store: ApprovalStore, user: str, pdf_roots: list[Path], token: str | None = None):
        self.store, self.user = store, user
        self.pdf_roots = [p.resolve() for p in pdf_roots]
        self.token = token or secrets.token_urlsafe(24)
        self.csrf = secrets.token_urlsafe(24)
        self.allowed_hosts: set[str] = set()

    def token_ok(self, value: str | None) -> bool:
        return bool(value) and hmac.compare_digest(value.encode(), self.token.encode())

    def csrf_ok(self, value: str | None) -> bool:
        return bool(value) and hmac.compare_digest(value.encode(), self.csrf.encode())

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
            self.send_header("Referrer-Policy", "no-referrer")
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
            self._send(code, self._page("Error", f'<div class="msg err">{escape(msg)}</div>').encode())

        def _redirect(self, to: str, headers=None):
            self._send(303, b"", "text/plain", {"Location": to, **(headers or {})})

        def _host_ok(self) -> bool:
            return (self.headers.get("Host") or "").lower() in app.allowed_hosts

        def _authed(self, query: dict) -> bool:
            c = SimpleCookie()
            try:
                c.load(self.headers.get("Cookie") or "")
            except Exception:
                return False
            cookie = c.get(COOKIE)
            return app.token_ok(cookie.value if cookie else None) or app.token_ok((query.get("token") or [None])[0])

        def _page(self, title: str, body: str) -> str:
            return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
                    f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                    f'<title>{escape(title)}</title><style nonce="{self._nonce}">{CSS}</style></head>'
                    f'<body><header><h1>AP approvals &middot; {escape(app.store.tenant)}</h1>'
                    f'<span class="muted">signed in as {escape(app.user)} &middot; approving never pays anyone'
                    f'</span></header><main>{body}</main></body></html>')

        # ------------------------------------------------------------ routes
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            self._nonce = secrets.token_urlsafe(12)
            if not self._host_ok():
                return self._error(421, "Unexpected Host header.")
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            if not self._authed(q):
                return self._error(401, "Not signed in. Open the URL with the token printed in the terminal.")
            if "token" in q:  # swap the token in the URL for a cookie, then drop it from the address bar
                rest = {k: v for k, v in q.items() if k != "token"}
                loc = u.path + ("?" + urlencode(rest, doseq=True) if rest else "")
                return self._redirect(loc, {"Set-Cookie": f"{COOKIE}={app.token}; HttpOnly; SameSite=Strict; Path=/"})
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
            if not self._authed({}):
                return self._error(401, "Not signed in.")
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc.lower() not in app.allowed_hosts:
                return self._error(403, "Cross-origin request refused.")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0 or n > MAX_BODY:
                return self._error(413, "Request too large.")
            form = parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True)
            f = {k: v[0] for k, v in form.items()}
            if not app.csrf_ok(f.get("csrf")):
                return self._error(403, "Missing or invalid CSRF token. Reload the page and try again.")
            if u.path != "/decide":
                return self._error(404, "Not found.")
            decision = {"approve": "approved", "reject": "rejected"}.get(f.get("decision", ""))
            try:
                item_id = int(f.get("id", ""))
            except ValueError:
                return self._error(400, "Bad item id.")
            if decision is None:
                return self._error(400, "Unknown decision.")
            try:
                item = app.store.decide(item_id, decision, app.user, f.get("note", ""),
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
            return self._page("AP approvals", "".join(parts))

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
            callback = ('<label class="callback"><input type="checkbox" name="verified_callback"> '
                        'Verified by call-back to the vendor at the phone number <b>on file</b> (not one on the '
                        'invoice or email)</label>') if app.store.needs_callback(it) else ""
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
                f'<input type="hidden" name="csrf" value="{escape(app.csrf)}">'
                f'<input type="hidden" name="id" value="{it.id}">'
                f'<input type="text" name="note" maxlength="2000" placeholder="{note_ph}" aria-label="note"{req}>'
                f'{callback}'
                f'<button class="approve" name="decision" value="approve">Approve</button>'
                f'<button class="reject" name="decision" value="reject" formnovalidate>Reject</button>'
                f'</form></div>')

    return Handler


def make_server(app: App, port: int = 8787) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    real = srv.server_address[1]
    app.allowed_hosts = {f"127.0.0.1:{real}", f"localhost:{real}"}
    return srv


def main(argv=None):
    p = argparse.ArgumentParser(description="Local approval page for the AP queue.")
    p.add_argument("--tenant", required=True)
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--user", default=getpass.getuser(), help="name recorded as decided_by")
    p.add_argument("--qbo", choices=["fake", "sandbox"], default="fake",
                   help="sandbox: approving creates the Bill / Vendor Credit in the Intuit sandbox (never pays)")
    p.add_argument("--vendors", type=Path, default=ROOT / "testset" / "data" / "vendors.csv",
                   help="vendor master CSV used to map vendor ids to QuickBooks vendors (with --qbo sandbox)")
    p.add_argument("--pdf-root", type=Path, action="append", default=[],
                   help="extra folder PDFs may be served from (default: data dir and test set)")
    args = p.parse_args(argv)
    qbo = None
    if args.qbo == "sandbox":
        import csv
        from .qbo_auth import Settings, TokenStore, load_dotenv
        from .qbo_client import QBOClient, RealQuickBooks, TenantQBOConfig
        load_dotenv()
        settings = Settings.from_env(force_env="sandbox")
        client = QBOClient(settings, TokenStore(args.tenant, settings.token_dir))
        with args.vendors.open() as f:
            names = {r["vendor_id"]: r["name"] for r in csv.DictReader(f) if r["tenant_id"] == args.tenant}
        qbo = RealQuickBooks(client, TenantQBOConfig.load(args.tenant, settings.token_dir), names)
    from .rules import Policy
    store = ApprovalStore(check_tenant(args.tenant), qbo=qbo,
                          approval_limit=Policy.for_tenant(args.tenant, ROOT).approval_limit)
    app = App(store, args.user, [data_dir(), ROOT / "testset" / "data" / "invoices", *args.pdf_root])
    srv = make_server(app, args.port)
    port = srv.server_address[1]
    print(f"Approval queue for {args.tenant}: {store.path}")
    print(f"Open this URL (the token is your login for this run; don't share it):\n"
          f"  http://127.0.0.1:{port}/?token={app.token}\nCtrl-C to stop.", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
