"""Email intake: pull PDF invoices from an IMAP inbox (Gmail with an App Password) into the pipeline.

Everything in an email is untrusted: headers, filenames and attachment bytes. So:
  * only PDF attachments are kept (application/pdf, or a .pdf name with a generic type), and the bytes
    must start with the PDF magic "%PDF-"; anything else (zip, exe, html, images...) is ignored;
  * each attachment is capped (20 MB by default) and whole messages above a cap are skipped unread;
  * filenames are reduced to a safe ASCII slug and the final path is checked to stay inside the inbox
    folder, so "../../x" or absolute paths cannot escape;
  * mail is never deleted, moved or marked read (BODY.PEEK). An optional Gmail label can be added.

Processed messages are tracked by Message-ID in a sqlite state store in the data directory
(outside OneDrive), so reruns never process the same message twice.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import imaplib
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .config import check_tenant, data_dir
from .models import Extracted, Flag
from .tenant import TenantData

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_MESSAGE_BYTES = 60 * 1024 * 1024
PROCESSED_LABEL = "ap-processed"
GENERIC_TYPES = {"application/octet-stream", "application/x-pdf", "application/acrobat", "binary/octet-stream"}

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    tenant_id    TEXT NOT NULL,
    message_id   TEXT NOT NULL,
    from_addr    TEXT,
    subject      TEXT,
    date         TEXT,
    status       TEXT NOT NULL,      -- done | no_pdf | error
    detail       TEXT,
    processed_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, message_id)
);
CREATE TABLE IF NOT EXISTS attachments (
    tenant_id    TEXT NOT NULL,
    message_id   TEXT NOT NULL,
    part_index   INTEGER NOT NULL,
    filename     TEXT,               -- original (untrusted) name, for reference only
    path         TEXT,
    sha256       TEXT,
    size         INTEGER,
    doc_id       TEXT,
    status       TEXT NOT NULL,      -- done | skipped | error
    detail       TEXT,
    action       TEXT,
    flags        TEXT,
    PRIMARY KEY (tenant_id, message_id, part_index)
);
"""


# ---------------------------------------------------------------------------- state store
class StateStore:
    def __init__(self, path: Path | None = None):
        self.path = path or data_dir() / "email_state.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(STATE_SCHEMA)

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def message_status(self, tenant: str, message_id: str) -> str | None:
        with self._db() as db:
            r = db.execute("SELECT status FROM messages WHERE tenant_id=? AND message_id=?",
                           (tenant, message_id)).fetchone()
        return r["status"] if r else None

    def is_done(self, tenant: str, message_id: str) -> bool:
        return self.message_status(tenant, message_id) in ("done", "no_pdf")

    def attachment_done(self, tenant: str, message_id: str, idx: int) -> bool:
        with self._db() as db:
            r = db.execute("SELECT status FROM attachments WHERE tenant_id=? AND message_id=? AND part_index=?",
                           (tenant, message_id, idx)).fetchone()
        return bool(r) and r["status"] in ("done", "skipped")

    def record_attachment(self, tenant: str, message_id: str, idx: int, **kw):
        cols = ["filename", "path", "sha256", "size", "doc_id", "status", "detail", "action", "flags"]
        vals = [kw.get(c) for c in cols]
        with self._db() as db:
            db.execute(f"INSERT OR REPLACE INTO attachments (tenant_id, message_id, part_index, {', '.join(cols)}) "
                       f"VALUES (?,?,?,{','.join('?' * len(cols))})", (tenant, message_id, idx, *vals))

    def record_message(self, tenant: str, m: "MailMeta", status: str, detail: str = ""):
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?)",
                       (tenant, m.message_id, m.from_addr, m.subject, m.date, status, detail[:500], _now()))

    def attachments(self, tenant: str) -> list[dict]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM attachments WHERE tenant_id=? ORDER BY rowid",
                                                (tenant,)).fetchall()]


