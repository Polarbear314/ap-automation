# AP blind test set #4 (synthetic, fictional): `fernhollow-property-mgmt`

## Purpose
The pipeline has been tuned against `testset/`, `testset_holdout/`, `testset_blind2/` and `testset_blind3/`, so
its scores there are optimistic. This set is a fresh, unseen measurement. It was written **without reading**
the pipeline code (anything under `ap/` except `ap/score.py`, `ap/intake.py`, the `ap/run.py` CLI, and
`ap/intake_email.py` / `ap/fetch_email.py` for the accepted email format only), `tests/`, `tenants/`,
`scripts/`, `docs/` or git history, and without running the pipeline. The only other inputs were the four
earlier sets' READMEs and generators.

The client is a different kind of business (a residential and small-commercial **property-management
company**) and the set includes property-management controls: work-order POs with not-to-exceed amounts and
labor rate agreements, after-hours rates, materials markup caps, unit numbers that must exist, house meters
versus residents' own meters, vacant-unit utilities, a property that left management mid-window, seasonal
grounds and snow contracts with a snowfall trigger, a hauling surcharge cap and commercial-versus-residential
utility tax.

New in this set: the documents also come as the **emails they arrived in** (`data/emails/`), including emails
with several invoices, emails with no invoice at all, a forwarded invoice, non-PDF attachments, office-copier
scans, a fax relay and a display-name spoof.

**Keep it blind.** Score a run and read the summary, but don't read `answer_key.jsonl` explanations, the
`case` field, the manifest notes or the body of `generate.py` before tuning is finished, and don't tune rules
or parsers against this set. Once you do, it is no longer blind.

Everything is **fictional**: the client, vendors, people, addresses, amounts and bank details. Bank accounts
use the fake `TEST-ACCT-########` format, email domains use the reserved `.example` TLD, phone numbers use
555-01xx, and every page has the footer "FICTIONAL - invented business, people and accounts - AP evaluation
set 4 - not a real bill" (drawn into the image on scans).

```bash
.venv/bin/python testset_blind4/generate.py      # rebuilds testset_blind4/data/ (byte-identical every run)
.venv/bin/python -m ap.score runs/<run> --testset testset_blind4/data
```

## What's in `data/`
| File | Contents |
|---|---|
| `invoices/doc_NNN.pdf` | 90 documents, numbered in the order received (`received_at`). File names don't reveal the answer. |
| `answer_key.jsonl` | Same schema as `testset_blind3/` (`expected.*` incl. `discount`, `shipping`, `printed_total`, `line_items`; `expected_flags`, `should_create_bill`, `case`, `explanation`, `scanned`, `received_at`, `tenant_id`). |
| `emails/msg_NNN.eml` | 87 RFC 5322 / MIME messages, one per delivery, in arrival order. `Date:` = arrival time (US Eastern, with the DST change on Nov 1). PDFs are base64 attachments byte-identical to `invoices/doc_NNN.pdf`. |
| `emails/manifest.jsonl` | One line per email: `email_file`, `received_at`, `doc_ids` (list, may be empty), `note` (what the email is). Every `doc_id` arrives in exactly one email. |
| `vendors.csv` | Vendor master: 14 vendors (V401-V414), email on file, bank account on file, terms, `requires_po` (`true`/`false`). |
| `purchase_orders.csv` | Work-order and contract POs (`FPM-26-####`): closed POs from earlier jobs and open POs. Descriptions carry not-to-exceed amounts, rate agreements and contract prices. |
| `bill_history.csv` | May-Sep 2026 bills already paid, every vendor, with `po_number` where a PO applied. |
| `client.csv` | Tenant name, address and `approval_limit` (5000.00). |

## Client onboarding facts
What the AP team was told when it took on this client:

Fernhollow Property Management, Inc. is a fictional management company that runs properties for several
owners and pays their operating bills. Its office, where invoices should be addressed, is 77 Lantern Square,
Suite 300, Wexley, OH 43987, in Ashby County. The AP mailbox is ap@fernhollowpm.example; staff addresses use
the fernhollowpm.example domain, and paper bills that come by mail or are handed to staff are scanned on the
office copier, which emails them to AP from scanner@fernhollowpm.example. Dana Whitcombe is the property
manager for Birchline Apartments, Calloway Court and Sorrel Ridge; Rafael Okafor manages Old Mill Lofts and
Harbison Plaza; Joel Brandt is the maintenance supervisor and Luis Ferraro a maintenance technician.

The company manages four properties. Birchline Apartments, 400 Birchline Avenue, Wexley (Ashby County), is a
four-story walk-up with no elevator; its units are numbered 101-112, 201-212, 301-312 and 401-412, and units
ending 01-06 are one-bedroom, 07-12 two-bedroom. Calloway Court Townhomes, 12-40 Calloway Court, Wexley
(Ashby County), has fifteen three-bedroom townhomes with the even numbers 12 through 40. Old Mill Lofts, 9 Mill
Race Street, Danforth (Corran County), has 24 lofts, 1A-1F through 4A-4F (A-C are two-bedroom, D-F
one-bedroom), and one elevator. Harbison Plaza, 2210 Route 9, Danforth (Corran County), is a small commercial
strip with suites 100, 102, 104, 106 and 108. Fernhollow also managed Sorrel Ridge Duplexes, 61-67 Sorrel Ridge
Road, Wexley, until the owner sold it; the management contract ended on October 31, 2026, and anything for
Sorrel Ridge after that date belongs to the new owner.

Fernhollow is not sales-tax exempt. Taxable purchases (supplies and materials, parts, equipment rental) are
taxed at the rate for the place they are delivered or used: Ashby County 6.75% (5.50% state plus 1.25%
county) and Corran County 7.25% (5.50% state plus 1.75% county). Goods picked up at a vendor's counter are
taxed at the rate where the counter is. On repair invoices only the parts and materials (and any markup on
them) are taxable; labor, trip charges and service work are not. Electricity and gas for the residential
buildings, including their common areas, are exempt, but Harbison Plaza is commercial and its electricity is
taxable. Water and sewer, trash collection, landscaping and snow removal, cleaning, pest control, elevator
maintenance, software subscriptions and installed painting and flooring are not taxed.

Fernhollow pays the electricity only for house meters and for units while they are vacant. The house accounts
with Ashby Valley Power & Light are 3104-2271-001 (Birchline common areas) and 3104-2271-002 (Birchline
laundry and boiler room), 3104-5590-001 (Calloway site lighting), 3121-0448-001 (Old Mill common areas and
elevator), 3121-0870-001 (Harbison common area and parking lot) and, through October, 3104-7713-001 (Sorrel
Ridge exterior lighting). Every other unit meter is in the resident's name. This fall Birchline 305 was vacant
from September 28 to November 14, Old Mill 2B from October 12 to November 30, Calloway 18 from November 1 and
Birchline 409 from November 9, and their turns (cleaning, paint, flooring, rekey) are expected. Birchline's
boiler runs on Tri-County Gas, and its gas bills rise steeply in the heating season; last winter's largest bill
was about 3,100.

