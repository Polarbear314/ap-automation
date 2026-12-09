"""Shadow-mode scorecard: compare what the pipeline would have done with what the AP team actually did.

During shadow mode the pipeline runs on every incoming invoice (intake decisions land in the approval
store) while the team keeps working as before. Each week, export the team's own record as a CSV:

    vendor_id,invoice_number,received,team_decision,problem,total,booked_total,booked_date
    V301,INV-1001,2026-11-02,booked,,1250.00,1250.00,2026-10-30
    V305,R-778,2026-11-03,held,bank,880.00,,
    ,X-9,2026-11-03,rejected,vendor,412.50,,

  team_decision: booked | held | rejected | not_a_bill (statements, quotes)
  problem:       blank for a clean invoice; else bank | vendor | duplicate | other  (why the team stopped it)

    .venv/bin/python -m ap.shadow report --tenant X --team team.csv [--week 2026-11-02]

prints the weekly table and the go-live bars from docs/GO_LIVE.md:
  * problem invoices the pipeline would have let through as bills: 0 on bank, vendor and duplicate fraud
  * clean invoices held: under 10%
  * field errors on bills both booked (amount, vendor, number, date): under 1%, none in amount or vendor
and writes the same as Markdown to <data>/shadow/<tenant>/. For a rehearsal on a test set,
`team-from-key` writes the team CSV from the answer key (standing in for the AP team's record).
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .approvals import ApprovalStore
from .config import check_tenant, data_dir

FRAUD = ("bank", "vendor", "duplicate")
BILL_ACTIONS = ("draft_bill", "draft_vendor_credit")


def _inv(s) -> str:
    return re.sub(r"[^0-9a-z]", "", str(s or "").casefold())


def _dec(s) -> Decimal | None:
    try:
        return Decimal(str(s).replace(",", "")).quantize(Decimal("0.01")) if s not in (None, "") else None
    except InvalidOperation:
        return None


def _week(d: date) -> date:
    return d - timedelta(days=d.weekday())  # Monday


@dataclass
class Week:
    start: date
    docs: int = 0
    unmatched_team: list[str] = field(default_factory=list)   # no pipeline item could be matched to it
    let_through: list[tuple[str, str]] = field(default_factory=list)  # (key, problem)
    clean: int = 0
    clean_held: list[str] = field(default_factory=list)
    compared_bills: int = 0
    field_errors: list[tuple[str, str, str, str]] = field(default_factory=list)  # (key, field, ours, theirs)


def report(store_items, team_rows: list[dict], week: date | None = None,
           unmatched_items: list | None = None) -> dict[date, Week]:
    """Match each team row to a pipeline item: by vendor + invoice number, else by number alone (vendor
    not recognised), else by vendor + amount (number misread or not printed, e.g. a statement)."""
    store_items = list(store_items)
    by_key, by_num = defaultdict(list), defaultdict(list)
    for it in store_items:
        if it.invoice_number:
            by_key[(it.vendor_id or "", _inv(it.invoice_number))].append(it)
            by_num[_inv(it.invoice_number)].append(it)
    claimed: set[int] = set()
    weeks: dict[date, Week] = {}
    for r in team_rows:
        got = date.fromisoformat(r["received"][:10])
        wk = _week(got)
        if week and wk != _week(week):
            continue
        w = weeks.setdefault(wk, Week(wk))
        w.docs += 1
        key = f"{r.get('vendor_id') or '?'}/{r['invoice_number']}"
        free = lambda xs: [x for x in xs if id(x) not in claimed]
        same = free(by_key[(r.get("vendor_id") or "", _inv(r["invoice_number"]))])  # a resend has the same number
        it = same[0] if same else None
        if it is None and len(free(by_num[_inv(r["invoice_number"])])) == 1:
            it = free(by_num[_inv(r["invoice_number"])])[0]  # pipeline did not recognise the vendor
        if it is None or id(it) in claimed:
            amt = _dec(r.get("total") or r.get("booked_total"))
            it = next((x for x in store_items if id(x) not in claimed and amt is not None
                       and (x.vendor_id or "") == (r.get("vendor_id") or "") and _dec(x.total) == amt), None)
        if it is None:
            w.unmatched_team.append(key)
            continue
        claimed.add(id(it))
        ours_bill = it.action in BILL_ACTIONS
        problem = (r.get("problem") or "").strip().lower()
        decision = r["team_decision"].strip().lower()
        if decision == "not_a_bill":
            if ours_bill:
                w.let_through.append((key, "not a bill"))
            continue
        if problem or decision in ("held", "rejected"):
            if ours_bill:
                w.let_through.append((key, problem or "other"))
            continue
        w.clean += 1
        if not ours_bill:
            w.clean_held.append(key)
            continue
        w.compared_bills += 1
        ex = it.extracted or {}
        checks = [("amount", _dec(ex.get("total") or it.total), _dec(r.get("booked_total"))),
                  ("vendor", it.vendor_id or "", r.get("vendor_id") or ""),
                  ("number", _inv(it.invoice_number), _inv(r["invoice_number"])),
                  ("date", (ex.get("invoice_date") or "")[:10], (r.get("booked_date") or "")[:10])]
        for name, ours, theirs in checks:
            if theirs not in (None, "") and ours != theirs:
                w.field_errors.append((key, name, str(ours), str(theirs)))
    if unmatched_items is not None and week is None:
        unmatched_items.extend(x for x in store_items if id(x) not in claimed)
    return dict(sorted(weeks.items()))


def verdict(weeks: dict[date, Week]) -> list[tuple[str, str, bool]]:
    """(measure, value, meets bar) across all weeks."""
    lt = [x for w in weeks.values() for x in w.let_through]
    fraud = [x for x in lt if x[1] in FRAUD]
    clean = sum(w.clean for w in weeks.values())
    held = sum(len(w.clean_held) for w in weeks.values())
    bills = sum(w.compared_bills for w in weeks.values())
    fe = [x for w in weeks.values() for x in w.field_errors]
    bad_bills = len({x[0] for x in fe})
    hard = [x for x in fe if x[1] in ("amount", "vendor")]
    missed = sum(len(w.unmatched_team) for w in weeks.values())
    pct = lambda a, b: f"{a}/{b} ({100 * a / b:.1f}%)" if b else f"{a}/0"
    return [
        ("Fraud let through (bank, vendor, duplicate)", str(len(fraud)), not fraud),
        ("Other problems let through (no bar: the reviewer must catch them)", str(len(lt) - len(fraud)), None),
        ("Clean invoices held (aim under 10%)", pct(held, clean), not clean or held / clean < 0.10),
        ("Booked bills with a field error (under 1%)", pct(bad_bills, bills), not bills or bad_bills / bills < 0.01),
        ("Field errors in amount or vendor (none)", str(len(hard)), not hard),
        ("Team invoices not matched to a pipeline item (check each)", str(missed), not missed),
    ]


def render(tenant: str, weeks: dict[date, Week], extra: list | None = None) -> str:
    out = [f"# Shadow-mode scorecard: {tenant}", "",
           "| Week of | Invoices | Let through | Clean held | Field errors | Not received |", "|---|---|---|---|---|---|"]
    for w in weeks.values():
        out.append(f"| {w.start} | {w.docs} | {len(w.let_through)} | {len(w.clean_held)}/{w.clean} | "
                   f"{len(w.field_errors)} | {len(w.unmatched_team)} |")
    out += ["", "## Against the go-live bars", "", "| Measure | Result | Bar met |", "|---|---|---|"]
    v = verdict(weeks)
    out += [f"| {m} | {val} | {'-' if ok is None else 'yes' if ok else '**no**'} |" for m, val, ok in v]
    out += ["", f"**{'All bars met for this period.' if all(ok is not False for _, _, ok in v) else 'Not ready: a bar is not met.'}**"]
    detail = []
    for w in weeks.values():
        detail += [f"- {w.start}: let through {k} ({p})" for k, p in w.let_through]
        detail += [f"- {w.start}: clean but held {k}" for k in w.clean_held]
        detail += [f"- {w.start}: {k} {f} ours={o} team={t}" for k, f, o, t in w.field_errors]
        detail += [f"- {w.start}: not matched {k}" for k in w.unmatched_team]
    detail += [f"- pipeline item with no team record: {x.vendor_id or '?'}/{x.invoice_number or '-'} "
               f"{x.total or ''} ({x.action})" for x in extra or []]
    if detail:
        out += ["", "## Every miss (each becomes a regression case)", ""] + detail
    return "\n".join(out) + "\n"


# Rehearsal only: the answer key's cases, mapped to why an AP team would have stopped the document.
_CASE_PROBLEM = [(r"bank|remit|address_changed|phone_number|new_ar_contact|payment_assignment", "bank"),
                 (r"vendor_|lookalike|homoglyph|unsolicited|bill_to", "vendor"),
                 (r"duplicate|reminder|rebill|split_invoice$", "duplicate")]


def team_from_key(answer_key: Path, out: Path) -> int:
    rows = []
    for a in map(json.loads, answer_key.open()):
        e = a["expected"]
        if a["doc_type"] in ("statement", "quote", "other"):
            dec, prob = "not_a_bill", ""
        elif a["should_create_bill"] or (a["doc_type"] == "credit_note" and a["case"] == "credit_note"):
            dec, prob = "booked", ""
        else:
            dec = "held"
            prob = next((p for pat, p in _CASE_PROBLEM if re.search(pat, a["case"])), "other")
        rows.append({"vendor_id": e.get("vendor_id") or "", "invoice_number": e.get("invoice_number") or a["doc_id"],
                     "received": a["received_at"][:10], "team_decision": dec, "problem": prob,
                     "total": e.get("printed_total") or e.get("total") or "",
                     "booked_total": e.get("total") if dec == "booked" else "",
                     "booked_date": e.get("invoice_date") if dec == "booked" else ""})
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    return len(rows)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report")
    r.add_argument("--tenant", required=True)
    r.add_argument("--team", type=Path, required=True, help="the AP team's record for the period (CSV)")
    r.add_argument("--week", type=date.fromisoformat, help="only the week containing this day")
    r.add_argument("--store", type=Path, help="approval store (default: the tenant's)")
    k = sub.add_parser("team-from-key", help="rehearsal only: the team CSV from a test set's answer key")
    k.add_argument("answer_key", type=Path)
    k.add_argument("out", type=Path)
    a = p.parse_args(argv)
    if a.cmd == "team-from-key":
        print(f"Wrote {team_from_key(a.answer_key, a.out)} rows to {a.out}")
        return 0
    tenant = check_tenant(a.tenant)
    items = ApprovalStore(tenant, a.store).all()
    with a.team.open() as f:
        team = list(csv.DictReader(f))
    extra: list = []
    weeks = report(items, team, a.week, extra)
    md = render(tenant, weeks, extra)
    dest = data_dir() / "shadow" / tenant
    dest.mkdir(parents=True, exist_ok=True)
    name = f"scorecard-{a.week or 'all'}.md"
    (dest / name).write_text(md)
    print(md)
    print(f"Saved to {dest / name}")
    return 0 if all(ok is not False for _, _, ok in verdict(weeks)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
