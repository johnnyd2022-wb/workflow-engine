# producer_hub: rounds

- spec-critic r1 (claude fallback grader): gaps-found, 28 (G0-G12 + 15 low). Resolved by assumptions A6 (revised), A14-A22 and AC edits. Founder addendum (switches) and founder decision (no Hub for Auditors) folded in.
- spec-critic r2: gaps-found, 9 new (N1-N5, L1-L4), no round-1 gap repeated. Resolved by A23-A27 and AC3/AC4/AC10 edits. Per new-feature step 1b (unattended: re-run once), no third round; the assumptions lead the MR description.
- migration-safety r1: clean (advisory: move the org_roles grant into its own revision -> done as hub_002).
- security-audit r1: findings-open (2 medium F1 story approval note to other orgs, F2 email local-part as display name; lows F3-F9, perf F11, F12). All patched in one round; 11 regression tests in tests/hub/test_hub_audit_fixes.py fail on the pre-fix code and pass on the fix. F10 (public story route flagged by route-missing-requires-auth) is a false positive: scoped nosemgrep with reason. Repo semgrep rules also flagged 7 query-in-loop hits (inbox N+1, hook loops): restructured, now clean.