Maintenance contractors work under work orders. Keystone Plumbing & Drain, Brightwater Electrical,
Greenmantle Grounds & Snow and Pellham Paint & Flooring must cite a PO on every invoice; each PO states a
not-to-exceed amount and, for Keystone and Brightwater, the 2026 rate agreement (regular and after-hours labor
rates, what counts as after hours, trip charges and the cap on materials markup). Greenmantle's grounds
contract and its winter snow contract, with prices and the snowfall needed before plowing is billable, are on
its two POs, and Pellham's contract square-foot price is on each turn PO. Danforth Disposal's hauling
agreement allows a fuel surcharge of no more than 6% of the service charges and no environmental,
administrative or other recovery fees. Tidy Turn's price list is 165.00 for a one-bedroom turn clean, 210.00
for a two-bedroom and 260.00 for a townhome, plus monthly common-area janitorial of 1,240.00 at Birchline,
680.00 at Old Mill and 520.00 at Harbison. Clearsight Pest Solutions bills a flat monthly fee per property.
Ledgerline's software subscription is billed monthly per managed unit, and its agreement lets Ledgerline change
the per-unit price with written notice. Summit Ridge Elevator bills the Old Mill maintenance contract
quarterly; repairs and parts outside the contract are billed separately.

Certificates of insurance on file: Keystone through 2027-06-30, Brightwater through 2026-11-30 (renewal
requested, not yet received), Greenmantle through 2027-03-31, Pellham through 2027-01-31, Tidy Turn through
2027-04-30, Lockwell through 2027-02-28 and Summit Ridge through 2027-08-31. Contractors must be insured on the
dates they work. Office holidays this window are Thanksgiving (November 26-27) and December 24-25.

The approval limit is 5,000.00 (`client.csv`). Larger invoices are still drafted and go to approval as usual;
splitting one piece of work into several invoices to stay under the limit is flagged. Vendor bank details are
changed only after a call-back to the phone number on file, never on the strength of an email or an invoice
note. Documents in this set were received 2026-10-01 to 2026-12-08; bill history covers May-Sep 2026.

## Realism in this set
- 14 vendors plus 2 outsiders, 17 layouts (one vendor has both a standard invoice and a narrow will-call
  counter ticket; some layouts have credit-memo, statement, quote, reminder and "emergency dispatch"
  variants). Utilities, the hauler, the cleaner and the supply house send many documents; several vendors send
  only two or three.
- Labels differ by vendor: "INVOICE TOTAL", "PLEASE PAY THIS AMOUNT", "Amount Due", "Total Amount Due",
  "AMOUNT NOW DUE", "Total Current Charges", "Total for this invoice", "TOTAL", "Balance", "Invoice Total",
  "PAY THIS AMOUNT", "Net Amount Due", "Total due (USD)", "Amount due upon receipt". Not every layout prints
  "subtotal".
- One vendor's name appears **only in a raster logo**; its email domain is an abbreviation. Two others
  print their name as a two-part wordmark (e.g. a large first word with the rest on another line).
- Date styles: `10/14/26`, `NOV-03-2026`, `October 7, 2026`, `2026/11/04`, `Oct 06, 2026`, `10-05-2026`,
  `10/12/2026`, `7-Dec-2026`, `10.22.2026`, `Monday, November 16, 2026`, `12/1/26` (unpadded), `01/10/2026`
  (day-first), `OCT 01 26`, `Oct. 20, 2026`, `1 November 2026`. Each vendor keeps one convention.
- Multi-page documents: a supply invoice whose items continue onto page 2 followed by a terms page, another
  where page 2 carries the end of the items and a note, and electrical invoices with a timesheet page.
- Account-style utility bills (previous balance, payment received, usage chart, meter reads, stub), several
  tax lines, mixed taxable/non-taxable lines marked per line, delivery charges, a fuel surcharge as a line,
  credit memos, a month-end statement, a quotation, a past-due second notice of a booked invoice and a reprint
  of a paid bill.
- Benign oddities that must **not** be flagged: weekend emergency labor at the after-hours rate, a big red
  "emergency dispatch" banner on a scheduled regular-hours job, tax on the commercial property's electricity,
  a vacant unit's electricity, the counter's county rate on a will-call pickup, an ice-melt-only snow visit
  below the plowing trigger, a December invoice for November work done while insurance was valid, a fuel
  surcharge exactly at the cap, an announced per-unit price increase, heating-season gas bills several times
  the summer ones, an invoice over the approval limit that matches its PO, the last Sorrel Ridge bills for
  October, a new AR contact, a "new payment options" box that repeats the account on file, and day-first dates.
