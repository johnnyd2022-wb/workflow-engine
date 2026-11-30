# spec-critic round 2: producer_hub

- Spec: `.agents/specs/producer-hub.md` (status `approved-unattended`, revised with A6 rev, A14-A22, AC36-AC41)
- Brief: `/home/johnny/workflow-engine/.agents/tmp/briefs/producer-hub-20261128.md`, founder addendum included
- Round 1: `.agents/reports/producer_hub/spec-critic.md` (G0-G12 plus 15 low)
- Grader: claude (fallback). Date: 2026-11-28. Round 2 of 2, the last before the circuit breaker.
- Re-graded after the founder's G11 decision (Auditors get no Hub: A1, DECISION A18, AC2b, edited in place).

## Summary

Every round-1 gap is now closed, either by an explicit assumption or by an AC edit. The
founder has since decided G11/A18: Auditors get no Hub access. The revision adds five new gaps,
one high and four medium, plus four low ones:
- **N1 and N4 come from the new rollout switches.** Switches are set per org, but Hub is
  cross-org, and the spec never says how one org's switch affects what other orgs see.
- **N2** is a status-code contradiction in AC3.
- **N3 and N5 follow from the Auditor decision.** The end-date guard that remains has no AC, and
  the cross-member liveness check doesn't exclude Auditors.

None of them repeats a round-1 gap, so the circuit breaker doesn't trip. Each one is small
enough to close with a single ASSUMPTION or AC line.

## Round-1 gaps: status

