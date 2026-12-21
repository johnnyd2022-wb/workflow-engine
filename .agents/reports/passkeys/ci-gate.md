# ci-gate (VERIFY): passkeys

Date: 2026-12-07. Worktree HEAD 9cf712cb (origin/main merged in, 0 commits behind origin/main; merge base 9ca1c209).
Mode: read-only chain stage. I did not run pytest (a full run is in progress on the private DB). Collection was
confirmed by reading the test code and the selector logic. No DB was touched.

```
GATE unit-collection: pass (tests/test_passkeys.py has 52 test_ functions with no skip markers; relevant_tests runs `tests/` for this diff)
GATE e2e-selection: fail (no merge-blocking job runs tests/e2e/test_passkeys.py; see F1)
GATE migrations: pass (single head passkeys_001 <- nameid_fifo_backfill_001; migration_reversibility's `downgrade base`/`upgrade head` and `downgrade feature_subscriptions_001` both reverse it)
GATE openapi: pass (scripts/check_openapi.py: "docs/openapi.json is current.")
GATE lint: pass (ruff 0.14.7: check app/ bize_mcp/ "All checks passed!", format --check "616 files already formatted")
GATE backend_size: pass (backend.py 475 lines at base, 475 at head; file untouched)
GATE semgrep: pass (repo rules, 29 changed .py/.js files, --error exit 0; the observability ERROR rules also exit 0; 3 new scoped nosemgrep, see N1)
GATE lockfile: pass (uv lock --check: in sync; webauthn==3.0.1 is pinned in pyproject.toml and uv.lock)
GATE uv_audit: pass (scripts/uv_audit_gate.py against origin/main: no known vulnerabilities in 127 packages)
GATE access-policy: pass (all 9 passkey endpoints are classified; nothing in the app is DENY; passkey_login.* = PUBLIC, passkeys.* = SIGNED_IN)
GATE openapi-coverage: pass (all 6 /api/core/passkeys operations have a summary; none is x-bize.mcp, so a bearer token can't reach them)
```

## Findings

### F1: CI never runs the new e2e file before merge (open)

`scripts/select_relevant_tests.py` runs the whole suite (`tests/`) for this diff. The diff changes `pyproject.toml`,
`uv.lock`, `app/config/*.ini`, `app/core/db/migrations/**` and `app/api/app_factory.py`, and has unmapped
`app/features/passkeys/**` paths. In full mode, `select()` returns early with `needs_e2e: False`
(`scripts/select_relevant_tests.py:441-458`). That early return happens before the "changed test" rule could add
`tests/e2e/test_passkeys.py` as an e2e target. `scripts/tia.py` also returns full, because `uv.lock`, `pyproject.toml`,
the ini files and the migrations are GLOBAL_INPUTS and `tests/passkey_authenticator.py` is shared test support.
So `relevant_tests` runs `ENVIRONMENT=test uv run pytest tests/ -n 6` without `E2E_ALLOW_TEST_INPROCESS=1`.
`tests/e2e/conftest.py:_e2e_skip_reason()` then skips both passkey browser tests, with a reason. They don't fail.

No other job picks the file up either:
- `mr_e2e` runs a fixed list of five smoke and audit files.
- `nightly_e2e` runs every e2e file, but only on a schedule against main, and it is `allow_failure: true`.
- `cd_e2e` runs smoke and MCP only.

So AC1, AC2, AC3, AC11, AC12 and AC15 (browser half) are enforced only by a local run. CLAUDE.md says "CI runs only
the e2e files your diff touches", but that is true only for diffs that stay in selected mode. Any diff that
touches a global input loses its e2e file. This is a gap in the CI design, not in the passkeys code.

Ways to close it (each is a CI change; the caller or the human decides):
1. In `select()` full mode, keep the changed `tests/e2e/*.py` paths as extra targets and set `needs_e2e`. The job then
   needs a second pytest invocation with the in-process opt-in, because `tests/` itself must keep e2e skipped.
2. Add a `passkeys_e2e` job modelled on `tastings_e2e`/`pulse_e2e` (`extends: mr_e2e`, `changes:` on the passkeys
   paths). This follows the precedent for feature-specific browser gates.
3. At minimum, run `tests/e2e/test_passkeys.py` locally (ENVIRONMENT unset) and say so in the MR description, as
   CLAUDE.md step 5 requires. Without that, the browser ACs have no proof at merge.

### N1: three new scoped suppressions (note, not a fail)

- `app/features/passkeys/routes/login_routes.py:51` and `:86`: `nosemgrep: route-missing-requires-auth`. These are
  the pre-session second-factor routes. They are PUBLIC in POLICY, gated on the pending 2FA sign-in, and
  rate-limited on the pending account. This matches the precedent at `app/features/google_sign_in/routes.py:93`.
  → resolved in the passkeys MR: a note, nothing owed; each suppression still carries its reason (now `login_routes.py:65`, `:101`, `:160`, `:189`) (verified 2026-12-18 by findings-sweep)
- `app/features/passkeys/frontend/static/passkeys.js:81`: `nosemgrep: raw-fetch-post`. I checked that the call sends
  `X-CSRFToken` in its headers (line 87). → resolved in the passkeys MR: a note, nothing owed; the header is still sent at `passkeys.js:87` (verified 2026-12-18 by findings-sweep)

security-audit F1 recommended these suppressions and each one carries a reason. ci-gate rule 6 still requires each
suppression to be listed, with its reason, in the MR description. merge-request must carry them over.

### Notes (pre-existing, not this branch)

- `lockfile_consistency` is `allow_failure: true` in `.gitlab-ci.yml`, so a stale lock wouldn't block a merge. It is
  in sync here, so nothing depends on it.
- `uv_audit` lets exit code 3 through (`allow_failure: exit_codes: [3]`). It is clean here.
- I ran the OpenAPI check with ENVIRONMENT unset (local), not CI's `test`. The passkey blueprints are mounted
  unconditionally (`app/api/app_factory.py:150-156`), and the script accepts local. The result carries over to CI.
- After the push, read the real gate on the merge_request_event pipeline. A local green proves only the commands above.
