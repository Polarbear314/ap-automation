"""Fetch PDF invoices from the project inbox and run them through the pipeline.

    .venv/bin/python -m ap.fetch_email --tenant cobalt-ridge --dry-run   # list what would be processed
    .venv/bin/python -m ap.fetch_email --tenant cobalt-ridge             # save PDFs, run pipeline, queue
    .venv/bin/python -m ap.fetch_email --tenant cobalt-ridge --label     # also add Gmail label ap-processed
    .venv/bin/python -m ap.fetch_email --tenant X --simulator --qbo simulator   # rehearsal: local inbox + books

Credentials come from AP_GMAIL_ADDRESS / AP_GMAIL_APP_PASSWORD (environment or the project's .env).
State, saved PDFs and outputs go to ~/.cache/ap_automation/ (override with AP_DATA_DIR).
"""

from __future__ import annotations

import argparse
import imaplib
import sys
from pathlib import Path

from .approvals import ApprovalStore
from .config import ROOT, check_tenant, data_dir, gmail_credentials
from .intake_email import (IMAP_HOST, MAX_ATTACHMENT_BYTES, StateStore, connect, fetch_and_process,
                           sender_domain_check)


def default_reference(tenant: str) -> Path:
    """The client's private folder (ap.onboard import) when it has a vendor master, else the demo test set."""
    from .config import client_data_dir
    private = client_data_dir(tenant)
    return private if (private / "vendors.csv").exists() else ROOT / "testset" / "data"


def queue_history(td, store) -> int:
    """Invoices already in the approval queue from earlier fetch runs count as seen, so a duplicate that
    arrives on a later day is still caught at intake (the pipeline's own memory lasts one run)."""
    from decimal import Decimal, InvalidOperation
    from .extract import from_json
    from .tenant import Bill
    have = {(b.vendor_id, b.invoice_number) for b in td.bills}
    n = 0
    for it in store.all():
        if it.doc_type not in (None, "invoice") or not it.vendor_id or not it.invoice_number or not it.total:
            continue
        if (it.vendor_id, it.invoice_number) in have:
            continue
        try:
            total = Decimal(it.total)
        except InvalidOperation:
            continue
        ex = from_json(it.extracted) if it.extracted else None
        held = it.status != "approved"
        td.bills.append(Bill(it.vendor_id, it.invoice_number, (ex.invoice_date if ex else "") or "", total,
                             "processed", lines=list(ex.line_items) if ex else None, held=held,
                             po_number=((ex.po_number if ex else "") or "").strip() or None))
        have.add((it.vendor_id, it.invoice_number))
        n += 1
    return n


