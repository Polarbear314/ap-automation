"""Email intake with a fake IMAP server. No network, no credentials, no LLM."""

from __future__ import annotations

import json
import re
import sys
from email.message import EmailMessage
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap.approvals import ApprovalStore  # noqa: E402
from ap.costlog import CostLog  # noqa: E402
from ap.extract import from_json  # noqa: E402
from ap.intake import pdf_text  # noqa: E402
from ap.intake_email import (StateStore, fetch_and_process, parse_message, safe_filename,  # noqa: E402
                             save_path, sender_domain_check, Attachment)
from ap.pipeline import Pipeline  # noqa: E402
from ap.qbo import FakeQuickBooks  # noqa: E402
from ap.tenant import TenantData  # noqa: E402

DATA = ROOT / "testset" / "data"
KEYS = {a["doc_id"]: a for a in map(json.loads, (DATA / "answer_key.jsonl").open())}
TENANT = "cobalt-ridge"


# ---------------------------------------------------------------------------- fakes
class FakeIMAP:
    """Just enough of imaplib.IMAP4_SSL: select, uid SEARCH/FETCH/STORE, logout."""

    def __init__(self, messages: list[bytes]):
        self.messages = {str(i + 1).encode(): raw for i, raw in enumerate(messages)}
        self.readonly = None
        self.stored: list[tuple] = []
        self.fetched_full: list[bytes] = []

    def select(self, mailbox, readonly=False):
        self.readonly = readonly
        return "OK", [str(len(self.messages)).encode()]

    def uid(self, cmd, *args):
        cmd = cmd.upper()
        if cmd == "SEARCH":
            return "OK", [b" ".join(self.messages)]
        if cmd == "FETCH":
            uid, item = args
            raw = self.messages[uid]
            if "RFC822.SIZE" in item:
                return "OK", [uid + b" (UID " + uid + b" RFC822.SIZE " + str(len(raw)).encode() + b")"]
            if "HEADER.FIELDS" in item:
                m = re.search(rb"^Message-ID:.*$", raw, re.M | re.I)
                return "OK", [(uid + b" (BODY[HEADER.FIELDS (MESSAGE-ID)] {n}", (m.group(0) if m else b"") + b"\r\n\r\n"), b")"]
            assert "PEEK" in item, "intake must never mark mail as read"
            self.fetched_full.append(uid)
            return "OK", [(uid + b" (BODY[] {n}", raw), b")"]
        if cmd == "STORE":
            assert not self.readonly
            self.stored.append(args)
            return "OK", [b""]
        raise AssertionError(f"unexpected IMAP command {cmd}")

    def logout(self):
        return "BYE", []


class KeyExtractor:
    """Stands in for the LLM extractor: returns the answer key's correct fields for a known document."""
    templates = None

    def __init__(self, doc_ids):
        self.by_text = {}
        for d in doc_ids:
            a = KEYS[d]
            text, _ = pdf_text(DATA / a["file"])
            self.by_text[text] = from_json(dict(a["expected"], doc_type=a["doc_type"],
                                                total=a["expected"]["printed_total"]))

    def extract(self, text, doc_id, tenant_id, text_method="text"):
        return self.by_text[text], "key:test"


def pdf_bytes(doc_id: str) -> bytes:
    return (DATA / KEYS[doc_id]["file"]).read_bytes()


def make_mail(mid: str, sender: str, attachments: list[tuple[str, str, bytes]], subject="Invoice") -> bytes:
    m = EmailMessage()
    m["From"] = f"Billing <{sender}>"
    m["To"] = "ap@example.test"
    m["Subject"] = subject
    m["Date"] = "Tue, 01 Dec 2026 10:00:00 +0000"
    if mid:
        m["Message-ID"] = mid
    m.set_content("Please find the invoice attached.")
    for name, ctype, data in attachments:
        maintype, subtype = ctype.split("/")
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return m.as_bytes()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AP_DATA_DIR", str(tmp_path / "data"))
    td = TenantData.from_csvs(TENANT, DATA)
    out = tmp_path / "data" / "out"
    store = ApprovalStore(TENANT)
    pipe = Pipeline(td, KeyExtractor(["doc_002", "doc_004"]), FakeQuickBooks(out / "qbo.jsonl"),
                    CostLog(out / "cost.jsonl"), out / "approvals.jsonl", store=store,
                    post_checks=[sender_domain_check])
    return {"pipe": pipe, "store": store, "state": StateStore(), "tmp": tmp_path, "out": out}


def mixed_inbox():
    return [
        make_mail("<m1@harborline-supply.example>", "billing@harborline-supply.example",
                  [("HOS-00584.pdf", "application/pdf", pdf_bytes("doc_002")),
                   ("notes.txt", "text/plain", b"hello"),
                   ("invoice.zip", "application/zip", b"PK\x03\x04fake")]),
        # Kestrel invoice sent from a look-alike domain, with a path-traversal filename
        make_mail("<m2@evil.example>", "ar@kestrel-it.example.evil.example",
                  [("../../../../etc/passwd/..\\..\\evil.pdf", "application/pdf", pdf_bytes("doc_004"))]),
        # an exe pretending to be a PDF by name and type
        make_mail("<m3@x.example>", "someone@x.example",
                  [("invoice.pdf", "application/pdf", b"MZ\x90\x00 not a pdf")]),
    ]


