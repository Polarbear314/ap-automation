"""A local stand-in for the Gmail inbox, for rehearsals without a real mailbox.

It is a small IMAP4rev1 server on 127.0.0.1 that serves .eml files from a folder in the data directory,
so `ap.fetch_email --simulator` exercises the real intake path (IMAP login, UID SEARCH/FETCH with
BODY.PEEK, the PDF checks, the state store) without touching Gmail. Mail "arrives" when it is
delivered into the folder, so a rehearsal can replay a month of invoices day by day.

    .venv/bin/python -m ap.imap_sim deliver --tenant X --through 2026-03-07 path/to/emails/*.eml
    .venv/bin/python -m ap.imap_sim serve --tenant X            # 127.0.0.1:8793, plain IMAP, loopback only
    .venv/bin/python -m ap.fetch_email --tenant X --simulator   # in another terminal

Only what the intake uses is implemented: CAPABILITY, LOGIN, SELECT/EXAMINE, UID SEARCH [SINCE],
UID FETCH (RFC822.SIZE, BODY.PEEK[...]), UID STORE (records labels), NOOP, LOGOUT. Every FETCH that
would mark a message as read (BODY[] without PEEK, RFC822) is refused and recorded as a violation, so a
rehearsal proves the intake never changes the client's mailbox.
"""

from __future__ import annotations

import argparse
import email
import email.policy
import email.utils
import json
import re
import shutil
import socketserver
import threading
from datetime import date, datetime
from pathlib import Path

from .config import check_tenant, data_dir

SIM_HOST, SIM_PORT = "127.0.0.1", 8793
SIM_USER, SIM_PASSWORD = "ap-simulator@localhost", "ap-simulator-password"  # not a secret: loopback only


def mailbox_dir(tenant: str) -> Path:
    return data_dir() / "imap_sim" / check_tenant(tenant) / "INBOX"


def _msg_date(raw: bytes) -> date | None:
    msg = email.message_from_bytes(raw[:20000], policy=email.policy.compat32)
    try:
        return email.utils.parsedate_to_datetime(msg.get("Date")).date()
    except (TypeError, ValueError, IndexError):
        return None


def deliver(tenant: str, files: list[Path], through: date | None = None, since: date | None = None) -> list[Path]:
    """Copy .eml files into the mailbox (each once), in Date order. Only mail dated within
    [since, through] is delivered, so a rehearsal can release one day at a time."""
    box = mailbox_dir(tenant)
    box.mkdir(parents=True, exist_ok=True)
    log = box.parent / "delivered.json"
    done = set(json.loads(log.read_text())) if log.exists() else set()
    todo = []
    for f in files:
        raw = f.read_bytes()
        d = _msg_date(raw)
        key = f.name
        if key in done or d is None:
            continue
        if (through and d > through) or (since and d < since):
            continue
        todo.append((d, key, f))
    nxt = max((int(p.stem) for p in box.glob("*.eml")), default=0) + 1
    out = []
    for d, key, f in sorted(todo):
        dst = box / f"{nxt:06d}.eml"
        shutil.copyfile(f, dst)
        done.add(key)
        out.append(dst)
        nxt += 1
    log.write_text(json.dumps(sorted(done)))
    return out


