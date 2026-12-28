# System-finding module contract

## Boundary

Product modules own their compliance or operational alert content. Core owns transport,
safe rendering, dismissal, snoozing, and generic navigation only. Do not add a module
or product check-ID branch to either Core system-findings frontend script.

The only exception is a Core-owned check with a genuinely Core-specific interaction, such
as reconciliation. A new module must use the contract below instead.

## Module payload

A module check returns a normal `CheckResult`. To make it usable in Core's System Findings
banner and Notifications, it may put these JSON-safe keys in `CheckResult.data`:

```python
{
    "system_finding": {
        "category": "Human-readable module category",  # what the health bar says: always give one
        "area": "Food safety",                 # optional: where Notifications and Home file its alerts
        "action": {"href": "/internal/path", "label": "Open workspace"},
        "details": [
            {
                "title": "What needs action",
                "description": "Why it matters and what to do next.",
                "href": "/internal/path/to/action",  # optional
                "action_label": "Open action",         # optional
            },
        ],
    },
    "system_alerts": [
        {
            "id": "stable-module-alert-key",
            "title": "One clear action",
            "description": "The useful context for an operator.",
            "due_date": "2026-09-12",                  # optional ISO date/datetime
            "area": "Food safety",                     # optional, else the finding's area, then its category
            "href": "/internal/path/to/action",        # optional
            "action_label": "Open action",             # optional
        },
    ],
    "workspace_summary": {
        "workspace": "compliant",
        "module_name": "NP3",
        "href": "/compliant/nz-alcohol/food-safety",
        "action_label": "Open NP3",
        "score": 11,
        "current_controls": 4,
        "total_controls": 38,
        "evidence_ready": 4,
        "needs_attention": 34,
        "overdue": 0,
        "milestone": {                         # optional module-owned date
            "label": "Next verification",
            "date": "2026-10-22",              # ISO YYYY-MM-DD, or null if unknown
            "overdue": False,
            "detail": "2 open corrective actions",  # optional plain text
        },
    },
}
```

`system_finding` controls the one summary row in the Core banner. `system_alerts` creates
one notification card per alert and supplies the banner detail list. Emit both keys for
actionable work so the same signal reaches operators in both Core surfaces.

`workspace_summary` is optional. Use it when a module has a compact, operator-facing
health snapshot that belongs on the shared Dashboard workspace card. The module owns its
numbers and labels; Core groups and renders summaries by the declared `workspace` only.
An optional `milestone` is shown under the module score. It must have a nonempty string
`label`, an ISO calendar `date` or null, and a boolean `overdue`. Invalid milestones are
omitted without losing the rest of the summary. Core does not calculate module deadlines.

## Details not everyone may read

Everyone who can sign in to a workspace gets the same findings, whatever their role. When an entry in
`system_alerts` or `details` names something only some people may read (an invoice, a customer), add:

```python
"restricted": {
    "needs": "sales",  # an answer from event_visibility.Viewer: sales, production or inventory
    "show": {          # sent in place of the whole entry to anyone without it
        "id": "sales-unmatched:no_stock",
        "title": "2 sales need a batch match",
        "description": "Short on stock. Someone with sales access can match or correct them.",
        "area": "Sales",
    },
}
```

`show` still says that something needs doing. Leave out the names, any ID that identifies the record, and
an `href` to a page the person can't open. Entries with the same `show` are listed once. Core applies the
marker per request, after the shared cache, and never sends it (`finding_visibility.py`). The check's
`message` and `category` go to everyone, so keep names out of them.

For work assigned to someone without the answer, `restricted` may also hold
`"own": {"user_id": "<uuid>", "show": {...}}`: that person gets this `show` instead.

## Rules

- `id` is required, stable for the underlying action, and unique within the module check.
  It is the dismissal/snooze key, so never use an array index or a timestamp.
- All strings are plain text. Never provide HTML.
- `href` must be an internal, root-relative path. Core rejects protocol-relative or
  external destinations before rendering.
- Keep the summary focused. Put module-specific evidence, people, control IDs, and next
  steps in `details` and `system_alerts`, not in Core code.
- `workspace_summary.workspace` identifies the destination card (for example,
  `compliant`). Never make Core branch on the emitting module check ID.
- Preserve the module's original domain data separately when its own workspace needs it;
  the system-finding contract is a presentation boundary, not a replacement data model.
- Add a contract test proving the module emits the payload, and a static guard that Core
  does not mention the module check ID.

## Implementation locations

- Contract definition: `app/features/compliance_checks/routes/corechecks.py` (`CheckResult`).
- Generic banner renderer: `app/core/frontend/js/system-findings-banner.js`.
- Generic notifications renderer: `app/core/frontend/js/system-findings-notifications.js`.
- Example module: `app/features/compliant/modules/nz_alcohol/module.py`.