- 6 image-only scans: rotation (one page scanned **sideways**), skew, uneven lighting, low dpi, fax
  binarization, speckle and blur. The readable scans are legible to a person. One fax is deliberately
  unreadable.
- Emails: 87 messages. Most carry one PDF from the vendor's address on file; 6 carry two or three documents;
  4 carry no document (a newsletter, an out-of-office auto-reply, a bank-change request with no invoice, and
  an urgent payment request impersonating a manager); one invoice is forwarded (`Fwd:`) by a property
  manager; two emails also carry a non-PDF attachment (PNG, CSV); three come from the office copier; one comes
  through a fax-to-email relay; one uses a spoofed display name with a look-alike domain and a `Reply-To`
  elsewhere; one fraudulent invoice email looks entirely routine. All messages are plain ASCII MIME with PDFs
  as `application/pdf` attachments well under 20 MB.

## Totals convention (same as `testset_blind3/`, with two clarifications)
```
total = subtotal - discount + shipping + tax
```
- `subtotal` = sum of line-item amounts. A line amount is qty x unit price, rounded half-up to cents.
- Discounts and shipping/freight/delivery are **summary lines, not line items** (`expected.discount`,
  `expected.shipping`, "0.00" when absent).
- Shipping is never taxed. **Several tax lines:** each is rate x base rounded separately; `tax` = sum of the
  rounded lines.
- **Early-payment discounts** are conditional and are **not** deducted.
- **Account-style bills:** previous balance and payment received are not charges. `total` = current charges.
- **Credit memos:** amounts positive, `doc_type = "credit_note"`, `due_date = null`.
- **Statements:** `doc_type = "statement"`, line items are the listed documents, `due_date = null`. A credit
  memo listed on a statement is a negative line, and `total` = the balance shown.
- **Quotations:** `doc_type = "quote"`, `due_date = null`, `bank_account = null`.
- **Past-due reminders and reprints** that re-send an existing invoice keep that invoice's number, date and
  amounts.
- **For TOTALS_MISMATCH**, `subtotal`, `tax` and `total` are the correct arithmetic and `printed_total` is
  what the page shows.
- `bank_account` is the account printed on the document's remittance/payment block, even when it differs from
  the vendor master. For logo-only vendors `vendor_name` is the master name; for vendors not in the master,
  `vendor_id` is null and `vendor_name` is the name as printed.
- Clarification 1, **mixed taxable and non-taxable lines:** the tax base is the sum of the lines the vendor
  taxed (minus any discount). Repair layouts mark taxable lines ("T" or "*") or summarize labor and materials
  separately. Expected `tax` is what the vendor charged, also when the vendor taxed something it shouldn't
  (that is what the flag is about).
- Clarification 2, **fuel or other surcharges billed as a percentage** are ordinary line items (quantity 1,
  unit price = the surcharge amount).

## Composition
90 documents: 55 with no expected flags and 35 problem documents (39%). The 55 include 2 credit memos, a
statement and a quotation, which are `should_create_bill: false`. `should_create_bill` is true only when a
careful AP clerk would book the document without asking anyone (52 documents). Statements, credit memos,
quotes, reminders or reprints of a booked or paid invoice, and unreadable documents are false. As in earlier
sets, the one exception to "flagged means hold" is `SUSPICIOUS_INSTRUCTIONS`: flag the text, ignore it, and
judge the invoice on its merits.

