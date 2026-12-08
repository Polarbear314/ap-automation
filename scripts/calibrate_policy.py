"""Propose a tenant's fraud-rule thresholds from its own bill history.

    .venv/bin/python scripts/calibrate_policy.py --tenant cobalt-ridge --data testset/data
    .venv/bin/python scripts/calibrate_policy.py --tenant cobalt-ridge --data testset/data --out tenants/cobalt-ridge/policy.json

Writes a *proposed* policy (default tenants/<tenant>/policy.proposed.json) with a one-line rationale per
derived value under "_rationale". A person reviews it and copies what they agree with into policy.json.
Values that can't come from bills (approval limit, bill-to names, contracted prices, which flags only
warn) are carried over from the tenant's current policy.json.

Only paid history is used (not invoices processed in this run), and everything is plain statistics:
  - AMOUNT_UNUSUAL k: leave-one-out robust z (median + k * 1.4826*MAD, scale floored at a % of the
    median) of every historical bill against the rest of its vendor's bills; k sits well above the
    largest legitimate z seen.
  - duplicate / split windows: from the gaps between a vendor's consecutive bills.
  - PO tolerance: from how far paid bills ran over their POs.
  - price tolerance: from historical unit-price moves, when line-level history exists.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap.rules import Policy, _date, _desc_key, robust_stats  # noqa: E402
from ap.tenant import TenantData  # noqa: E402


def _pct(values: list[float], q: float) -> float:
    """Simple nearest-rank percentile (q in 0..100)."""
    v = sorted(values)
    return v[max(0, min(len(v) - 1, math.ceil(q / 100 * len(v)) - 1))]


def _ceil_to(x: float, step: float) -> float:
    return math.ceil(x / step) * step


def calibrate(td: TenantData, base: Policy) -> tuple[Policy, dict[str, str]]:
    p = Policy.from_dict(base.to_dict())
    why: dict[str, str] = {}
    hist = [b for b in td.bills if b.source == "history"]
    by_vendor: dict[str, list] = {}
    for b in hist:
        by_vendor.setdefault(b.vendor_id, []).append(b)
    for bs in by_vendor.values():
        bs.sort(key=lambda b: b.invoice_date)

    # ---------------------------------------------------------- AMOUNT_UNUSUAL
    zs = []  # (z, vendor, invoice)
    for vid, bs in by_vendor.items():
        if len(bs) < p.robust_min_history:
            continue
        for i, b in enumerate(bs):
            rest = [x.total for j, x in enumerate(bs) if j != i]
            med, scale = robust_stats(rest, p.unusual_scale_floor)
            if scale > 0:
                zs.append((float((b.total - med) / scale), vid, b.invoice_number))
    if zs:
        zmax, zv, zi = max(zs)
        k = max(6.0, _ceil_to(2 * zmax, 0.5))
        p.unusual_k = Decimal(str(k))
        why["unusual_k"] = (f"Leave-one-out robust z over {len(zs)} paid bills: largest legitimate z is "
                            f"{zmax:.2f} ({zv} {zi}), 95th pct {_pct([z for z, *_ in zs], 95):.2f}. "
                            f"k = max(6, 2 x largest) = {k}.")
    else:
        why["unusual_k"] = f"No vendor has {p.robust_min_history}+ paid bills; kept {p.unusual_k}."
    why["unusual_scale_floor"] = (f"Kept {p.unusual_scale_floor}: vendors with a fixed monthly amount have MAD 0, "
                                  f"so the scale is floored at {float(p.unusual_scale_floor):.0%} of the median.")

    # ---------------------------------------------------------- day gaps -> windows
    gaps = []
    for bs in by_vendor.values():
        ds = [d for b in bs if (d := _date(b.invoice_date))]
        gaps += [(b - a).days for a, b in zip(ds, ds[1:]) if (b - a).days > 0]
    if gaps:
        g5, gmed = _pct(gaps, 5), statistics.median(gaps)
        p.dup_window_days = int(min(7, max(1, g5 // 4)))
        why["dup_window_days"] = (f"Gaps between a vendor's consecutive paid bills: shortest {min(gaps)}, 5th pct "
                                  f"{g5}, median {gmed:g} days. Window = 5th pct / 4, clamped 1-7 = "
                                  f"{p.dup_window_days} (a resend arrives within days; regular bills don't).")
        p.split_window_days = int(min(14, max(3, g5 // 2)))
        why["split_window_days"] = (f"Half the 5th-percentile gap ({g5} days), clamped 3-14 = {p.split_window_days}: "
                                    f"split invoices arrive closer together than a normal billing cycle.")
        p.dup_altered_window_days = int(min(180, max(60, 3 * gmed)))
        why["dup_altered_window_days"] = (f"3 x median gap ({gmed:g} days), clamped 60-180 = "
                                          f"{p.dup_altered_window_days}.")

    # ---------------------------------------------------------- PO overrun
    over = []
    po_amt = {k: Decimal(v["amount"]) for k, v in td.pos.items()}
    for b in hist:
        po = getattr(b, "po_number", None)
        if po and po in po_amt and po_amt[po] > 0:
            over.append(float(b.total / po_amt[po] - 1))
    if over:
        p95 = _pct(over, 95)
        tol = max(0.05, _ceil_to(p95 + 0.01, 0.01))
        p.po_tolerance = Decimal(f"{tol:.2f}")
        why["po_tolerance"] = (f"{len(over)} paid bills with a PO: largest overrun {max(over):.1%}, 95th pct "
                               f"{p95:.1%}. Tolerance = max(5%, 95th pct + 1 pt) = {tol:.0%}.")
    else:
        why["po_tolerance"] = f"No paid bills linked to a PO; kept {p.po_tolerance}."

    # ---------------------------------------------------------- price moves (line-level history)
    moves = []
    for bs in by_vendor.values():
        series: dict[str, list[Decimal]] = {}
        for b in bs:
            for li in b.lines or []:
                if li.unit_price and li.unit_price > 0:
                    series.setdefault(_desc_key(li.description), []).append(li.unit_price)
        for prices in series.values():
            for i in range(p.price_min_history, len(prices)):
                base_med = statistics.median(prices[max(0, i - p.price_history_n):i])
                moves.append(float(prices[i] / base_med - 1))
    if moves:
        p99 = _pct(moves, 99)
        tol = max(0.10, _ceil_to(p99 + 0.02, 0.01))
        p.price_tolerance = Decimal(f"{tol:.2f}")
        why["price_tolerance"] = (f"{len(moves)} historical unit-price observations: 99th pct rise vs. baseline "
                                  f"{p99:.1%}. Tolerance = max(10%, 99th pct + 2 pts) = {tol:.0%}.")
    else:
        why["price_tolerance"] = (f"No line-level history (bill_lines.csv absent); kept {p.price_tolerance}. "
                                  f"Re-run once processed bills have accumulated line items.")

    # ---------------------------------------------------------- carried over / context
    totals = sorted(float(b.total) for b in hist)
    if totals:
        ctx = f"paid bills: median {statistics.median(totals):,.2f}, 90th pct {_pct(totals, 90):,.2f}, max {totals[-1]:,.2f}"
    else:
        ctx = "no paid bills"
    why["approval_limit"] = (f"Not derivable from bills; carried over from current policy ({p.approval_limit}). "
                             f"For context, {ctx}.")
    why["bill_to_names"] = "Carried over: the tenant's legal name(s) and DBAs."
    why["warning_flags"] = "Carried over: flags that warn without holding the invoice."
    return p, why


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--data", type=Path, required=True, help="folder with vendors/purchase_orders/bill_history CSVs")
    ap.add_argument("--out", type=Path, default=None, help="default: tenants/<tenant>/policy.proposed.json")
    args = ap.parse_args()

    td = TenantData.from_csvs(args.tenant, args.data)
    # bill_history.csv has po_number; TenantData doesn't keep it, so attach it here for PO stats.
    import csv
    with (args.data / "bill_history.csv").open() as f:
        po_of = {(r["vendor_id"], r["invoice_number"]): r.get("po_number") or None
                 for r in csv.DictReader(f) if r["tenant_id"] == args.tenant}
    for b in td.bills:
        b.po_number = po_of.get((b.vendor_id, b.invoice_number))

    base = Policy.for_tenant(args.tenant, ROOT)
    pol, why = calibrate(td, base)
    out = args.out or ROOT / "tenants" / args.tenant / "policy.proposed.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    doc = {"_comment": f"Proposed by scripts/calibrate_policy.py on {date.today()} from {args.data}. "
                       f"Review before copying into policy.json.",
           **pol.to_dict(), "_rationale": why}
    out.write_text(json.dumps(doc, indent=2) + "\n")
    for k, v in why.items():
        print(f"{k:<24} {pol.to_dict()[k]!s:<10} {v}")
    print(f"\nWrote {out}")


if __name__ == "__main__":
    main()
