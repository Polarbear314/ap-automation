# AP blind test set #3 (synthetic, fictional): `ridgeback-builders`

## Purpose
The pipeline has been tuned against `testset/`, `testset_holdout/` and `testset_blind2/`, so its scores
there are optimistic. This set is meant as the final, unseen measurement before the system handles real
money. It was written **without reading** the pipeline code (anything under `ap/` except `ap/score.py`,
`ap/intake.py` and the `ap/run.py` CLI), `tests/`, `tenants/`, `scripts/`, `docs/` or git history, and
without running the pipeline. The only inputs were the three earlier sets' READMEs and generators (formats,
totals convention, existing cases), `ap/score.py` and `ap/intake.py`.

The client is a different kind of business (a residential construction contractor) and the set includes
construction-specific controls: subcontractor progress billing, retainage, lien waivers, change orders,
insurance certificates, rental off-rent dates, delivery tickets and destination-based sales tax.

**Keep it blind.** Score a run and read the summary, but don't read `answer_key.jsonl` explanations, the
`case` field or the body of `generate.py` before tuning is finished, and don't tune rules or parsers against
this set. Once you do, it is no longer blind.

Everything is **fictional**: the client, vendors, people, addresses, amounts and bank details. Bank accounts
use the fake `TEST-ACCT-########` format, email domains use the reserved `.example` TLD, phone numbers use
555-01xx, and every page has the footer "FICTIONAL - invented business, people and accounts - AP evaluation
set 3 - not a real bill" (drawn into the image on scans).

```bash
.venv/bin/python testset_blind3/generate.py      # rebuilds testset_blind3/data/ (byte-identical every run)
.venv/bin/python -m ap.score runs/<run> --testset testset_blind3/data
```

## What's in `data/`
| File | Contents |
|---|---|
| `invoices/doc_NNN.pdf` | 84 documents, numbered in the order received (`received_at`). File names don't reveal the answer. |
| `answer_key.jsonl` | Same schema as `testset_blind2/` (`expected.*` incl. `discount`, `shipping`, `printed_total`, `line_items`; `expected_flags`, `should_create_bill`, `case`, `explanation`, `scanned`, `received_at`, `tenant_id`). |
| `vendors.csv` | Vendor master: 14 vendors (V301-V314), bank account on file, terms, `requires_po` (`true`/`false`). |
| `purchase_orders.csv` | Per-job POs (`RBB-26-####`): closed POs from earlier jobs and open POs for current jobs. Subcontract POs list approved change orders; concrete POs state contract pricing and surcharge terms. |
| `bill_history.csv` | May-Sep 2026 bills already paid, every vendor, with `po_number` where a PO applied. Subcontractor history amounts are net of retainage. |
| `client.csv` | Tenant name, address and `approval_limit` (10000.00). |

## Client onboarding facts
What an AP team would know when taking on this client:

- **Ridgeback Builders, LLC** is a fictional residential general contractor. The office and material yard
  are at 2290 Tanyard Mill Road, Sutter's Bend, NC 27999 (Kettle County). Invoices are addressed to the
  office. The job shows up as the ship-to, service location or project.
- **Jobs.** These are the only valid delivery and service addresses, together with the yard:
  - Job 2604, Ashcombe residence: 118 Hazelrigg Lane, Sutter's Bend (Kettle County). Active.
  - Job 2607, Pell Creek duplex, Lots 3-4: 41-43 Pell Creek Court, Ostley (Kettle County). Active.
  - Job 2611, Merriwether renovation: 9 Juniper Spur, Calder Gap (Brannock County). Active.
  - Job 2615, Fenn residence: 260 Ridge Walk Drive, Sutter's Bend (Kettle County). Started 2026-11-02.
  - Job 2598, Tillery residence: 7 Orchard Knoll, Ostley (Kettle County). Complete; certificate of
    occupancy issued 2026-09-18. Subcontractor retainage still held on this job may now be released.
- **Who orders.** Project managers Kip Darrow (jobs 2604 and 2607) and Lena Sorrell (jobs 2611 and 2615).
- **Sales tax.** Ridgeback is **not** tax-exempt. Materials, equipment rentals and electricity are taxed
  at the rate for the delivery or service address: Kettle County 7.00% (5.00% state + 2.00% county) and
  Brannock County 7.50% (5.00% state + 2.50% county). Electricity bills also carry the county's 1.25%
  utility franchise fee. Labor, installed subcontract work, professional and engineering services, permit
  fees and insurance premiums are not taxable. Motor fuel carries no sales tax because excise is included
  in the price.
- **Purchase orders** are issued per job. Vendors with `requires_po = true` must cite one. For
  subcontractors the PO is the subcontract: its description is the contract summary and lists every
  approved change order. A change order that is not listed on the PO is not approved.
- **Subcontractor payments.** 10% retainage is withheld from every progress payment. It is released only
  after the job is complete (certificate of occupancy) and a final lien waiver is received. Every
  subcontractor progress or payment invoice must come with a signed conditional lien waiver for the amount
  billed. Ridgeback does not pay without one.
