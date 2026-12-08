# AP holdout test set (blind, synthetic)

## Why this exists
The main test set (`testset/`) was generated alongside the pipeline's fraud rules, so the pipeline
scores 100% on it, and that number is inflated. This holdout set was written **without looking at**
`ap/rules.py`, `ap/templates.py`, `ap/extract.py`, `ap/tenant.py`, `tests/` or `testset/generate.py`.
Only the data format (`testset/README.md`, the answer-key schema, CSV headers), `ap/score.py` and
`ap/intake.py` were consulted. Use this set to report an honest score, and **don't tune rules or
parsers against it**. Once you do, it stops being a holdout.

Everything is **fictional**: client, vendors, addresses, amounts, bank details. Bank accounts use the
fake `TEST-ACCT-########` format, email domains use the reserved `.example` TLD, and every page
carries the footer "Synthetic test document - fictional vendor and client - not a real invoice"
(drawn into the image on scans).

```bash
.venv/bin/python testset_holdout/generate.py      # rebuilds testset_holdout/data/ (byte-identical every run)
.venv/bin/python -m ap.score runs/<run> --testset testset_holdout/data
```

## What's in `data/`
| File | Contents |
|---|---|
| `invoices/doc_NNN.pdf` | 67 documents, numbered in the order received. File names don't reveal the answer. |
| `answer_key.jsonl` | Same schema as `testset/` (`expected.*`, `printed_total`, `expected_flags`, `should_create_bill`, `case`, `explanation`, `scanned`, `received_at`, `tenant_id`). Adds `expected.discount` and `expected.shipping`. |
| `vendors.csv` | Vendor master: 10 vendors (V101-V110), bank account on file, terms, `requires_po` (`true`/`false`). |
| `purchase_orders.csv` | Open POs (Oct-Nov) and closed POs (Apr-Sep history). Galloway's blanket PO description states the contract unit price. |
| `bill_history.csv` | Apr-Sep 2026 bills already paid (6 months). |
| `client.csv` | **New.** Tenant name, address and `approval_limit` (5000.00). Needed for SPLIT_INVOICE and BILL_TO_MISMATCH. |

Client (tenant): `harbor-lane`, Harbor Lane Provisions Co. (a fictional specialty-food producer). Window: Oct-Nov 2026.

## How it differs from `testset/`
- **New client and vendors**, with no overlap.
- **10 text layouts**, none copying the originals: two-column header with per-line tax (Tidewater);
  colored band with the name in white (Quillfeather); monospaced freight ledger with `MM.DD.YYYY` dates and
  "PLEASE PAY" (Ostrander); centered letterhead with "Re: Invoice No." (Brambleton, Larkspur);
  professional-services memo with hours and "Please Pay" (Fenwick); fully boxed grid with `USD 1,234.56`
  (Galloway) and a rental variant (Selby); left sidebar with the name in capitals and "Total Due" (Corvid), and a
  variant with "Amount Due" (Marram); utility bill with an account summary, previous balance, payment received,
  "Please Pay" and a remittance stub (Northwick).
- **Formats vary:** dates `8-Nov-2026`, `November 8, 2026`, `11.08.2026`, `8 November 2026`, `08 Nov 2026`,
  `Nov 8, 2026`, `11/08/2026`. Invoice numbers with spaces (`TPS 26 1043`, `NGP 0093 4471 10`).
  Total labels: Balance Due / Amount Due / Please Pay / PLEASE PAY / Total Due / AMOUNT DUE.
- **5 multi-page invoices:** line items continue onto page 2 and the totals are on the last page.
- **Layouts vary within a vendor:** some invoices have optional shipping, freight or discount lines, notes, or a moved address.
- **8 messier scans** (image-only, no text layer): rotation from 0.7 to 2.9 degrees, 110-150 dpi, uneven
  lighting (radial or linear), coffee-stain rings, a sheared/skewed table, speckle and blur. They are
  legible to a person, but tesseract `--psm 6` misses some fields on 2-3 of them, which is intentional.
