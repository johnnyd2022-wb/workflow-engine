# Production planner

The planner turns what you need to make into physical batches. It shows when each product runs
out, and it says whether a batch can start. Open **Production → Planner**. Anyone with
`production.view` can read it. Planning, changing or starting batches needs `production.record`.

The exact rules, every formula and worked examples are in the spec:
[`.agents/specs/production-planning.md`](../.agents/specs/production-planning.md).

## Stock cover

For each product (a workflow output) that sells, has a stock target, or has a product mapping:

- **Rate**: units sold a week over the chosen window (4–52 weeks, default 12), from your connected
  sales source. A new product is rated over the weeks since its first sale (at least 2).
- **Seasonal adjustment**: once a product has a year of its own sales, its rate is scaled by how
  last year's coming weeks sold against the weeks just before them (×0.25 to ×4).
- **On hand**: lots made as this product at this site that aren't expired, on hold or under a
  quality hold, less what an unfinished batch has already used, and whose Ready Date has come.
  Lots with no workflow output, such as bought-in, imported or legacy stock, are not counted yet.
- **Resting**: lots still waiting for their Ready Date (for example a three-week wait after
  bottling). They aren't stock today: each counts from its Ready Date, like a planned batch. A
  lot whose Ready Date wasn't recorded counts as ready now (it can be used now), and the row says so.
- **Planned / blocked / ordered**: output of batches that can go ahead, output of blocked batches
  (shown on its own, not counted as stock) and open manual orders.
- **Runs out on**: the first day stock runs out, using each resting lot and each batch from its
  ready date and each order on its due date.
- **Suggestion**: with a weeks-of-cover target, the whole batches to plan and the date to plan them
  by. **Plan it** turns the suggestion into planned batches in one step.

Anything the planner can't work out stays blank and gives the reason. It never guesses.

## Sales waiting for stock

An approved sale whose stock hasn't been taken yet shows in the Planner as **Sold**: one entry per
product, with the total still waiting. It goes down as finished batches fill the sales, and closes
when none are left. Sales count from the go-live date, for up to 180 days. Drafts don't count,
and credited goods come off. Cancelling an entry dismisses those sales; only new ones bring it back. A
product must be linked to its workflow output in Sales. Nothing is planned until you ask.

## What planned batches need

When a planned batch uses something another of your workflows makes, that shows in the Planner as
**Ingredient**: one entry per product, with the total the planned batches still need and the day the first
of them starts. It follows the plan: fewer batches, less needed. Stock on hand comes off when you plan it.
If you've also typed an order for the same product, the two are planned as one need, the larger of them.
Contract orders and sales are always on top. Two workflows that each need the other's product ask for
nothing. Cancelling an entry dismisses it for those batches. Nothing is planned until you ask.

## Planning a demand

Planning a demand nets it against stock on hand and batches already planned for other orders,
earliest due first. A resting lot only meets an order due on or after its Ready Date. It then rounds the shortfall up to whole batches and dates them back from the
due date along the workflow's step timings. A contract order is met only from that
customer's stock and from goods its own linked batches have made, whoever owns them. What an open order
still needs of those goods isn't counted as your spare stock; anything made beyond it is. Each batch keeps a snapshot of its quantity, timing and workflow version, so a
later settings change doesn't alter it.

With several sites, **Choose for me** plans it at the main site if that site can make it, else at the
first site that can. For NZ alcohol that means a food registration covering manufacturing that day and,
for a product with a Customs profile, a Customs manufacturing licence, once you've recorded one against a
site. A site you pick yourself is refused only when it can't make the product and another site can. If no
site can, it's planned anyway and the card says what's missing. Stock is still counted at one site at a time.

The board shows batches by day, week or month. You can change priority, pin or move a date, or
cancel a batch. Started batches can't be changed.

## When the plan changes by itself

The planner keeps unstarted, unpinned batches right as things change, and lists what it did under "What the
planner changed". It does this when you change the plan, when you open the board or Planner, and as soon as
a batch step is finished, a batch ends, a quality hold is placed or released, or a lot's Ready Date or
expiry changes. An open board updates itself, unless you have a card open: then it tells you to reload.

## Starting a batch

**Start** works only when every check passes at that moment:

- **Inputs another workflow makes**: the material check looks for the other workflow's output in stock,
  then for batches of it being made or planned, from the day they can be ready. Batches made for a contract
  order never count: that stock goes to the order. A batch that counts on
  one not made yet waits: it can't start until that stock exists and you check materials again.
- **Materials**: the latest material check found enough, and the lots it holds are still there,
  not on hold, not expired and not taken by another batch.
- **Capacity**: the site's resource groups aren't over capacity on any day the batch uses them.
  A site with no capacity settings isn't limited.
- **Compliance**: the site's compliance module allows production that day. For NZ alcohol, a food
  registration must cover manufacturing at the site.
- The workflow hasn't changed since planning, the proposed start is today or earlier, and the
  order is still open.

Each blocker is shown as a sentence. Starting creates the execution once, even if you press it
twice.

## Closed days

Under **Planning settings, Closed days**, close a site for a day with a reason, such as a verification
visit or a stocktake. biz-e doesn't add these itself: a booked visit isn't recorded anywhere else, so
somebody has to enter the day. Batches that aren't pinned, and that nobody placed by hand, move so no step
works that day; waiting time isn't affected. A batch that stays can't start until it's moved. Opening the
day again doesn't move batches back.

## Not done yet

- Lots with no workflow output aren't counted as stock (design review P4).
- Planned dates are not delivery promises, and planning never reserves finished stock.
