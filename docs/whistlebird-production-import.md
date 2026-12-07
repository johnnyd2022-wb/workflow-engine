# Whistlebird production-history import

## Two loading paths (as of 2026-09-15)

There are now two ways to load `Whistlebird Ltd`, and they produce data that looks
different in one specific way — read this before touching either.

1. **`scripts/whistlebird_migration.py`** (documented below) — writes directly at the
   ORM/repository layer. Fast, and the layer `scripts/whistlebird_replay_timeline.py`
   itself reads from. Every row it writes carries `date_confidence` and
   `timestamp_policy: derived_noon_pacific_auckland` in its provenance marker (see
   "Provenance marker" below) — this is intentional for this path: an internal
   curation-confidence trail on a script-owned migration artifact.
2. **`scripts/whistlebird_replay.py`** + **`scripts/whistlebird_replay_correct_timestamps.py`**
   (see `docs/whistlebird-replay-plan.md`) — replays the exact same underlying data
   through the real application API instead (real auth, validation, business logic,
   real inventory consumption), then a second pass stamps real historical dates
   on the resulting rows directly at the database level. **This path never writes
   `date_confidence`, `timestamp_policy`, or any other internal-curation language into
   the loaded data** — verified by a direct SQL sweep across every `execution_data`/
   `extra_data`/`details` column. The curation trail lives only in this repo's docs and
   JSON manifests, never in the data itself. This is the preferred path going forward,
   including for resetting/populating a demo tenant.

Both paths are safe to run against `Whistlebird Ltd` (guarded the same way, preserve
users) and read from the same two sources below.

### API replay audit dates

`scripts/whistlebird_rebuild_api.py` runs the timestamp pass automatically after
the HTTP replay. The pass dates process definitions and versions before their first
execution, execution creation and completed steps, purchased and produced inventory,
inventory consumption events, wastage and ledger rows, customs audit logs, CRM mappings,
and the Core event summaries. Pending steps keep a null completion date. NP3 records
and their audit logs use the signed/event dates in their manifest; NP3 staff creation
is placed before the earliest evidence. The live API has no backdating option.

Source dates with no time use noon Pacific/Auckland; events on one day receive
deterministic seconds in replay order. Where a source receipt date is *later* than the
first batch that depends on it, the source `purchase_date` stays unchanged while the
purchase creation/audit timestamp moves to the day before that use. The pass also checks
the actual FIFO consumption links and moves an audit timestamp before consumption if
needed. This is the explicit exception to matching `purchase_date` exactly, chosen
because those source dates cannot also show the ingredient arriving first.
The same dependency rule places VAT53's inferred preparation/aging audit events before
its documented Green Gold diversion on 2026-07-31; VAT53's recorded Wildflower
bottling remains dated 2026-09-01.

Workflow creation is anchored one day before that workflow's first execution. CRM
mappings are anchored just after their first matching finished product; the CRM
configuration precedes the first mapping. Compliant setup predates the first replayed
event. These setup dates have no independent historical date in the manifests.

To validate the Core correction against a populated test tenant without keeping
changes, run `uv run python scripts/whistlebird_replay_correct_timestamps.py
--target-url "$BIZE_MIGRATION_DATABASE_URL" --org-id "$WHISTLEBIRD_ORG_ID" --dry-run`. The full rebuild uses the
same correction with the production, CRM, NP3 and disposal manifests it replayed.

`scripts/whistlebird_migration.py` loads Whistlebird's real production history into a
`Whistlebird Ltd` organisation in `workflow-engine-test` so the tool shows what the
business has actually done, from two frozen sources:

1. **The prior inventory database**, committed as `docs/whistlebird-legacy-source.json`
   (exported by `scripts/whistlebird_legacy.py`). Covers ingredient/GNS/bottle purchases,
   Wildflower batches VAT1–25, the first Rosella vat (VAT26), the 2023–2025
   recipe/distillation trials, and every Customs lodgement. The API replay reads this file,
   so **a clone of the repository is enough to rebuild the org -- the old database does not
   need to be running.** See "Legacy database snapshot" in `docs/whistlebird-replay-plan.md`.
2. **A curated per-batch manifest** — `docs/whistlebird-production-sheet-source.json`,
   a human-reviewed snapshot of the founder's "Production!!" Google-Sheet tab. Covers the
   post-cutoff batches (Solstice VAT27+, later Wildflower, the Rosella-from-Solstice
   conversion) that exist in no database.

