# Source-to-sale product plan

Plan to turn biz-e into excellent **NZ craft-alcohol compliance software, from source to
sale**: the system a New Zealand distillery, brewery or winery trusts for production,
compliance and sales, from supplier lot to customer invoice.

This file holds what someone reading the code needs: the decisions behind the product, the
finish line, and the official guidance the rules came from. The checklist itself is on the WB
board.

| What | Where |
| --- | --- |
| Every plan item and whether it is finished | `wb sql "select title, status, task_id from work.assessment_items where assessment_id = 'S2S-2026-09-25' order by ord"` |
| The full text of a phase, with the merge request that delivered each part | `wb doc S2S-PLAN phase7` (phase0 to phase8) |
| The order the phases were planned in | `wb doc S2S-PLAN order` |
| Work still to do | the tasks named on the unfinished items, most of them `S2S-…` |

Item IDs (`1.3`, `4.7c`) in code, specs and old merge requests are the plan's, and the board
keeps them. Give a new item the next free number; don't renumber.

## Decisions already made

Don't reopen these without the founder. They were made on purpose.

| Topic | Decision |
| --- | --- |
| Pre-sales | Producers do sell stock before it's made. FIFO filling a sale from a later batch is correct, not an error. Make it visible, and give owners a choice of matching mode (1.1); never block it by default. |
| Partial fills | Whole units only for counted goods. Remainders go to a **Library stock** category by default, which can be sold, reused or written off (1.2). |
| Batch / lot IDs | No new lot-code concept. Orgs configure their own batch ID as a step prompt, and the production board already shows it (`core-active-batches-graph.js:140`). Label-run mapping (e.g. VATs to rolls of 500 labels) is org configuration. |
| Databases | At go-live a new production database holds real tenants, and a demo org lives in a test database (0.1). |
| Customs | The Customs page was placeholder data when this was written. 2.1 set the design rules it was then built to. |
| Module shape | NZ Alcohol is one module made of NP1/NP2/NP3, Customs and liquor licensing. Each part plugs into Core the way ABV does: required fields on the relevant steps when switched on, with no change to the producer's process (2.4). No second module is planned. |
| "Just works" | NZ producers expect it to work without setup or babysitting. Defaults must need no attention; control is opt-in. |
| Architecture | Follow the agreed feature-slicing plan (`.agents/plans/feature-slicing-plan.md`): slices under `app/features/<slice>/`, moved through the `register_routes(core_bp)` seam with no URL changes. Don't invent another split (5.1). |
| Excise | Built around what Customs taxes: alcohol **removed** from the licensed area, per lodgement period, with sales as the main source of removals (2.1). Stocktakes reconcile counted stock to lodged duty (2.6). |
| Access | Staff roles are permission sets enforced on the server, default deny; the UI only hides what the server already refuses (0.4). |
| Sites and licences | Business-specific. A site may have its own Customs licence (CCA), share one, or have none; the same for food registrations and liquor licences. The system adapts to whatever the business has; nothing assumes one licence per site. |
| Multi-site shape | Opt-in. When switched on, inventory items and manufacturing events (executions) are tagged to a site, and stock can move between sites. When stock moves, the compliance modules enforce their rules (e.g. Customs requirements for moving goods between CCAs). Single-site producers see no change. |
| Contract materials | Either way, seamlessly: the customer supplies materials, the producer does, or a mix, per order. |
| Contract duty | Either way, seamlessly: whoever the contract says is liable. The system records it per order and the excise module follows it. |
| Scheduling | A high-level planner for small and mid-sized producers, not per-workstation or IoT scheduling. |

## What excellent means

The finish line for this plan. Each outcome can be tested.

