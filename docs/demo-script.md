# Demo script (GL-C06)

**Draft.** Not demoing until the go-live checklist is done (founder, 2026-10-26). The two
orgs and the order below are a starting point to rehearse and rewrite.

## Load the orgs

```bash
env -u ENVIRONMENT uv run python scripts/demo_orgs.py load     # prints the two sign-ins and one password
env -u ENVIRONMENT uv run python scripts/demo_orgs.py status
env -u ENVIRONMENT uv run python scripts/demo_orgs.py purge    # after the demo
```

`load` records the two org ids in `$UI_SHOTS_HOME/demo-orgs.json` (default
`~/.cache/workflow-engine-ui-shots/`), and `status` and `purge` act on those ids only. Run all
three with the same `UI_SHOTS_HOME`.

| Org | What's in it | Use it for |
|---|---|---|
| Demo · Kōwhai Distillery (new) | An admin, the Compliance (NZ Alcohol) plan, nothing else | "How fast do I get value?" |
| Demo · Harbour Spirits (established) | Months of history: two sites with their own licences, stock with suppliers, prices and expiries, gin and limoncello batches costed from their ingredients and traced to Xero sales, biz-e invoices, tastings, purchases, excise periods (two lodged, a backlog), a sale to a duty free shop, stock moves, stocktakes, NP3 evidence, liquor licences, contract orders, a team with different roles, sales tasks, cases | Specific questions |

On a deployed test site, staff set up and reset the same two businesses from the admin site's **Demo**
page instead (`app/admin_site/demo.py`). It is off until `[admin_site] demo_reset = on` (or
`ADMIN_DEMO_RESET=on`), and never available in production. A reset builds the replacement first, then
deletes the old one, and only ever deletes an organisation recorded in `demo_organisations`.
A reset also needs a database login that may delete and build organisations. A deployed admin site runs on its
own restricted login (`app/admin_site/db_role.py`), so there the page lists the demos but refuses to reset them.

The data is synthetic, built from the screenshot harness's seeds (`scripts/ui_shots.py`).
Whistlebird's own replay (`scripts/replay_whistlebird.sh`) has real customers and suppliers, so
it is not used in front of prospects.

## Scenario 1: a new setup, value fast (Kōwhai, about 10 minutes)

The point: from sign-up to "this batch went to these customers" without a consultant.

1. **Home → Getting started** (`/core/getting-started`). Six steps, in order, each one link.
2. **Set up a product workflow:** *Pick a template* → *Spirit: receive to bottle*. Say what
   comes switched on: ABV at bottling, batch numbers, the checks NP3 and Customs ask for.
3. **Count the stock you hold today:** add two botanicals and a neutral spirit with batch
   numbers. Opening stock is how they start without rebuilding history.
4. **Record your first batch:** *Record production step* → start a batch → record the first
   step. Two taps to any step.
5. **Connect Xero** (talk track only in the demo org): every authorised invoice takes its
   bottles off the oldest batch (FIFO), so the trace and the excise entry build themselves.
6. Close on the setup guide: what's done, what's next.

## Scenario 2: an established distillery, the exception loop (Harbour Spirits, 15–20 minutes)

The assessment's test: receipt → production → sale → exception → corrected trace and duty,
with every manual step visible. Pick the parts the prospect asks about.

| Question | Where | What to show |
|---|---|---|
| "What needs me today?" | Home (`/core/dashboard`) | Needs attention, the compliance score, this week's figures |
| "Where is everything at?" | Production (`/core`), Production board | Batches at different steps; *Record next step* |
| "A supplier recalls a botanical lot" | Trace and recall (`/core/sourcemap`) | From the lot to every batch and every customer invoice, and back |
| "What do I lodge with Customs this month?" | Compliance → Customs (`/compliant/nz-alcohol/customs`) | The entry in Trade Single Window's order, copy buttons, overdue months, the year's duty |
| "We sell to the airport duty free" | Customs → Transfers | Left out of duty; when it left, the carrier, the receipt |
| "Our stock doesn't match" | Customs → Stock, stocktake | Counted against expected, what explains the difference |
| "MPI verification is next month" | Compliance → NP3 | The checks, the evidence each has, what's overdue |
| "We make for other brands" | Production → Contract orders | Orders, customer-owned materials, dispatch to their CCA |
| "Who did what?" | Any batch → its history | Every step, who recorded it and when |
| "A batch is cloudy, stop it going out" | Inventory → the lot → *Hold…* | The lot already on hold (lab check pending): can't be used, sold or dispatched; the released one shows its history and who signed it off (GL-P02) |
| "A customer sent bottles back" | Sales → Overview → *Did stock come back?* | Credit note CN-0007 from Xero: one bottle back damaged (now its own lot, on hold), one still to decide; record *Fine*, *Destroyed* or *Credit only*. Bond returns appear on the excise draft as a possible credit (GL-P01) |
| "Run a recall drill" | Cases → *Recall drill: …* | The drill on a sold lot: every customer who got it, notices drafted (never sent), one acknowledged, what still blocks closing; nothing held because it's a drill (GL-P03) |
| "What does a bottle cost me, and what do I make on it?" | Sales → Analytics → Margins; the gin batch → its cost | Cost built from the botanicals, spirit, bottle and label that went in, then duty, then margin by month. Some months say *Includes estimated cost*, and why |
| "We have two sites" | Settings → Sites; Inventory; Customs | Gracefield makes it, Seaview stores it. Stock on its way between them, and each site's own excise entry |
| "We sell more than alcohol" | Compliance → Customs → Settings | The tonic water is marked as not alcohol, so it stays off the excise entry |
| "We credited a sale. Is the stock right?" | Sales → Analytics → Batch matching | Search for INV-1064. It was part credited by CN-0009: biz-e asks whether those bottles ever went out before it takes any stock |
| "We do tastings and markets" | Sales → Sales tasks, showing *Tastings*; *Tasting stock* | Outings planned, under way with stock out, and finished with what was sold and brought back |
| "Can my staff see everything?" | Settings → People | Roles for production, compliance, the cellar door and an auditor whose access ends by itself |
| "What days are we closed?" | Production board → *Closed days* | Two closed days coming up that the plan works around |

### Not in either demo

Have an answer ready, because these pages look empty or say they aren't set up:

- **Purchases** has bills, but says *Not using Xero*: it needs a real Xero connection, and a made-up one would fail to sync.
- **Producer Hub, the contract customers' own sign-in, food registration and AI assistants** aren't set up.
- **Overheads and closed stock months** are empty: they depend on a real set of accounts.

## Before the first real demo

- Founder rehearses both scenarios and rewrites this page in their own words.
- Decide whether the demo runs locally or on the deployed test environment (the loader refuses
  anything but the local test database today).
- Re-run `load` the morning of a demo: the dates are relative to today.
