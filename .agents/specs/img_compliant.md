# SPEC: img_compliant
status: built
name: Product images in Compliance (IMG-COMPLIANT)
slug: img_compliant
blueprint: app/features/compliant/ (existing feature; no new blueprint)
url_prefix: /compliant, /api/compliant (existing)

## Description
Show the Core final-product photo (MR !776) wherever a finished product appears in the NZ Alcohol
Compliance module, so an auditor recognises a product faster. Compliance never stores or copies an
image: it asks Core which image applies (Core's `ProductImageRepository`, through Core's
authenticated image endpoints for pages and through the repository for exports), and shows Core's
placeholder frame when there is none. Core never imports Compliance.

### Identity rule (founder rule, 2026-12-01, from the review of !790)
1. **A name, label or any other display string is never an identifier.** That covers workflow names,
   output names, product names, customer names and SKUs typed by users. Identity, joins, lookups and
   image resolution use real keys: UUIDs or foreign keys.
2. **UUIDs are never shown to users.** That covers visible text, `title` attributes, the PDF and exports.
   APIs may carry ids for the frontend to call back with.
3. **When labels collide, the label is disambiguated, not the identity.** Show
   "Workflow name – Output name", and add more context only if that still collides. Never silently pick one.

The founder rejected the first version of !790, which matched by output name with "first workflow by
name wins". This version resolves every image by key:
- **A workflow's final output** is identified by its workflow (`process_id`). An output has no id of its
  own, and the photo belongs to the workflow. Its image is
  `ProductImageRepository.workflow_image_versions`, served at `/api/core/processes/<id>/product-image?v=`.
  Core's `go_live.final_outputs_by_workflow` lists every final output with its workflow id and never
  merges outputs by name.
- **A stock or excise lot** (inventory item id) follows its recorded batch through Core's
  `ProductImageRepository.inventory_images`, served at `/api/core/inventory/<id>/product-image?v=`. A
  group of lots shows one image only when every lot resolves to the same one; otherwise it shows the
  placeholder, or each lot's own image where lots are listed.
- **A Customs product profile** links to its workflow by a new nullable
  `compliance_alcohol_product_profiles.process_id`. An unlinked profile shows the placeholder and a
  picker until a person chooses the workflow. It is never matched by name at read time.

## Users & permissions
- roles: any signed-in member who can already see the Compliance page (unchanged); image bytes are
  served by Core's existing `@requires_auth` endpoints and access policy.
- tenant_scoped: yes. Every image lookup is keyed on the request's `g.current_org_id`; a name or lot
  shared with another organisation never resolves to that organisation's image.

## Surfaces
1. Customs settings → Products (`/compliant/nz-alcohol/customs/settings`, API
   `GET /api/compliant/nz-alcohol/excise/products`): a thumbnail beside each product name, from the
   linked workflow (`process_id`).
   - Excise still counts a product by its name, which is the duty engine's existing rule and out of scope
     here (see AUDIT-NAME-AS-ID). So rows stay one per name.
   - A row lists `workflows` (`process_id` plus a disambiguated label) to choose from when it is unlinked
     or more than one workflow makes it. The page shows them as a "Workflow that makes …" select.
   - `PUT` takes `process_id`, and only one of the caller's own workflows is accepted.
   - A row with no profile yet that exactly one workflow makes *is* that workflow's output, so its
     `process_id` is the output's own key.
2. Customs entry (`/compliant/nz-alcohol/customs`, API `GET /api/compliant/nz-alcohol/excise`):
   - `compute_lines` records each lot's `item_id` on removals, returns and transfers. That is an id, not
     an image, so it is stored in new lodgement snapshots.
   - The route adds `product_image_url`, resolved per lot, after `excise.draft()`: on each removal,
     return and transfer, and on each line when all its lots share one image. It copies every nested row,
     so a stored snapshot never holds a URL.
   - Periods lodged before lot ids were kept show the placeholder.
   - The page shows the line's photo on each breakdown heading. When the line's lots come from different
     workflows, each removal shows its own lot's photo instead.
   - The Product cell of saved lines and each return row also get a photo.
3. Customs stock (`/compliant/nz-alcohol/customs/stock`): the place cards are built from Core's
   `/api/core/stock-position` (lots carry `id`, no image keys). The page also fetches Core's
   `/api/core/inventory?type=final_product` (already fetched for the move form) and joins on lot id.
   Each product row groups lots by name, stage *and* `product_image_id`, which is one per workflow, so
   two workflows' same-named lots become two rows. Colliding labels read "Workflow – Product", using
   Core's display `process_name`. A row shows the image only when every lot in it resolves to the same
   `product_image_id`, else the placeholder.
   In-progress lots have no Core image, so their rows show the placeholder. Library stock stays a
   plain text list.
4. NP3 audit pack: `GET /api/compliant/np3-audit` returns `products`, one per workflow final output
   (`label`, `name`, `workflow`, `process_id`, `product_image_url`). `label` is disambiguated:
   `Output`, then `Workflow – Output`, then `… (final step)`, then a number. The summary page shows a
   "Products in this pack" card, and the PDF export (`?format=pdf`) gets a "Finished products" section
   with each label and a resized image or a drawn placeholder. No id appears in either.

## Acceptance criteria
- AC1: The Customs products API returns `product_image_url` for a product whose workflow has an image
  (`/api/core/processes/<process_id>/product-image?v=<version>`), and `null` for one without.
- AC2: The excise period API returns `product_image_url` on every line, return and CCA transfer,
  resolved from each removal's lot id for the requesting org. A lodged period gets it at read time, and
  the stored lodgement snapshot never contains it.
