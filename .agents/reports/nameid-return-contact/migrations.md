# Migrations: NAMEID-RETURN-CONTACT (2026-12-07)

| Revision | Tables | Destructive | up/down/up |
|---|---|---|---|
| `nameid_return_contact_001` (on `nameid_excise_001`) | `xero_credit_notes`: add nullable `xero_contact_id varchar(100)` | No (downgrade drops only the new column) | Pass, private DB `workflow-engine-test_nrc`: `upgrade head`, `downgrade -1` ×2, `upgrade head`; one head |
| `nameid_return_contact_fill_001` | `xero_credit_notes.xero_contact_id` backfill; record table `nameid_return_contact_backfill` | No | Pass (same run) |

Backfill: only NULLs, only from a stored ContactID (the note's `raw_fields.contact_id`, else its allocated
invoices when every one is stored and they agree on one `xero_contact_id`). Never from a name. Downgrade
clears exactly the rows it wrote whose value is unchanged (a later sync's value survives), then drops the
record table. Verified by `tests/test_nameid_return_contact.py::test_migration_backfills_only_from_a_stored_contact_id_and_reverses`
(raw / agreeing invoices / disagreeing / name only / invoice without id / invoice not synced; idempotent re-run;
later-sync value kept; column down then up again).
