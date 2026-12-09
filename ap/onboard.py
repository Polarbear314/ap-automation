"""Onboard a client: set up its files, check them against each other, and say whether it is ready.

    .venv/bin/python -m ap.onboard init  --tenant acme-co --name "Acme Co, LLC" --approval-limit 10000
    .venv/bin/python -m ap.onboard import --tenant acme-co --from ~/Downloads/acme-export   # CSVs from the client
    .venv/bin/python -m ap.onboard check --tenant acme-co                                   # go / no-go

A real client's data is confidential, so it never goes in the repo or OneDrive:
  <data dir>/clients/<tenant>/   vendors.csv, purchase_orders.csv, bill_history.csv, client.csv
  <data dir>/tenants/<tenant>/   policy.json, facts.json
(<data dir> is ~/.cache/ap_automation unless AP_DATA_DIR says otherwise.) The repo's tenants/ folder holds only
the fictional test clients. `check --data <folder>` checks another folder (e.g. a test set's data/).

`check` reads everything the pipeline will rely on and reports FAIL (must fix before processing invoices),
WARN (works, but a control is weaker) or OK, with the reason. It never changes anything.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .config import ROOT, check_tenant, client_data_dir, data_dir, tenant_dir

VENDOR_COLS = ["tenant_id", "vendor_id", "name", "address", "email", "phone", "bank_name", "bank_account",
               "terms_days", "requires_po"]
PO_COLS = ["po_number", "tenant_id", "vendor_id", "amount", "issued_date", "status", "description"]
BILL_COLS = ["tenant_id", "vendor_id", "invoice_number", "invoice_date", "total", "po_number", "status",
             "bank_account_paid_to"]
CLIENT_COLS = ["tenant_id", "name", "address", "approval_limit"]
FILES = {"vendors.csv": VENDOR_COLS, "purchase_orders.csv": PO_COLS, "bill_history.csv": BILL_COLS,
         "client.csv": CLIENT_COLS}
REQUIRED = {"vendors.csv": ["vendor_id", "name", "email", "bank_account", "requires_po"],
            "purchase_orders.csv": ["po_number", "vendor_id", "amount", "issued_date"],
            "bill_history.csv": ["vendor_id", "invoice_number", "invoice_date", "total"],
            "client.csv": ["name"]}

FACTS_TEMPLATE = {
    "_comment": "Client onboarding facts. Enter from the client's own records and confirm with the client; never "
                "from invoices. See ap/facts.py. Delete sections that don't apply.",
    "client_addresses": [{"name": "Main office", "address": "<number> <street>, <city>, <state> <zip>",
                          "county": "<tax county>", "status": "office"}],
    "sites": [],
    "sales_tax": {"exempt": False, "rates": {}, "nontaxable_categories": []},
    "vendor_categories": {},
    "subcontractors": {},
}


class Report:
    def __init__(self):
        self.rows: list[tuple[str, str, str]] = []

    def add(self, level: str, what: str, why: str = ""):
        self.rows.append((level, what, why))

    def ok(self, what, why=""):
        self.add("OK", what, why)

    def warn(self, what, why=""):
        self.add("WARN", what, why)

    def fail(self, what, why=""):
        self.add("FAIL", what, why)

    @property
    def failed(self) -> bool:
        return any(lvl == "FAIL" for lvl, _, _ in self.rows)

    def print(self, out=sys.stdout):
        for lvl, what, why in self.rows:
            print(f"  {lvl:4}  {what}" + (f"\n        {why}" if why else ""), file=out)
        n = {lvl: sum(1 for r in self.rows if r[0] == lvl) for lvl in ("FAIL", "WARN", "OK")}
        verdict = "NOT READY: fix every FAIL" if n["FAIL"] else ("READY, with warnings" if n["WARN"] else "READY")
        print(f"\n  {n['FAIL']} fail, {n['WARN']} warn, {n['OK']} ok  ->  {verdict}", file=out)


# ---------------------------------------------------------------- init / import
def init(tenant: str, name: str, approval_limit: str | None, address: str = "") -> list[Path]:
    from .rules import Policy
    tdir, cdir = data_dir() / "tenants" / tenant, client_data_dir(tenant)
    made = []
    tdir.mkdir(parents=True, exist_ok=True)
    cdir.mkdir(parents=True, exist_ok=True)
    pol = tdir / "policy.json"
    if not pol.exists():
        d = Policy().to_dict()
        d["approval_limit"] = approval_limit
        d["bill_to_names"] = [name]
        d = {"_comment": f"Policy for {name}. Calibrate with scripts/calibrate_policy.py once bill history is "
                         f"loaded; review every value.", **d}
        pol.write_text(json.dumps(d, indent=1) + "\n")
        made.append(pol)
    facts = tdir / "facts.json"
    if not facts.exists():
        facts.write_text(json.dumps(FACTS_TEMPLATE, indent=1) + "\n")
        made.append(facts)
    for fname, cols in FILES.items():
        p = cdir / fname
        if not p.exists():
            with p.open("w", newline="") as f:
                w = csv.writer(f)
                w.writerow(cols)
                if fname == "client.csv":
                    w.writerow([tenant, name, address, approval_limit or ""])
            made.append(p)
    return made


def import_csvs(tenant: str, src: Path) -> list[Path]:
    """Copy the client's export into the private client folder, adding the tenant_id column where missing."""
    cdir = client_data_dir(tenant)
    cdir.mkdir(parents=True, exist_ok=True)
    out = []
    for fname in FILES:
        p = src / fname
        if not p.exists():
            continue
        with p.open(newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        cols = list(rows[0].keys()) if rows else FILES[fname]
        if "tenant_id" not in cols:
            cols = ["tenant_id"] + cols
        dst = cdir / fname
        if dst.exists():
            shutil.copy2(dst, dst.with_suffix(".csv.bak"))
        with dst.open("w", newline="") as f:
            w = csv.DictWriter(f, cols)
            w.writeheader()
            for r in rows:
                w.writerow({**r, "tenant_id": r.get("tenant_id") or tenant})
        out.append(dst)
    return out


# ---------------------------------------------------------------- check
def _rows(path: Path, tenant: str) -> list[dict] | None:
    if not path.exists():
        return None
    with path.open(newline="", encoding="utf-8-sig") as f:
        return [r for r in csv.DictReader(f) if (r.get("tenant_id") or tenant) == tenant]


def _dec(s) -> Decimal | None:
    try:
        return Decimal(str(s).replace(",", "").replace("$", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _date(s) -> date | None:
    try:
        return date.fromisoformat(str(s).strip())
    except ValueError:
        return None


_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)
_PHONE = re.compile(r"\d{3}\D*\d{3}\D*\d{4}")


def check(tenant: str, data: Path | None = None, root: Path = ROOT) -> Report:
    from .auth import UserStore
    from .facts import ClientFacts, address_pattern
    from .rules import Policy
    rep = Report()
    check_tenant(tenant)
    data = data or client_data_dir(tenant)
    tdir = tenant_dir(tenant, root)
    rep.ok(f"tenant files: {tdir}", f"client data: {data}")
    if str(data).startswith(str(ROOT)) and data.parts[-1] == "data" and "testset" not in str(data):
        rep.warn("client data is inside the repo", "move it to the data directory (ap.onboard import)")

    # ---- vendor master
    vendors = _rows(data / "vendors.csv", tenant)
    vids: set[str] = set()
    if not vendors:
        rep.fail("vendors.csv", "missing or empty: no invoice can be approved without a vendor master")
        vendors = []
    else:
        missing_cols = [c for c in REQUIRED["vendors.csv"] if c not in vendors[0]]
        if missing_cols:
            rep.fail("vendors.csv columns", f"missing {missing_cols}")
        names, seen = {}, set()
        no_bank, no_phone, no_addr, bad_email, dup = [], [], [], [], []
        for v in vendors:
            vid = (v.get("vendor_id") or "").strip()
            if not vid or vid in seen:
                dup.append(vid or "(blank)")
            seen.add(vid)
            nm = " ".join((v.get("name") or "").casefold().split())
            if nm in names:
                dup.append(f"{v.get('name')} (same name as {names[nm]})")
            names[nm] = vid
            if not (v.get("bank_account") or "").strip():
                no_bank.append(vid)
            if not _PHONE.search(v.get("phone") or ""):
                no_phone.append(vid)
            if not (v.get("address") or "").strip():
                no_addr.append(vid)
            if not _EMAIL.match((v.get("email") or "").strip()):
                bad_email.append(vid)
            if (v.get("requires_po") or "").strip().lower() not in ("true", "false", "yes", "no", "1", "0", "y", "n"):
                rep.fail(f"vendor {vid}: requires_po", f"'{v.get('requires_po')}' is not true/false")
        vids = seen
        rep.ok(f"vendors.csv: {len(vendors)} vendors")
        if dup:
            rep.fail("duplicate vendor ids or names", ", ".join(dup))
        if no_bank:
            rep.warn(f"{len(no_bank)} vendors without a bank account on file",
                     "any bank details on their invoices will be held as BANK_DETAILS_CHANGED (fails closed): "
                     + ", ".join(no_bank))
        if no_phone:
            rep.fail(f"{len(no_phone)} vendors without a phone number on file",
                     "a bank-detail change can only be verified by calling the number ON FILE: " + ", ".join(no_phone))
        if no_addr:
            rep.warn(f"{len(no_addr)} vendors without an address", "remit-address changes can't be checked: "
                     + ", ".join(no_addr))
        if bad_email:
            rep.warn(f"{len(bad_email)} vendors without a valid email", "lookalike-domain checks need it: "
                     + ", ".join(bad_email))

    # ---- POs
    pos = _rows(data / "purchase_orders.csv", tenant)
    po_ids: set[str] = set()
    if pos is None:
        rep.warn("purchase_orders.csv missing", "PO checks off; vendors marked requires_po will all be held")
    else:
        bad = []
        for po in pos:
            po_ids.add(po.get("po_number", "").strip())
            if po.get("vendor_id") not in vids:
                bad.append(f"{po.get('po_number')}: unknown vendor {po.get('vendor_id')}")
            if _dec(po.get("amount")) is None or _dec(po.get("amount")) <= 0:
                bad.append(f"{po.get('po_number')}: amount '{po.get('amount')}'")
            if not _date(po.get("issued_date")):
                bad.append(f"{po.get('po_number')}: issued_date '{po.get('issued_date')}' is not YYYY-MM-DD")
        (rep.fail("purchase_orders.csv", "; ".join(bad[:10])) if bad else
         rep.ok(f"purchase_orders.csv: {len(pos)} POs ({sum(1 for p in pos if (p.get('status') or 'open') != 'closed')} open)"))

    # ---- bill history
    bills = _rows(data / "bill_history.csv", tenant)
    if not bills:
        rep.warn("bill_history.csv missing or empty", "duplicate, split-invoice and unusual-amount checks start "
                                                      "from nothing; load at least 6-12 months of paid bills")
    else:
        bad = [f"{b.get('invoice_number')}: vendor {b.get('vendor_id')}" for b in bills if b.get("vendor_id") not in vids]
        bad += [f"{b.get('invoice_number')}: total '{b.get('total')}'" for b in bills if _dec(b.get("total")) is None]
        bad += [f"{b.get('invoice_number')}: date '{b.get('invoice_date')}'" for b in bills if not _date(b.get("invoice_date"))]
        if bad:
            rep.fail("bill_history.csv", "; ".join(bad[:10]))
        else:
            ds = sorted(_date(b["invoice_date"]) for b in bills)
            months = (ds[-1] - ds[0]).days / 30.4
            (rep.ok if months >= 6 else rep.warn)(f"bill_history.csv: {len(bills)} bills over {months:.0f} months",
                                                  "" if months >= 6 else "less than 6 months: amount checks are weak")

    # ---- policy
    try:
        pol = Policy.load(tdir / "policy.json")
        if not (tdir / "policy.json").exists():
            rep.fail("policy.json missing", "run: python -m ap.onboard init")
        if pol.approval_limit is None:
            rep.fail("policy: approval_limit not set", "two-person approval above the limit and split-invoice "
                                                       "checks need it")
        else:
            rep.ok(f"policy: approval limit {pol.approval_limit}")
        if not pol.bill_to_names:
            rep.warn("policy: bill_to_names empty", "invoices addressed to another company won't be caught")
        if pol.sales_tax_exempt:
            rep.ok("policy: client is sales-tax exempt", "keep the exemption certificate on file")
    except (ValueError, json.JSONDecodeError) as e:
        rep.fail("policy.json invalid", str(e))

    # ---- facts
    fpath = tdir / "facts.json"
    if not fpath.exists():
        rep.warn("facts.json missing", "site, tax, insurance, retainage and rental checks are off")
    else:
        try:
            raw = json.loads(fpath.read_text())
            f = ClientFacts.from_dict(raw)
            txt = fpath.read_text()
            if "<" in txt and ">" in txt and re.search(r"<[a-z ]+>", txt):
                rep.fail("facts.json still has template placeholders", "fill in or delete them")
            for s in f.known_places():
                if not re.match(r"\s*\d", s.address):
                    rep.fail(f"facts: address '{s.address}'", "must start with a street number to be matched")
                if f.tax_rates and s.county and s.county not in f.tax_rates and s.status != "complete":
                    rep.fail(f"facts: {s.name}", f"county '{s.county}' has no sales-tax rate")
                if f.tax_rates and not s.county:
                    rep.warn(f"facts: {s.name}", "no county: tax-rate check skipped for it")
            for vid in list(f.vendor_categories) + list(f.coi_expires) + list(f.surcharges):
                if vids and vid not in vids:
                    rep.fail(f"facts: vendor {vid}", "not in vendors.csv")
            for po in f.change_orders:
                if po_ids and po not in po_ids:
                    rep.fail(f"facts: change orders for PO {po}", "PO not in purchase_orders.csv")
            today = date.today()
            for vid, exp in f.coi_expires.items():
                if exp and exp < today:
                    rep.warn(f"facts: insurance for {vid} expired {exp}", "invoices for work after it will be held")
            subs = [v for v, c in f.vendor_categories.items() if c in (f.retainage_categories | f.lien_waiver_categories)]
            for v in subs:
                if v not in f.coi_expires:
                    rep.warn(f"facts: subcontractor {v} has no insurance expiry on file")
            rep.ok(f"facts.json: {len(f.sites)} sites, {len(f.tax_rates)} tax rates, "
                   f"{len(f.vendor_categories)} vendor categories, {len(f.coi_expires)} insurance certificates")
            if vids:
                uncategorised = sorted(vids - set(f.vendor_categories))
                if f.vendor_categories and uncategorised:
                    rep.warn(f"facts: {len(uncategorised)} vendors without a category",
                             "tax-on-non-taxable and subcontractor checks skip them: " + ", ".join(uncategorised))
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            rep.fail("facts.json invalid", str(e))

    # ---- approvers
    users = UserStore(tenant).users()
    deciders = [u for u in users if u["active"] and u["role"] in ("approver", "admin")]
    if len(deciders) < 2:
        rep.fail(f"approver accounts: {len(deciders)}", "two-person approval needs at least two active approvers "
                                                        f"(python -m ap.auth --tenant {tenant} add-user <name>)")
    else:
        rep.ok(f"approver accounts: {len(deciders)} active")
    return rep


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("init")
    a.add_argument("--tenant", required=True)
    a.add_argument("--name", required=True, help="the client's legal name")
    a.add_argument("--address", default="")
    a.add_argument("--approval-limit")
    b = sub.add_parser("import")
    b.add_argument("--tenant", required=True)
    b.add_argument("--from", dest="src", type=Path, required=True)
    c = sub.add_parser("check")
    c.add_argument("--tenant", required=True)
    c.add_argument("--data", type=Path, help="folder with the CSVs (default: the private client folder)")
    args = p.parse_args(argv)
    check_tenant(args.tenant)
    if args.cmd == "init":
        for m in init(args.tenant, args.name, args.approval_limit, args.address):
            print(f"created {m}")
        print(f"\nNext: put the client's CSV export in a folder and run `python -m ap.onboard import --tenant "
              f"{args.tenant} --from <folder>`, fill in facts.json, add approvers, then `check`.")
        return 0
    if args.cmd == "import":
        for m in import_csvs(args.tenant, args.src):
            print(f"imported {m}")
        return 0
    rep = check(args.tenant, args.data)
    print(f"Onboarding check for {args.tenant}:")
    rep.print()
    return 1 if rep.failed else 0


if __name__ == "__main__":
    sys.exit(main())