- AC3: The NP3 audit JSON returns `products`, one per workflow final output, with
  `product_image_url` set or `null`.
- AC4: The NP3 PDF embeds a resized image (longest side ≤ 240 px, JPEG) for a product with an
  image, and a drawn placeholder (no image object) for one without; the pack renders in both cases.
- AC5: Another organisation's image never appears: with org B owning a workflow and image whose
  final output has the same name as org A's product, org A's products API, excise API, NP3 JSON and
  NP3 PDF all carry no image (no URL, no embedded image), and org B's image URL returns 404 to org A.
- AC6: Pages show Core's placeholder frame (`.product-image` without an `<img>`) when a product has
  no image, and the photo when it has one (Playwright: Customs settings product cards and the NP3
  summary's "Products in this pack" card).
- AC9: The Customs entry page shows a product thumbnail on each breakdown heading and each return row
  (Playwright).
- AC10: A Customs stock product row shows the image when all its lots share one image, and the
  placeholder when its lots have different images or none (JS unit test of the grouping rule, plus
  Playwright for the rendered row). A lot missing from Core's inventory list (for example sold out)
  counts as "no image", so its group shows the placeholder.
- AC7: Adding images keeps the NP3 PDF small: for a sample pack with 3 products whose stored images
  are 720 px WebP, the PDF grows by less than 150 KB over the same pack without images. The before
  and after sizes are reported in the MR.
- AC8: the Core modules this feature reads (`go_live.py`, `product_image_routes.py`,
  `product_image_repo.py`, `models/product_image.py`, `services/product_images.py`) never import
  `app.features.compliant` (asserted by a test). `app/core` as a whole already has two older imports
  (`db/migrations/env.py`, `db/repositories/inventory_repo.py:665`), reported in the MR, not changed.
- AC11: A lodged period's stored `ExciseLodgement.snapshot` contains no `product_image_url` after
  lodging, while the API read of that lodged period does.
- AC12: Two workflows with identically named final outputs each show their own image: in NP3 JSON,
  pages and the PDF (two embedded images), in excise removals and in stock rows. The Customs product
  they share shows the placeholder and a two-option, disambiguated choice until a person picks one,
  then shows that workflow's photo. Picking another org's workflow is refused (400).
- AC13: Renaming a workflow or its output doesn't change or break which image shows: Customs rows,
  NP3 and excise lines still show that workflow's photo.
- AC14: The migration backfill links a legacy profile only when exactly one workflow in its org has a
  matching final output. Ambiguous or unmatched profiles stay unlinked and show the placeholder.
- AC15: Colliding labels render disambiguated (Python `disambiguate`, JS `CustomsUI.disambiguate`,
  and Playwright on stock rows, NP3 and the Customs picker).
- AC16: No UUID-shaped string appears in rendered page text or `title` attributes (Playwright, all
  four pages), or in the PDF text.

## Data model
- changes: `compliance_alcohol_product_profiles.process_id` (UUID, nullable), with a composite FK
  `(org_id, process_id) → processes(org_id, id) ON DELETE SET NULL (process_id)` and an index
  `(org_id, process_id)`. The migration is `alcohol_product_workflow_001`, with a backfill only where
  unambiguous.
- destructive: no. The change is additive. The downgrade drops only the new column, index and FK.

## External surfaces
- none new. Reuses Core's authenticated image endpoints. No new routes.

## Assumptions (unattended run)
- ASSUMPTION: excise duty still counts a Customs product by its name (`AlcoholProductProfile.inventory_name`
  matched against lot names in `excise.compute_lines`). That is the existing duty engine, not part of this
  MR. Moving it to ids is the repo-wide AUDIT-NAME-AS-ID item. This MR keys every *image* by id, and keeps
  Customs rows one per name only because the duty engine does.
- ASSUMPTION: an output has no stable id of its own, and its photo belongs to its workflow, so a final
  output's key is its workflow id (plus its position in the final step, used only to keep the NP3 list
  in order).
- ASSUMPTION: Core change: `go_live` gains `final_outputs_by_workflow`, which shares `_ordered_steps`
  with `workflow_outputs`, so the "which step is final" rule stays in one place. `workflow_outputs` is
  unchanged.
- ASSUMPTION: a Customs row with no profile that exactly one workflow makes is identified by that
  workflow's id, because the row is that output. A row two workflows make waits for a person's choice.
- ASSUMPTION: the framework audit pack (`audit_pack.html`) is a checksummed snapshot of records and
  controls with no product references, so it is left unchanged. CSV exports can't carry images and are
  unchanged. The licensing pack PDF has no product references and is unchanged.
- ASSUMPTION: the dashboard's `renderProducts` in `compliant.js` targets `[data-alcohol-products]`,
  which no template renders, so it is left alone.
- ASSUMPTION: PDF images are converted to JPEG (quality 72, longest side 240 px, transparency
  flattened on white). Rejected: embedding Core's 720 px WebP, which costs 3–4x the bytes per image.
- ASSUMPTION: the four Compliance templates load Core's `product-image.css` and `product-image.js`
  (`core.serve_core_css` / `core.serve_core_js`) rather than copying them.
- ASSUMPTION: `products` is independent of the NP3 rows: a disabled profile (which returns empty rows)
  still gets the org's products, and an enabled profile with an invalid programme keeps the existing 409.
- ASSUMPTION: a stored image that Pillow can't decode becomes the PDF placeholder, never a failed export.

## Out of scope
- Uploading or editing images from Compliance (Core owns that).
- Product images on Wine, Licensing, Food registrations, Premises and Tastings pages.
- Emailing the pack to an auditor (AUDIT-CONNECT, parked).
