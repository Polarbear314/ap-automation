"""Fetch PDF invoices from the project inbox and run them through the pipeline.

    .venv/bin/python -m ap.fetch_email --tenant cobalt-ridge --dry-run   # list what would be processed
    .venv/bin/python -m ap.fetch_email --tenant cobalt-ridge             # save PDFs, run pipeline, queue
    .venv/bin/python -m ap.fetch_email --tenant cobalt-ridge --label     # also add Gmail label ap-processed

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


def build_pipeline(tenant: str, model: str, reference: Path, no_parsers: bool = False):
    """The standard pipeline for live intake, with the sqlite approval store and the sender check."""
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
    templates = None if no_parsers else TemplateStore(d / "templates" / f"{tenant}.json")
    extractor = PipelineExtractor(OllamaLLM(model), cost, d / "cache" / "extract", templates=templates,
                                  identify=td.identify)
    policy = Policy.for_tenant(tenant, ROOT)
    pipe = Pipeline(td, extractor, FakeQuickBooks(out / "quickbooks_fake.jsonl"), cost, out / "approvals.jsonl",
                    store=ApprovalStore(tenant, approval_limit=policy.approval_limit), post_checks=[sender_domain_check],
                    policy=policy)
    return pipe, templates


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tenant", required=True)
    p.add_argument("--dry-run", action="store_true", help="list what would be processed; change nothing")
    p.add_argument("--label", action="store_true", help=f"add the Gmail label 'ap-processed' (default off)")
    p.add_argument("--since-days", type=int, default=30, help="only look at mail from the last N days")
    p.add_argument("--max-mb", type=float, default=MAX_ATTACHMENT_BYTES / 1024 / 1024, help="attachment size cap")
    p.add_argument("--model", default="gemma4:e4b")
    p.add_argument("--reference", type=Path, default=ROOT / "testset" / "data",
                   help="folder with vendors.csv / purchase_orders.csv / bill_history.csv")
    p.add_argument("--no-parsers", action="store_true")
    p.add_argument("--host", default=IMAP_HOST)
    args = p.parse_args(argv)
    tenant = check_tenant(args.tenant)

    try:
        addr, pw = gmail_credentials()
    except RuntimeError as e:
        sys.exit(str(e))
    try:
        imap = connect(addr, pw, host=args.host)
    except imaplib.IMAP4.error as e:
        sys.exit(f"IMAP login failed for {addr}: {e}")

    pipe, templates = (None, None) if args.dry_run else build_pipeline(tenant, args.model, args.reference,
                                                                       args.no_parsers)
    try:
        rep = fetch_and_process(imap, tenant, pipe, StateStore(), dry_run=args.dry_run, apply_label=args.label,
                                since_days=args.since_days, gmail=args.host == IMAP_HOST,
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
        print(f"Review the queue: python -m ap.approve_server --tenant {tenant}")
    for s in rep.skipped:
        print(f"  skipped {s.get('filename') or s.get('uid')!r}: {s['reason']}")


if __name__ == "__main__":
    main()
