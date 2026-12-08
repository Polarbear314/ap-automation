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
| Approval queue: every draft and every hold goes to a person | `pipeline.py` | no |
| Cost log per tenant / doc / step | `costlog.py` | n/a |

The LLM only copies fields. Invoice text is passed to it as data, and every decision is made by code
or by a person. Nothing is paid automatically.

## Outputs of a run (`~/.cache/ap_automation/runs/<name>/`, outside OneDrive; set `AP_DATA_DIR` to change)
`results.jsonl` (per-document fields, flags, action) · `approvals.jsonl` (the human queue) ·
`quickbooks_fake.jsonl` (what would be sent to QuickBooks) · `cost.jsonl` (the cost map's raw data).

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
