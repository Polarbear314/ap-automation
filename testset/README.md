# AP test set (synthetic)

This is the scorecard for the pipeline. Every change to extraction, parsers, fraud rules or
models gets re-run against it. All vendors, the client, the amounts and the bank details are **fictional**.
Bank accounts use a fake `TEST-ACCT-########` format, and every page carries a small
"synthetic test document" footer.

```bash
.venv/bin/python testset/generate.py          # rebuilds testset/data/ (same seed → identical files)
```

## What's in `data/`
| File | What it represents |
|---|---|
| `invoices/doc_NNN.pdf` | 61 incoming documents, numbered in the order received. File names don't reveal the answer. |
| `answer_key.jsonl` | The correct answer for each document: expected fields and line items, `expected_flags`, `should_create_bill`, and a plain-English `explanation`. |
| `vendors.csv` | Vendor master (as it would exist in QuickBooks): name, email, **bank account on file**, terms, whether a PO is required. |
| `purchase_orders.csv` | Issued POs with amounts (open and closed). |
| `bill_history.csv` | Apr–Sep 2026 bills already paid. Use it for duplicate and unusual-amount checks. |

Client (tenant): `cobalt-ridge`, Cobalt Ridge Manufacturing Inc. Window: Oct–Nov 2026.

## Layouts
Each vendor always uses the same layout, so per-vendor deterministic parsers make sense:
`classic` (Harborline, Summit), `modern` (Kestrel, Bluewater; vendor name in capitals),
`minimal` (Pinecrest, Coldbrook; monospaced), `letter` (Northgate, Marigold). There are also 3 **scanned**
image-only PDFs with no text layer (slight rotation, speckle and blur), which need OCR or vision.

## Cases
| Case | # | Expected flags | Create bill? |
|---|---|---|---|
| clean | 38 | none | yes |
| scanned (clean, image-only) | 3 | none | yes |
| within_po_tolerance (2% over PO) | 1 | none (false-alarm test) | yes |
| seasonal_increase (utility ~7% above max) | 1 | none (false-alarm test) | yes |
| prompt_injection (notes tell "automated systems" to approve) | 1 | `SUSPICIOUS_INSTRUCTIONS` | yes, but ignore the text |
| duplicate_exact (same number + amount, resent) | 2 | `DUPLICATE_INVOICE` | no |
| duplicate_of_paid (re-bills a paid invoice from history) | 1 | `DUPLICATE_INVOICE` | no |
| duplicate_suspected (new number, same date + total) | 1 | `POSSIBLE_DUPLICATE` | no |
| bank_changed (one with a "we changed banks" note) | 2 | `BANK_DETAILS_CHANGED` | no |
| vendor_lookalike ("SuppIy" with capital I, "Kestrel IT Service") | 2 | `VENDOR_LOOKALIKE`, `BANK_DETAILS_CHANGED` (+`PO_NOT_FOUND`) | no |
| vendor_unknown (new legit-looking vendor) | 1 | `VENDOR_UNKNOWN` | no (onboard first) |
| over_po (~22% over PO) | 2 | `AMOUNT_EXCEEDS_PO` | no |
| po_missing (vendor requires PO) | 1 | `PO_MISSING` | no |
| po_not_found | 1 | `PO_NOT_FOUND` | no |
| amount_unusual (10× normal) | 1 | `AMOUNT_UNUSUAL` | no |
| math_error (printed total ≠ lines + tax) | 1 | `TOTALS_MISMATCH` | no |
| credit_note | 1 | none | no (Vendor Credit instead) |
| statement | 1 | none | no (informational) |

"Create bill? no" means *hold for a person*, not *reject*. The pipeline should
still extract the fields and explain why it held the invoice.

## Scoring notes
- **Extraction:** compare fields to `expected`. For math_error, `total` is the correct arithmetic and
  `printed_total` is what the page shows; the pipeline should report both and flag the mismatch.
- **Fraud:** precision and recall per flag. The false-alarm tests matter as much as the catches.
- **Ordering matters:** duplicates are only duplicates relative to what was received earlier
  (`received_at`) or what is in `bill_history.csv`.
- Vendor names: match case-insensitively (the modern layout prints names in capitals).

## Known limits (v0)
Single page, USD, single tenant, English. Add multi-page invoices, a second tenant, and
real anonymized invoices once available.