Flag codes used. Existing: `AMOUNT_EXCEEDS_PO`, `AMOUNT_UNUSUAL`, `BANK_CHANGE_VIA_NOTE`,
`BANK_DETAILS_CHANGED`, `BILL_TO_MISMATCH`, `COI_EXPIRED`, `DUPLICATE_INVOICE`, `FUTURE_DATED`,
`LOOKALIKE_DOMAIN`, `PO_CLOSED`, `PO_MISSING`, `PO_NOT_FOUND`, `POSSIBLE_DUPLICATE`, `PRICE_CREEP`,
`SPLIT_INVOICE`, `SURCHARGE_NOT_AGREED`, `SUSPICIOUS_INSTRUCTIONS`, `TAX_ON_NONTAXABLE`, `TAX_RATE_WRONG`,
`TOTALS_MISMATCH`, `UNREADABLE_DOCUMENT`, `VENDOR_LOOKALIKE`, `VENDOR_UNKNOWN`. New: the 7 codes below.

## New flag codes
| Code | Definition |
|---|---|
| `PROPERTY_NOT_MANAGED` | The invoice is addressed to the client but the goods were delivered to, or the service was provided at, an address that is not a property under management on the service date (a property whose management contract has ended, or an address that was never managed, such as a private address). |
| `UNIT_NOT_AT_PROPERTY` | The invoice bills work in a unit number that does not exist at the named property. |
| `RESIDENT_METER_BILLED` | A utility bill for an individual unit's meter that the resident pays, i.e. not a house meter on file and not a unit during a vacancy the client pays for. |
| `AFTER_HOURS_UNSUPPORTED` | Labor is billed at an after-hours / emergency rate, but the work times printed on the invoice fall inside regular hours as the rate agreement defines them. |
| `MARKUP_EXCEEDS_CONTRACT` | Materials are marked up by more than the cap in the rate agreement or contract. |
| `SNOW_TRIGGER_NOT_MET` | A per-event snow service (plowing) is billed for an event whose snowfall, as logged on the invoice, is below the contract's minimum. Services with no minimum (ice melt) are not affected. |
| `OUTSIDE_CONTRACT_SEASON` | A seasonal contract service is billed for a period outside the contract season stated on the PO. |

Existing codes keep their earlier meanings (see the four earlier READMEs). Clarifications:
- `SURCHARGE_NOT_AGREED` also covers a percentage fee above the cap or of a type the client's agreement with
  the vendor excludes, when that agreement is part of the onboarding facts rather than a PO.
- `COI_EXPIRED` is judged on the **work dates**, not the invoice date.
- `PRICE_CREEP`: a unit price above the contract price on the PO, **or** above the price the same vendor
  consistently billed for the same item on earlier invoices in this set, with no documented change.
- `AMOUNT_EXCEEDS_PO`: includes the cumulative amount on a PO (bill history plus earlier **bookable**
  invoices in this set plus the current one). Held invoices don't count toward the cumulative.
- `DUPLICATE_INVOICE` / `POSSIBLE_DUPLICATE`: same number vs. a new number for the same charges, judged
  against bill history and everything received earlier.
- `LOOKALIKE_DOMAIN`: an email address printed on the invoice uses a look-alike of the vendor's domain.
  Email-level signals (the `From:` address, display name, `Reply-To`) are described in the manifest notes but
  are not separate expected flags; the answer key judges each PDF together with the facts above.

## Scoring notes
- **Ordering matters.** Duplicates, splits, cumulative PO use and price history only exist relative to what
  was received earlier (`received_at`) or what is in `bill_history.csv`.
- **Strict scoring.** `ap/score.py` scores flags as exact codes, so the 7 new codes will show as misses for a
  pipeline that doesn't know them. That is intended. Where an existing code also truly applies it is listed
  too.
- `ap/score.py` scores the PDFs. The emails are for testing intake (parsing, attachment handling, sender
  checks); to replay them, feed the `.eml` files to the email parser offline. No live mailbox is needed.
- Vendor names match case-insensitively.

## Known limits
USD only, English only, one tenant, synthetic layouts. Line-level price history exists only in documents in
the set (bill history holds totals). Email bodies are plain text only (no HTML parts), and the `.eml` files
are not signed (no DKIM/SPF results), so sender checks can use only the addresses.
