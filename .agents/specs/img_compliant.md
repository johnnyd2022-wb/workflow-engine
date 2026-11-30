# SPEC: img_compliant
status: approved-unattended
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

Two Core resolution rules are reused, never re-implemented:
- **By product (name)**: Compliance identifies a product by the name of a workflow's final output
  (`go_live.workflow_outputs`, which the Customs products list already uses). The product's image is
  that workflow's image (`ProductImageRepository.workflow_image_versions`), served at
  `/api/core/processes/<id>/product-image?v=<version>`.
- **By lot**: a stock lot's image follows its recorded source execution
  (`ProductImageRepository.inventory_images`, exposed per lot by Core's `/api/core/inventory`
  `product_image_url` / `product_image_id`). A group of lots shows an image only when every lot in it
  resolves to the same image (Core's `ProductImage.thumbnailForLots`).

## Users & permissions
- roles: any signed-in member who can already see the Compliance page (unchanged); image bytes are
  served by Core's existing `@requires_auth` endpoints and access policy.
- tenant_scoped: yes. Every image lookup is keyed on the request's `g.current_org_id`; a name or lot
  shared with another organisation never resolves to that organisation's image.

## Surfaces
1. Customs settings → Products (`/compliant/nz-alcohol/customs/settings`, API
   `GET /api/compliant/nz-alcohol/excise/products`): a thumbnail beside each product name.
2. Customs entry (`/compliant/nz-alcohol/customs`, API `GET /api/compliant/nz-alcohol/excise`):
   `lines[]`, `returns[]` and `cca_transfers[]` each get `product_image_url` (not `entry.lines`, which
   are per tariff item, nor `problems`/`adjustments`). The URL is added in the route, after
   `excise.draft()` returns, so neither `compute_lines()` nor `lodge()` ever sees it. The page shows the
   thumbnail on each product heading in "Where these figures come from", on the Product cell of saved
   (older lodged) lines, and on each returned product: the returns note becomes the same sentence
   followed by a list, one row per return (thumbnail, quantity and unit, product, date).
3. Customs stock (`/compliant/nz-alcohol/customs/stock`): the place cards are built from Core's
   `/api/core/stock-position` (lots carry `id`, no image keys). The page also fetches Core's
   `/api/core/inventory?type=final_product` (already fetched for the move form) and joins on lot id.
   Each product row (grouped by name plus stage, as today) shows the lot-group thumbnail: the image
   only when every lot in the group resolves to the same `product_image_id`, else the placeholder.
   In-progress lots have no Core image, so their rows show the placeholder. Library stock stays a
   plain text list.
4. NP3 audit pack: `GET /api/compliant/np3-audit` returns `products` (name, workflow,
   `product_image_url`); the summary page shows a "Products in this pack" card; the PDF export
   (`?format=pdf`) gets a "Finished products" section with each product's name, workflow and a
   resized image or a drawn placeholder.

## Acceptance criteria
- AC1: The Customs products API returns `product_image_url` for a product whose workflow has an image
  (`/api/core/processes/<process_id>/product-image?v=<version>`), and `null` for one without.
- AC2: The excise period API returns `product_image_url` on every line, return and CCA transfer,
  resolved by product name for the requesting org; a lodged period gets it at read time and the
  stored lodgement snapshot never contains it.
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

## Data model
- changes: none
- destructive: no

## External surfaces
- none new. Reuses Core's authenticated image endpoints. No new routes.

## Assumptions (unattended run)
- ASSUMPTION: product identity in Compliance is the final-output name (the existing Customs rule).
  When two workflows have a final output with the same name, the first by workflow name wins —
  the same workflow the Customs products list already shows as "From <workflow>". Rejected:
  showing no image on ambiguity (hides a correct image in the common one-workflow case).
- ASSUMPTION: excise lines, returns and transfers resolve by product name, not lot, because a
  lodged snapshot holds no lot ids and lines aggregate many lots. Rejected: per-lot lookup on
  draft lines only (two answers for the same product depending on lodged state).
- ASSUMPTION: Core change — `workflow_outputs` entries gain a `process_id` (string). One additive
  key, so Compliance does not re-derive "which workflow makes this product". Rejected: copying
  the terminal-output query into Compliance.
- ASSUMPTION: the framework audit pack (`audit_pack.html`) is a checksummed snapshot of records and
  controls with no product references; it is left unchanged. CSV exports cannot carry images and
  are unchanged. The licensing pack PDF has no product references and is unchanged.
- ASSUMPTION: the dashboard's `renderProducts` in `compliant.js` targets `[data-alcohol-products]`,
  which no template renders; it is left alone.
- ASSUMPTION: PDF images are converted to JPEG (quality 72, longest side 240 px, transparency
  flattened on white). Rejected: embedding Core's 720 px WebP (3–4x the bytes per image).

- ASSUMPTION: the four Compliance templates load Core's `product-image.css` and `product-image.js`
  (`core.serve_core_css` / `core.serve_core_js`) rather than copying them.
- ASSUMPTION: `products` is independent of the NP3 rows: a disabled profile (which returns empty rows)
  still gets the org's products; an enabled profile with an invalid programme keeps the existing 409.
- ASSUMPTION: a stored image Pillow cannot decode becomes the PDF placeholder, never a failed export.
- ASSUMPTION: adding `process_id` to `workflow_outputs` also reaches `go_live_status` (JSON) and
  `sales_excise` (reads names/units only); tests that pin the dict shape get updated, none found.

## Out of scope
- Uploading or editing images from Compliance (Core owns that).
- Product images on Wine, Licensing, Food registrations, Premises and Tastings pages.
- Emailing the pack to an auditor (AUDIT-CONNECT, parked).