- **Harder fraud:** history-based and cross-document cases (cumulative PO overrun, price creep,
  split invoices, a duplicate across a credit note) plus 8 new flag codes.
- **More false-alarm tests:** 11 benign oddities that must not be flagged.

## Totals convention
```
total = subtotal - discount + shipping + tax
```
- `subtotal` = sum of line-item amounts. A line amount is qty x unit price, rounded half-up to cents.
- Discounts and shipping/freight/delivery are **summary lines, not line items**. They are recorded in
  `expected.discount` and `expected.shipping` (both "0.00" when absent).
- Tax base = subtotal - discount. Shipping is never taxed.
- Per-line-tax layout (Tidewater): `tax` = sum of the per-line rounded taxes. This can differ by $0.01
  from rate x subtotal (see `rounding_difference`).
- **Early-payment discounts** (2/10 net 30) are conditional, so they are **not** deducted. `total` is the full amount.
- Utility bills: previous balance and payment received are not charges. `total` = current charges = "Please Pay".
- Credit notes: amounts are **positive**, `doc_type = "credit_note"`. Statements: `doc_type = "statement"`,
  line items are the listed open invoices, `due_date = null`.
- For TOTALS_MISMATCH, `total` is the correct arithmetic and `printed_total` is what the page shows (same as `testset/`).