| Outcome | How we know |
| --- | --- |
| **Recall in minutes.** From any finished batch or supplier lot to a customer list with quantities and contacts. | A timed mock recall takes under 5 minutes and ends in an export, with no manual lookups. |
| **Stock you can trust.** Finished goods in the system match the shelf. | Stocktake variance on finished goods is under 1%, and every screen shows the same number. |
| **Excise from records.** Litres of alcohol (LAL) per period come from recorded removals and sales. | The producer checks a draft and lodges it, with no spreadsheet; a Customs stocktake reconciles counted stock to lodged duty. |
| **Right people, right data.** Staff see what their role needs. | A production user gets 403 from every sales endpoint and sees no revenue anywhere. |
| **Audit day is a download.** NP evidence pack, verification result and corrective actions are all in the app. | No manual assembly before a visit; the next verification date is always on screen. |
| **Live in a day.** A new producer goes from sign-up to a first traced sale in one sitting. | Template + Xero + go-live stocktake, with no back-dated history. |
| **Works on the floor.** Recording a step, scanning stock and attaching photo evidence work on a phone. | The main action is visible without scrolling at 390 px on every recording screen. |
| **Safe by default.** Admins use 2FA, production data is isolated, backups are restore-tested. | No admin can sign in with a password alone; a restore has been rehearsed. |

## Sources

Official guidance checked 25 Sep 2026. Re-check before building, because rules and rates
change.

- NZ Customs, [Entry lodgement timing](https://www.customs.govt.nz/business/excise/entry-lodgement-timing):
  lodgement periods, thresholds, due dates, nil returns.
- NZ Customs, [Record-keeping obligations for alcohol licensed manufacturing areas and off-site storage](https://www.customs.govt.nz/business/excise/alcohol-and-excise/record-keeping-obligations-for-alcohol-licenced-manufacturing-areas-and-off-site-storage):
  stock register, 7-year retention, NZ storage.
- NZ Customs, [CCA licence holder guide: licensed manufacturing area](https://www.customs.govt.nz/media/vitaw55u/customer-guide-cca-licence-holder-licensed-manufacturing-area-alcohol-products-oct-2018.pdf):
  at-least-annual stocktakes; confirmed losses are dutiable and must be reported. (Oct
  2018 PDF; this link returned 404 on 25 Sep 2026, and the wording was confirmed from
  Customs' own search excerpts. Find the current guide on customs.govt.nz.)
- NZ Customs, [Excise duty remissions](https://www.customs.govt.nz/business/excise/excise-duty/excise-duty-remissions):
  damaged, destroyed, lost, stolen and faulty goods; form NZCS 277.
- NZ Customs, [Pay excise duty and other charges](https://www.customs.govt.nz/business/excise/pay-excise-duty-and-other-charges/).
- NZ Customs, [Moving products excise-unpaid](https://www.customs.govt.nz/business/excise/alcohol-and-excise/moving-products-excise-unpaid)
  and [Customs-controlled areas](https://www.customs.govt.nz/business/customs-controlled-areas):
  CCA-to-CCA transfers without duty need prior approval, with records of every movement
  (7.1d). Checked 28 Sep 2026.
- Planning concepts for 7.3: MRPeasy, [What is a master production schedule](https://www.mrpeasy.com/blog/what-is-master-production-schedule/)
  (MPS and available-to-promise); User Solutions, [Rough-cut capacity planning](https://usersolutions.com/blog/rough-cut-capacity-planning);
  Nexelem, [Finite vs infinite capacity planning](https://nexelem.com/en/blog/finite-vs-infinite-capacity-planning-which-approach-fits-your-factory/);
  BrewPlanner, [Brewery production scheduling](https://brewplanner.com/blog/how-to-build-a-brewery-production-schedule-that-maximizes-tank-utilization)
  (backward-scheduled tank timelines).
- Google, [OpenID Connect](https://developers.google.com/identity/openid-connect/openid-connect):
  ID token claims (`sub`, `email_verified`, `hd`) for 0.5.
- [Sale and Supply of Alcohol Act 2012](https://www.legislation.govt.nz/act/public/2012/0120/latest/DLM3339333.html)
  and its regulations, for 2.5.