| Gap | Resolution in spec | Status |
|---|---|---|
| G0 rollout switches | A14 (ini `[features]` defaults, `hub_org_settings` overrides, CLI, gated per request), A15 (feed off), AC36-AC38 | resolved (but see N1) |
| G1 eligibility misses suspensions and expiry | Users & permissions (lines 133-136), AC3, A19, AC7 restore rule | resolved (but see N2 on the status code) |
| G2 others' view relies on the flush hook | A6 revised: liveness checked in SQL on every cross-member read, with the hook as a backup; AC4 "on that same request" | resolved (master switch missing from the A6 list, see N1) |
| G3 cross-org stored XSS | A16, AC40 | resolved |
| G4 members-only stories at "sign-in" | AC27: `/stories/<slug>` serves only published public stories and returns 404 for everything else | resolved |
| G5 AC3 page outcome contradicts itself | AC3: pages redirect to `/core/dashboard?denied=1`, a switch that is off gives 404 | resolved |
| G6 custom-role edit and reactivation | AC4(c), and lazy reactivation in AC4 | resolved |
| G7 cascades vs audit and "Former member" | Data model cascades note: soft delete only, cascade only on a hard purge or org deletion | resolved (an explicit decision) |
| G8 destructive on downgrade | `destructive: DESTRUCTIVE ON DOWNGRADE`, citing the precedent | resolved |
| G9 CSP `frame-src` | A17, AC41 | resolved |
| G10 platform admin grant | AC39 | resolved |
| G11 Auditor and `hub.manage` scope | Founder decision: A1, DECISION A18, AC2b (Auditors and Auditor-based custom roles get no Hub) | resolved by the founder (see N3 and N5 for follow-ons) |
| G12 story consent withdrawal | AC26 `withdrawn`, and AC38 (404 when the featured org's Hub or stories pillar is off) | resolved |
| 15 low gaps | AC2, AC7b, AC15, AC22, AC23, AC29, AC30, AC3 (MCP), A20, A21, A22, AC9, Out of scope | resolved, except one stale sentence (L1) |

## New gaps introduced by the revision

### High

- **N1 GAP (high): the spec doesn't say how one org's switches affect what other orgs see.**
  The switches are per org (A14), but Hub content and people cross orgs. AC36 and AC37 only say
  what the members of the org with the switch off get: 404s and no nav entry. They don't say
  what happens to that org's people and content in orgs where Hub is on. A6's SQL liveness check, which
  is the only rule for cross-member reads, lists the entitlement, org status, user status and role.
  It leaves out the master switch and the pillar switches, even though Users & permissions (line 134)
  makes the master switch part of eligibility.

  Here is what happens as written in production, where the platform default is off and one org is
  piloted by override:
  - Every other org that is entitled and has used Hub before stays "live".
  - Their members appear in the pilot org's directory (AC7b) and can be messaged (AC18, AC19), but they
    get 404 on their own inbox.
  - Their old posts, offers, events and stories still show.

  The same question applies to each pillar:
  - If org A has DMs off, can org B start a conversation with A's members?
  - If org A has offers off, are A's existing offers still in B's browse results (AC12)?
  - Do A's feed posts, groups and events still show to B?

  Only stories answer it, in AC38. The AC37 parametrised test can't be written without a rule, and a
  guess here decides whose names and content reach other organisations.
  → State one rule as an ASSUMPTION and pin it in AC36 and AC37. The rule that matches the founder's "no traces" wording:
  - An org whose effective Hub is off is not live for anyone. Its members leave the directory,
    can't be messaged (403), and its content is hidden from every org, the same as the A6 cut-off.
  - A pillar that is off for org A hides A's content of that kind from every viewer, and
    refuses cross-org writes that would land in A (no DM to A's members, no order request on A's offers).
  - Add the master switch and the pillar switches (`COALESCE(override, :platform_default)`) to A6's
    SQL liveness list.
  - AC37's test asserts both directions: what A's members see and what org B's members see of A.

### Medium

- **N2 GAP (medium): AC3 says a passed access end date gets 403, but the code returns 401.** AC3 (line 159)
  lists "a user whose access end date has passed" with the cases that get **403** from every Hub API and a
  page redirect. The policy hook ends that session before any Hub code runs. It returns **401**
  `access_expired` for every non-PUBLIC endpoint (`app/core/security/access_policy.py:583-588`), and AC4(g)
  agrees ("session ends"). A builder who follows AC3 will write a test that can't pass, or will try to
  reorder the hook.
  → Move the expired-access case out of AC3's 403 list. State that it gets the existing 401 `access_expired`
  on the API and ends the session on a page, the same as AC4(a) and (g).

- **N3 GAP (medium): DECISION A18's end-date guard has no AC, and its scope is unclear.** After the
  founder's decision, Auditors are out of Hub altogether, but A18 keeps a second rule: any *other* user with an
  access end date can't approve or withdraw a story, or publish an offer. Any role can carry
  `access_expires_at` (`app/api/routes/org_payloads.py:32`), so this rule still applies to people. No AC tests it. AC10 and AC26 grant those actions to any `hub.publish` or `hub.manage` holder.
  "Publish an offer" also doesn't say whether it covers creating a draft, editing, relisting, or
  handling order requests. A1 puts order requests under `hub.publish`. That would make it an untested authz rule that the
  build may not implement.
  → Add the guard to AC10, AC13 and AC26: a user whose `access_expires_at` is set (not yet passed) gets 403
  on story approve and withdraw, on offer create, edit and relist, and on order-request status updates (or
  name the subset). Include one test per action.

- **N4 GAP (medium): the spec doesn't say which outcome wins when an ineligible org also has its switch off.**
  AC3 gives a non-entitled org 403 or a redirect. AC36 gives a switch that is off 404. In production
  the platform default is off, so most non-entitled orgs meet both conditions, and the spec doesn't say
  which applies. This also decides what a member of a non-entitled org sees at `/hub`: a redirect or a 404.
  → State the order of checks, for example: switch off → 404 before any eligibility check, so a 404
  means "not launched for you" whatever the entitlement. Add one test with both conditions true.

- **N5 GAP (medium): the Auditor exclusion isn't in A6's cross-member liveness check or AC4's cut-off list.**
  AC2b says what an Auditor sees of their own access. A6's SQL liveness rule decides what other members
  see of them, and it checks only that a custom role holds `hub.access`. It has no rule for a built-in
  `auditor` role, or for a custom role whose `org_roles.base_role = 'auditor'`, and AC2b says such a role
  can still carry a `hub.*` tick. The cases that leak:
  - a member whose role changes to Auditor
  - an Auditor-based custom role that an admin ticks `hub.*` on

  In both, the person would stay in other orgs' directories and stay messageable until the flush hook
  happens to fire. That is the G2 problem again, for a new cause.
  → Add to A6's liveness check: `users.role <> 'auditor'` AND (no custom role, OR the custom role has
  `base_role <> 'auditor'` and holds `hub.access`). Add AC4(h): a member is changed to Auditor → their
  next Hub request redirects or returns 403, and on that same request they drop out of `/api/hub/members` and
  can't be messaged.

### Low

- **L1 GAP (low):** Users & permissions (lines 141-143) still says Hub "never imports an operational model
  other than `User` … and `Organisation`". That contradicts A22 and A6, which read `org_roles` and
  `feature_subscriptions`. → Delete the sentence or point it at A22.
- **L2 GAP (low):** the `workflow hub switch` CLI (A14, "audit-logged") has no AC. AC38 only tests the
  effect of an override. → Add to AC38: the CLI sets, clears (`--default`) and audit-logs an override.
- **L3 GAP (low):** no rule says who may read a draft or `awaiting_approval` story at `/hub/stories/<id>`.
  The featured business's `hub.manage` holders need it to approve (AC26), and other members must not
  see it. A `withdrawn` story's next state (re-request approval, or terminal) is also unstated. → State
  that a draft or awaiting story is readable only by platform admins and the featured org's `hub.manage`
  holders (404 for everyone else), and whether `withdrawn` can return to `awaiting_approval`.
- **L4 GAP (low):** AC2 has a broken sentence ("profile edit, After sign-in it lands…"). → Copy-edit it.

## Record

`python scripts/skill_metrics.py record --skill spec-critic --run-type chained --scope producer_hub --verdict findings-open --findings 10 --ref feature/producer-hub`

VERDICT: gaps-found
