"""Dress rehearsal for a new client, as close to go-live as possible without real accounts.

    .venv/bin/python scripts/rehearse.py --set testset_blind4 --tenant <tenant-id> --name "Client LLC"

Everything runs in its own data directory (default ~/.cache/ap_automation/rehearsal/<tenant>), so it
never mixes with other runs. In order:

  1. onboarding: ap.onboard import of the client's CSV export into the private client folder, then check
  2. QuickBooks: the local stand-in (ap.qbo_sim) is seeded with the client's vendors and POs, started,
     and connected through the same OAuth flow as Intuit's
  3. approvers: two approver accounts with generated passwords and authenticator secrets, recorded in
     <data dir>/approvers.seed.json (mode 600, outside the repository)
  4. inbox: the set's emails are released into the local IMAP stand-in (ap.imap_sim) one day at a time,
     and each day `ap.fetch_email --simulator --qbo simulator` runs, exactly as a daily job would
  5. shadow scorecard: the answer key stands in for the AP team's record (ap.shadow)

Afterwards, approve on the page with the two accounts:
    AP_DATA_DIR=<data dir> AP_QBO_TOKEN_DIR=<data dir>/qbo .venv/bin/python -m ap.approve_server \\
        --tenant <tenant> --qbo simulator        (with `python -m ap.qbo_sim serve` running)
"""

from __future__ import annotations

import argparse
import email
import email.utils
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
sys.path.insert(0, str(ROOT))
QBO_PORT = 8790


def sh(*args, env, check=True, **kw):
    print("  $ python " + " ".join(str(a) for a in args[1:]), flush=True)
    return subprocess.run([PY, *map(str, args)], cwd=ROOT, env=env, check=check, **kw)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def connect_qbo(tenant: str):
    """The OAuth code flow against the stand-in (it consents at once): authorize, redirect, exchange."""
    from ap.qbo_auth import Settings, TokenStore, authorize_url, exchange_code
    s = Settings.from_env(force_env="simulator")
    state = secrets.token_urlsafe(16)
    try:
        urllib.request.build_opener(_NoRedirect).open(authorize_url(s, state))
        raise SystemExit("QuickBooks stand-in did not redirect")
    except urllib.error.HTTPError as e:
        qs = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(e.headers["Location"]).query))
    if qs.get("state") != state:
        raise SystemExit("OAuth state mismatch")
    TokenStore(tenant, s.token_dir).save(exchange_code(s, qs["code"], qs["realmId"]))
    print(f"  connected QuickBooks stand-in, company {qs['realmId']}")


def make_approvers(tenant: str, data: Path, names=("approver-a", "approver-b")) -> Path:
    from ap.auth import UserStore
    st = UserStore(tenant)
    have = {u["name"] for u in st.users()}
    seed = data / "approvers.seed.json"
    rec = json.loads(seed.read_text()) if seed.exists() else {}
    for n in names:
        if n in have:
            continue
        pw = "-".join(secrets.token_urlsafe(6) for _ in range(3))
        rec[n] = {"password": pw, "totp_secret": st.add_user(n, pw, "approver"), "role": "approver"}
    seed.write_text(json.dumps(rec, indent=2))
    seed.chmod(0o600)
    print(f"  approver accounts {', '.join(names)}; credentials in {seed} (mode 600)")
    return seed


def by_day(emails: list[Path]) -> dict[str, list[Path]]:
    days = defaultdict(list)
    for p in emails:
        msg = email.message_from_bytes(p.read_bytes()[:20000])
        days[email.utils.parsedate_to_datetime(msg["Date"]).date().isoformat()].append(p)
    return dict(sorted(days.items()))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", required=True, help="test-set folder with data/ (CSVs, emails/, answer_key.jsonl)")
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--name", required=True, help="client legal name, for onboard init")
    ap.add_argument("--data-dir", type=Path)
    ap.add_argument("--days", type=int, help="only the first N days of mail")
    ap.add_argument("--chaos", type=float, default=0.05, help="share of QuickBooks calls that fail transiently")
    ap.add_argument("--skip-fetch", action="store_true", help="steps 1-3 and 5 only (mail already processed)")
    args = ap.parse_args()

    data = (args.data_dir or Path.home() / ".cache" / "ap_automation" / "rehearsal" / args.tenant).expanduser()
    data.mkdir(parents=True, exist_ok=True)
    os.environ.update(AP_DATA_DIR=str(data), AP_QBO_TOKEN_DIR=str(data / "qbo"),
                      AP_QBO_SIM_URL=f"http://127.0.0.1:{QBO_PORT}")
    env = dict(os.environ)
    src = ROOT / args.set / "data"
    t = args.tenant
    print(f"Rehearsal for {t} in {data}")

    print("1. onboarding")
    from ap import config
    if not (config.client_data_dir(t) / "vendors.csv").exists():
        sh("-m", "ap.onboard", "import", "--tenant", t, "--from", src, env=env)
    print("2. QuickBooks stand-in")
    qbo = None
    if not (data / "qbo_sim" / f"{t}.json").exists():
        cdir = config.client_data_dir(t)
        sh("-m", "ap.qbo_sim", "seed", "--tenant", t, "--vendors", cdir / "vendors.csv",
           "--pos", cdir / "purchase_orders.csv", env=env)
    qbo = subprocess.Popen([PY, "-m", "ap.qbo_sim", "serve", "--port", str(QBO_PORT), "--chaos", str(args.chaos)],
                           cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1.0)
        connect_qbo(t)
        print("3. approver accounts")
        make_approvers(t, data)
        sh("-m", "ap.onboard", "check", "--tenant", t, env=env, check=False)

        if not args.skip_fetch:
            print("4. inbox, one day at a time")
            from ap import imap_sim
            srv = imap_sim.serve(t)
            try:
                days = by_day(sorted((src / "emails").glob("*.eml")))
                for i, (day, files) in enumerate(days.items()):
                    if args.days and i >= args.days:
                        break
                    imap_sim.deliver(t, files)
                    print(f"  {day}: {len(files)} message(s) arrive", flush=True)
                    sh("-m", "ap.fetch_email", "--tenant", t, "--simulator", "--qbo", "simulator",
                       "--since-days", "3650", env=env, stdout=open(data / "fetch.log", "a"), stderr=subprocess.STDOUT)
            finally:
                srv.shutdown()
            v = imap_sim.violations(t)
            print(f"  mailbox changes attempted by the intake: {len(v)}")

        print("5. shadow scorecard")
        team = data / "team_record.csv"
        sh("-m", "ap.shadow", "team-from-key", src / "answer_key.jsonl", team, env=env)
        sh("-m", "ap.shadow", "report", "--tenant", t, "--team", team, env=env, check=False)
        sh("-m", "ap.qbo_sim", "books", "--tenant", t, env=env)
    finally:
        if qbo is not None:
            qbo.terminate()


if __name__ == "__main__":
    main()
