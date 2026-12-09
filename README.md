# AP Automation

Automated accounts payable for multiple client companies: invoice in → fields extracted →
validation and fraud rules → QuickBooks draft → a person approves. The goal is to be
token-efficient by design. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full design
(Python core, one Nod instance per client for agentic steps, Laya as a local classifier).

## Quick start
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
brew install tesseract ollama && ollama pull gemma4:e4b     # OCR + local extraction model
.venv/bin/python -m ap.run --out ~/.cache/ap_automation/runs/v0  # process the test set
.venv/bin/python -m ap.score ~/.cache/ap_automation/runs/v0 -v  # score against the answer key
.venv/bin/python -m ap.run --fresh --out ~/.cache/ap_automation/runs/fresh  # no cache, no parsers: true token use
.venv/bin/python -m pytest tests/ -q                        # rules + parser tests, no LLM
```

## Pipeline (`ap/`)
| Stage | File | Tokens? |
|---|---|---|
| Intake: PDF text layer, OCR fallback for scans | `intake.py` | no |
| Extraction: per-vendor parser → cache → LLM with strict JSON schema | `extract.py` | only on LLM path |
| Learned per-vendor parsers (JSON templates, learned from clean LLM extractions) | `templates.py` | no |
| Vendor matching (exact / lookalike / unknown) | `tenant.py` | no |
| Validation + fraud rules | `rules.py` | no |
| Client onboarding facts (`tenants/<id>/facts.json`) and the rules that use them | `facts.py`, `fact_rules.py` | no |
| Facts read from the page text (job site, work dates, retainage, lien waiver, off-rent, meters, tickets) | `docfacts.py` (called by `normalize.py`) | no |
| QuickBooks bill / vendor credit: fake client (default) or real QBO API | `qbo.py`, `qbo_client.py`, `qbo_auth.py` | no |
| Email intake: PDF attachments from the project inbox (IMAP) | `intake_email.py`, `fetch_email.py` | no |
| Approval queue: every draft and every hold goes to a person (sqlite + `approvals.jsonl`) | `pipeline.py`, `approvals.py` | no |
| Local approval page | `approve_server.py` | no |
| Cost log per tenant / doc / step | `costlog.py` | n/a |

The LLM only copies fields. Invoice text is passed to it as data, and every decision is made by code
or by a person. Nothing is paid automatically.

## Fraud rules (`ap/rules.py`)
Plain deterministic code, no LLM. Every flag carries a human-readable reason. A **blocking** flag holds
the invoice for a person; a **warning** flag is shown but doesn't hold it on its own. By default every
flag blocks except `SUSPICIOUS_INSTRUCTIONS` (policy key `warning_flags`).

| Flag | Meaning | Policy knobs (default) |
|---|---|---|
| `SUSPICIOUS_INSTRUCTIONS` | Raw text addresses automated systems or asks to bypass checks | — (warning) |
| `VENDOR_UNKNOWN` | Vendor name not in the vendor master | — |
| `VENDOR_LOOKALIKE` | Name resembles a vendor but isn't it: near-spelling, `SuppIy` for `Supply`, Cyrillic/Greek homoglyphs or zero-width characters in the name, or homoglyphs in the email domain | — |
| `LOOKALIKE_DOMAIN` | Exact vendor name, but sender domain a few edits from the one on file (subdomains are fine) | `domain_max_edits` (2) |
| `BANK_DETAILS_CHANGED` | Printed remit-to account differs from the account on file (reason quotes any "we changed banks" note) | — |
| `BANK_CHANGE_VIA_NOTE` | Text asks to change bank/payment details while the printed account is unchanged or absent | — |
| `BILL_TO_MISMATCH` | Invoice addressed to a company other than the tenant (skipped when `bill_to` wasn't extracted) | `bill_to_names` ([] = off), `bill_to_match_ratio` (0.85) |
| `TOTALS_MISMATCH` | Lines + tax ≠ printed total | `math_tolerance` ($0.02) |
| `PO_NOT_FOUND` / `PO_MISSING` | PO doesn't exist / belongs to another vendor; vendor requires a PO and none given | — |
| `AMOUNT_EXCEEDS_PO` | Total over the PO amount | `po_tolerance` (5%) |
| `DUPLICATE_INVOICE` | Same vendor + same invoice number (ignoring punctuation) already paid or received | — |
| `POSSIBLE_DUPLICATE` | Same vendor + total within N days, new number | `dup_window_days` (3) |
| `DUPLICATE_ALTERED` | Number differs only by prefix/suffix/punctuation/leading zeros (`INV-1001` vs `INV-1001-A`, `1001` vs `INV1001`) with the same total or lines; or identical multi-line invoice + total re-dated beyond the duplicate window | `dup_altered_window_days` (120), `dup_altered_min_lines` (2) |
| `SPLIT_INVOICE` | Several invoices from one vendor, each just under the approval limit, within N days, together over it | `approval_limit` (none = off), `split_band` (10%), `split_window_days` (7) |
| `PRICE_CREEP` | A line's unit price jumps above its recent baseline (beyond tolerance *and* the item's own normal variation), or its monthly price rose N months running. Needs line-level history (`bill_lines.csv` or processed bills); skipped without it | `price_tolerance` (15%), `price_k` (3), `price_history_n` (4), `price_volatility_n` (12), `price_min_history` (4), `drift_months` (4), `drift_total` (8%), `price_match_ratio` (0.9), `price_agreements` |
| `AMOUNT_UNUSUAL` | Total above vendor median + k × robust scale (1.4826·MAD, floored at 10% of the median). With 3–5 prior bills, falls back to "> 2× max and > 3× median" | `unusual_k` (8), `unusual_scale_floor` (0.10), `robust_min_history` (6), `min_history` (3), `unusual_vs_max`, `unusual_vs_median` |

**Per-tenant policy.** `ap.run` loads `tenants/<tenant_id>/policy.json`; any key it leaves out uses the
`Policy` defaults, keys starting with `_` are comments, and unknown keys are an error. `price_agreements`
records contracted prices (`{"V002": [{"description": "...", "unit_price": "2600.00", "effective": "2026-11-01"}]}`)
so an agreed increase isn't flagged.

**Client facts.** `tenants/<tenant_id>/facts.json` (optional; see `ap/facts.py`) records what the AP team
knows at onboarding: job sites and valid delivery addresses (with county and status), sales-tax rates by
county and non-taxable vendor categories, subcontractors' insurance expiry dates, retainage % and lien-waiver
requirements, rental terms, and extra surcharge or change-order approvals not written on POs. Rules that
use them (each does nothing without its facts):

| Flag | Meaning |
|---|---|
| `SHIP_TO_NOT_JOBSITE` | Delivered to an address that is not a job site or the client's office/yard |
| `TAX_RATE_WRONG` | Printed sales-tax rates don't add up to the rate of the job site's county |
| `TAX_ON_NONTAXABLE` | Sales tax charged by a vendor whose category is not taxable (services, subcontract labor, permits...) |
| `COI_EXPIRED` | Subcontractor's certificate of insurance expired before the work dates billed |
| `BILLED_AFTER_OFF_RENT` | Rental billed through a date after the printed off-rent date |
| `RETAINAGE_NOT_WITHHELD` | Progress invoice withholds less than the contract retainage (or releases it before completion) |
| `LIEN_WAIVER_MISSING` | Progress invoice without a signed lien waiver for the amount billed |
| `CHANGE_ORDER_UNAPPROVED` | Bills a change order not listed on the subcontract PO |
| `PREVIOUS_BILLED_MISMATCH` | "Previous certificates / previously billed" differs from what was booked on the PO |

Rules that need no facts: `QTY_EXCEEDS_DELIVERED` (quantity above the invoice's own meter readings or
delivery tickets), `SURCHARGE_NOT_AGREED` (surcharge the PO text excludes or caps), contract price lists on
POs (`PRICE_CREEP`), and line extension errors (`TOTALS_MISMATCH` when qty × unit price ≠ amount).

**Onboarding a client.** `python -m ap.onboard init|import|check --tenant <id>` scaffolds the client's
policy and facts, imports its CSV export, and checks everything against everything else (vendors with no
phone or bank account on file, POs or facts naming unknown vendors, template placeholders, fewer than two
approvers...) with a go/no-go verdict. Real client files live in `<data dir>/clients/<id>/` and
`<data dir>/tenants/<id>/`, never in the repo; they take precedence over `tenants/<id>/`.

**Calibration.** `scripts/calibrate_policy.py --tenant cobalt-ridge --data testset/data` derives thresholds
from the tenant's paid bills (leave-one-out robust z for `unusual_k`, day gaps between bills for the
duplicate/split windows, PO overrun percentiles, unit-price moves when line history exists) and writes
`tenants/<tenant>/policy.proposed.json` with a rationale per value for a person to review.

## Outputs of a run (`~/.cache/ap_automation/runs/<name>/`, outside OneDrive; set `AP_DATA_DIR` to change)
`results.jsonl` (per-document fields, flags, action) · `approvals.jsonl` (the human queue) ·
`quickbooks_fake.jsonl` (what would be sent to QuickBooks) · `cost.jsonl` (the cost map's raw data).

## Email intake and approvals
Credentials: `AP_GMAIL_ADDRESS` and `AP_GMAIL_APP_PASSWORD` (a Gmail App Password), read from the
environment or the project's `.env` (never printed). Everything is stored under `~/.cache/ap_automation/`
(or `AP_DATA_DIR`): `email_state.sqlite` (processed Message-IDs), `inbox/<tenant>/<date>/*.pdf`,
`approvals/<tenant>.sqlite` (the queue), `email/<tenant>/` (approvals.jsonl, fake QuickBooks ledger, cost log).

```bash
.venv/bin/python -m ap.fetch_email --tenant cobalt-ridge --dry-run   # list PDFs that would be processed
.venv/bin/python -m ap.fetch_email --tenant cobalt-ridge             # save PDFs, run the pipeline, queue them
.venv/bin/python -m ap.fetch_email --tenant cobalt-ridge --label     # also add the Gmail label "ap-processed"
.venv/bin/python -m ap.approve_server --tenant cobalt-ridge          # prints http://127.0.0.1:8787/?token=...
.venv/bin/python -m ap.run --queue --source folder:~/some/pdfs       # test-set style run into the same queue
```

The approval page lists pending items (held first, then drafts) with vendor, invoice number, total,
action, flags with reasons and a link to the PDF. Approve / Reject take an optional note; approving a
**held** item requires a note saying why the flags are overridden. Decisions are stored with who and when.
**Approving never pays anyone**: it marks the draft approved in the store and in the fake QuickBooks
ledger (`record_decision_in_qbo` in `ap/approvals.py` is the hook for the real QuickBooks client).

Security notes:
- Intake never deletes, moves or marks mail read (it uses `BODY.PEEK`, read-only mailbox unless `--label`).
  Reruns are deduplicated by Message-ID.
- Email content is untrusted: only PDFs are kept (`application/pdf`, or `.pdf` with a generic type, and the
  bytes must start with `%PDF-`); zips and everything else are ignored; attachments are capped at 20 MB
  (`--max-mb`); filenames are reduced to a safe slug and the save path is checked to stay inside the inbox.
- The sender address is recorded. If its domain differs from the matched vendor's email domain in the
  vendor master, a non-blocking `SENDER_DOMAIN_MISMATCH` warning is added.
- The approval page needs a personal account per approver (`python -m ap.auth --tenant <id> add-user <name>`):
  password (scrypt, 12+ characters) plus an authenticator-app code, lockout after 5 failures, server-side
  sessions (30 min idle, 12 h max). Each decision records the signed-in account, so two-person approval means
  two people. It binds to 127.0.0.1 and checks the Host header; serving other machines needs `--tls-cert`,
  `--tls-key` and `--public-host`. POSTs need the session's CSRF token. Viewer accounts can't decide. All values are
  HTML-escaped and a strict Content-Security-Policy blocks scripts. PDFs are served only by item id, from the
  stored path, inside the data folder or the test set (`--pdf-root` adds a folder).
- Tests use a fake IMAP server and never touch the network. **The live inbox test is run by the user**:
  send a PDF invoice to the project address, then run the dry run, the fetch, and the approval page.

## Results on the test set (61 docs, local `gemma4:e4b`, fresh run)
| | LLM for everything | With learned parsers |
|---|---|---|
| Fields correct | 99.9% | 99.9% |
| Planted problems caught / false alarms | 19 of 19 / 0 | 19 of 19 / 0 |
| Draft-vs-hold decisions | 61 of 61 | 61 of 61 |
| Handled with zero tokens | 0% | 64% |
| Total tokens | ~44,000 | ~16,000 |

A parser only accepts a document when every line is one it understands and the arithmetic adds up.
Anything unusual (a note, a changed layout, a credit note, a scan) gets a full LLM read.
Caveat: the rules and test set were built together, so these results show the logic works,
not how it does on real invoices.

## Rehearsing without an Intuit account: the QuickBooks stand-in
`ap/qbo_sim.py` serves Intuit's API on 127.0.0.1 (OAuth consent and token rotation, the query language, Bill,
VendorCredit and attachment upload, Intuit's fault codes such as 6140 duplicate number, and optional throttling,
outages and short token lifetimes with `--chaos` / `--access-ttl`). The real client code talks to it unchanged:
```bash
.venv/bin/python -m ap.qbo_sim seed --tenant ridgeback-builders --vendors testset_blind3/data/vendors.csv
.venv/bin/python -m ap.qbo_sim serve --chaos 0.1
.venv/bin/python -m ap.qbo_auth --tenant ridgeback-builders --simulator
.venv/bin/python -m ap.approve_server --tenant ridgeback-builders --qbo simulator
.venv/bin/python -m ap.qbo_sim books --tenant ridgeback-builders
```
`books` lists what was booked, with attachments, and any call to an endpoint outside the allowlist (a payment
attempt would show there). The stand-in proves the integration logic, not Intuit's exact behaviour: the
sandbox run below is still required before the first real client.

## Dress rehearsal: a new client end to end, on this machine
`scripts/rehearse.py` runs a client from onboarding to booked bills with local stand-ins for everything
external, in its own data folder (`~/.cache/ap_automation/rehearsal/<tenant>`):
```bash
.venv/bin/python scripts/rehearse.py --set testset_blind4 --tenant fernhollow-property-mgmt \
    --name "Fernhollow Property Management, Inc."
```
It imports the client's CSVs (`ap.onboard`), seeds and connects the QuickBooks stand-in, creates two approver
accounts (credentials in `approvers.seed.json` there, mode 600), releases the set's emails one day at a time
into a local IMAP server (`ap.imap_sim`, which refuses any fetch that would mark mail read) and runs
`ap.fetch_email --simulator --qbo simulator` after each day, then prints the shadow scorecard. Approve on the
page with the two accounts (`ap.approve_server --qbo simulator` with the same `AP_DATA_DIR`) and check
`ap.qbo_sim books`.

**Shadow-mode scorecard** (`ap/shadow.py`): during real shadow mode, export the AP team's record each week
(vendor, invoice number, received, booked/held/rejected/not_a_bill, why it was stopped, booked amount and
date) and run `python -m ap.shadow report --tenant X --team team.csv`. It reports, per week and overall,
problem invoices the pipeline would have let through, clean invoices it held, and field errors on bills both
booked, against the go-live bars in `docs/GO_LIVE.md`, and lists every miss.

## Connecting QuickBooks (sandbox)
By default the pipeline uses `FakeQuickBooks` and needs no account. To create real Bills in an Intuit
**sandbox** company:

> **Bills are created only when a person approves.** QuickBooks has no draft state: a created Bill is
> immediately an open payable on the books. So with `--qbo sandbox` the pipeline only queues invoices, and
> the Bill or Vendor Credit is created when someone clicks Approve on the approval page
> (`python -m ap.approve_server --tenant <id> --qbo sandbox`). If QuickBooks rejects it, the item stays
> pending. Paying a bill is always a separate manual step in QuickBooks; this code has no payment calls.

1. **Developer account and sandbox company (you do this yourself).** Sign up at
   [developer.intuit.com](https://developer.intuit.com), create an app with the **Accounting** scope, and
   create a sandbox (test) company from your developer dashboard. No real books are touched.
2. **App keys and redirect URI.** In the app's *Keys & credentials* (Development), copy the Client ID and
   Client Secret, and add the redirect URI `http://localhost:8765/callback` (it must match exactly).
3. **Environment variables.** Put these in the real environment or in a `.env` file in the repo root
   (`.env` is git-ignored and read at runtime; real environment variables win):

   | Variable | Meaning |
   |---|---|
   | `AP_QBO_CLIENT_ID` | Client ID from Keys & credentials |
   | `AP_QBO_CLIENT_SECRET` | Client Secret |
   | `AP_QBO_REDIRECT_URI` | Redirect URI, default `http://localhost:8765/callback` |
   | `AP_QBO_ENV` | `sandbox` (default) or `production` |
   | `AP_QBO_TOKEN_DIR` | Optional; default `~/.cache/ap_automation/qbo` |

4. **Connect the company:** `.venv/bin/python -m ap.qbo_auth --tenant cobalt-ridge`. It prints the Intuit
   authorize URL (and opens it), waits on the localhost redirect, checks `state`, exchanges the code, and saves
   tokens to `~/.cache/ap_automation/qbo/cobalt-ridge.json` (mode 600, outside the repo). The access token
   (1 hour) refreshes automatically; the refresh token rolls for 100 days, after which you reconnect.
5. **Mapping file** `~/.cache/ap_automation/qbo/cobalt-ridge.mapping.json` (not secret). List account and vendor
   Ids with `python -m ap.qbo_auth --tenant cobalt-ridge --show`:
   ```json
   {"default_expense_account": "7",
    "vendor_expense_accounts": {"V002": "64"},
    "vendor_map": {"V001": "56"},
    "ap_account": "33",
    "multicurrency": false}
   ```
   A vendor not in `vendor_map` is looked up by `DisplayName` (exactly one match required), so either map the
   test-set vendors or create vendors with the same names in the sandbox.
6. **Run:** `.venv/bin/python -m ap.run --qbo sandbox --limit 3`. Add `--ref-data qbo` to load vendors, open
   POs and the last 400 days of bills from QuickBooks instead of the CSVs. `--qbo sandbox` always uses the sandbox,
   whatever `AP_QBO_ENV` says.

**What it does.** For each `draft_bill` / `draft_vendor_credit` it first queries for an existing Bill
(vendor + DocNumber) or VendorCredit (DocNumber, vendor checked in code) and reuses it if found. Otherwise it creates one
with `VendorRef`, `TxnDate`, `DueDate`, `DocNumber` = invoice number, one `AccountBasedExpenseLineDetail` line
per invoice line (plus a tax line), and the mapped expense account. It refuses to post if the lines don't add up to the
printed total (QuickBooks computes `TotalAmt` itself). Then it uploads the PDF linked to the new entity. 401 → one refresh
and retry; 429/5xx → up to 4 retries with backoff (honours `Retry-After`); QuickBooks `Fault` messages are raised as
`QBOError`, including faults that come back with HTTP 200. Tokens and secrets are never logged.

**Nothing pays anyone.** The client has an endpoint allowlist (`query`, `bill`, `vendorcredit`, `upload`); BillPayment
and every other payment endpoint is refused, and a test checks this. Note that QuickBooks has **no draft state for
Bills**: a created Bill is an open, unpaid payable that appears in the company's A/P immediately. It's marked in
`PrivateNote` as pending approval, and approval still happens in our queue. Nobody is paid until a person records a payment
in QuickBooks.

**API limits found in Intuit's docs.**
- **Bank details:** `Vendor.VendorPaymentBankDetail` exists, but `BankAccountNumber` comes back masked (last four
  digits), and the branch format (xxx-xxx) suggests it is locale-specific (AU). So the full remit-to account can't
  come from QuickBooks. Keep bank details in our own vendor master (`vendors.csv` columns). `--ref-data qbo` merges it in.
  A vendor with no account on file fails closed: any bank details on an invoice get flagged `BANK_DETAILS_CHANGED`.
- **DocNumber:** max 21 characters. Longer invoice numbers are truncated, and the full number goes in `PrivateNote`.
  QBO rejects duplicate DocNumbers (error 6140) depending on company preferences. We send
  `include=allowduplicatedocnum` so another vendor's identical invoice number doesn't block us, after our own
  vendor + DocNumber check.
- `PurchaseOrder.POStatus` isn't documented as filterable, so open POs are filtered in code. `VendorRef` isn't
  documented as filterable on VendorCredit.
- Minor version 75 is sent on every call (Intuit ignores anything lower since Aug 2025).

**Not yet verified against a live sandbox** (the tests use a mock built from the doc samples):
whether the redirect URI `http://localhost:8765/callback` is accepted for development keys; the exact JSON
casing of `Fault` bodies (the parser accepts both `Fault/Error/Message` and lower-case); the base64 multipart upload
(as documented; some clients send raw binary); `include=allowduplicatedocnum` on create; the `VendorRef` filter in
the Bill query; `Retry-After` on 429; and whether `--show`'s account filter (`Classification`/`AccountType`) lists the
right accounts. A QuickBooks error in the middle of a run currently stops the run; the bills created before it stay
and are found again by the idempotency check on rerun.

Docs used: [OAuth 2.0](https://developer.intuit.com/app/developer/qbo/docs/develop/authentication-and-authorization/oauth-2.0),
[discovery doc](https://developer.api.intuit.com/.well-known/openid_sandbox_configuration),
[Bill](https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/bill),
[VendorCredit](https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/vendorcredit),
[Attachable](https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/attachable),
[Attach images and notes](https://developer.intuit.com/app/developer/qbo/docs/workflows/attach-images-and-notes),
[Vendor](https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/vendor),
[PurchaseOrder](https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/purchaseorder),
[Queries](https://developer.intuit.com/app/developer/qbo/docs/learn/explore-the-quickbooks-online-api/data-queries),
[Error codes](https://developer.intuit.com/app/developer/qbo/docs/develop/troubleshooting/error-codes),
[Minor versions](https://developer.intuit.com/app/developer/qbo/docs/learn/explore-the-quickbooks-online-api/minor-versions).
