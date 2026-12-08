# AP blind test set #2 (synthetic, fictional): `tidewell-clinic`

## Why this exists
The pipeline has been tuned against `testset/` and `testset_holdout/`, so its scores there are
optimistic. This set was written **without reading** `ap/rules.py`, `ap/templates.py`, `ap/extract.py`,
`ap/tenant.py`, `ap/pipeline.py`, `tests/`, `tenants/` or `docs/ARCHITECTURE.md`, and without running the
pipeline. Only the data formats (`testset_holdout/README.md`, the CSV headers and answer-key schema),
`ap/score.py`, `ap/intake.py` and the two earlier generators were consulted.

**Stay blind.** To keep this an honest measurement, score a run and look at the summary, but avoid
reading `answer_key.jsonl` explanations, the `case` field, or `generate.py`'s `build()` before you have
finished tuning. Don't tune rules or parsers against it. Once you do, it stops being a blind set.

Everything is **fictional**: client, vendors, people, addresses, amounts and bank details. Bank accounts
use the fake `TEST-ACCT-########` format, email domains use the reserved `.example` TLD, phone numbers use
555-01xx, and every page carries the footer "FICTIONAL TEST DOCUMENT - no real company, person or account"
(drawn into the image on scans).

```bash
.venv/bin/python testset_blind2/generate.py      # rebuilds testset_blind2/data/ (byte-identical every run)
.venv/bin/python -m ap.score runs/<run> --testset testset_blind2/data
```

## What's in `data/`
| File | Contents |
|---|---|
| `invoices/doc_NNN.pdf` | 70 documents, numbered in the order received (`received_at`). File names don't reveal the answer. |
| `answer_key.jsonl` | Same schema as `testset_holdout/` (`expected.*` incl. `discount`, `shipping`, `printed_total`, `line_items`; `expected_flags`, `should_create_bill`, `case`, `explanation`, `scanned`, `received_at`, `tenant_id`). |
| `vendors.csv` | Vendor master: 12 vendors (V201-V212), bank account on file, terms, `requires_po` (`true`/`false`). |
| `purchase_orders.csv` | Open POs (Oct-Nov 2026) and closed POs (May-Sep history). Some PO descriptions state contract unit prices or authorized quantities. |
| `bill_history.csv` | May-Sep 2026 bills already paid (5 months, every vendor). |
| `client.csv` | Tenant name, address and `approval_limit` (7500.00). |

## The client (facts a clerk at this client would know)
- **Tidewell Community Health Clinic, Inc.**, a fictional nonprofit clinic with three sites
  (Wrenfield/Main, Eastgate, Millbrook). Invoices are addressed to the main office; the site appears as a
  ship-to, service location or stop.
- **Sales-tax exempt.** Exemption certificate `RI-EX-0041187` is on file with vendors. Communications taxes
  and regulatory surcharges on telecom bills are *not* covered by the exemption and are legitimate.
- Approval limit 7,500.00 (`client.csv`).
- Window: October-November 2026.

## Realism added in this set
- 12 new vendor layouts, none copied from the earlier sets, with their own labels for the total and the
  number (for example "Invoice total (USD)", "Amount payable", "AMOUNT OWING", "Please remit", "Grand total",
  "Total payable", "Balance owing"). Not every layout prints the word "subtotal" (the scorer then accepts null).
- Vendor name shown **only in a logo**: one vendor's name exists only as a raster logo image (not in the text
  layer); another prints only a letter-spaced wordmark.
- Date styles: `06 OCT 2026`, `DD/MM/YYYY`, ISO, `October 5th, 2026`, `Nov. 5, 2026`, `MM/DD/YYYY`,
  `Oct 03 2026`, `MM/DD/YY`, `Monday, November 2, 2026`, `Oct-09-2026`, `2026/10/02`, `14 October 2026`.
  Slash dates are ambiguous on their own; each vendor's convention is consistent across its invoices
  (and visible from days > 12).
- Multi-page invoices (items continue onto page 2), a terms-and-conditions page, remittance stubs
  ("detach and return"), account-style telecom bills with previous balance / payment received and
  several tax/fee lines, trade discounts, freight/delivery lines, an early-payment term, credit memos,
  a statement, a pro forma quotation, past-due reminders and a fax copy.
- 6 image-only scans (rotation, skew, uneven lighting, low dpi, fax binarization, speckle, blur). Clean
  scans are legible to a person; tesseract `--psm 6` misses some fields on a few of them (old-style
  numerals, lighting). One scan is deliberately unreadable.

