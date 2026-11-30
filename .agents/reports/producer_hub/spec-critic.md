# spec-critic: producer_hub

- Spec: `.agents/specs/producer-hub.md` (untracked, status `approved-unattended`)
- Brief: `/home/johnny/workflow-engine/.agents/tmp/briefs/producer-hub-20261128.md`
- Base: detached at `c8c65cdb` (origin/main)
- Grader: claude (fallback, no independent engine)
- Date: 2026-11-28

## Summary

The spec is well structured. Every section is present, the assumptions are explicit, and
most ACs name an assertion. Coverage of the founder's three instructions and the eight slices
is close to complete. One gap is new scope. The brief gained a founder addendum (per-pillar rollout switches) after the spec was written, and the spec covers none of it (G0). The other gaps sit where the brief said the risk is: the cross-org boundary
and the cut-off rules.

1. The eligibility definition leaves out three states the codebase already has: platform Hub
   suspension, a suspended organisation, and time-limited (Auditor) access expiry.
2. Other members' visibility depends on a flush hook, and a time-based expiry never flushes.
3. Stored XSS through cross-org user content has no AC.
4. The rule for members-only stories says "sign-in" where it means "eligible member".

**4 high, 9 medium and 15 low gaps.** None of them needs the founder except G11.

## Codebase facts checked (what the gaps rest on)

- Built-in role permissions are in code: `ROLE_PERMISSIONS` in `app/core/security/access_policy.py:72`.
  `org_roles` holds custom roles only (`app/core/db/models/org_role.py:13`, `permissions` is JSONB, line 27).
  For a custom role, `permissions_for` returns `custom.permissions & GRANTABLE` (`access_policy.py:142`),
  so the Hub permissions must be in `GRANTABLE`. AC2 already says so.
- `users.manage` is in `ADMIN_ONLY` (`access_policy.py:122`). A2's `hub.manage + users.manage` rule
  therefore means "built-in Admin only". That works, but the spec should say it.
- The policy hook redirects a denied GET page to `/core/dashboard?denied=1` and returns 403 for the API
  (`access_policy.py:600-604`). It also ends the session with a **401** when `access_expires_at` has
  passed (`access_policy.py:563-569`).
- The middleware ends a session for an inactive user with a 401 (`app/api/middleware/tenant_context.py:185-193`).
  It does **not** check `Organisation.status`. `SUSPENDED` (`app/core/db/models/organisation.py:17`) is
  enforced only for OAuth tokens and Google sign-in (`app/features/mcp_oauth/services/token_service.py:108`,
  `app/features/google_sign_in/service.py:72`).
- `User` and `OrgRole` are `TenantScoped`, so the global filter applies to them. `FeatureSubscription` is plain
  `Base` (`app/core/db/models/feature_subscription.py:25`). As a result, Hub code can't read another org's
  `users` row during a request. Any judgement about another member (directory, DM recipient) must come
  from `hub_members` columns. That is why the flush hook carries more weight than A6 admits.
- Removing someone from an org is a soft delete (`is_active=False`, `app/core/db/repositories/user_repo.py:157-165`,
  `app/api/routes/org_routes.py:362`). The flush hook will see it.
- CSP has no `frame-src`. Frames fall back to `default-src 'self'` (`app/core/security/csp.py:45-59`). The
  header is built once, globally, in `app/api/app_factory.py:587`. A per-page `frame-src` therefore needs a new
  mechanism there.
- `grant-feature` accepts any key (`app/admin_site/operations.py:764-782`). `KNOWN_FEATURES = ("compliant", "costing")`
  (`operations.py:53`) drives the admin-site list, so `hub` won't show there unless it's added.
- Precedent: a migration whose downgrade drops a new table is labelled "DESTRUCTIVE ON DOWNGRADE", with
  `\copy` instructions and a row-count warning (`app/core/db/migrations/versions/feature_subscriptions_001.py:1-17`).

## Gaps

### High

