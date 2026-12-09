"""Approver accounts for the approval page: one account per person, so "two different approvers" means two
different people.

    .venv/bin/python -m ap.auth --tenant cobalt-ridge add-user dana --role approver
    .venv/bin/python -m ap.auth --tenant cobalt-ridge list
    .venv/bin/python -m ap.auth --tenant cobalt-ridge reset-password dana   # also: reset-totp, disable, enable, unlock
    .venv/bin/python -m ap.auth --tenant cobalt-ridge audit

Per tenant, in <data dir>/auth/<tenant>.sqlite (outside the repo and OneDrive, file mode 600):
- passwords: scrypt (n=2**14, r=8, p=1) with a random salt; at least 12 characters, not a common password,
  not containing the user name;
- second factor: a TOTP authenticator code (RFC 6238, 30 s, 6 digits, one step of clock drift allowed); a code
  can't be used twice;
- lockout: 5 failed sign-ins lock the account for 15 minutes;
- sessions: random 256-bit id in an HttpOnly cookie, only its SHA-256 stored; 30 minutes idle, 12 hours at
  most; a CSRF token per session;
- roles: viewer (read only), approver (approve / reject), admin (approver; reserved for account management);
- audit: every sign-in, failure, lockout, sign-out and account change is recorded.

Accounts are managed only here, on the command line of the machine that holds the data, never on the web page.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import os
import secrets
import sqlite3
import struct
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from .config import check_tenant, data_dir

ROLES = ("viewer", "approver", "admin")
DECIDE_ROLES = ("approver", "admin")
MAX_FAILS = 5
LOCK_SECONDS = 15 * 60
IDLE_SECONDS = 30 * 60
MAX_SESSION_SECONDS = 12 * 3600
MIN_PASSWORD = 12
_SCRYPT = dict(n=2 ** 14, r=8, p=1, dklen=32)
_COMMON = {"password", "password1", "password123", "123456789012", "qwertyuiop12", "letmein12345",
           "welcome12345", "administrator", "changeme1234", "iloveyou1234", "passw0rd1234", "1234567890ab"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    name         TEXT PRIMARY KEY,
    role         TEXT NOT NULL,
    pw_hash      TEXT NOT NULL,
    totp_secret  TEXT NOT NULL,
    totp_last    INTEGER NOT NULL DEFAULT 0,   -- last accepted time step (no code reuse)
    active       INTEGER NOT NULL DEFAULT 1,
    failed       INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    sid_hash   TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    csrf       TEXT NOT NULL,
    created    REAL NOT NULL,
    last_seen  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT NOT NULL,
    name   TEXT,
    event  TEXT NOT NULL,
    detail TEXT
);
"""


class AuthError(ValueError):
    pass


@dataclass
class Session:
    name: str
    role: str
    csrf: str

    @property
    def can_decide(self) -> bool:
        return self.role in DECIDE_ROLES


# ---------------------------------------------------------------- primitives
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${salt.hex()}${dk.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, dk = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(bytes.fromhex(dk)))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), dk)


