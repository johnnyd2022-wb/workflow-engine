# How biz-e bills its customers

biz-e invoices customers with its own product. A customer's invoices are ordinary biz-e invoices
(`xero_invoices`, `source = 'bize'`) in biz-e's own organisation, with the same numbering, GST rules and PDF
template any producer gets. Code: `app/features/billing/`.

1. **Staff put a customer on a plan** on the admin site (organisation page, Billing): plan, price before GST,
   monthly or yearly, and the next invoice date. The price is the customer's own: changing the price list in
   `app/ui/legal.py` doesn't change it.
2. **The invoice makes itself.** The background worker (`xero-sync-<env>`, the one process that is always
   running) looks every hour. On the next invoice date it makes and approves an invoice for the period ahead,
   then moves the date on. `uv run workflow issue-customer-invoices` does the same by hand.
3. **The customer sees it** in Settings > Billing (administrators only) and downloads the PDF.

## Switching it on

Set `[billing] issuer_org_id` in `app/config/<env>.ini` to the ID of biz-e's own organisation, and fill in that
organisation's invoice details (Sales settings): legal name, GST number, payment instructions, due days and
logo. While the ID is empty nobody is invoiced. The staff page says when either is missing.

## Rules

- A period is invoiced once: `org_billing_invoices` is keyed on customer and period, and the invoice, its number
  and the next date are saved in one transaction.
- Missed runs are caught up, up to three periods. Further behind than that is treated as a wrong date: nothing is
  made and `billing_invoice_failed` (`TooFarBehindError`) is logged. The staff page shows when a date has passed
  with no invoice.
- Due date: the issuer's default due days, else the 20th of the following month.
- While a customer is suspended its next invoice date waits. When it is active again, a new period starts within
  a day and is invoiced then, and that becomes their billing day. The date only waits while the worker runs: if
  the worker is down while a suspension ends, up to three periods that include suspended time can be billed. Nothing is refunded for a period already invoiced. A closing customer keeps its date, and
  carries on from it if the account is reopened.
- A period whose invoice was voided isn't invoiced again automatically: make the replacement by hand in biz-e's own
  organisation, for the same contact, and the customer sees it.
- Payments are marked by hand on the invoice in biz-e's own organisation, as for any biz-e invoice.
- A customer only ever reads the invoices of its own contact there (`service._linked_invoices`). No request can
  set that contact.

Not built: emailing the invoice (needs an email service) and anything that happens when one is overdue beyond the
notice in Settings > Billing.