- **G0 GAP (high): the spec doesn't cover the brief's addendum on staged rollout switches.** The brief
  was amended on 2026-11-28 (brief lines 188-200, "Addendum from the founder: staged rollout switches").
  The spec has no trace of it. The addendum asks for:
  - a master Hub switch plus one switch per pillar (offers, feed, DMs, groups, events, stories), stored
    per org with a platform default, following the `crm_enabled` / `compliant_enabled` pattern
  - when a pillar is off: its nav entry gone, its pages and API returning 404, and no traces on other pages
    (no offer cards in the feed, no DM buttons on profiles)
  - both states tested for every pillar
  - every switch on by default in local and test, off by default in production

  The existing pattern has two layers. One is a platform-level ini flag (`app/config/prod.ini:44-45`). It
  is read at app start to register a blueprint (`app/api/app_factory.py:71`), or at request time
  (`app/features/compliant/compliant_bp.py:62`, `config.compliant_enabled and org_has_feature(...)`). The
  other is a per-org `feature_subscriptions` row. A3's single `hub` row is only the master switch.
  → Add an assumption and ACs:
  - Platform defaults are `[hub] enabled`, `offers_enabled`, `feed_enabled`, `dms_enabled`, `groups_enabled`,
    `events_enabled` and `stories_enabled` in each `app/config/*.ini`. They are `true` in `local.ini` and
    `test.ini` and `false` in `prod.ini`.
  - Per-org overrides are stored somewhere named: either `feature_subscriptions` keys `hub.offers` and so on,
    or a `hub_org_settings` table, plus the CLI and admin-site way to set them.
  - The effective value is the per-org override if one exists, else the platform default, and always false
    when the master switch is off.
  - Gate at request time, not at blueprint registration, so the per-org value works and the POLICY coverage
    test still sees the routes.
  - An AC per pillar: with the switch off, its nav entry is absent, `GET` on its page and API returns 404,
    and its traces are absent elsewhere. Name each trace: `offer` posts and offer cards in the feed, DM
    buttons on profiles and member cards, group chips on posts, event cards, the story feed item and
    `/stories/<slug>` (404 even when public). Notifications for that kind are not created or listed.
  - A parametrised test runs every pillar in both states.
  - State how AC2-AC4 and the e2e flows interact with a pillar being off, and what happens to existing
    content when a pillar is switched off and back on (hidden, not deleted).

- **G1 GAP (high): the eligibility definition leaves out platform suspension, org suspension and access expiry.**
  `## Users & permissions` (spec lines 86-88) defines a member as an active user, of an entitled org, holding
  `hub.access`, "whose Hub membership is not suspended by their org". It leaves out three things:
  - **Platform-wide Hub suspension.** AC31 (line 208) creates it, and `hub_members.platform_suspended_at`
    (line 230) stores it.
  - **`Organisation.status == SUSPENDED`.** The middleware doesn't block it, so a suspended org's live
    sessions would keep full Hub access.
  - **`access_expires_at`.** The hook ends that session itself, but see G2 for what other members still see.

  AC3 says only "a Hub-suspended member" (line 110), which doesn't say which suspension.
  → State eligibility as: `user.is_active` AND not `access_expired(user)` AND `org.status == ACTIVE` AND an
  active `hub` subscription AND `hub.access` AND `org_suspended_at IS NULL` AND `platform_suspended_at IS NULL`.
  Extend AC3 and AC4 with one case each for platform suspension, org `SUSPENDED` and passed `access_expires_at`.
  For an expired user, assert the existing 401 the policy hook returns.
  Also state that an org admin's "restore" (AC7) clears only `org_suspended_at` and never a platform
  suspension, and add a test that proves it.

- **G2 GAP (high): other members' visibility depends on a hook that time-based changes never fire.**
  A6 (lines 56-60) says "their own access is checked live, so the cut-off does not depend on the hook".
  That holds for the departed member's own requests. It doesn't hold for what *others* see. `users` is
  tenant-filtered, so the directory (AC4 "drop out of `/api/hub/members`"), DM recipient checks (AC19)
  and order-request notifications (AC13) can only read `hub_members.is_active`. Several changes never flush:
  - an Auditor's `access_expires_at` passing
  - an org moved to `SUSPENDED`, which isn't on the hook list (`organisations` is missing from A6)
  - a raw SQL or migration edit

  After any of these, the departed person stays listed and messageable.
  → Pick one rule and state it. Either the hook also covers `organisations.status`, and every cross-member
  read also filters `access_expires_at` (copied onto `hub_members`) and the org's status and entitlement
  through joins; or a lazy re-check on read deactivates stale rows. Add an AC: an Auditor whose
  `access_expires_at` has passed is absent from `/api/hub/members` and gets a 403 as a DM recipient, with
  no further write.

