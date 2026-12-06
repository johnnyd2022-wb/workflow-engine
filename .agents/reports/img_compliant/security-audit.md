# SECURITY: img_compliant
verdict: clean
scanned: semgrep(1 finding, pre-existing, out of diff), gitleaks(0), uv-audit(not run: no dependency change in diff)
manual_checklist: completed (chain stage, read-only; no code edited)
tests run: tests/test_img_compliant.py + tests/*/test_compliant_product_images.py = 15 passed

## Findings
none open.
- Semgrep csv-writer-injection at api_routes.py:799 is an existing line (blame b7e54a00, not in this diff): not this feature's, left alone.

## Attempted but clean
- Tenant isolation: workflow_outputs filters Process and Step by org_id; ProductImageRepository.workflow_image_versions and workflow_image both filter ProductImage.org_id == org_id AND process_id. Org comes from g.org_id in api_routes (_org_id) and is passed explicitly. A foreign process_id can only come from the caller's own workflow_outputs, so there is no user-supplied id on the new paths. PDF embed uses the same org-keyed lookup. Image URLs go to Core's /api/core/processes/<id>/product-image, which is @requires_auth and org-keyed (404 cross-org). Test ac5 covers same-name-different-org.
- JS stock-lot join: images come from the caller's own /api/core/inventory response (Core is org-scoped), matched by lot id from /api/core/stock-position (also org-scoped). No cross-org data enters.
- Lodged snapshot: _with_product_images builds new dicts ({**draft}, and with_image_urls copies each row); the shallow {**lodged.snapshot} in excise.draft is never mutated. lodge builds its own snapshot before the URL step, and the URL is added only to the response after commit. No URL can reach ExciseLodgement.snapshot.
- np3_audit: audit dict is built fresh per request; products added only to the response (json/csv/pdf), not persisted.
- XSS: all new JS uses el(..., {text:...}) / textContent (product name, workflow, reference); no innerHTML. ProductImage.thumbnail only sets img.src after a strict regex on /api/core/(processes|inventory)/<uuid>/product-image[?v=<uuid>]. Templates add only url_for-built static paths. reportlab: _products_story passes name and workflow through _text (escape + br); the placeholder is a literal. Image(BytesIO(jpeg)) takes server-generated JPEG only.
- PDF decoding: pdf_image catches UnidentifiedImageError/OSError/ValueError/DecompressionBombError. Stored bytes were already validated at upload by app/core/services/product_images.py (MAX_PIXELS 25M, DecompressionBombError handled), then thumbnailed to 240px and re-encoded, so no raw bytes pass into the PDF. RGBA decode of at most 25MP is bounded (~100MB worst case, in practice stored images are normalised webp). Residual: low, no action.
- Auth: new code adds no routes; the touched routes keep their existing decorators. CSRF unchanged (GETs only added).
- Secrets: gitleaks clean on origin/main..HEAD.

rule_added: none (no new vulnerable pattern found)
not_verified: uv audit (no lockfile or dependency change in the diff).
