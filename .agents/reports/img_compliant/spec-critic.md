# spec-critic: img_compliant
Verdict: gaps-found (no high-severity gaps; four medium gaps change what gets built)

Checked: tenant scoping, destructive data change, ACs, external surfaces, out of scope, and the spec's claims against the code.

## Sound
- Tenant scoping is decided and tested (AC5). Data model is "none", which is true.
- Out of scope is specific.
- `workflow_outputs`, `ProductImageRepository.workflow_image_versions` and `inventory_images`, and Pillow (`pillow>=13.0.0` is already a dependency) all exist as described.

## Gaps

GAP (medium): Surface 3 names the wrong data source. The Customs stock place cards are built from `GET /api/core/stock-position` (`places[].lots[]`, in `customs-stock.js` `loadPlaces`), not from `/api/core/inventory?type=final_product`. That inventory call only fills the "move" form dropdown (`loadMoveForm`). `stock-position` lots carry `id`, `name`, `stage` and `batch` but no `product_image_url` or `product_image_id`.
→ State which source to use. Options: (a) add the two keys to the stock-position lots in Core (additive, like the `process_id` change), or (b) fetch `/api/core/inventory?type=final_product` and join on lot id. Option (b) pulls the heavy enriched list, which hides sold-out lines and is paginated. Also state that "In progress" lots and Library stock lots (the `LIBRARY` regex branch) get the placeholder, because only finished lots resolve an image. The place-card grouping key is name plus stage, and the all-lots-same-image rule applies per that group. No AC covers surface 3.

GAP (medium): Surfaces 2 and 3 have no AC, and surface 4's summary card has none either.
- AC2 covers the excise API only.
- AC6 covers only "Customs settings and NP3 summary" in Playwright.
- The excise page thumbnails, the stock-card lot-group thumbnail (including mixed-image lots showing a placeholder) and the "Products in this pack" card are untested.
→ Add ACs for: the excise page thumbnails (heading, saved lines, returns); a stock group whose lots resolve to different images or to none; and the NP3 "Products in this pack" card. The first two could be unit-level on the Core `thumbnailForLots` rule or a Playwright check.

GAP (medium): "each returned product, now listed one per row" is an unspecified UI restructure. `excise.js:309` currently joins returns into one sentence (`qty unit product, ...`). The spec doesn't say what the row looks like. It also doesn't name the "Where these figures come from" and "Product cell of saved lines" templates, or which of `lines`, `entry.lines` and `problems` count as "each excise line".
→ Say exactly which arrays get `product_image_url`. The code has `lines`, `entry`, `problems`, `returns`, `cca_transfers` and `adjustments`; the spec lists only lines, returns and cca_transfers. Say whether `problems` entries and `entry.lines` are in or out. Give the return row layout, or declare it builder's choice. Add it to an AC.

GAP (medium): The lodged-period enrichment point is unstated, and a wrong choice would break AC2's "snapshot never contains it" rule.
- `excise.draft()` returns `{**lodged.snapshot, ...}`.
- `lodge()` builds its snapshot from `compute_lines`/`current`.
- If a builder adds the URL inside `compute_lines` or `draft()`, lodging stores it.
→ State that enrichment happens in the `get_excise_period` route (or a wrapper) after `draft()`, never in `compute_lines`. The AC2 test should lodge a period, read the row's `snapshot` from the DB, and assert there is no `product_image_url`. Also say the lodged snapshot's lines carry `product`, so name matching works. Snapshots are old but the key is stable.

GAP (low): The spec doesn't say that Compliance pages lack Core's image assets. No compliant template loads `product-image.js` or `product-image.css` (grep found none), and `ProductImage.thumbnail` only accepts `/api/core/(processes|inventory)/<uuid>/product-image?v=<uuid>`.
→ Add "load product-image.js and product-image.css on the four pages via the page head block" to the build notes (CLAUDE.md says to use head blocks for page-owned styles). Say the JS is reused as-is.

GAP (low): NP3 `products` has undefined behaviour in edge cases.
- `np3_audit()` is org-scoped but profile-gated (`profile.enabled`, programme). AC3 should say whether `products` is returned when the Compliance profile is disabled (an empty list, or still the final outputs?).
- The PDF path calls the builder with `audit`, so `products` would flow through. The paths for `np3_evidence_pdf.py` and the audit service are `app/features/compliant/np3_evidence_pdf.py` and `service.py`, not `modules/nz_alcohol/`.
→ Decide the disabled-profile case. Add a PDF-failure rule: an image that fails to decode renders the placeholder and does not fail the pack.

GAP (low): `workflow_outputs` is shared. Adding `process_id` also reaches `go_live.py:128/201` and `sales_excise.py:91`. The key is additive, so it is fine, but the spec should name `workflow_outputs`'s Core tests (or any API that serialises it) as in scope. If an existing test pins the exact dict shape of `final_outputs`, it must be updated, and the spec should say so. This is a Core change, so the AC8 "boundary" is the only AC touching it.
→ Add an AC or note for the Core `process_id` change, and check whether `/api/core/go-live` surfaces the dict.

GAP (low): AC8 is worded confusingly ("Compliance does not import Compliance into Core"). Intended: `app/core` never imports `app.features.compliant`. Fix the wording; the assertion is testable. Also confirm that importing `app.core.backend.product_image_routes.workflow_image_url` from a feature route is allowed. Process Design and Execution already do it, so the precedent exists.

## Out of scope / external surfaces
Both fine. No new routes. The only new outbound behaviour is the PDF JPEG conversion, which is local.

## Round 2
Verified against the code: `serve_core_css` and `serve_core_js` exist, and the inventory view template uses them the same way. The route-level enrichment, AC9, AC10 and AC11 and the stock-position join now close the four medium gaps from round 1.

Remaining, all low:
- GAP (low): the assumption "NP3 `products` follows the existing 409 for a disabled profile" is wrong. `np3_audit()` raises ValueError (409) only for an enabled profile with an invalid programme. A disabled profile returns normally, with empty rows. State that `products` is still returned (or is empty) for a disabled profile, whichever is intended. Both are testable, and the builder will just pick one.
- Note (low): the stock join uses the inventory list, and the enriched list hides sold-out lines when paginated. A lot missing from it gets the placeholder. That is harmless, but it is worth stating in AC10.
- The AC8 wording, the PDF decode-failure rule, and the tests-pinning-dict-shape note are now handled.

None of these would send the builder in a wrong direction. A builder can resolve the disabled-profile case with a one-line decision, and the existing ASSUMPTION structure covers it.