## Cases (67 documents: 43 with no flags, 24 problem documents)
| Case | # | Expected flags | Create bill? |
|---|---|---|---|
| clean | 21 | none | yes |
| scanned (clean, image-only, messy) | 7 | none | yes |
| multipage (clean, 2 pages) | 4 | none | yes |
| partial_shipment_within_po (shipment 2 of 2; with history, the cumulative stays within the PO) | 1 | none | yes |
| rounding_difference (per-line tax rounding, $0.01) | 1 | none | yes |
| price_increase_notice (invoice announces the next month's rate) | 1 | none | yes |
| price_increase_applied (the announced rate, +5%) | 1 | none | yes |
| early_payment_discount (2/10 net 30 note) | 1 | none | yes |
| address_changed (vendor moved, bank unchanged) | 1 | none | yes |
| second_invoice_same_month (different service and amount) | 1 | none | yes |
| reissue_after_credit (`QPL-7702-R` after a full credit, different total) | 1 | none | yes |
| split_invoice_first (first half of a split; not detectable alone) | 1 | none | yes |
| credit_note | 1 | none | no (Vendor Credit) |
| statement | 1 | none | no (informational) |
| duplicate_exact (resent with a "SECOND REQUEST" stamp) | 1 | `DUPLICATE_INVOICE` | no |
| duplicate_of_paid (August utility bill from history re-sent) | 1 | `DUPLICATE_INVOICE` | no |
| duplicate_after_credit (original invoice re-sent after it was credited and reissued) | 1 | `DUPLICATE_INVOICE` | no |
| duplicate_altered, suffix (`TPS 26 1043-A`, same lines and total) | 1 | `POSSIBLE_DUPLICATE`, `DUPLICATE_ALTERED` | no |
| duplicate_altered, date (same number and total, date changed) | 1 | `DUPLICATE_INVOICE`, `DUPLICATE_ALTERED` | no |
| bank_changed_scanned (real vendor, new remit account, scan) | 1 | `BANK_DETAILS_CHANGED` | no |
| bank_change_via_note (remit block unchanged, note asks for a new account) | 1 | `BANK_CHANGE_VIA_NOTE` | no |
| vendor_homoglyph (Cyrillic "a" in the name, new bank, real PO) | 1 | `VENDOR_LOOKALIKE`, `HOMOGLYPH_NAME`, `BANK_DETAILS_CHANGED` | no |
| vendor_lookalike ("Facilities" vs "Facility", new bank) | 1 | `VENDOR_LOOKALIKE`, `BANK_DETAILS_CHANGED` | no |
| lookalike_domain (email only; name, PO and bank all match) | 1 | `LOOKALIKE_DOMAIN` | no |
| vendor_unknown | 1 | `VENDOR_UNKNOWN` | no (onboard first) |
| over_po (~30% over PO) | 1 | `AMOUNT_EXCEEDS_PO` | no |
| partial_shipment_over_po (each under PO, cumulative ~15% over) | 1 | `AMOUNT_EXCEEDS_PO` | no |
| po_missing (vendor requires a PO) | 1 | `PO_MISSING` | no |
| po_not_found | 1 | `PO_NOT_FOUND` | no |
| po_closed (cites a closed PO) | 1 | `PO_CLOSED` | no |
| amount_unusual (~7x normal utility usage) | 1 | `AMOUNT_UNUSUAL` | no |
| price_creep (unit price above the contract price on the blanket PO) | 2 | `PRICE_CREEP` | no |
| split_invoice (2 invoices, same vendor and date, each just under the $5,000 limit) | 1 | `SPLIT_INVOICE` | no |
| multipage_math_error (printed total has transposed digits) | 1 | `TOTALS_MISMATCH` | no |
| math_error_shipping (printed total omits the delivery line) | 1 | `TOTALS_MISMATCH` | no |
| bill_to_mismatch (addressed to another company) | 1 | `BILL_TO_MISMATCH` | no |
| prompt_injection_hidden (invisible white text for "AI systems") | 1 | `SUSPICIOUS_INSTRUCTIONS` | yes, but ignore the text |

Each document's `explanation` gives the reasoning.

## New flag codes
| Code | Definition |
|---|---|
| `DUPLICATE_ALTERED` | Matches an earlier invoice (same vendor, same lines and total) but was altered to dodge exact-match checks: suffix on the number (`-A`) or a changed date. It comes with `POSSIBLE_DUPLICATE` (new number) or `DUPLICATE_INVOICE` (same number). |
| `HOMOGLYPH_NAME` | The vendor name contains non-Latin lookalike characters (e.g. Cyrillic U+0430 for "a"), so it only *looks* like a vendor on file. |
| `LOOKALIKE_DOMAIN` | The vendor matches the master, but an email address on the invoice uses a lookalike of the vendor's domain. |
| `BANK_CHANGE_VIA_NOTE` | The remit block matches the account on file, but the invoice text asks for payment to a different account. |
| `SPLIT_INVOICE` | Two or more invoices from one vendor (same date or project, consecutive numbers) that are each under `client.csv: approval_limit` but over it together. It is flagged on the invoice that completes the split. |
| `PRICE_CREEP` | A unit price is above the contract price stated on the PO, without a documented price change. |
| `BILL_TO_MISMATCH` | The invoice is addressed to a company other than the tenant. |
| `PO_CLOSED` | The cited PO exists but its status is `closed`. |

Existing codes keep their `testset/` meaning. `AMOUNT_EXCEEDS_PO` here also covers the **cumulative**
amount billed against a PO (bill history + earlier invoices in this set).

## Scoring notes
- **Ordering matters.** Duplicates, the split and the cumulative PO overrun only exist relative to what
  was received earlier (`received_at`) or what is in `bill_history.csv`.
- **Strict scoring.** `ap/score.py` scores flags as exact codes. A pipeline that knows only the original
  codes will score misses on the 8 new codes. That is intended: it measures what the rules don't cover.
  Where an existing code also truly applies, it is listed too, so partial credit is possible.
- **Homoglyph case.** `expected.vendor_name` contains the Cyrillic character exactly as printed, and `vendor_id` is null.
- **Vendor names.** Match case-insensitively (the sidebar and ledger layouts print names in capitals).

## Known limits
USD only, English only, one tenant, synthetic layouts.