# ---------------------------------------------------------------------------- parsing (pure functions)
@dataclass
class MailMeta:
    message_id: str
    from_addr: str
    from_domain: str
    subject: str
    date: str  # ISO date YYYY-MM-DD

    def as_meta(self) -> dict:
        return {"source": "email", "from": self.from_addr, "from_domain": self.from_domain,
                "subject": self.subject, "date": self.date, "message_id": self.message_id}


@dataclass
class Attachment:
    index: int
    filename: str          # original name (untrusted, display/reference only)
    safe_name: str
    content_type: str
    data: bytes | None     # None when rejected
    reason: str = ""       # why it was rejected (empty when accepted)

    @property
    def ok(self) -> bool:
        return self.data is not None and not self.reason


@dataclass
class ParsedMail:
    meta: MailMeta
    attachments: list[Attachment] = field(default_factory=list)

    @property
    def pdfs(self) -> list[Attachment]:
        return [a for a in self.attachments if a.ok]


def _clean_header(v, limit: int = 300) -> str:
    s = str(v or "")
    s = "".join(ch for ch in s if ch.isprintable())  # drops CR/LF and control characters
    return s.strip()[:limit]


def parse_meta(msg, raw: bytes) -> MailMeta:
    mid = _clean_header(msg.get("Message-ID"), 500)
    if not mid:  # no Message-ID: derive a stable one from the content so dedupe still works
        mid = "<sha256:" + hashlib.sha256(raw).hexdigest()[:32] + "@local>"
    _, addr = email.utils.parseaddr(_clean_header(msg.get("From")))
    addr = addr.lower() if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", addr or "") else ""
    dom = addr.rsplit("@", 1)[-1] if addr else ""
    try:
        d = email.utils.parsedate_to_datetime(_clean_header(msg.get("Date"))).date().isoformat()
    except (TypeError, ValueError, IndexError):
        d = date.today().isoformat()
    return MailMeta(mid, addr, dom, _clean_header(msg.get("Subject")), d)


def safe_filename(name: str, fallback: str = "attachment") -> str:
    """Reduce an untrusted filename to [A-Za-z0-9._-], no leading dots, ending in .pdf, <= 100 chars."""
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    s = s.replace("\\", "/").split("/")[-1]           # drop any directory part
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s)
    s = re.sub(r"\.{2,}", ".", s).strip("._-")
    stem = s[:-4] if s.lower().endswith(".pdf") else s
    stem = stem.strip("._-")[:90] or fallback
    return stem + ".pdf"


def parse_message(raw: bytes, max_attachment: int = MAX_ATTACHMENT_BYTES) -> ParsedMail:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    pm = ParsedMail(parse_meta(msg, raw))
    idx = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        fname = part.get_filename()
        disp = part.get_content_disposition()
        if not fname and disp != "attachment":
            continue  # body text / inline content, not an attachment
        idx += 1
        ctype = part.get_content_type().lower()
        fname_c = _clean_header(fname or "", 255)
        safe = safe_filename(fname_c)
        att = Attachment(idx, fname_c, safe, ctype, None)
        pm.attachments.append(att)
        is_pdf_type = ctype == "application/pdf"
        is_pdf_name = fname_c.lower().endswith(".pdf")
        if not (is_pdf_type or (is_pdf_name and ctype in GENERIC_TYPES)):
            att.reason = f"not a PDF ({ctype})"
            continue
        payload = part.get_payload(decode=True) or b""
        if len(payload) > max_attachment:
            att.reason = f"too large ({len(payload)} bytes > {max_attachment})"
            continue
        if not payload.startswith(b"%PDF-"):
            att.reason = "content is not a PDF (missing %PDF- header)"
            continue
        att.data = payload
    return pm