def build_pipeline(tenant: str, model: str, reference: Path, no_parsers: bool = False, qbo_mode: str = "fake"):
    """The standard pipeline for live intake, with the sqlite approval store and the sender check.
    qbo_mode fake writes a local ledger; sandbox/simulator queue everything and create the bill in
    QuickBooks only when a person approves it on the approval page."""
    from .costlog import CostLog
    from .extract import OllamaLLM, PipelineExtractor
    from .pipeline import Pipeline
    from .rules import Policy
    from .qbo import FakeQuickBooks
    from .templates import TemplateStore
    from .facts import ClientFacts
    from .tenant import TenantData

    d = data_dir()
    out = d / "email" / tenant
    out.mkdir(parents=True, exist_ok=True)
    cost = CostLog(out / "cost.jsonl")
    # Vendor master / POs / bill history: test-set CSVs until the real QuickBooks client provides them.
    td = TenantData.from_csvs(tenant, reference)
    td.facts = ClientFacts.for_tenant(tenant, ROOT)
    policy = Policy.for_tenant(tenant, ROOT)
    templates = None if no_parsers else TemplateStore(d / "templates" / f"{tenant}.json")
    extractor = PipelineExtractor(OllamaLLM(model), cost, d / "cache" / "extract", templates=templates,
                                  identify=td.identify)
    if qbo_mode in ("sandbox", "simulator"):
        from .qbo_auth import Settings, TokenStore, load_dotenv
        from .qbo_client import QBOClient, RealQuickBooks, TenantQBOConfig
        load_dotenv()
        settings = Settings.from_env(force_env=qbo_mode)  # never a production company from this flag
        qbo = RealQuickBooks(QBOClient(settings, TokenStore(tenant, settings.token_dir)),
                             TenantQBOConfig.load(tenant, settings.token_dir),
                             {vid: v.name for vid, v in td.vendors.items()})
    else:
        qbo = FakeQuickBooks(out / "quickbooks_fake.jsonl")
    store = ApprovalStore(tenant, approval_limit=policy.approval_limit)
    queue_history(td, store)
    pipe = Pipeline(td, extractor, qbo, cost, out / "approvals.jsonl",
                    store=store, post_checks=[sender_domain_check], policy=policy)
    return pipe, templates


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tenant", required=True)
    p.add_argument("--dry-run", action="store_true", help="list what would be processed; change nothing")
    p.add_argument("--label", action="store_true", help=f"add the Gmail label 'ap-processed' (default off)")
    p.add_argument("--since-days", type=int, default=30, help="only look at mail from the last N days")
    p.add_argument("--max-mb", type=float, default=MAX_ATTACHMENT_BYTES / 1024 / 1024, help="attachment size cap")
    p.add_argument("--model", default="gemma4:e4b")
    p.add_argument("--reference", type=Path, default=None,
                   help="folder with vendors.csv / purchase_orders.csv / bill_history.csv "
                        "(default: the client's private folder from ap.onboard import, else testset/data)")
    p.add_argument("--qbo", choices=["fake", "sandbox", "simulator"], default="fake",
                   help="fake: local ledger. sandbox/simulator: bills are created on approval")
    p.add_argument("--simulator", action="store_true",
                   help="read the local IMAP stand-in (ap.imap_sim) instead of Gmail; no credentials needed")
    p.add_argument("--no-parsers", action="store_true")
    p.add_argument("--host", default=IMAP_HOST)
    args = p.parse_args(argv)
    tenant = check_tenant(args.tenant)
    reference = args.reference or default_reference(tenant)

    if args.simulator:
        from .imap_sim import SIM_HOST, SIM_PASSWORD, SIM_PORT, SIM_USER
        try:
            imap = imaplib.IMAP4(SIM_HOST, SIM_PORT)  # plain IMAP is allowed only to the loopback stand-in
            imap.login(SIM_USER, SIM_PASSWORD)
        except (OSError, imaplib.IMAP4.error) as e:
            sys.exit(f"IMAP simulator not reachable on {SIM_HOST}:{SIM_PORT} ({e}). "
                     f"Start it: python -m ap.imap_sim serve --tenant {tenant}")
        gmail = False
    else:
        try:
            addr, pw = gmail_credentials()
        except RuntimeError as e:
            sys.exit(str(e))
        try:
            imap = connect(addr, pw, host=args.host)
        except imaplib.IMAP4.error as e:
            sys.exit(f"IMAP login failed for {addr}: {e}")
        gmail = args.host == IMAP_HOST

    pipe, templates = (None, None) if args.dry_run else build_pipeline(tenant, args.model, reference,
                                                                       args.no_parsers, args.qbo)
    try:
        rep = fetch_and_process(imap, tenant, pipe, StateStore(), dry_run=args.dry_run, apply_label=args.label,
                                since_days=args.since_days, gmail=gmail,
                                max_attachment=int(args.max_mb * 1024 * 1024))
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    if templates is not None:
        templates.save()

    if args.dry_run:
        print(f"Dry run: {len(rep.would_process)} PDF(s) would be processed "
              f"({rep.seen} matching messages, {rep.already_done} already done).")
        for w in rep.would_process:
            print(f"  {w['date']}  {w['from']:<32} {w['filename']!r} ({w['size']:,} bytes)  subject: {w['subject']!r}")
    else:
        print(f"\nProcessed {len(rep.processed)} PDF(s); {rep.already_done} message(s) already done; "
              f"{len(rep.errors)} error(s).")
        print(f"Review the queue: python -m ap.approve_server --tenant {tenant}"
              + (f" --qbo {args.qbo}" if args.qbo != "fake" else ""))
    for s in rep.skipped:
        print(f"  skipped {s.get('filename') or s.get('uid')!r}: {s['reason']}")


if __name__ == "__main__":
    main()
