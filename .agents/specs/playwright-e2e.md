# Spec: Playwright browser suite

The design rules behind `tests/e2e/`. The code and skills cite them as D1 to D5, F1 and F2, so keep
those labels. Owner skill: `e2e-playwright`; performance budgets belong to `perf-guardrails`. What
the suite covers today comes from `scripts/e2e_coverage.py`, and open work is on the WB board.

## Goal

A headless suite that covers every core flow in a real browser, repairs drift in the tests
themselves, and stops when the app is at fault.

## Decisions

| # | Decision |
|---|---|
| D1 | Local runs boot the app on a free port with `ENVIRONMENT` **unset** (so `local.ini`, test database on :8401). `ENVIRONMENT=test` hangs from a host shell, because `test.ini` points at `host.docker.internal`. CI sets `E2E_ALLOW_TEST_INPROCESS=1` to allow it there. `E2E_BASE_URL` points the suite at a running deployment and boots nothing. |
| D2 | **Two tiers.** *Blocking* checks are deterministic and may stop a merge. *Advisory* checks are heuristic: they report and never block. A gate that sometimes fails for no reason gets switched off within a month and then protects nothing. An advisory check that proves reliable may be promoted, as a deliberate decision. |
| D3 | Self-healing covers **selectors and locators only**. A test that fails because the app behaves differently is reported, never rewritten to match, and assertions are never weakened to get green (`.agents/autonomy.md`, suite-warden). |
| D4 | A missing dependency (Chromium, the TLS certificate, the test database) is a **skip with a reason**, never a failure. The nightly run forbids skips. |
| D5 | Which tests a change needs is decided by a **script**, `scripts/select_relevant_tests.py`, not by an agent's judgement. When it can't tell, it runs more, never less. |

### What each tier holds

**Blocking**
- Security: another organisation's object can't be reached; session cookies are `HttpOnly`, `Secure`
  and `SameSite`; CSP and HSTS headers are present; a write without a CSRF token is refused; a
  protected page while signed out redirects and shows nothing.
- Pages: no JavaScript errors, no failed requests or 5xx, and a page that isn't blank (`assert_clean_page`).
- Performance: generous ceilings and deterministic query counts.

**Advisory**
- Visual difference from a baseline, someone looking at the screenshots, accessibility scans, and
  tight performance budgets.

## Rules for every test

- **A test never touches a real Xero organisation.** It could write real invoices into live accounts.
  Xero is replaced at the HTTP layer; our own code runs unchanged.
- **CRM is switched on for the test boot,** not skipped when the flag is off: a flag must not
  silently drop coverage.
- Every form has a test of invalid input: an error is shown and nothing is saved.
- Tests that change a user (2FA, password) use `fresh_user`. `e2e_user` lasts the whole session and
  backs the shared sign-in, so changing it breaks every later test.
- Rows created through the app itself (sign-up) are registered with `purge_after` *before* the
  action, so they are cleaned up even when the assertion in between fails.

## Traps in the harness

| Finding | Consequence |
|---|---|
| `create_app()` is **not** the whole app. `app/app.py` builds it, then registers `/`, `/dashboard` and `/healthcheck` on that instance. | Boot `app.app:app`, or every one of those pages is a 404. |
| `SESSION_COOKIE_SECURE` defaults to True, and HSTS is only sent on secure requests. | The suite serves real TLS. Over plain HTTP nobody can sign in. |
| `factory.Sequence` starts at 0 in every process. | After a crashed run, leftover names collide. Names here carry a random id for the run. |
| Signing in writes an `audit_logs` row that points at the user. | `purge_org()` deletes in reverse table order, so new models are covered without a change. |
| Looking for Chromium through `sync_playwright()` in a fixture raises an event-loop error, depending on test order. | The check looks for the file instead. |
| Chromium logs "Failed to load resource" to the console for a 401 or 404. | `assert_clean_page` ignores those: in an unhappy-path test the 4xx is the point. Console errors mean JavaScript faults only. |

## The two bugs the first run found

Both were on the landing page, silent, and invisible to the unit suite. They are pinned by
`tests/e2e/test_landing_regressions.py`.

### F1. `password-policy.js` never loaded on the landing page

`/ui/shared/<filename>` needs a session, but the signed-out landing page loads
`password-policy.js` from it. The request was redirected and came back as HTML, and the page's
`if (window.PasswordPolicy)` guard hid the failure, so sign-up gave no password guidance.
`PUBLIC_UI_SHARED_FILES` in `app/api/app_factory.py` now lists the files that are public. Everything
else there still needs a session (`test_gated_shared_assets_still_require_auth`).

### F2. The sign-in form wiped its fields after opening

`openModal()` reset the form again 50 ms after opening it, to clear a stuck 2FA state, and took
anything a password manager had filled in with it. Sign-up did the same at 100 and 300 ms. Anything
run on a timer now resets only the state (2FA hidden, errors cleared, button reset). Clearing the
values happens only on open and on a forced close.
