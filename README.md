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
| QuickBooks bill / vendor credit: fake client (default) or real QBO API | `qbo.py`, `qbo_client.py`, `qbo_auth.py` | no |
| Email intake: PDF attachments from the project inbox (IMAP) | `intake_email.py`, `fetch_email.py` | no |
| Approval queue: every draft and every hold goes to a person (sqlite + `approvals.jsonl`) | `pipeline.py`, `approvals.py` | no |
| Local approval page | `approve_server.py` | no |
| Cost log per tenant / doc / step | `costlog.py` | n/a |

The LLM only copies fields. Invoice text is passed to it as data, and every decision is made by code
or by a person. Nothing is paid automatically.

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
- The approval page binds to 127.0.0.1 only and checks the Host header. A random login token is printed at
  startup and swapped for an HttpOnly, SameSite=Strict cookie. POSTs need a per-run CSRF token. All values are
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