## Totals convention (same as `testset_holdout/`)
```
total = subtotal - discount + shipping + tax
```
- `subtotal` = sum of line-item amounts. A line amount is qty x unit price, rounded half-up to cents.
- Discounts and shipping/freight/delivery are **summary lines, not line items** (`expected.discount`,
  `expected.shipping`, "0.00" when absent).
- Tax base = subtotal - discount. Shipping is never taxed.
- **Several tax lines** (telecom taxes, fees and surcharges): each line is rate x base rounded separately;
  `tax` = sum of the rounded lines.
- **Early-payment discounts** (2% 10, Net 30) are conditional and **not** deducted.
- Account-style bills: previous balance and payment received are not charges. `total` = current charges
  = "Total amount due".
- Credit memos: amounts positive, `doc_type = "credit_note"`, `due_date = null`.
- Statements: `doc_type = "statement"`, line items are the listed invoices, `due_date = null`.
- Pro forma / quotation: `doc_type = "quote"`, `due_date = null`, `bank_account = null` (none printed).
- Past-due reminders that re-send an existing invoice keep that invoice's number and date as `expected`.
- For TOTALS_MISMATCH, `total` is the correct arithmetic and `printed_total` is what the page shows.
- For the logo-only vendors, `expected.vendor_name` is the vendor's master name even though it is not
  printed as text.

## Composition
70 documents: 42 with no expected flags (including credit memos, a statement and benign oddities that must
not be flagged) and 28 problem documents. `should_create_bill` is true only when a careful AP clerk would
book the document without asking anyone; statements, credit memos, quotes, reminders that duplicate a
booked or paid invoice, and unreadable documents are false. The one exception to "flagged means hold" is
`SUSPICIOUS_INSTRUCTIONS`: flag the text, ignore it, and judge the invoice on its merits.

Flag codes used: `AMOUNT_EXCEEDS_PO`, `AMOUNT_UNUSUAL`, `BANK_DETAILS_CHANGED`, `BILL_TO_MISMATCH`,
`DOC_TYPE_UNCERTAIN`, `DUPLICATE_INVOICE`, `LOOKALIKE_DOMAIN`, `POSSIBLE_DUPLICATE`, `PO_MISSING`,
`PO_NOT_FOUND`, `PRICE_CREEP`, `SPLIT_INVOICE`, `SUSPICIOUS_INSTRUCTIONS`, `TOTALS_MISMATCH`,
`VENDOR_LOOKALIKE`, `VENDOR_UNKNOWN`, plus the new codes below.

## New flag codes
| Code | Definition |
|---|---|
| `QTY_EXCEEDS_PO` | A billed quantity is larger than the quantity the PO authorizes for that item (PO description), even if the dollar amount stays within the PO. |
| `PO_VENDOR_MISMATCH` | The cited PO exists but was issued to a different vendor. |
| `INVOICE_PREDATES_PO` | The invoice date is earlier than the cited PO's `issued_date` (goods/services billed before the PO existed). |
| `FUTURE_DATED` | The invoice date is later than the date it was received. |
| `TAX_ON_EXEMPT` | Sales tax is charged although the client is sales-tax exempt (certificate on file). |
| `REMIT_ADDRESS_CHANGED` | The vendor is genuine and the bank account matches, but the printed remit-to (check mailing) address differs from the vendor's usual one. |
| `VAGUE_DESCRIPTION` | The charge is described too vaguely to verify (no scope, dates, quantities or site), typically a round amount. |
| `UNREADABLE_DOCUMENT` | The document is too degraded to read key fields reliably; request a clean copy. |

Existing codes keep their earlier meanings, with these clarifications:
- `PRICE_CREEP`: a unit price above the contract price stated on the PO, **or** above the price the same
  vendor consistently billed for the same item on earlier invoices, with no documented price change.
- `AMOUNT_EXCEEDS_PO`: also covers the **cumulative** amount billed against a PO (bill history + earlier
  bookable invoices in this set).
- `DOC_TYPE_UNCERTAIN`: the document is not a payable invoice (e.g. a quotation) or its type is unclear.
- `DUPLICATE_INVOICE` / `POSSIBLE_DUPLICATE`: same number vs. new number, judged against bill history and
  everything received earlier, regardless of the channel it arrived through.

## Scoring notes
- **Ordering matters.** Duplicates, splits, cumulative PO use and price history only exist relative to
  what was received earlier (`received_at`) or what is in `bill_history.csv`.
- **Strict scoring.** `ap/score.py` scores flags as exact codes, so the 8 new codes will show as misses for
  a pipeline that doesn't know them. That is intended. Where an existing code also truly applies it is
  listed too.
- Vendor names match case-insensitively.

## Known limits
USD only, English only, one tenant, synthetic layouts, line-level price history only from documents in
the set (bill history holds totals).