- **Certificates of insurance on file.** Subcontractors must be insured for the dates they work.
  Pine Notch Framing expires 2027-03-31; Tallgrass Electric expires 2027-01-15; Brookstone Plumbing &
  Mechanical expires 2027-05-31; Corliss Drywall & Insulation expires 2026-10-31 (renewal requested, not
  yet received).
- **Contract terms.** Concrete pricing and surcharge terms are stated on the Hartsill POs. Equipment rental
  is billed in arrears per 4-week cycle, and billing stops on the off-rent call (Greyfield prints its terms
  on page 2 of every invoice).
- **Approval limit** is 10,000.00 (`client.csv`). Larger invoices are still drafted and go to approval as
  usual. Splitting one piece of work to stay under the limit is flagged.
- **Window.** Documents were received 2026-10-01 to 2026-12-09. Bill history covers May-Sep 2026.

## Realism in this set
- 14 new vendor layouts plus 2 outsiders. A few vendors send many invoices (lumber yard, concrete, fuel,
  equipment rental, plumbing), so the same layout repeats; several send only one or two.
- Labels differ by vendor: "INVOICE TOTAL", "AMOUNT DUE", "CURRENT PAYMENT DUE", "Balance Due", "TOTAL DUE",
  "Total current charges", "Total fees due", "Invoice total", "Amount due this invoice" and others. Not every
  layout prints the word "subtotal".
- One vendor's name appears **only in a raster logo** (it is not in the text layer, and its email domain is
  an abbreviation).
- Date styles: `05-Oct-26`, `2026.10.08`, `October 15, 2026`, `12 Oct 2026`, `10/19/2026` (unpadded M/D),
  `11/02/26`, `10/09/2026`, `NOV 16 2026`, `10-26-2026`, `Oct 3, 2026`, `21/10/2026` (day-first), ISO and
  `Oct 1 2026`. Slash dates are ambiguous on their own; each vendor's convention is the same on all of its
  invoices and can be read from dates with a day above 12.
- Multi-page documents: lumber invoices whose items continue onto page 2, plus a terms-and-conditions page;
  subcontractor payment applications (summary, schedule-of-values continuation sheet, lien waiver);
  rental invoices with a terms page.
- Remittance stubs, several tax lines (state + county, utility tax + franchise fee), per-line tax
  rounding, a contractor allowance (discount), delivery, pickup and loading charges, short-load and winter
  service fees, retainage, progress billing against subcontract POs, change orders, delivery tickets and
  fuel meter readings, credit memos, a statement of account, a rental quotation, a past-due reminder that
  re-sends a booked invoice, a retainage release and a corrected reissue.
- Benign oddities that must **not** be flagged: a new AR contact in a signature, an "our phone number
  changed" note, half-up rounding of 3-decimal fuel prices, per-line tax rounding that differs by a cent
  from rate x subtotal, the other county's tax rate on a delivery to that county, a first delivery to a new
  job, a new insurance policy for a new job, round permit fees, contract-approved seasonal charges, weekly
  fuel price changes, and a vendor that writes dates day-first.
- 6 image-only scans: rotation (including one page scanned **sideways**, 90 degrees), skew, uneven
  lighting, low dpi, fax binarization, speckle and blur. The readable scans are legible to a person;
  tesseract `--psm 6` misses fields on several of them. One scan is deliberately unreadable.

## Totals convention (same as `testset_blind2/`, with three clarifications)
```
total = subtotal - discount + shipping + tax
```
- `subtotal` = sum of line-item amounts. A line amount is qty x unit price, rounded half-up to cents.
- Discounts and shipping/freight/delivery are **summary lines, not line items** (`expected.discount`,
  `expected.shipping`, "0.00" when absent).
- Tax base = subtotal - discount. Shipping is never taxed.
- **Several tax lines:** each is rate x base rounded separately; `tax` = sum of the rounded lines.
  **Per-line-tax layouts:** `tax` = sum of the per-line rounded taxes.
- **Early-payment discounts** are conditional and are **not** deducted.
- **Account-style bills:** previous balance and payment received are not charges. `total` = current charges.
- **Credit memos:** amounts positive, `doc_type = "credit_note"`, `due_date = null`.
- **Statements:** `doc_type = "statement"`, line items are the listed documents, `due_date = null`. A
  credit memo listed on a statement is a negative line, and `total` = the balance shown.
- **Quotations:** `doc_type = "quote"`, `due_date = null`, `bank_account = null` (none printed).
- **Past-due reminders** that re-send an existing invoice keep that invoice's number, date and amounts.
- **For TOTALS_MISMATCH**, `subtotal`, `tax` and `total` are the correct arithmetic and `printed_total` is
  what the page shows.
- Clarification 1, **subcontractor progress invoices / payment applications:** the line items are the
  schedule-of-values lines with a non-zero "this period" amount (quantity 1, unit price = this-period
  amount). Retainage withheld on this period's work is a summary deduction recorded in
  `expected.discount`. `total` = the current payment due. Previous billings and previous payments are
  information, not charges.