class _Handler(socketserver.StreamRequestHandler):
    def send(self, line: str | bytes):
        self.wfile.write((line.encode() if isinstance(line, str) else line) + b"\r\n")

    def handle(self):
        srv: "IMAPSim" = self.server  # type: ignore[assignment]
        authed, selected = False, False
        self.send("* OK [CAPABILITY IMAP4rev1] ap simulator ready")
        while True:
            line = self.rfile.readline(65536)
            if not line:
                return
            parts = line.decode("utf-8", "replace").rstrip("\r\n").split(" ")
            if len(parts) < 2:
                self.send("* BAD missing command")
                continue
            tag, cmd, args = parts[0], parts[1].upper(), parts[2:]
            if cmd == "CAPABILITY":
                self.send("* CAPABILITY IMAP4rev1 AUTH=PLAIN")
                self.send(f"{tag} OK CAPABILITY completed")
            elif cmd == "NOOP":
                self.send(f"{tag} OK NOOP completed")
            elif cmd == "LOGOUT":
                self.send("* BYE logging out")
                self.send(f"{tag} OK LOGOUT completed")
                return
            elif cmd == "LOGIN":
                user, pw = (a.strip('"') for a in (args + ["", ""])[:2])
                if (user, pw) == (SIM_USER, SIM_PASSWORD):
                    authed = True
                    self.send(f"{tag} OK LOGIN completed")
                else:
                    self.send(f"{tag} NO [AUTHENTICATIONFAILED] invalid credentials")
            elif not authed:
                self.send(f"{tag} NO not authenticated")
            elif cmd in ("SELECT", "EXAMINE"):
                selected = True
                n = len(srv.uids())
                self.send(f"* {n} EXISTS")
                self.send("* 0 RECENT")
                self.send("* FLAGS (\\Seen)")
                self.send(f"{tag} OK [{'READ-ONLY' if cmd == 'EXAMINE' else 'READ-WRITE'}] {cmd} completed")
            elif not selected:
                self.send(f"{tag} NO no mailbox selected")
            elif cmd == "UID" and args:
                self.uid(tag, args[0].upper(), args[1:], srv)
            else:
                self.send(f"{tag} BAD unsupported command {cmd}")

    def uid(self, tag: str, sub: str, args: list[str], srv: "IMAPSim"):
        if sub == "SEARCH":
            since = None
            up = [a.upper() for a in args]
            if "SINCE" in up and up.index("SINCE") + 1 < len(args):
                since = datetime.strptime(args[up.index("SINCE") + 1].strip('"'), "%d-%b-%Y").date()
            hits = [u for u in srv.uids() if since is None or (_msg_date(srv.raw(u)) or date.max) >= since]
            self.send("* SEARCH" + "".join(f" {u}" for u in hits))
            self.send(f"{tag} OK SEARCH completed")
        elif sub == "FETCH" and len(args) >= 2:
            uid, item = args[0], " ".join(args[1:]).strip("()").upper()
            if not uid.isdigit() or int(uid) not in srv.uids():
                self.send(f"{tag} OK FETCH completed")
                return
            raw = srv.raw(int(uid))
            if item == "RFC822.SIZE":
                self.send(f"* {uid} FETCH (UID {uid} RFC822.SIZE {len(raw)})")
            elif item.startswith("BODY.PEEK[HEADER.FIELDS"):
                names = re.findall(r"[A-Z0-9-]+", item.split("(", 1)[1]) if "(" in item else []
                hdr = b"".join(l + b"\r\n" for l in raw.split(b"\r\n\r\n", 1)[0].replace(b"\r\n", b"\n").split(b"\n")
                               if l.split(b":", 1)[0].strip().decode("latin-1").upper() in names) + b"\r\n"
                self.send(f"* {uid} FETCH (UID {uid} BODY[HEADER.FIELDS ({' '.join(names)})] {{{len(hdr)}}}")
                self.wfile.write(hdr)
                self.send(")")
            elif item == "BODY.PEEK[]":
                self.send(f"* {uid} FETCH (UID {uid} BODY[] {{{len(raw)}}}")
                self.wfile.write(raw)
                self.send(")")
            else:
                srv.violation(f"FETCH {item} (would mark the message read or is not used by the intake)")
                self.send(f"{tag} NO refused: the simulator only serves BODY.PEEK fetches")
                return
            self.send(f"{tag} OK FETCH completed")
        elif sub == "STORE" and len(args) >= 3:
            srv.record_store(args[0], " ".join(args[1:]))
            self.send(f"{tag} OK STORE completed")
        else:
            self.send(f"{tag} BAD unsupported UID command {sub}")


class IMAPSim(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, tenant: str, port: int = SIM_PORT):
        self.box = mailbox_dir(tenant)
        self.box.mkdir(parents=True, exist_ok=True)
        self.journal = self.box.parent / "journal.jsonl"
        self._lock = threading.Lock()
        super().__init__((SIM_HOST, port), _Handler)

    def uids(self) -> list[int]:
        return sorted(int(p.stem) for p in self.box.glob("*.eml") if p.stem.isdigit())

    def raw(self, uid: int) -> bytes:
        return (self.box / f"{uid:06d}.eml").read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")

    def _log(self, rec: dict):
        with self._lock, self.journal.open("a") as f:
            f.write(json.dumps(dict(rec, at=datetime.now().isoformat(timespec="seconds"))) + "\n")

    def violation(self, what: str):
        self._log({"event": "violation", "what": what})

    def record_store(self, uid: str, what: str):
        self._log({"event": "store", "uid": uid, "what": what})


def serve(tenant: str, port: int = SIM_PORT) -> IMAPSim:
    """Start the server in a background thread (tests, rehearsal scripts). Call .shutdown() to stop."""
    srv = IMAPSim(tenant, port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def violations(tenant: str) -> list[dict]:
    j = mailbox_dir(tenant).parent / "journal.jsonl"
    if not j.exists():
        return []
    return [r for r in map(json.loads, j.open()) if r["event"] == "violation"]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("deliver", help="put .eml files into the simulated inbox")
    d.add_argument("--tenant", required=True)
    d.add_argument("--through", type=date.fromisoformat, help="only mail dated on or before this day")
    d.add_argument("--since", type=date.fromisoformat, help="only mail dated on or after this day")
    d.add_argument("files", nargs="+", type=Path)
    s = sub.add_parser("serve", help="run the IMAP server on 127.0.0.1")
    s.add_argument("--tenant", required=True)
    s.add_argument("--port", type=int, default=SIM_PORT)
    st = sub.add_parser("status", help="messages in the inbox and any violations")
    st.add_argument("--tenant", required=True)
    a = p.parse_args(argv)
    if a.cmd == "deliver":
        got = deliver(a.tenant, a.files, a.through, a.since)
        print(f"Delivered {len(got)} message(s) to {mailbox_dir(a.tenant)}")
    elif a.cmd == "serve":
        srv = IMAPSim(a.tenant, a.port)
        print(f"IMAP simulator for {a.tenant} on {SIM_HOST}:{a.port} (Ctrl-C to stop)")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
    else:
        n = len(list(mailbox_dir(a.tenant).glob("*.eml")))
        v = violations(a.tenant)
        print(f"{n} message(s) in the simulated inbox; {len(v)} violation(s)")
        for r in v:
            print(f"  {r['at']}  {r['what']}")


if __name__ == "__main__":
    main()