def password_problem(pw: str, name: str) -> str | None:
    if len(pw) < MIN_PASSWORD:
        return f"use at least {MIN_PASSWORD} characters"
    if pw.casefold() in _COMMON or len(set(pw)) < 5:
        return "that password is too common or too simple"
    if name and name.casefold() in pw.casefold():
        return "the password must not contain the user name"
    return None


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    return f"{(struct.unpack('>I', mac[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_now(secret: str, t: float | None = None) -> str:
    return totp(secret, int((t if t is not None else time.time()) // 30))


def otpauth_uri(secret: str, name: str, tenant: str) -> str:
    label = quote(f"AP approvals ({tenant}):{name}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote('AP approvals')}&digits=6&period=30"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sid_hash(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


_DUMMY = hash_password("unknown-user-placeholder")


# ---------------------------------------------------------------- store
class UserStore:
    def __init__(self, tenant: str, path: Path | None = None, clock=time.time):
        self.tenant = check_tenant(tenant)
        self.path = Path(path) if path else data_dir() / "auth" / f"{self.tenant}.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        new = not self.path.exists()
        with self._db() as db:
            db.executescript(SCHEMA)
        if new:
            os.chmod(self.path, 0o600)

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def _audit(self, db, name: str | None, event: str, detail: str = "") -> None:
        db.execute("INSERT INTO audit(ts, name, event, detail) VALUES (?,?,?,?)", (_now(), name, event, detail))

    # ------------------------------------------------------------ accounts (command line only)
    def add_user(self, name: str, password: str, role: str = "approver") -> str:
        name = name.strip()
        if not name or len(name) > 64 or not name.replace(".", "").replace("-", "").replace("_", "").isalnum():
            raise AuthError("user names are letters, digits, dot, dash or underscore")
        if role not in ROLES:
            raise AuthError(f"role must be one of {ROLES}")
        why = password_problem(password, name)
        if why:
            raise AuthError(why)
        secret = new_totp_secret()
        with self._db() as db:
            if db.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
                raise AuthError(f"user {name!r} already exists")
            db.execute("INSERT INTO users(name, role, pw_hash, totp_secret, created_at) VALUES (?,?,?,?,?)",
                       (name, role, hash_password(password), secret, _now()))
            self._audit(db, name, "user_added", role)
        return secret

    def set_password(self, name: str, password: str) -> None:
        why = password_problem(password, name)
        if why:
            raise AuthError(why)
        with self._db() as db:
            self._need(db, name)
            db.execute("UPDATE users SET pw_hash=?, failed=0, locked_until=0 WHERE name=?",
                       (hash_password(password), name))
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
            self._audit(db, name, "password_reset")

    def reset_totp(self, name: str) -> str:
        secret = new_totp_secret()
        with self._db() as db:
            self._need(db, name)
            db.execute("UPDATE users SET totp_secret=?, totp_last=0 WHERE name=?", (secret, name))
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
            self._audit(db, name, "totp_reset")
        return secret

    def set_active(self, name: str, active: bool) -> None:
        with self._db() as db:
            self._need(db, name)
            db.execute("UPDATE users SET active=? WHERE name=?", (1 if active else 0, name))
            if not active:
                db.execute("DELETE FROM sessions WHERE name=?", (name,))
            self._audit(db, name, "enabled" if active else "disabled")

    def unlock(self, name: str) -> None:
        with self._db() as db:
            self._need(db, name)
            db.execute("UPDATE users SET failed=0, locked_until=0 WHERE name=?", (name,))
            self._audit(db, name, "unlocked")

    def users(self) -> list[dict]:
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT name, role, active, failed, locked_until, created_at FROM users ORDER BY name")]

    def audit_log(self, limit: int = 50) -> list[dict]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))]

    def _need(self, db, name: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
        if not row:
            raise AuthError(f"no user {name!r}")
        return row

    # ------------------------------------------------------------ sign-in
    def login(self, name: str, password: str, code: str) -> str:
        """Returns a new session id. Raises AuthError with a deliberately vague message on any failure.
        Failures are committed before raising (a rolled-back transaction would forget them)."""
        err = self._login(name, password, code)
        if isinstance(err, AuthError):
            raise err
        return err

    def _login(self, name: str, password: str, code: str):
        vague = AuthError("Sign-in failed. Check your user name, password and authenticator code.")
        now = self.clock()
        with self._db() as db:
            row = db.execute("SELECT * FROM users WHERE name=?", (name.strip(),)).fetchone()
            if row is None:
                check_password(password, _DUMMY)  # same work as a real check
                self._audit(db, name[:64], "login_failed", "unknown user")
                return vague
            if not row["active"]:
                self._audit(db, row["name"], "login_failed", "disabled")
                return vague
            if row["locked_until"] > now:
                self._audit(db, row["name"], "login_failed", "locked")
                return AuthError("This account is locked after repeated failed sign-ins. Try again later or ask "
                                 "an administrator to unlock it.")
            step = int(now // 30)
            code = "".join(c for c in code if c.isdigit())
            ok_pw = check_password(password, row["pw_hash"])
            good_step = next((s for s in (step, step - 1, step + 1)
                              if hmac.compare_digest(totp(row["totp_secret"], s), code)), None)
            if not ok_pw or good_step is None or good_step <= row["totp_last"]:
                failed = row["failed"] + 1
                locked = now + LOCK_SECONDS if failed >= MAX_FAILS else 0
                db.execute("UPDATE users SET failed=?, locked_until=? WHERE name=?",
                           (0 if locked else failed, locked, row["name"]))
                why = "password" if not ok_pw else ("code reused" if good_step is not None else "code")
                self._audit(db, row["name"], "locked" if locked else "login_failed", why)
                return vague
            sid = secrets.token_urlsafe(32)
            db.execute("UPDATE users SET failed=0, locked_until=0, totp_last=? WHERE name=?", (good_step, row["name"]))
            db.execute("DELETE FROM sessions WHERE last_seen < ? OR created < ?",
                       (now - IDLE_SECONDS, now - MAX_SESSION_SECONDS))
            db.execute("INSERT INTO sessions(sid_hash, name, csrf, created, last_seen) VALUES (?,?,?,?,?)",
                       (_sid_hash(sid), row["name"], secrets.token_urlsafe(24), now, now))
            self._audit(db, row["name"], "login")
        return sid

    def session(self, sid: str | None) -> Session | None:
        if not sid:
            return None
        now = self.clock()
        with self._db() as db:
            r = db.execute("SELECT s.*, u.role, u.active FROM sessions s JOIN users u ON u.name = s.name "
                           "WHERE s.sid_hash=?", (_sid_hash(sid),)).fetchone()
            if r is None:
                return None
            if not r["active"] or r["last_seen"] < now - IDLE_SECONDS or r["created"] < now - MAX_SESSION_SECONDS:
                db.execute("DELETE FROM sessions WHERE sid_hash=?", (r["sid_hash"],))
                return None
            db.execute("UPDATE sessions SET last_seen=? WHERE sid_hash=?", (now, r["sid_hash"]))
            return Session(r["name"], r["role"], r["csrf"])

    def logout(self, sid: str | None) -> None:
        if not sid:
            return
        with self._db() as db:
            r = db.execute("SELECT name FROM sessions WHERE sid_hash=?", (_sid_hash(sid),)).fetchone()
            db.execute("DELETE FROM sessions WHERE sid_hash=?", (_sid_hash(sid),))
            if r:
                self._audit(db, r["name"], "logout")


# ---------------------------------------------------------------- command line
def _ask_password(name: str, from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\n")
    while True:
        a = getpass.getpass(f"New password for {name}: ")
        b = getpass.getpass("Repeat it: ")
        if a != b:
            print("They don't match; try again.")
            continue
        why = password_problem(a, name)
        if why:
            print(f"Not accepted: {why}.")
            continue
        return a


def _show_secret(secret: str, name: str, tenant: str) -> None:
    print(f"\nAuthenticator setup for {name} (shown once; give it to {name} privately):")
    print(f"  secret: {secret}")
    print(f"  or add this link in the authenticator app: {otpauth_uri(secret, name, tenant)}\n")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Manage approver accounts for the approval page.")
    p.add_argument("--tenant", required=True)
    p.add_argument("--password-stdin", action="store_true", help="read the password from stdin (for scripts)")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add-user")
    a.add_argument("name")
    a.add_argument("--role", choices=ROLES, default="approver")
    for c in ("reset-password", "reset-totp", "disable", "enable", "unlock"):
        sub.add_parser(c).add_argument("name")
    sub.add_parser("list")
    sub.add_parser("audit")
    args = p.parse_args(argv)
    st = UserStore(args.tenant)
    try:
        if args.cmd == "add-user":
            secret = st.add_user(args.name, _ask_password(args.name, args.password_stdin), args.role)
            print(f"Added {args.name} ({args.role}).")
            _show_secret(secret, args.name, args.tenant)
        elif args.cmd == "reset-password":
            st.set_password(args.name, _ask_password(args.name, args.password_stdin))
            print("Password changed; existing sessions signed out.")
        elif args.cmd == "reset-totp":
            _show_secret(st.reset_totp(args.name), args.name, args.tenant)
        elif args.cmd in ("disable", "enable"):
            st.set_active(args.name, args.cmd == "enable")
            print(f"{args.name} {args.cmd}d.")
        elif args.cmd == "unlock":
            st.unlock(args.name)
            print(f"{args.name} unlocked.")
        elif args.cmd == "list":
            for u in st.users():
                state = "disabled" if not u["active"] else ("locked" if u["locked_until"] > time.time() else "active")
                print(f"{u['name']:20} {u['role']:9} {state:9} since {u['created_at']}")
        elif args.cmd == "audit":
            for e in reversed(st.audit_log(100)):
                print(f"{e['ts']}  {e['name'] or '-':20} {e['event']:14} {e['detail'] or ''}")
    except AuthError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
