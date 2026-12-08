"""Run the pipeline over the test set in the order documents were received.

    .venv/bin/python -m ap.run                       # writes ~/.cache/ap_automation/runs/<timestamp>/
    .venv/bin/python -m ap.run --model gemma4:e4b --limit 5
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from .costlog import CostLog
from .extract import OllamaLLM, PipelineExtractor
from .pipeline import Pipeline
from .qbo import FakeQuickBooks
from .templates import TemplateStore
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
    args = ap.parse_args()

    out = args.out or DATA_DIR / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    cost = CostLog(out / "cost.jsonl")
    td = TenantData.from_csvs(args.tenant, args.testset)
    cache = out / "cache" if args.fresh else DATA_DIR / "cache" / "extract"
    # Parsers persist per tenant across runs; a fresh run starts with an empty store inside the run folder.
    tpl_path = (out if args.fresh else DATA_DIR) / "templates" / f"{args.tenant}.json"
    templates = None if args.no_parsers else TemplateStore(tpl_path)
    extractor = PipelineExtractor(OllamaLLM(args.model), cost, cache, templates=templates, identify=td.identify)
    store = None
    if args.queue:
        from .approvals import ApprovalStore
        store = ApprovalStore(args.tenant)
    pipe = Pipeline(td, extractor, FakeQuickBooks(out / "quickbooks_fake.jsonl"), cost, out / "approvals.jsonl",
                    store=store)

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
            r = pipe.process(a["doc_id"], args.testset / a["file"])
            f.write(json.dumps(r.to_json()) + "\n")
            f.flush()
            codes = ",".join(fl.code for fl in r.flags) or "-"
            print(f"[{i:>3}/{len(keys)}] {r.doc_id} {r.extract_method:<18} {r.action:<20} {codes}", flush=True)
    if templates is not None:
        templates.save()  # persist usage counts
    print(f"\nRun written to {out}")


if __name__ == "__main__":
    main()