The data is treated as **live production history**: no row it writes carries the words
"legacy", "historical", "migration" or "v1". A small machine-only `import_ref` marker on
every written row is the only trace, and it exists purely so a scoped reset-and-replay is
exact.

**NP3 food-control evidence** (attestations, control logs, NP3 profile settings, staff)
is replayed by the API path too, from `docs/whistlebird-np3-evidence-source.json` -- see
"NP3 food-control evidence" in `docs/whistlebird-replay-plan.md`. One command rebuilds
everything: `scripts/whistlebird_rebuild_api.py`. Snapshot NP3 evidence out of the database
(`scripts/whistlebird_np3.py snapshot --org-id <id>`) and commit it **before** any reset.

**Expired stock**: the replay never draws a lot after its expiry date; the demand only expired lots
could have met is covered by modelled `resolved_by_context` purchases in the raw-material manifest, and
lots left with stock once expired are written off from `docs/whistlebird-disposals-source.json` through
the real wastage API. See "Expired ingredients" in `docs/whistlebird-replay-plan.md`.

**CRM product mappings and matching config** (which Xero lines draw down which final
product) are replayed by the API path from `docs/whistlebird-crm-config-source.json`
(`scripts/whistlebird_crm.py`), because the scoped reset deletes them. The Xero OAuth
connection cannot be replayed: after a rebuild, reconnect Xero in the app and sync.

## Model

**One workflow per product; one execution per VAT batch.** Each batch execution walks its
workflow's steps in order and every step is stamped with its own real date.

| Workflow | Steps | Batch source |
| --- | --- | --- |
| **Wildflower gin** | Maceration → Distilling → Aging → Bottling → Labelling & packaging | prior DB VAT1–25 + manifest continuations/new |
| **Solstice gin** | Maceration → Distilling → Aging → Bottling → Labelling & packaging | manifest only (VAT27+) |
| **Rosella gin** | Rhubarb maceration → Aging → Bottling → Labelling & packaging | prior DB VAT26 + manifest VAT48 conversion; the rhubarb step consumes an aged Solstice VAT batch |
| **GG gin trials** | Distilling → Library stock | prior DB `product_actions_flavor_experiments` GG* |
| **WB recipe trials** | Distilling → Library stock | prior DB `flavor_experiments` WB* + `samples_created` |
| **SGS spirit trials** | Distilling → Library stock | prior DB `product_actions_distillation_experiments` |

- **Step dates.** Maceration = earliest flavour-prep date; Distilling = latest
  flavour-prep ("clearing") date; Aging = VAT-fill date; Bottling = first bottling date;
  Labelling = the final bottling date. Aging therefore spans distilling → bottling.
- **`derived` dates.** When a source records no separate event for a step, that step
  inherits the nearest recorded step's date and is flagged `date_confidence: "derived"`
  on the row. Step timestamps are clamped non-decreasing so they never run backwards.
- **Raw materials** (ingredients, GNS, bottles, premix prep) load as dated
  `raw_material` inventory items with an `ADD` movement. The API-replay path also
  consumes the measured NGS quantities against those items during Wildflower/Solstice
  production; water and foraged botanicals are recorded as non-inventory "other
  materials" inputs, never as phantom purchases.
- **Finished product:** the Labelling & packaging step consumes its bottled-product WIP
  and produces an obvious product-line final item at exactly the same recorded bottle
  quantity. Historical bottle counts already account for breakages, and no sales have
  been replayed, so that stock remains on hand.
- **Customs lodgements** load as NZ-alcohol compliance records
  (`customs-alcohol` / `period-lodgement`) with their real periods.
- **Trial sample consumption** rows become dated adjustment movements against the trial's
  library-stock item; consumed volumes are not recorded in the source and are not invented.

## Provenance marker

Every written `inventory_items.extra_data`, `execution_steps.execution_data`,
`inventory_movements.movement_metadata` and `compliance_records.details` carries:

```json
{"import_ref": "<batch/step key>", "batch_ref": "<batch key>",
 "source_ref": {"table": "...", "id": 123}, "timestamp_policy": "derived_noon_pacific_auckland"}
```

`batch_ref` groups a batch's steps; the apply actions skip a batch/trial/item/lodgement
whose marker already exists, so every action is re-runnable.

