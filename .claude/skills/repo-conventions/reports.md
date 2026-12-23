# Where a skill's report goes

A report about work on the code goes on the WB board, not in a new md file (`CLAUDE.md`,
"Tracking lives on the WB board").

| What you have | Where |
|---|---|
| One finding or decision | `wb log <task> <skill> finding "<what, file:line, evidence>"` (or `decision`) |
| A full report | a section on the task, saved as below, read with `wb doc <task> <key>` |

`<task>` is the board task the run is for. For a run with only an MR, look it up:
`wb sql "select id from work.tasks where mr = <iid>"`. A run with no task, such as a scheduled
sweep, uses `SKILL-REPORTS`.

Start `<key>` with `report-<skill>-` and add what makes this run unique, such as the date or the
MR. Saving again under the same key replaces the report, so never reuse a key you didn't write.

Write the report to a temporary file outside the repo, set the three values, and run:

```bash
task=SKILL-REPORTS
key=report-docs-truth-2026-12-23
file=/path/to/report.md
wb sql "INSERT INTO work.doc_sections (doc_id, key, ord, body)
  SELECT '$task', '$key', coalesce(max(ord), 0) + 1, \$report\$$(cat "$file")\$report\$
    FROM work.doc_sections WHERE doc_id = '$task'
  ON CONFLICT (doc_id, key) DO UPDATE SET body = EXCLUDED.body, updated_at = now()"
wb doc "$task" "$key"
```

The last line reads it back. `wb doc <task>` lists a task's sections by their first line, so
start with a heading. Never put a secret or customer data in a report. If the board can't be
reached, put the report in the MR description or your final reply and say the board copy is
missing. Don't write a file instead.

## What stays a file

Something reads each of these from disk. Don't move them:

- `.agents/reports/migrations/<revision_id>.md`, the permit for a migration that deletes data.
- `.agents/reports/<slug>/review.md` and `baseline.md`. `scripts/feature_index_sweep.py` uses them
  to tell which features have been reviewed.
- `.agents/reports/<slug>/<stage>.md`, the stage reports of a verification chain, which later
  stages read (`.agents/verification-chain.md` §5).
- `.agents/reports/prod-sentinel/known-issues.md`, which `scripts/error_scan.py --known` reads.
- What a script or CI job writes: scanner JSON, `.agents/reports/security/`, `.agents/reports/perf/`,
  `.agents/reports/session-sweep/` and the watchers' logs.

Reports already in `.agents/reports/` stay there as history. Code and tests link to them.
