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
| QuickBooks draft bill / vendor credit (fake client for now) | `qbo.py` | no |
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
