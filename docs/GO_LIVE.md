# Going live with real money

What the system enforces in code, and what still has to happen before a client's real invoices flow
through it. Synthetic test sets measure the code; they cannot certify it. Real money needs a period of
shadow running on the client's own invoices.

## Enforced in code

**Nothing moves money.** The QuickBooks client can only call `query`, `bill`, `vendorcredit` and
`upload`. It has no payment endpoints. A Bill in QuickBooks is an unpaid payable, and paying it
remains a separate, human step in QuickBooks.

**Nothing is booked without a person.** With real QuickBooks, a Bill or Vendor Credit is created only
when someone approves it on the approval page. If QuickBooks errors, the item stays pending.

**Approval controls** (`ap/approvals.py`, enforced in the store, so a page or script cannot skip them):
- Overriding a hold needs a written reason.
- Changed bank or remit details (`BANK_DETAILS_CHANGED`, `BANK_CHANGE_VIA_NOTE`,
  `REMIT_ADDRESS_CHANGED`) need a ticked call-back confirmation: the vendor was called at the phone
  number on file, never one printed on the invoice or in the email.
- Each approver signs in with their own account (password + authenticator code), so the two approvers
  below are two real people.
- Two different approvers are needed for totals above the tenant's `approval_limit`, and for
  overriding a fraud hold (bank, lookalike vendor or domain, duplicates, split invoice, injected text).
- An invoice number already approved for the same vendor is refused, even with different punctuation.
- Rejecting needs one person.

**Fail-safe decisions.** Unreadable documents, statements and quotes go to review and never become
bills. A vendor not in the vendor master cannot be approved. The rules run on the raw text as well
as on the model's output, so a bank account the model failed to copy is still compared with the one
on file.

## Before the first real invoice

1. **Approver accounts.** *Done in code* (`ap/auth.py`): one account per person with password and
   authenticator code, lockout, session timeouts and an audit log (`python -m ap.auth --tenant <id> audit`).
   Still to do per client: create an account for each approver (never shared), give each their
   authenticator secret privately, disable accounts when people leave, and if approvers work from other
   machines run the page on an office server with a TLS certificate (`--host/--tls-cert/--tls-key/--public-host`).
2. **Onboard the client with `python -m ap.onboard`** (`init`, then `import --from <export folder>`, then
   `check`). Real client files stay in the data directory, outside the repo and OneDrive. Use real bank
   accounts, remit addresses, email domains, `requires_po` settings and **phone numbers** (call-backs use
   only the number on file), verified independently of any invoice. `check` must report no FAIL before the
   first invoice is processed.
3. **Tenant policy.** Run `scripts/calibrate_policy.py` on the client's paid-bill history. Then set
   by hand the facts it cannot infer: `approval_limit`, `bill_to_names` (legal name and DBAs),
   `sales_tax_exempt`, and contract prices if they are not on the POs.
4. **Client facts.** Write `tenants/<id>/facts.json` (`ap/facts.py` lists the sections): job sites and the
   client's own addresses with their tax county and status, sales-tax rates and non-taxable vendor
   categories, subcontractors' insurance expiry dates, retainage % and lien-waiver rules, rental terms.
   Enter them from the client's records and confirm them with the client, never from invoices. Keep them
   current: a job that starts or completes, a renewed insurance certificate or a rate change is a facts
   update, and a stale fact either lets a problem through or holds clean invoices.
5. **QuickBooks sandbox run.** Connect the client's sandbox with `ap.qbo_auth`, approve a handful of
   documents, and check the Bills, Vendor Credits and attachments in QuickBooks.

## Shadow mode (recommended: 4–6 weeks or ~300 invoices per client)

Run the pipeline on every incoming invoice while the AP team keeps working exactly as before. Each
week, compare its decisions with theirs:

| Measure | Bar before going live |
|---|---|
| Problem invoices it would have let through as bills | 0 on bank, vendor and duplicate fraud |
| Clean invoices held | low enough that reviewers read every flag (aim for under 10%) |
| Field errors on booked bills (amount, vendor, number, date) | under 1%, and none in amount or vendor |

`python -m ap.shadow report --tenant X --team <the team's weekly record>.csv` scores each week against
these bars and lists every miss (see the README). Before shadow mode, run the dress rehearsal
(`scripts/rehearse.py`) on a test set in the client's industry.

Every miss becomes a test case: add the document, with its identifying details removed, to a
regression set, fix the general cause, and re-run all sets.

## After go-live

- Keep the approval queue's history. `approvals.jsonl` is append-only, and the sqlite store keeps who
  approved what, when and why.
- Re-calibrate each tenant's policy every quarter as bill history grows.
- Re-run every test set after any change to prompts, rules, parsers or OCR. A change that helps one
  set can hurt another.