- **G3 GAP (high): no AC covers stored XSS across orgs.** This is the first surface where org B's text renders
  in org A's browser. That text includes posts, comments, bios, offer details, event descriptions and
  business "about" text. The frontend is vanilla JS. Nothing in the spec says how user text is rendered.
  A story `body` (AC25, line 187) has no stated format (plain text, Markdown, HTML?), and it renders on a
  **public** page. The profile `website` (AC5, line 118) has no scheme rule, so `javascript:` is possible.
  A10 covers only checkout links.
  → Add an AC: all Hub user text is rendered as text (`textContent`, or autoescaped Jinja), never as HTML.
  The story body is plain text with paragraph breaks only, or a named sanitiser if Markdown is wanted.
  `website` must be `https://` (or `http(s)://`), at most 500 characters, and rendered with
  `rel="noopener noreferrer nofollow"`. Test: post `<img src=x onerror=…>` and `<script>` payloads as
  org B. Assert that org A's API returns them verbatim and that the rendered page or e2e test shows them
  inert. Assert that `website="javascript:alert(1)"` gets a 400.

### Medium

- **G4 GAP (medium): members-only stories say "sign-in" where they mean "eligible member".** A7 (line 65)
  says "members-only stories need sign-in". AC27 (lines 193-196) tests only the signed-out 404.
  `/stories/<slug>` will be `PUBLIC` in `POLICY`, so the policy hook does nothing for a signed-in user. A
  signed-in user of a **non-entitled** org, or one without `hub.access`, would read a members-only story,
  or a draft one.
  → Define it this way: a `members` story, or one not published, returns 404 for anyone who isn't an
  eligible member. A platform admin or the featured business's `hub.manage` holders may preview a draft
  inside `/hub`, never at `/stories/<slug>`. Add a test case for a signed-in user from a non-entitled org.

- **G5 GAP (medium): AC3's page-route behaviour contradicts itself.** "404 for page routes redirects to the
  dashboard through the normal policy hook" (line 110) names two outcomes. Also, the policy hook only
  handles a missing *permission*. Entitlement and suspension are checked in the route, so the hook can't
  redirect for them.
  → Name one outcome per cause. A missing `hub.access` on a GET page gets the hook's 302 to
  `/core/dashboard?denied=1`. A missing entitlement, or a suspended or ineligible member, gets the same
  302 from a Hub `before_request` (or a 404; pick one). The API gets 403 in every case. A deactivated
  user gets 401.

- **G6 GAP (medium): AC4 leaves out the main way to revoke a permission, and reactivation.** The brief says
  "revoking the permission cuts off Hub access immediately". AC4(b) tests only moving a user to another
  role. It doesn't test **editing their custom role** to drop `hub.access`, which affects every holder at
  once, though A6 lists custom roles as a hook trigger. AC4 also checks only `/api/hub/feed`, not a page,
  while the brief says "sessions and API". The spec never says what happens when someone becomes eligible
  again: role restored, subscription re-granted or org unsuspended. Does the `hub_members` row reactivate?
  It must not reactivate when `org_suspended_at` or `platform_suspended_at` is set.
  → Add AC4(e): an admin removes `hub.access` from the custom role → every holder gets a 403 on the next
  request, every one is marked inactive, and `GET /hub` redirects. Add AC4(f): eligibility returns →
  the row is active again unless a suspension column is set, and the member reappears in the directory.

- **G7 GAP (medium): the cascade rules contradict A6 and the audit log.** The data model says
  `hub_members.user_id … ON DELETE CASCADE` and "FKs between Hub tables are `ON DELETE CASCADE`" (lines 229, 240-241).
  A hard delete of a user would therefore delete:
  - their posts, which contradicts A6's "posts stay … 'Former member'"
  - their messages inside other people's conversations
  - reports filed against them
  - the `hub_audit_events` that AC31 promises

  Cascading deletes on the audit table defeat the audit.
  → State per FK: `hub_audit_events` and `hub_reports` actor and target columns are `ON DELETE SET NULL`
  (or `RESTRICT`). Authored content survives a member delete, either with `SET NULL` and the
  "Former member" label, or because members are only ever soft-deleted, stated and tested. Cascade only
  true children: reactions, RSVPs, group memberships, notifications.

- **G8 GAP (medium): "destructive: no" contradicts the downgrade.** Line 244 says the downgrade "drops only
  the new Hub tables". Once Hub is live, those tables hold every post, DM, offer and report. The repo's
  precedent labels this "DESTRUCTIVE ON DOWNGRADE" (`feature_subscriptions_001.py:6-16`).
  → Set `destructive: on downgrade only (drops Hub tables and their content)`. Require the migration
  docstring's `\copy` instructions and a row-count warning, so migration-safety grades it as such.

