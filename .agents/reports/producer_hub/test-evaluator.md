# TEST EVALUATION — 2026-11-28 (producer_hub, grader: claude fallback)

batch: tests/hub/{conftest,test_hub_access,test_hub_audit_fixes,test_hub_boundary,test_hub_feed,
test_hub_groups_events,test_hub_messages,test_hub_offers,test_hub_safety,test_hub_stories}.py (all new),
tests/e2e/test_hub_browser.py (new, 6 tests), tests/test_page_registry.py:46 (one-line allow-list change).
Baseline on private DB (PYTEST_XDIST_WORKER=hub): tests/hub + test_page_registry 128 passed; e2e 6 passed.

## static
- Every test asserts concrete status codes, ids, field values or set membership. No `try/except: pass`,
  no asserting a mock or fixture back at itself, and no expected value recomputed with the code under
  test. The one monkeypatch, test_ac38_code_default_is_off, stubs only the ini read, so the code default is what it checks.
- Cross-org (hostile org) cases are present wherever scoping matters: offers edit/withdraw (b vs a),
  order-request update, DM outsiders (same-org admin, other-org member, platform admin), story
  decision by another org, business member suspension across orgs, AC34 sweep of every Hub GET for org A's
  operational needles.
- No skip/xfail/quarantine markers added.
- tests/test_page_registry.py:46 adds "hub" to the closed allow-list `{None,"crm","compliant","costing","hub"}`.
  **Legitimate extension, not a weakening.** It is still an exact subset check against a closed set. "hub" is the
  real entitlement key (app/features/hub/__init__.py:7 FEATURE_KEY = "hub"), and the 8 new Page rows in
  app/ui/page_registry.py:166-174 use it. No other assertion in the file changed.

## mutations (app/features/hub, each reverted with git checkout HEAD -- <path>)
Killed (test went red):
- M1 Auditor allowed in resolve_viewer → test_ac2b_auditor_* red
- M2 entitlement check dropped → test_ac1_no_tab_without_entitlement red
- M4 suspension ignored → test_ac4_restoring / test_ac7_org_restore red
- M5 offers._own drops org check → test_ac11_edit_withdraw_relist_own_only red
- M6 order-request update drops seller-org check → test_ac13 red
- M7 DM participant check bypassed → test_ac18_participants_only red
- M8 block check dropped in can_message → test_ac19 red
- M11 public story ignores visibility → test_ac27_members_only... red
- M12 notify ignores blocks → test_f4 / test_ac29 red
- M13 X-Robots-Tag removed → test_ac8 red
- M14 switched_off answered 403 not 404 → test_ac36 red
- M15 pillar decorator no-op → test_ac37 red
- M16 browse ignores expiry → test_ac11_drafts_and_expired red
- M17 browse ignores entitlement/pillar → test_ac12_offers_hidden... red
- M18 hub.publish check dropped → test_ac2_hub_only_custom_role red
- M19 speaks_for_business always True → test_a25 (offers + stories) red
- M20 tab ignores entitlement → test_ac1_no_tab_without_entitlement red
- M23 liveness org-status clause dropped → test_ac4[org_suspended] red
- M27 blocked_ids returns empty → test_ac17 + test_f5 red
- E2E: blocked_ids returns empty → test_block_hides_their_posts red at the post-reload check (line 160)

Survived alone, killed in combination (a redundant layer, not a hollow test):
- M9/M10/M21/M22/M24/M25: each single clause of liveness.member_live_clause/org_live_clause
  (Auditor, is_active, custom-role hub.access, access end date, subscription, platform suspension)
  dropped alone → test_ac4_cut_off_is_immediate stays green. With the membership_hook disabled as well
  (membership_hook.py:53 forced to return), H1-H4 go red: custom-role → [role_without_hub, edit_custom_role];
  expiry → [access_expires]; subscription → test_ac12_offers_hidden...; is_active → [deactivate] +
  test_ac19_inactive_recipient_refused. With the hook disabled and liveness intact (H0), everything stays green.
  So the tests guard the behaviour, but not either layer on its own.
- M3: the hub.access check in resolve_viewer was dropped and the tests stayed green. The access-policy hook refuses first, so this mutant behaves the same as the original.

Survived, with no test claiming it:
- M26: dropping the `hub.access` check from membership.hub_tab_visible (membership.py:148-149) leaves
  all 38 test_hub_access tests green.

## findings (none block the verdict; listed for the orchestrator)
1. test_hub_access.py:292 test_ac4_cut_off_is_immediate :: its comment (line 342) and AC4/A6 say the leaver
   leaves the directory "on that same request" because liveness is evaluated in SQL. The test can't tell
   the SQL path from the after-flush hook, or from the leaver's own request at line 338, which calls
   _deactivate. Survivors M9/M10/M21/M22/M24/M25 show this. Fix: add a case that changes account state
   through a Core `UPDATE` (no ORM flush, so the hook doesn't fire), makes no request as the leaver,
   and then checks /api/hub/members and can_message from org B.
2. AC1's "absent without hub.access" half has no test (M26 survived). Fix: a custom role without
   hub.access asserts `data-nav-hub` is not in /core/dashboard.
3. test_hub_access.py:226 accepts `status_code in (302, 404)` for /core, /core/inventory/view, /crm,
   /compliant. A 404 (route gone) passes as "denied". Pin the expected code per path.
4. test_hub_access.py:341 accepts a page status `in (302, 401, 404)` for every cut-off route. AC3 says the 403-class
   cases redirect to /core/dashboard?denied=1. Pin the code and Location per case.
5. test_hub_access.py:367 test_ac7_org_restore_never_lifts_a_platform_suspension never asserts that the
   suspend and restore PUTs succeeded (lines 371, 373). A restore that failed outright would still pass. Assert 200 on both.
6. test_hub_audit_fixes.py:364-367 (test_f4, the second half) and test_hub_safety.py:37 (test_ac29) check
   "no notification" after an action that was itself refused with 404. The zero count is guaranteed, so this
   isn't a blocked-notify check. M12 is still killed by test_f4's first half, so this is advisory.
7. test_hub_boundary.py:198 checks migration behaviour with a source grep only. The downgrade removal in AC2
   isn't exercised. migration-safety covers this; it is noted here only because the test's name claims the behaviour.
8. tests/e2e/test_hub_browser.py:142 `.hub-facts` to_contain_text("1") is weak: the start date in the same
   block can contain a "1". The aria-pressed assertion on line 141 carries the test. Target the Going `dd`.
9. (coverage, not validity) AC7b's 30-per-page directory paging and search by job title/business name
   have no tests.

Tree: app/ and tests/ were clean at the end (`git status --porcelain app tests` printed nothing). During the run,
.agents/history/findings.jsonl and .agents/reports/producer_hub/rounds.md were changed by another process
(orchestrator round notes). This evaluator didn't touch them.

verdict: valid
