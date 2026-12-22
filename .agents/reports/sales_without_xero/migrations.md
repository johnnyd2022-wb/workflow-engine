# Migrations: sales_without_xero

## sales_nx_invoices_001 + sales_nx_invoices_002 (SALES-NX-INVOICES, 2026-12-16)

Follows the founder decisions of 2026-12-16 (`wb doc SALES-NX-SPEC decisions`), which replace the
!844 spec's data model where they differ: no Xero push columns, paid marked by hand.

### sales_nx_invoices_001 (schema)
- Revises: `hub_product_001` (the single head of origin/main when cut).
- `xero_invoices`: add `source varchar(10) NOT NULL DEFAULT 'xero'` (the server default is the
  backfill: every existing row reads 'xero', catalogue-only, no rewrite), `authorised_at`,
  `authorised_by` (FK users SET NULL), `voided_at`, `paid_marked_at`, `paid_marked_by` (FK users
  SET NULL). `xero_tenant_id` NOT NULL -> NULL, guarded by
  `ck_xero_invoices_tenant_unless_bize` (`source = 'bize' OR xero_tenant_id IS NOT NULL`), plus
  `ck_xero_invoices_source`. Partial unique `(org_id, invoice_number) WHERE source = 'bize'`.
- `xero_invoice_line_items`: add `product_mapping_id` + composite FK to
  `product_mappings(org_id, id)` (NO ACTION rather than the spec's RESTRICT: same effect on a
  mapping delete, and an org delete can cascade to both tables in any order).
- New `sales_invoice_settings` (one row per org: identity, GST registration, numbering, logo).
- Destructive: **no**.
- Downgrade: refuses (RuntimeError) while any `source = 'bize'` invoice exists; otherwise drops what
  upgrade added and restores NOT NULL.

### sales_nx_invoices_002 (data: permission grant)
- Gives `sales.invoice.approve` (founder decision 7) to custom `org_roles` that hold `sales.record`,
  except Auditor-based ones. Idempotent. Downgrade removes exactly that string. Built-in roles get
  it in code (Admin, Staff, Sales).

### Verification
- Up/down/up (`upgrade head`, `downgrade -2`, `upgrade head`) on the private DB
  `workflow-engine-test_nxinv`: green. One head after.
- `alembic check`: nothing on this revision's objects except `ix_sales_invoice_settings_org_id`,
  which the model's TenantScoped `org_id` index implies. The unique constraint on `org_id` already
  serves that lookup, so I didn't add it. The DB has other drift that predates this revision.
- AC14 is pinned by `tests/test_sales_bize_invoices.py::test_ac14_*` against a throwaway schema.
  Existing Xero rows read `source = 'xero'` and keep their keys. The downgrade refuses while a
  Biz-E row exists and succeeds without one, and `xero_tenant_id` is NOT NULL again afterwards.
  `test_custom_roles_that_record_sales_*` pins 002 (grant, re-run, Auditor excluded, downgrade).
