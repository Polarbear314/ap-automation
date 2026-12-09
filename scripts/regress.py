"""Regression gate: run every test set and refuse any change that makes one of them worse.

    .venv/bin/python scripts/regress.py            # check against tests/baseline.json
    .venv/bin/python scripts/regress.py --update   # after an improvement: record the new bests

For each set it runs the full pipeline (parsers learned from scratch, model answers from a shared cache
so reruns cost no tokens), scores it, and compares two numbers with the baseline:
  - correct bill-vs-hold decisions (must not go down)
  - problem documents let through as bills (must not go up)  <- the number that costs money
Exit code 1 if any set got worse. Run it before every commit.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("AP_DATA_DIR", Path.home() / ".cache" / "ap_automation"))
BASELINE = ROOT / "tests" / "baseline.json"
SETS = [("testset", "cobalt-ridge"), ("testset_holdout", "harbor-lane"),
        ("testset_blind2", "tidewell-clinic"), ("testset_blind3", "ridgeback-builders"),
        ("testset_blind4", "fernhollow-property-mgmt")]
PY = sys.executable


def run_set(folder: str, tenant: str) -> dict:
    out = DATA / "regress" / folder
    cache = DATA / "regress-cache" / folder
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    cache.mkdir(parents=True, exist_ok=True)
    shutil.copytree(cache, out / "cache")  # --fresh reads the model cache from the run folder
    subprocess.run([PY, "-m", "ap.run", "--testset", f"{folder}/data", "--tenant", tenant, "--fresh",
                    "--out", str(out)], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
    shutil.copytree(out / "cache", cache, dirs_exist_ok=True)  # keep new model answers for next time
    score = subprocess.run([PY, "-m", "ap.score", str(out), "--testset", f"{folder}/data", "-v"],
                           cwd=ROOT, check=True, capture_output=True, text=True,
                           encoding="utf-8", errors="replace",  # Windows defaults to cp1252
                           env={**os.environ, "PYTHONIOENCODING": "utf-8"}).stdout
    m = re.search(r"correct (\d+)/(\d+)", score)
    wrong = [ln.strip() for ln in score.splitlines() if ln.strip().startswith("WRONG")]
    let_through = [w for w in wrong if "expected_bill=False got=draft_bill" in w]
    return {"correct": int(m.group(1)), "of": int(m.group(2)), "let_through": len(let_through),
            "wrong": wrong}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--update", action="store_true", help="record current results as the new baseline")
    ap.add_argument("--only", help="run one set folder, e.g. testset_blind2")
    args = ap.parse_args()
    base = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    worse, now = [], {}
    for folder, tenant in SETS:
        if args.only and folder != args.only:
            continue
        r = run_set(folder, tenant)
        now[folder] = {k: r[k] for k in ("correct", "of", "let_through")}
        b = base.get(folder)
        mark = ""
        if b:
            if r["correct"] < b["correct"]:
                worse.append(f"{folder}: correct {r['correct']} < baseline {b['correct']}")
                mark = "  WORSE"
            if r["let_through"] > b["let_through"]:
                worse.append(f"{folder}: let through {r['let_through']} > baseline {b['let_through']}")
                mark = "  WORSE"
        print(f"{folder:18} correct {r['correct']}/{r['of']}  let through {r['let_through']}"
              f"   (baseline {b['correct'] if b else '-'}/{b['of'] if b else '-'}, "
              f"{b['let_through'] if b else '-'}){mark}")
        for w in r["wrong"]:
            print("    " + w)
    if args.update:
        merged = {**base}
        for k, v in now.items():
            old = base.get(k)
            if old and (v["correct"] < old["correct"] or v["let_through"] > old["let_through"]):
                print(f"not lowering the baseline for {k}")
                continue
            merged[k] = v
        BASELINE.write_text(json.dumps(merged, indent=1) + "\n")
        print(f"baseline written: {BASELINE}")
    if worse:
        print("\nREGRESSION:\n  " + "\n  ".join(worse))
        return 1
    print("\nno set got worse")
    return 0


if __name__ == "__main__":
    sys.exit(main())
