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

**Calibration.** `scripts/calibrate_policy.py --tenant cobalt-ridge --data testset/data` derives thresholds
from the tenant's paid bills (leave-one-out robust z for `unusual_k`, day gaps between bills for the
duplicate/split windows, PO overrun percentiles, unit-price moves when line history exists) and writes
`tenants/<tenant>/policy.proposed.json` with a rationale per value for a person to review.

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