# ---------------------------------------------------------------------------- tests
def test_fetch_processes_pdfs_and_rejects_the_rest(env):
    imap = FakeIMAP(mixed_inbox())
    rep = fetch_and_process(imap, TENANT, env["pipe"], env["state"], log=lambda *a: None)
    assert imap.readonly is True  # no label requested -> read-only mailbox
    assert len(rep.processed) == 2
    reasons = " | ".join(s["reason"] for s in rep.skipped)
    assert "text/plain" in reasons and "application/zip" in reasons and "%PDF-" in reasons

    inbox = (env["tmp"] / "data" / "inbox").resolve()
    for p in rep.processed:
        path = Path(p["path"]).resolve()
        assert path.is_relative_to(inbox / TENANT / "2026-12-01")
        assert path.read_bytes().startswith(b"%PDF-")
        assert ".." not in path.name and "/" not in path.name and "\\" not in path.name

    items = env["store"].all()
    assert len(items) == 2
    assert {i.sender for i in items} == {"billing@harborline-supply.example", "ar@kestrel-it.example.evil.example"}
    assert all(i.pdf_path and Path(i.pdf_path).exists() for i in items)


def test_sender_domain_mismatch_is_a_warning(env):
    rep = fetch_and_process(FakeIMAP(mixed_inbox()), TENANT, env["pipe"], env["state"], log=lambda *a: None)
    by_from = {p["from"]: p for p in rep.processed}
    good = by_from["billing@harborline-supply.example"]
    bad = by_from["ar@kestrel-it.example.evil.example"]
    assert "SENDER_DOMAIN_MISMATCH" not in good["flags"]
    assert "SENDER_DOMAIN_MISMATCH" in bad["flags"]
    item = next(i for i in env["store"].all() if i.sender == "ar@kestrel-it.example.evil.example")
    flag = next(f for f in item.flags if f["code"] == "SENDER_DOMAIN_MISMATCH")
    assert flag["blocking"] is False and "kestrel-it.example" in flag["reason"]
    # non-blocking: on its own it does not turn a clean draft into a hold
    assert bad["action"] == ("hold" if any(f["blocking"] for f in item.flags) else "draft_bill")


def test_rerun_does_not_double_process(env):
    msgs = mixed_inbox()
    fetch_and_process(FakeIMAP(msgs), TENANT, env["pipe"], env["state"], log=lambda *a: None)
    imap2 = FakeIMAP(msgs)
    rep2 = fetch_and_process(imap2, TENANT, env["pipe"], env["state"], log=lambda *a: None)
    assert rep2.processed == [] and rep2.already_done == 3
    assert imap2.fetched_full == []  # dedupe happens on the Message-ID header, before downloading bodies
    assert len(env["store"].all()) == 2


def test_dry_run_changes_nothing(env):
    rep = fetch_and_process(FakeIMAP(mixed_inbox()), TENANT, None, env["state"], dry_run=True, log=lambda *a: None)
    assert len(rep.would_process) == 2 and rep.processed == []
    assert env["state"].attachments(TENANT) == []
    assert not (env["tmp"] / "data" / "inbox").exists()
    assert env["store"].all() == []


def test_oversized_attachment_and_message(env):
    big = b"%PDF-1.4\n" + b"0" * 3000
    msgs = [make_mail("<big@x.example>", "a@x.example", [("big.pdf", "application/pdf", big)])]
    rep = fetch_and_process(FakeIMAP(msgs), TENANT, env["pipe"], env["state"], max_attachment=1000,
                            log=lambda *a: None)
    assert rep.processed == [] and "too large" in rep.skipped[0]["reason"]
    rep = fetch_and_process(FakeIMAP([make_mail("<big2@x.example>", "a@x.example",
                                                [("big.pdf", "application/pdf", big)])]),
                            TENANT, env["pipe"], env["state"], max_message=500, log=lambda *a: None)
    assert rep.processed == [] and "message too large" in rep.skipped[0]["reason"]


def test_label_only_when_asked(env):
    imap = FakeIMAP(mixed_inbox()[:1])
    fetch_and_process(imap, TENANT, env["pipe"], env["state"], apply_label=True, log=lambda *a: None)
    assert imap.readonly is False
    assert imap.stored and imap.stored[0][1] == "+X-GM-LABELS" and "ap-processed" in imap.stored[0][2]


def test_octet_stream_pdf_accepted_and_missing_message_id(env):
    raw = make_mail("", "billing@harborline-supply.example",
                    [("scan.PDF", "application/octet-stream", pdf_bytes("doc_002"))])
    pm = parse_message(raw)
    assert len(pm.pdfs) == 1 and pm.meta.message_id.startswith("<sha256:")


@pytest.mark.parametrize("name,expect", [
    ("../../etc/passwd", "passwd.pdf"),
    ("..\\..\\windows\\evil.pdf", "evil.pdf"),
    ("/abs/path/inv.pdf", "inv.pdf"),
    ("....pdf", "pdf.pdf"),
    ("...", "attachment.pdf"),
    ("in<script>v.pdf", "in_script_v.pdf"),
    ("", "attachment.pdf"),
    ("rechnung-ü.pdf", "rechnung-u.pdf"),
])
def test_safe_filename(name, expect):
    assert safe_filename(name) == expect


def test_save_path_stays_inside(tmp_path):
    a = Attachment(1, "x", safe_filename("../../x.pdf"), "application/pdf", b"%PDF-")
    p = save_path(tmp_path, TENANT, "../../etc", "<id>", a)  # bad date falls back to today
    assert p.is_relative_to(tmp_path.resolve())
    with pytest.raises(ValueError):
        save_path(tmp_path, "../evil", "2026-12-01", "<id>", a)
