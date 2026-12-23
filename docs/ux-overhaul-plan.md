# Biz-E navigation and page loading: how it works and why

From the UX overhaul of October 2026. Code comments refer to its item IDs (`1.3`, `2.2`), so the
ones they need are explained here. The audit, the work plan and what is still open are on the WB
board: `wb doc UX-OVERHAUL-PLAN` for the text, and assessment `UX-2026-10-01` for each item. Open
items belong to the `GL-UX-…` tasks.

## Goals (from the founder)

1. **Pages load fully on in-app navigation.** htmx boost must give the same page as a full load, with no refresh needed.
2. **Fix placement** of icons, buttons and sections. Some are poorly placed at a glance.
3. **One consistent UI style** across every screen.
4. **Five main tabs only:** Home (called Dashboard until !512), Production, Compliance, Sales, Settings. Everything else lives inside one of them. Planner and contract orders belong inside Production.

## Page loading

An in-app click is an htmx boosted request, and it must give the same page as a full load.

- **1.2 One page registry.** `app/ui/page_registry.py` lists every page: URL, section, sub-nav
  tab, title, permission and feature flag. The sidebar, sub-nav, breadcrumbs and the boosted
  navigation test all read it, so none of them can drift.
- **1.3 Page assets travel with the page.** A boosted response (`HX-Boosted`) carries its
  stylesheets and scripts inside `#page-content`. A full load keeps CSS in the head and scripts
  at the end of the body. Alpine starts after the swap settles.
- **1.4 One way to start a page script.** `bize.onPage(selector, init)` in
  `app/ui/shared/page-init.js` runs `init` on first load and after every boosted swap that
  contains `selector`, and tears down before the next one.
- **1.7 Back and forward reload from the server,** so a restored page is never inert.

`tests/e2e/test_boosted_navigation.py` checks every page in the registry both ways.

## Navigation

Five main tabs share one sub-nav, with at most four primary destinations each; the rest are
contextual actions on the page they belong to. The founder asked for this on 4 October 2026.
`app/ui/page_registry.py` is the current list of tabs and pages. Hub and some of the
Settings tabs came later. The table planned in October is in `wb doc UX-OVERHAUL-PLAN navigation`.

**Why contract orders live under Production:** a contract order is work Whistlebird makes for a customer. It drives planned batches, reserves customer-supplied materials, and is fulfilled by production runs, so its home is next to Planner. Two cross-links are meant to join them up (2.6, listed as open):
- the Planner shows contract-order demand, with each item linking to its order;
- a Sales customer's detail page lists that customer's contract orders, each linking into Production.

Keep existing URLs working. Where a page moves, keep the old URL as a 301 redirect, or just change which tab is marked active; don't break bookmarks.

- **2.1 One sidebar,** built from the registry with each tab's permission and feature gate.
- **2.2 One sub-nav.** `app/ui/templates/shared/section_tabs.html` serves every main tab, with at
  most four primary tabs (2.7).
- **2.3 Breadcrumbs** come from the registry for third-level pages. The back arrow goes one level
  up the same trail, and is hidden on a tab's own page.

Ask Johnny before removing a page outright. Moving or redirecting one is fine.