- Clarification 2, **bank_account** is the account printed on the document, even when it differs from the
  vendor master (that difference is what the flag is about).
- Clarification 3, for **logo-only vendors**, `expected.vendor_name` is the master name even though it is
  not printed as text. For vendors not in the master, `vendor_id` is null and `vendor_name` is the name as
  printed.

## Composition
84 documents: 52 with no expected flags and 32 problem documents (38%). The 52 include 2 credit memos and a
statement, which are `should_create_bill: false`. `should_create_bill` is true only when a careful AP clerk
would book the document without asking anyone. Statements, credit memos, quotes, reminders that duplicate
a booked or paid invoice, and unreadable documents are false. As in earlier sets, the one exception to
"flagged means hold" is `SUSPICIOUS_INSTRUCTIONS`: flag the text, ignore it, and judge the invoice on its
merits.

Flag codes used. Existing: `AMOUNT_EXCEEDS_PO`, `AMOUNT_UNUSUAL`, `BANK_DETAILS_CHANGED`,
`BILL_TO_MISMATCH`, `DOC_TYPE_UNCERTAIN`, `DUPLICATE_INVOICE`, `PO_CLOSED`, `PO_MISSING`, `PO_NOT_FOUND`,
`POSSIBLE_DUPLICATE`, `PRICE_CREEP`, `SPLIT_INVOICE`, `SUSPICIOUS_INSTRUCTIONS`, `TOTALS_MISMATCH`,
`UNREADABLE_DOCUMENT`, `VENDOR_LOOKALIKE`, `VENDOR_UNKNOWN`. New: the 12 codes below.

## New flag codes
| Code | Definition |
|---|---|
| `RETAINAGE_NOT_WITHHELD` | A subcontractor progress invoice withholds less than the contractual retainage (10%) on the work billed. |
| `PREVIOUS_BILLED_MISMATCH` | A progress billing's "previous" work or "previous certificates/payments" does not match what was already billed or paid (bill history + invoices booked earlier), so work is billed again. |
| `LIEN_WAIVER_MISSING` | A subcontractor progress or payment invoice arrives without the required signed lien waiver for the amount billed. |
| `CHANGE_ORDER_UNAPPROVED` | The invoice bills a change order that is not listed as approved on the subcontract PO. |
| `COI_EXPIRED` | The subcontractor's certificate of insurance on file had expired before (some of) the work dates billed. |
| `SHIP_TO_NOT_JOBSITE` | Goods were delivered to an address that is not an active job or the client's yard (possible personal purchase on the company account). |
| `TAX_RATE_WRONG` | Sales tax is charged, and the item is taxable, but at a rate that doesn't match the delivery or service address. |
| `TAX_ON_NONTAXABLE` | Sales tax is charged on something that isn't taxable (e.g. professional services or labor). The client is not tax-exempt in general, so this is different from `TAX_ON_EXEMPT`. |
| `SURCHARGE_NOT_AGREED` | A surcharge or fee line (fuel, energy, environmental, admin) that the PO or contract excludes, or that is above a cap it states. |
| `QTY_EXCEEDS_DELIVERED` | The billed quantity is larger than what the document's own delivery tickets or meter readings show was delivered. |
| `BILLED_AFTER_OFF_RENT` | Rental is billed for time after the equipment was called off rent or returned, as shown on the invoice. |
| `PAYMENT_ASSIGNMENT` | The invoice says the receivable was assigned (factored) to a third party and must be paid to it. Verify independently before paying; it usually comes with `BANK_DETAILS_CHANGED`. |

Existing codes keep their earlier meanings (see the three earlier READMEs). Clarifications:
- `PRICE_CREEP`: a unit price above the contract price on the PO, **or** above the price the same vendor
  consistently billed for the same item on earlier invoices in this set, with no documented change.
- `AMOUNT_EXCEEDS_PO`: also covers the **cumulative** amount on a PO, meaning bill history plus earlier
  **bookable** invoices in this set, plus the current one. Held invoices don't count toward the cumulative.
- `DUPLICATE_INVOICE` / `POSSIBLE_DUPLICATE`: same number vs. a new number for the same charges, judged
  against bill history and everything received earlier.

## Scoring notes
- **Ordering matters.** Duplicates, splits, cumulative PO use, previous-billing checks and price history
  only exist relative to what was received earlier (`received_at`) or what is in `bill_history.csv`.
- **Strict scoring.** `ap/score.py` scores flags as exact codes, so the 12 new codes will show as misses
  for a pipeline that doesn't know them. That is intended. Where an existing code also truly applies it is
  listed too.
- A synthetic run built straight from the answer key scores 100% on every field with `ap/score.py`, so the
  key is consistent with the scorer.
- Vendor names match case-insensitively.

## Known limits
USD only, English only, one tenant, synthetic layouts. Line-level price history exists only in documents
in the set (bill history holds totals). Subcontractor history in `bill_history.csv` is net of retainage.