## Commands

```bash
# The API replay (scripts/whistlebird_rebuild_api.py) needs none of the legacy variables below:
# it reads docs/whistlebird-legacy-source.json. WB_LEGACY_DATABASE_URL is only for the older
# ORM-direct path here (dry-runs, --rebuild-whistlebird-test), which still queries the live
# database, and for re-exporting the snapshot.
export WB_LEGACY_DATABASE_URL='postgresql://wb_admin:whistlebird@localhost:5401/whistlebird_inventory'
export BIZE_MIGRATION_DATABASE_URL='postgresql://workflow_rw:<db password>@localhost:8401/workflow-engine-test'
export WHISTLEBIRD_TEST_ADMIN_PASSWORD='<store in your password manager>'
# The tenant is selected by its id, never by its name (the admin console shows the id).
export WHISTLEBIRD_ORG_ID='<Whistlebird Ltd organisation id>'

# read-only
uv run python scripts/whistlebird_migration.py --dry-run-core
uv run python scripts/whistlebird_migration.py --dry-run-production
uv run python scripts/whistlebird_migration.py --dry-run-manifest
uv run python scripts/whistlebird_migration.py --verify-import --org-id "$WHISTLEBIRD_ORG_ID"

# first time only, on a database without the tenant: creates it and prints its org_id
uv run python scripts/whistlebird_migration.py --ensure-whistlebird-org

# Set WHISTLEBIRD_DISPOSABLE_ORG_ID from the verified disposable tenant in the admin console.
# Full rebuild runs preflight, scoped reset, replay and verification.
uv run python scripts/whistlebird_migration.py --rebuild-whistlebird-ltd --org-id "$WHISTLEBIRD_ORG_ID"
```

Individual apply actions (`--setup-workflows`, `--apply-raw-materials`, `--apply-batches`,
`--apply-trials`, `--apply-customs-lodgements`) exist for iterating. Every target action
takes `--org-id`; there is no `--org-name`. The workflows the load creates carry a
`whistlebird_migration_key` in `Process.settings`, and every re-run finds them by that key, so
renaming the organisation or a workflow in the app never makes a re-run create a second one.
A workflow an earlier run created before keys existed is adopted (tagged) only when exactly one
untagged workflow has its name; otherwise the run stops and lists the candidates.
`--confirm-reset-whistlebird-ltd` deletes only that tenant's loaded data and preserves its org,
users and 2FA. Reset, either rebuild that resets data, and explicit password sync also require
`WHISTLEBIRD_DISPOSABLE_ORG_ID` to match the selected tenant. They refuse after the tenant is renamed.
The direct reset and ORM rebuild refuse to erase NP3 records. Snapshot them and use the API
rebuild to restore the evidence.

## Non-negotiable rules

- Never write to the prior database or the Google Sheet.
- Every written row carries the `import_ref` marker and a `date_confidence` per step.
- A target timestamp derived from a source `DATE` is set to **12:00 Pacific/Auckland**.
- No step date, quantity, or bottle count is fabricated: unknowns are `derived`/`None`
  and flagged, or the batch is excluded (see `docs/whistlebird-import-decisions.md`).
- Reset, rebuild and the admin-password sync select the org by `--org-id` and also refuse
  it unless it is still named `Whistlebird Ltd`: once the founder renames the tenant to take
  it live, these destructive actions stop working on it. The additive loads keep working.

## Outstanding review

Per-batch **maceration and distillation dates for VAT28+** currently load as `derived`
(inherited from the recorded VAT-fill/bottling date) except where a specific step date
was recoverable from context. The "Production!!" tab records those events but with mixed
date formats — spreadsheet date serials sometimes day/month-swapped — and several
self-contradictions; each is resolved by chronological fit against its neighbours, not a
single global format assumption. VAT27 and all prior-DB batches (VAT1–26, trials) already
have real per-step dates. Five batches remain excluded pending founder confirmation
(VAT52, VAT55, VAT57, and an unlabelled bottling line). Green Gold (gg01) is loaded
by the API replay from the manifest's `green_gold_records` section as a `Green Gold gin`
final-product workflow (aged Wildflower from VAT53 → 126 bottles, founder-corrected from the sheet's 144; the remaining VAT53 stock is modelled as 28.3214 Wildflower bottles) — see the decisions log.
