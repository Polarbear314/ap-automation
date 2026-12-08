"""Score a pipeline run against the test-set answer key.

    .venv/bin/python -m ap.score runs/v0

Reports the four project metrics: extraction accuracy, fraud caught vs. false alarms,
cost per invoice, and the share of invoices handled with zero tokens.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIELDS = ["doc_type", "vendor_name", "invoice_number", "invoice_date", "due_date", "po_number",
          "subtotal", "tax", "total", "bank_account"]


def norm(field: str, v):
    if v in (None, ""):
        return None
    if field in ("subtotal", "tax", "total"):
        return Decimal(str(v)).quantize(Decimal("0.01"))
    return str(v).strip().casefold()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run", type=Path)
    ap.add_argument("--testset", type=Path, default=ROOT / "testset" / "data")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    keys = {a["doc_id"]: a for a in map(json.loads, (args.testset / "answer_key.jsonl").open())}
    results = {r["doc_id"]: r for r in map(json.loads, (args.run / "results.jsonl").open())}
    cost = [json.loads(l) for l in (args.run / "cost.jsonl").open()]

    # ---------------- extraction
    field_ok, field_n = Counter(), Counter()
    line_ok = line_n = 0
    misses = []
    from .intake import pdf_text
    for did, r in results.items():
        a = keys[did]
        page = pdf_text(args.testset / a["file"])[0].lower()
        exp = dict(a["expected"], doc_type=a["doc_type"])
        unprinted_subtotal = "subtotal" not in page  # null or the true subtotal are both correct
        exp["total"] = a["expected"]["printed_total"]  # extraction should read what's printed
        got = r["extracted"]
        for f in FIELDS:
            if f == "tax" and norm(f, exp[f]) == Decimal("0.00") and got.get(f) in (None, 0, "0"):
                field_ok[f] += 1; field_n[f] += 1; continue
            ok = norm(f, exp[f]) == norm(f, got.get(f)) or (
                f == "subtotal" and unprinted_subtotal and got.get(f) is None)
            field_ok[f] += ok
            field_n[f] += 1
            if not ok:
                misses.append((did, f, exp[f], got.get(f)))
        exp_amts = sorted(Decimal(li["amount"]) for li in a["expected"]["line_items"])
        got_amts = sorted(Decimal(str(li["amount"])) for li in got["line_items"] if li.get("amount") is not None)
        line_n += 1
        line_ok += exp_amts == got_amts
        if exp_amts != got_amts:
            misses.append((did, "line_items", [str(x) for x in exp_amts], [str(x) for x in got_amts]))

    # ---------------- flags and decisions
    tp, fp, fn = Counter(), Counter(), Counter()
    wrong_decision = []
    clean_docs = flagged_clean = 0
    for did, r in results.items():
        a = keys[did]
        exp, got = set(a["expected_flags"]), {f["code"] for f in r["flags"]}
        for c in exp & got: tp[c] += 1
        for c in got - exp: fp[c] += 1
        for c in exp - got: fn[c] += 1
        if not exp:
            clean_docs += 1
            flagged_clean += bool(got)
        if (r["action"] == "draft_bill") != a["should_create_bill"]:
            wrong_decision.append((did, a["case"], a["should_create_bill"], r["action"], sorted(got)))

    # ---------------- cost
    ext = [c for c in cost if c["step"] == "extract"]
    per_doc_tokens = defaultdict(int)
    for c in ext:
        per_doc_tokens[c["doc_id"]] += c["tokens_in"] + c["tokens_out"]
    parser_n = sum(1 for c in ext if c["method"].startswith("parser:"))
    cache_n = sum(1 for c in ext if c["method"].startswith("cache:"))
    usd = [c["usd"] for c in ext if c["usd"] is not None]
    llm_ms = [c["ms"] for c in ext if c["method"].startswith("llm:")]

    # ---------------- report
    n = len(results)
    print(f"Run: {args.run}   documents scored: {n}/{len(keys)}\n")
    print("EXTRACTION ACCURACY")
    for f in FIELDS:
        print(f"  {f:<15} {field_ok[f]:>3}/{field_n[f]:<3} {100 * field_ok[f] / max(field_n[f], 1):5.1f}%")
    print(f"  {'line_items':<15} {line_ok:>3}/{line_n:<3} {100 * line_ok / max(line_n, 1):5.1f}%")
    allf = sum(field_ok.values()) + line_ok
    print(f"  {'ALL FIELDS':<15} {allf:>3}/{sum(field_n.values()) + line_n:<3} "
          f"{100 * allf / max(sum(field_n.values()) + line_n, 1):5.1f}%\n")

    print("FRAUD / VALIDATION FLAGS")
    print(f"  {'flag':<24} {'caught':>6} {'missed':>6} {'false':>6}")
    for c in sorted(set(tp) | set(fp) | set(fn)):
        print(f"  {c:<24} {tp[c]:>6} {fn[c]:>6} {fp[c]:>6}")
    T, P, F = sum(tp.values()), sum(fp.values()), sum(fn.values())
    print(f"  recall {T}/{T + F} = {100 * T / max(T + F, 1):.0f}%   precision {T}/{T + P} = "
          f"{100 * T / max(T + P, 1):.0f}%   clean docs falsely flagged: {flagged_clean}/{clean_docs}\n")

    print("DECISIONS (draft bill vs. hold)")
    print(f"  correct {n - len(wrong_decision)}/{n}")
    for w in wrong_decision:
        print(f"  WRONG {w[0]} case={w[1]} expected_bill={w[2]} got={w[3]} flags={w[4]}")
    print()

    print("COST")
    print(f"  deterministic (parser) extractions: {parser_n}/{len(ext)} ({100 * parser_n / max(len(ext), 1):.0f}%)"
          f"   cache hits (reruns only): {cache_n}")
    toks = list(per_doc_tokens.values())
    print(f"  tokens per document: mean {sum(toks) / max(len(toks), 1):.0f}, max {max(toks, default=0)}")
    print(f"  API spend: ${sum(usd):.4f} (local model = $0; unknown prices excluded)")
    if llm_ms:
        print(f"  LLM latency: mean {sum(llm_ms) / len(llm_ms) / 1000:.1f}s per call")

    if args.verbose and misses:
        print("\nEXTRACTION MISSES")
        for m in misses:
            print(f"  {m[0]} {m[1]}: expected {m[2]!r} got {m[3]!r}")


if __name__ == "__main__":
    main()