def save_path(base: Path, tenant: str, day: str, message_id: str, att: Attachment) -> Path:
    """inbox/<tenant>/<date>/<hash>_<safe-name>.pdf, guaranteed to stay inside base."""
    check_tenant(tenant)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        day = date.today().isoformat()
    tag = hashlib.sha256(f"{message_id}|{att.index}".encode()).hexdigest()[:10]
    p = (base / tenant / day / f"{tag}_{att.safe_name}").resolve()
    p.relative_to(base.resolve())  # raises ValueError on any escape
    return p


# ---------------------------------------------------------------------------- sender check hook
def sender_domain_check(ex: Extracted, vendor_id: str | None, td: TenantData, meta: dict) -> list[Flag]:
    """Pipeline post-check: warn (non-blocking) when the email sender's domain differs from the
    matched vendor's email domain in the vendor master. No sender or no matched vendor -> no flag."""
    sender = (meta or {}).get("from") or ""
    if not sender or not vendor_id or vendor_id not in td.vendors:
        return []
    v = td.vendors[vendor_id]
    if not v.email or "@" not in v.email:
        return []
    want = v.email.rsplit("@", 1)[-1].lower()
    got = sender.rsplit("@", 1)[-1].lower()
    if got == want or got.endswith("." + want):
        return []
    return [Flag("SENDER_DOMAIN_MISMATCH",
                 f"Emailed from {sender}, but {v.name}'s email on file is at {want}.", blocking=False)]


# ---------------------------------------------------------------------------- IMAP fetch
def connect(address: str, app_password: str, host: str = IMAP_HOST, port: int = IMAP_PORT) -> imaplib.IMAP4_SSL:
    imap = imaplib.IMAP4_SSL(host, port)
    imap.login(address, app_password)
    return imap


def _search(imap, since_days: int, gmail: bool) -> list[bytes]:
    since = (date.today() - timedelta(days=since_days)).strftime("%d-%b-%Y")
    if gmail:
        typ, data = imap.uid("SEARCH", "X-GM-RAW", '"has:attachment filename:pdf"', "SINCE", since)
    else:
        typ, data = imap.uid("SEARCH", None, "SINCE", since)
    if typ != "OK" or not data or not data[0]:
        return []
    return data[0].split()


def _fetch_part(imap, uid: bytes, item: str) -> bytes | None:
    typ, data = imap.uid("FETCH", uid, f"({item})")
    if typ != "OK" or not data:
        return None
    for d in data:
        if isinstance(d, tuple) and len(d) >= 2:
            return d[1]
    return None


def _fetch_size(imap, uid: bytes) -> int:
    typ, data = imap.uid("FETCH", uid, "(RFC822.SIZE)")
    if typ == "OK" and data and data[0]:
        line = data[0] if isinstance(data[0], bytes) else data[0][0]
        m = re.search(rb"RFC822\.SIZE (\d+)", line)
        if m:
            return int(m.group(1))
    return 0


def _header_message_id(imap, uid: bytes) -> str:
    hdr = _fetch_part(imap, uid, "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]") or b""
    msg = email.message_from_bytes(hdr, policy=email.policy.default)
    return _clean_header(msg.get("Message-ID"), 500)


@dataclass
class FetchReport:
    seen: int = 0
    already_done: int = 0
    processed: list[dict] = field(default_factory=list)   # one per PDF run through the pipeline
    skipped: list[dict] = field(default_factory=list)     # rejected attachments / messages
    errors: list[dict] = field(default_factory=list)
    would_process: list[dict] = field(default_factory=list)  # dry run