- **G9 GAP (medium): the CSP `frame-src` change has no AC.** The external surfaces section (lines 247-248)
  promises `frame-src` with exactly the allow-listed hosts, "only on Hub/story pages". No AC tests it, and
  the CSP is built globally (`app_factory.py:587`). An untested change here could widen `frame-src`
  app-wide. The iframe `sandbox` tokens are also unstated.
  → Add an AC: the CSP on `/hub/stories/<id>` and `/stories/<slug>` contains `frame-src` with exactly
  those five host origins. The CSP on `/core/dashboard` and another Hub page without embeds has no
  `frame-src` change (byte-equal to today's). Embeds render with a stated `sandbox` value, for example
  `allow-scripts allow-same-origin allow-presentation`, and `referrerpolicy="strict-origin-when-cross-origin"`.

- **G10 GAP (medium): no AC tests the platform Hub admin grant.** A4 (lines 47-50) decides it. The brief asks
  for it explicitly ("decide how that role is granted, and keep it off by default"), and it's the most
  powerful cross-org role. No AC proves:
  - that `hub grant-admin` and `revoke-admin` work
  - that no web route writes `hub_platform_admins`
  - that the table starts empty
  - that an admin who stops being eligible loses admin powers ("must still be an eligible member")
  → Add an AC covering all four. The CLI test checks grant and revoke. A URL-map test checks that no
  endpoint writes the table. A test checks that a platform admin whose org loses `hub` gets a 403 on the
  moderation queue.

- **G11 GAP (medium): `hub.manage` and `hub.publish` on every role reach roles the brief may not mean.** The
  founder said "on for all roles", and A2 already tightened suspension for this reason. The same reasoning
  applies elsewhere, but the spec doesn't address it:
  - Any Production, Sales or **Auditor** user can approve a **public** story about the business (AC26).
  - They can rewrite the business profile (AC5).
  - They can publish offers in the business's name and see its order requests (AC10, AC13).

  The Auditor role is an external, time-limited reviewer, not an "employee" (brief line 126, "remains
  eligible while employed"). Giving it Hub membership exposes other producers' private member pricing to
  outside auditors.
  → State it explicitly as an ASSUMPTION, either way. Either Auditor is included (founder's literal
  instruction) or excluded from Hub (the brief's "employees"). Either story approval needs
  `hub.manage + users.manage`, as A2 does, or any `hub.manage` holder may approve. If this can't be
  decided unattended, raise it as a `hub-builder blocked:` question and default to the stricter option
  for Auditor and for story approval.

- **G12 GAP (medium): story publication consent can't be withdrawn.** The brief says producers "approve
  publication and use of their content" (line 179). AC26 covers approval before publishing. Nothing lets
  the featured business withdraw a published public story, or have it unpublished, and nothing says what
  happens to a public story when the business loses the `hub` entitlement.
  → Add to AC26: a `hub.manage` holder at the featured business can withdraw approval → the story returns
  to `awaiting_approval` and `/stories/<slug>` returns 404. A story whose featured org loses the
  entitlement stops being public (404), or state that it stays public.

### Low

- **GAP (low):** AC2 (line 104) says a `hub.access`-only role "reaches every Hub page and API". Publishing
  offers and editing the profile need `hub.publish` and `hub.manage`, so this is false as written. →
  Change it to "every endpoint whose rule requires only `hub.access`", and assert a 403 on offer create
  and profile edit for that role.
- **GAP (low):** a Hub-only custom role signs in and lands on `/core/dashboard` (SIGNED_IN, line 279 of the
  policy), not on Hub. → State where it lands (redirect to `/hub` when the role holds no workspace
  permission, or accept the empty dashboard) and test it.
- **GAP (low):** A11's "group posts show in the main feed for group members" (line 76-77) has no AC. →
  Add to AC22: a group post appears in a group member's `/api/hub/feed` and not in a non-member's.
- **GAP (low):** A6's "posts stay but show as 'Former member'" has no AC. → Add to AC4: after the
  cut-off, the departed member's post is still in the feed, with author shown as "Former member" and no
  member link.
- **GAP (low):** the member directory `/api/hub/members` is used in AC4 but no AC defines it: who's
  listed, search, paging, fields. → Add a short AC that also pins the AC6 field allow-list for list rows.
- **GAP (low):** the feed's `story` kind (AC15) can be posted by any member, but stories are admin-written
  (A7). Does publishing a story create a feed item ("Hub discussion", brief line 175)? → State whether
  members may post `story` items and whether a published story auto-posts to the feed.
- **GAP (low):** what moderators see. → State that the moderation queue shows only the reported message,
  not the rest of the conversation, and that platform admins get a 404 on DMs they aren't party to (AC18).
- **GAP (low):** an event's `optional group` (AC23) has no visibility rule. → State whether a group's
  event is visible to, and can be RSVP'd by, non-members of the group.
- **GAP (low):** blocks and notifications. → State that a blocked member's comments, reactions and DMs
  never create a notification for the blocker (AC28 with AC29).
- **GAP (low):** "length caps", "currency" and price precision are unspecified (AC10, AC33). → Name the
  caps (title 120, body 5,000, bio 1,000 and so on), the currency set (ISO 4217, default NZD) and
  `Numeric(12,2)`, so the 400 tests have values.
- **GAP (low):** boundary claim. "Hub code never imports an operational model other than `User` and
  `Organisation`" (lines 93-95) can't hold. Eligibility needs `FeatureSubscription` and the
  `OrgRole`-backed `permissions_for`, and the hook needs `OrgRole`. It also isn't an AC. → Name the
  allowed imports and add an import-boundary test, or drop the claim and let AC34 carry it.
- **GAP (low):** bearer tokens. MCP `bza_` tokens are already out of scope for routes without an overlay
  entry. → State that Hub routes get no `x-bize.mcp` overlay entry, add one test (token on
  `/api/hub/feed` → 403 `insufficient_scope`), and note the `scripts/check_openapi.py --write` regen.
- **GAP (low):** admin-site visibility. `KNOWN_FEATURES` (`operations.py:53`) lacks `hub`, so the
  admin-site page won't list it even though A3 says it's granted "from the admin site". → Say that `hub`
  is added to `KNOWN_FEATURES`.
- **GAP (low):** AC9's "looks the same before and after, shown by screenshots" is evidence, not a test,
  and with the entitlement on, the Hub tab is a real change to the sidebar on non-Hub pages. → Shoot the
  before/after with an org *without* `hub` (no visible change) and one with it (only the tab added).
- **GAP (low):** out of scope is missing the brief's "short clips for public social channels" and
  "reusable promotional assets" (lines 174-176), and a weekly series. A builder could gold-plate an asset
  export. → List them as out of scope.

## Coverage check: brief → spec

| Brief requirement | Covered by | Status |
|---|---|---|
| New main tab "Hub", sidebar and phone nav | AC1 | ok |
| Dedicated Hub permissions, on for all roles, separate from operational | A1, AC2 | ok (see G11 on Auditor) |
| Glass theme, Hub-scoped, no change outside Hub, before/after proof | AC9, AC35 | ok (low note on AC9) |
| Mobile first, bottom bar, bottom sheets, three layouts, light and dark | AC35 | ok |
| Hub never reads another org's operational data | AC34, A5 | ok |
| Offer shows only fields the producer publishes | A5 (by construction) | ok |
| Member = entitled org + permission + still employed | Users & permissions, AC3 | **gap G1** |
| Removal or revocation cuts off immediately (sessions and API), tested | AC4 | **gaps G2, G6** |
| Offers and pricing only for authenticated members, noindex, nothing public | AC8, AC14, AC27 | ok |
| Stories public only after producer approval; linked offers stay private | AC26, AC27 | **gaps G4, G12** |
| DMs readable by participants only | AC18 | ok |
| Block hides both ways and stops DMs | AC17, AC19, AC29 | ok |
| Reports → moderation queue | AC30, AC31 | ok |
| Org admins manage their own members | AC7 | ok (restore scope, G1) |
| Platform Hub admin, how granted, off by default | A4 | **gap G10** (no AC) |
| `request_validation` on every input, CSRF, auth, negative authz test | AC33 | ok |
| Rate limits on posts, comments, DMs, reports | A12, AC32 | ok |
| Additive, reversible migration | Data model | **gap G8** (downgrade labelling) |
| Offers: create, edit, expire, withdraw, terms, checkout or order request, browse/filter | AC10-AC13 | ok |
| Chronological feed with comments and reactions | AC15-AC17 | ok |
| Groups: admins create, members propose, no fragmentation | A11, AC21, AC22 | ok (low: feed AC) |
| Events with RSVPs | AC23, AC24 | ok |
| Stories: Biz-e authored, embeds, approval, public/private | A7, AC25-AC27 | gaps G3 (body), G4, G12 |
| Notification preferences | AC28 | ok |
| Addendum: master and per-pillar switches, per org with platform default, 404 and no traces when off, both states tested, on in local/test and off in prod | none | **gap G0** |
| No real-time needed | A9 | ok |

## Record

`python scripts/skill_metrics.py record --skill spec-critic --run-type chained --scope producer_hub --verdict findings-open --findings 28 --ref feature/producer-hub`

VERDICT: gaps-found
