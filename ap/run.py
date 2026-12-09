"""Run the pipeline over the test set in the order documents were received.

    .venv/bin/python -m ap.run                       # writes ~/.cache/ap_automation/runs/<timestamp>/
    .venv/bin/python -m ap.run --model gemma4:e4b --limit 5
    .venv/bin/python -m ap.run --qbo sandbox --limit 3   # real Bills in your Intuit sandbox company
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import date, datetime
from pathlib import Path

from .costlog import CostLog
from .extract import OllamaLLM, PipelineExtractor
from .pipeline import Pipeline
from .qbo import FakeQuickBooks
from .rules import Policy
from .templates import TemplateStore
from .facts import ClientFacts
from .tenant import TenantData

ROOT = Path(__file__).resolve().parent.parent
# Run output and the extraction cache are written constantly; keep them out of cloud-synced folders
# (OneDrive locks files mid-sync and writes time out). Override with AP_DATA_DIR.
DATA_DIR = Path(os.environ.get("AP_DATA_DIR", Path.home() / ".cache" / "ap_automation"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--testset", type=Path, default=ROOT / "testset" / "data")
    ap.add_argument("--tenant", default="cobalt-ridge")
    ap.add_argument("--model", default="gemma4:e4b")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--fresh", action="store_true",
                    help="ignore the shared extraction cache and start with no parsers (measures true token use)")
    ap.add_argument("--no-parsers", action="store_true", help="disable learned parsers (LLM for everything)")
    ap.add_argument("--source", default="testset",
                    help="testset (default) or folder:<path> to process every PDF in a folder, by name")
    ap.add_argument("--queue", action="store_true",
                    help="also add items to the sqlite approval store used by ap.approve_server")
    ap.add_argument("--qbo", choices=["fake", "sandbox", "simulator"], default="fake",
                    help="fake: write quickbooks_fake.jsonl (default). sandbox: create Bills in the Intuit sandbox")
    ap.add_argument("--ref-data", choices=["csv", "qbo"], default="csv",
                    help="where vendors/POs/bill history come from (qbo needs --qbo sandbox)")
    args = ap.parse_args()
    if args.ref_data == "qbo" and args.qbo == "fake":
        ap.error("--ref-data qbo needs --qbo sandbox or simulator")

    out = args.out or DATA_DIR / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    cost = CostLog(out / "cost.jsonl")
    qbo_client = qbo_cfg = None
    if args.qbo in ("sandbox", "simulator"):
        from .qbo_auth import Settings, TokenStore, load_dotenv
        from .qbo_client import QBOClient, TenantQBOConfig
        load_dotenv()
        settings = Settings.from_env(force_env=args.qbo)  # this flag never touches a production company
        qbo_client = QBOClient(settings, TokenStore(args.tenant, settings.token_dir))
        qbo_cfg = TenantQBOConfig.load(args.tenant, settings.token_dir)
    if args.ref_data == "qbo":
        td = TenantData.from_qbo(args.tenant, qbo_client, qbo_cfg.vendor_map, args.testset / "vendors.csv")
    else:
        td = TenantData.from_csvs(args.tenant, args.testset)
    td.facts = ClientFacts.for_tenant(args.tenant, ROOT)  # tenants/<tenant>/facts.json, else none
    policy = Policy.for_tenant(args.tenant, ROOT)  # tenants/<tenant>/policy.json, else defaults
    cache = out / "cache" if args.fresh else DATA_DIR / "cache" / "extract"
    # Parsers persist per tenant across runs; a fresh run starts with an empty store inside the run folder.
    tpl_path = (out if args.fresh else DATA_DIR) / "templates" / f"{args.tenant}.json"
    templates = None if args.no_parsers else TemplateStore(tpl_path)
    extractor = PipelineExtractor(OllamaLLM(args.model), cost, cache, templates=templates, identify=td.identify)
    if qbo_client is not None:
        from .qbo_client import RealQuickBooks
        qbo = RealQuickBooks(qbo_client, qbo_cfg, {vid: v.name for vid, v in td.vendors.items()})
    else:
        qbo = FakeQuickBooks(out / "quickbooks_fake.jsonl")
    store = None
    if args.queue or qbo_client is not None:
        # Real QuickBooks has no draft bills, so entries are created only when a person approves them
        # on the approval page; the queue is therefore always on with --qbo sandbox.
        from .approvals import ApprovalStore
        store = ApprovalStore(args.tenant, qbo=qbo if qbo_client is not None else None,
                              approval_limit=policy.approval_limit)
    pipe = Pipeline(td, extractor, qbo, cost, out / "approvals.jsonl", store=store, policy=policy)

    if args.source.startswith("folder:"):
        folder = Path(args.source[len("folder:"):]).expanduser()
        keys = [{"doc_id": p.stem, "file": p.resolve()} for p in sorted(folder.glob("*.pdf"))]
    else:
        keys = [json.loads(l) for l in (args.testset / "answer_key.jsonl").open()]
        keys.sort(key=lambda a: a["received_at"])  # pipeline sees documents in arrival order
    if args.limit:
        keys = keys[: args.limit]

    with (out / "results.jsonl").open("w") as f:
        for i, a in enumerate(keys, 1):
            rcv = date.fromisoformat(a["received_at"][:10]) if a.get("received_at") else None
            r = pipe.process(a["doc_id"], args.testset / a["file"], received=rcv)
            f.write(json.dumps(r.to_json()) + "\n")
            f.flush()
            codes = ",".join(fl.code for fl in r.flags) or "-"
            print(f"[{i:>3}/{len(keys)}] {r.doc_id} {r.extract_method:<18} {r.action:<20} {codes}", flush=True)
    if templates is not None:
        templates.save()  # persist usage counts
    print(f"\nRun written to {out}")


if __name__ == "__main__":
    main()