def fetch_and_process(imap, tenant: str, pipeline, state: StateStore, *, inbox_dir: Path | None = None,
                      dry_run: bool = False, apply_label: bool = False, since_days: int = 30,
                      gmail: bool = True, max_attachment: int = MAX_ATTACHMENT_BYTES,
                      max_message: int = MAX_MESSAGE_BYTES, log=print) -> FetchReport:
    """Find unprocessed messages with PDF attachments, save the PDFs and run each through the pipeline.

    `imap` is a logged-in imaplib client (or a stub in tests). `pipeline` needs a
    process(doc_id, path, meta=..., source_key=...) method; it may be None for a dry run.
    """
    check_tenant(tenant)
    base = (inbox_dir or data_dir() / "inbox")
    rep = FetchReport()
    typ, _ = imap.select("INBOX", readonly=not (apply_label and not dry_run))
    if typ != "OK":
        raise RuntimeError("could not open INBOX")
    for uid in _search(imap, since_days, gmail):
        rep.seen += 1
        mid = _header_message_id(imap, uid)
        if mid and state.is_done(tenant, mid):
            rep.already_done += 1
            continue
        size = _fetch_size(imap, uid)
        if size > max_message:
            rep.skipped.append({"uid": uid.decode(), "message_id": mid, "reason": f"message too large ({size} bytes)"})
            log(f"skip uid {uid.decode()}: message too large ({size} bytes)")
            continue
        raw = _fetch_part(imap, uid, "BODY.PEEK[]")
        if raw is None:
            rep.errors.append({"uid": uid.decode(), "reason": "fetch failed"})
            continue
        pm = parse_message(raw, max_attachment)
        m = pm.meta
        if state.is_done(tenant, m.message_id):  # header-less Message-ID derived from content
            rep.already_done += 1
            continue
        for a in pm.attachments:
            if not a.ok:
                rep.skipped.append({"message_id": m.message_id, "filename": a.filename, "reason": a.reason})
        if dry_run:
            for a in pm.pdfs:
                if not state.attachment_done(tenant, m.message_id, a.index):
                    rep.would_process.append({"from": m.from_addr, "subject": m.subject, "date": m.date,
                                              "filename": a.filename, "size": len(a.data)})
            continue
        if not pm.pdfs:
            for a in pm.attachments:
                state.record_attachment(tenant, m.message_id, a.index, filename=a.filename, status="skipped",
                                        detail=a.reason)
            state.record_message(tenant, m, "no_pdf")
            continue
        failed = False
        for a in pm.attachments:
            if state.attachment_done(tenant, m.message_id, a.index):
                continue
            if not a.ok:
                state.record_attachment(tenant, m.message_id, a.index, filename=a.filename, status="skipped",
                                        detail=a.reason)
                continue
            path = save_path(base, tenant, m.date, m.message_id, a)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(a.data)
            sha = hashlib.sha256(a.data).hexdigest()
            doc_id = f"email-{hashlib.sha256(f'{m.message_id}|{a.index}'.encode()).hexdigest()[:12]}"
            try:
                r = pipeline.process(doc_id, path, meta=dict(m.as_meta(), filename=a.filename),
                                     source_key=f"email:{tenant}:{m.message_id}:{a.index}")
            except Exception as e:  # keep going; the attachment is retried on the next run
                failed = True
                state.record_attachment(tenant, m.message_id, a.index, filename=a.filename, path=str(path),
                                        sha256=sha, size=len(a.data), doc_id=doc_id, status="error",
                                        detail=f"{type(e).__name__}: {e}"[:500])
                rep.errors.append({"message_id": m.message_id, "filename": a.filename, "reason": str(e)[:200]})
                log(f"error on {a.safe_name}: {type(e).__name__}: {e}")
                continue
            codes = [f.code for f in r.flags]
            state.record_attachment(tenant, m.message_id, a.index, filename=a.filename, path=str(path),
                                    sha256=sha, size=len(a.data), doc_id=doc_id, status="done",
                                    action=r.action, flags=",".join(codes))
            rep.processed.append({"doc_id": doc_id, "from": m.from_addr, "filename": a.filename,
                                  "path": str(path), "action": r.action, "flags": codes})
            log(f"{doc_id} {m.from_addr:<30} {r.action:<20} {','.join(codes) or '-'}")
        state.record_message(tenant, m, "error" if failed else "done")
        if apply_label and not failed:
            imap.uid("STORE", uid, "+X-GM-LABELS", f"({PROCESSED_LABEL})")
    return rep


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
