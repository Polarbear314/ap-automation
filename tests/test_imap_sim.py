"""The local IMAP stand-in: real imaplib against it, through the normal fetch path."""

import imaplib
import socket
from email.message import EmailMessage

import pytest

from test_intake_email import KEYS, TENANT, env, pdf_bytes  # noqa: F401  (env is a fixture)

from ap import imap_sim
from ap.fetch_email import queue_history
from ap.intake_email import fetch_and_process


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def mail(mid: str, day: str, doc: str, tmp, sender="billing@harborline-supply.example"):
    m = EmailMessage()
    m["From"] = f"Billing <{sender}>"
    m["To"] = "ap@example.test"
    m["Subject"] = "Invoice"
    m["Date"] = f"{day} 09:00:00 +0000"
    m["Message-ID"] = mid
    m.set_content("Invoice attached.")
    m.add_attachment(pdf_bytes(doc), maintype="application", subtype="pdf", filename=f"{doc}.pdf")
    p = tmp / f"{mid.strip('<>').split('@')[0]}.eml"
    p.write_bytes(m.as_bytes())
    return p


@pytest.fixture
def sim(env):
    port = free_port()
    srv = imap_sim.serve(TENANT, port)
    yield port
    srv.shutdown()
    srv.server_close()


def login(port):
    imap = imaplib.IMAP4("127.0.0.1", port)
    imap.login(imap_sim.SIM_USER, imap_sim.SIM_PASSWORD)
    return imap


def test_delivery_by_day_and_fetch_through_real_imaplib(env, sim):
    tmp = env["tmp"]
    files = [mail("<a1@x>", "Mon, 30 Nov 2026", "doc_002", tmp), mail("<a2@x>", "Wed, 02 Dec 2026", "doc_004", tmp)]
    assert len(imap_sim.deliver(TENANT, files, through=imap_sim.date(2026, 12, 1))) == 1
    imap = login(sim)
    rep = fetch_and_process(imap, TENANT, env["pipe"], env["state"], gmail=False, since_days=3650,
                            log=lambda *a: None)
    assert len(rep.processed) == 1
    # the second day's mail arrives; the first is not processed again
    assert len(imap_sim.deliver(TENANT, files)) == 1
    rep = fetch_and_process(imap, TENANT, env["pipe"], env["state"], gmail=False, since_days=3650,
                            log=lambda *a: None)
    assert len(rep.processed) == 1 and rep.already_done == 1
    imap.logout()
    assert imap_sim.violations(TENANT) == []


def test_wrong_password_and_read_marking_fetch_refused(env, sim):
    with pytest.raises(imaplib.IMAP4.error):
        imaplib.IMAP4("127.0.0.1", sim).login(imap_sim.SIM_USER, "nope")
    imap_sim.deliver(TENANT, [mail("<b1@x>", "Mon, 30 Nov 2026", "doc_002", env["tmp"])])
    imap = login(sim)
    imap.select("INBOX", readonly=True)
    typ, _ = imap.uid("FETCH", b"1", "(BODY[])")  # would mark it read
    assert typ == "NO"
    assert len(imap_sim.violations(TENANT)) == 1


def test_queue_history_catches_duplicate_on_a_later_run(env):
    from ap.tenant import TenantData
    from test_intake_email import DATA
    env["pipe"].process("d1", __import__("pathlib").Path(DATA / KEYS["doc_002"]["file"]))
    td = TenantData.from_csvs(TENANT, DATA)  # a fresh run starts from the CSVs only
    before = len(td.bills)
    assert queue_history(td, env["store"]) == 1
    assert len(td.bills) == before + 1 and td.bills[-1].source == "processed"
    assert queue_history(td, env["store"]) == 0  # idempotent
