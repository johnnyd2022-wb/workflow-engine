# SECURITY: producer_hub
date: 2026-11-28
invoked_as: chain stage (read-only grader). Nothing under app/, tests/ or scripts/ was changed.
verdict: findings-open
base: detached HEAD a9fc46ad vs origin/main c8c65cdb (5 commits; `git fetch` failed over SSH, so
origin/main is the last fetched ref)
scanned: semgrep (8 findings, 0 fix), gitleaks (0 on origin/main..HEAD), uv-audit (0 of 122 packages)
manual_checklist: 7/7 completed, plus the Hub-specific hunt list from the stage prompt
tests: `PYTEST_XDIST_WORKER=hub env -u ENVIRONMENT uv run pytest tests/hub -q` gave 111 passed and 1 failed.
The failure, `test_ac12_browse_filters_and_paging` (page 2 had 8 rows, the test expects 4), comes from
offers left in the private `workflow-engine-test_hub` DB by another org, probably the ui_shots seed
data. It is environmental, not a security issue. To confirm the findings I ran probes from the
scratchpad against the same private DB: a pytest file loading `tests.conftest` and
`tests.hub.conftest` as plugins, using the `hub` fixture world, which purges its orgs afterwards.
All 9 probes reproduced. Each result is quoted under its finding.

## Summary

There are no critical or high findings. The boundary holds where it matters most:
- No Hub response carries another org's operational data, `org_id`, email field, role or phone.
- Direct messages are 404 to non-participants, platform admins included.
- Every id-taking write checks ownership (org, author, host or participant) and answers 404.
- Drafts and members-only stories never reach `/stories/<slug>`.
- The live-membership gate refuses Auditors, Auditor-based custom roles, suspended orgs, revoked
  entitlements, switched-off orgs and both suspension kinds.
- The platform admin role has no HTTP grant path.
- The JavaScript renders only text nodes.
- CSRF is enforced and the rate limits are keyed per user.

Two **medium** findings need a fix before merge (F1, F2). The rest are **low**. Most low findings are
gaps against the spec's own block and switch rules (AC29, A23, A10).

## Findings

- **F1 [fix] MEDIUM: a story's `approval_note` is served to every Hub member in every org.**
  Already fixed, `stories.py:131-141` (verified 2026-12-07 by findings-sweep): `approval_note`, `body` and `media_links` are added only for a platform admin or the featured business's manager. Pinned by `test_f1_approval_note_and_working_copy_stay_between_biz_e_and_the_business`.
  `app/features/hub/services/stories.py:328-336`. `serialize()` adds `approval_note` (also `status`,
  `body`, `media_links`) for any non-public viewer. `can_edit` and `can_approve` gate only the
  buttons, not the field. `hub-pages.js:734` hides the note in the UI, but the API still returns it.
  The note is the featured business's private message to Biz-e staff: its approval note, or its
  "request changes" or withdrawal reason (`decide`: line 459, `withdraw`: line 475).
  - **Exploit:** org A's manager approves with the note "drop the line about our supplier Acme".
    Biz-e publishes the story. Any member of org B calls `GET /api/hub/stories` or
    `/api/hub/stories/<id>` and reads the note.
  - **Probe result:** `P1 approval_note seen by org B member: internal: please drop the line about
    our supplier Acme can_edit False`. It is the same through the list endpoint.
  - **Fix:** include `approval_note` (and arguably `media_links` and `status`) only when
    `viewer.is_platform_admin or _is_manager_of(viewer, story)`. Add a test that an org-B member's
    story JSON has no `approval_note` key.
  - rule_added: none. This is a field-exposure logic flaw, not a syntactic pattern.

- **F2 [fix] MEDIUM: the default Hub display name is the user's email local part, shown across orgs.**
  Already fixed, `membership.py:62-65` (verified 2026-12-07 by findings-sweep): `_name_for` falls back to "Hub member", never the email. Pinned by `test_f2_no_email_text_as_a_display_name`.
  `app/features/hub/services/membership.py:62-64` (`_name_for`), used at line 116.
  `first_name`/`last_name` are nullable (`app/core/db/models/user.py:37-38`), and invited users often
  have neither. On their first Hub visit, the member row is created with
  `display_name = email.split("@")[0]`. That value then goes to every org through the directory,
  member cards, feed authors and DMs. AC6 and AC7b say no email may appear. The local part is
  usually the person's work email minus the domain, and the domain is easy to guess from the
  business card.
  - **Exploit:** `jane.private@acme.co.nz` has no name set and opens Hub once. Any member of org B
    can search `/api/hub/members?q=jane`.
  - **Probe result:** `P2 org B sees: ['jane.private.67d6']`.
  - **Fix:** fall back to a neutral placeholder ("Member" or the business name plus "team member"),
    never to email text. Prompt the person to set a name on first visit. Add a test that a user with
    no name set does not have their email local part in `/api/hub/members`.
  - rule_added: none.

- **F3 [fix] LOW: a story's feed post outlives the featured business's stories switch and entitlement (A23).**
  Already fixed, `feed.py:84-92` (verified 2026-12-07 by findings-sweep): a story post is shown only while its `HubStory` is published and `pillar_on_clause(HubStory.org_id, "stories")` holds. Pinned by `test_f3_story_post_follows_the_featured_business` and `test_f3_story_post_hidden_when_featured_org_switches_stories_off`.
  `app/features/hub/services/feed.py:33` filters story posts by
  `pillar_on_clause(HubPost.org_id, "feed")`. That `org_id` is the **platform admin's** org
  (`stories.py:507`), not the featured org's. `viewer.pillar("stories")` (feed.py:40) is the
  viewer's own switch. Result: when the featured org switches stories off, or loses Hub, the story
  summary stays in everyone's feed. Opening the story then gives 404.
  - **Probe result:** after stories are off at A, and after A loses the entitlement, the B member's
    feed still holds `'Secret summary'`, while `/api/hub/stories/<id>` gives 404.
  - **Fix:** join story posts to `HubStory` and require
    `pillar_on_clause(HubStory.org_id, "stories")` plus `status == 'published'`. Alternatively,
    hide or unhide the post from the same hooks that change those switches.

- **F4 [fix] LOW: blocked members still create notifications for the person who blocked them (AC29).**
  Already fixed, `common.py:148-160` (verified 2026-12-07 by findings-sweep): `notify` takes `actor` and skips when `is_blocked_between(actor, member)`, and all call sites pass `actor=`. Pinned by three `test_f4_*` tests in `tests/hub/test_hub_audit_fixes.py`, which count stored rows (the notifications API hides a blocked actor's rows, so counting through it passed with the guard deleted; found and fixed by findings-sweep 2026-12-07).
  - **Where:** `offers.py:256-263` (order request: `publishers_of` has no block check),
    `offers.py:297-298` (status update notifies a requester who blocked the seller),
    `events.py:161-164` (cancel notifies `going` members who blocked the host).
  - **Probe results:** `P4 order request status 201 ... seller notifs before/after 0 1 ['Ben asked
    to order ...']` (the seller had blocked Ben), and `P5 blocker notifs: ['Tasting was cancelled']`.
  - **Fix:** skip `notify` when `is_blocked_between(actor, recipient)`. It is probably cleaner to
    do the check inside `common.notify` with an `actor_id` parameter, so no new call site can forget
    it.
  - rule_added: none. A semgrep rule for "a `notify(` call with no `is_blocked_between` near it" is
    possible, but it would be noisy. Moving the check into `notify` is the real guard.

- **F5 [fix] LOW: group member lists include members blocked either way (AC17/AC29 spirit).**
  Already fixed, `groups.py:49-51,197` (verified 2026-12-07 by findings-sweep): the member list goes through `_visible_members`, which drops `blocked_ids`. Pinned by `test_f5_group_members_hide_blocked`.
  `groups.py:381-385`: `get()` builds the member cards without `blocked_ids`. Business pages
  (`profiles.py:214`), event attendees (`events.py:111`) and the directory do filter.
  - **Probe result:** `P6 blocker sees in group members: ['Alex', 'Bea']`, where Alex is blocked.
  - **Fix:** filter `member_ids` with `blocked_ids(db, viewer.id)`.

- **F6 [fix] LOW: an existing conversation stays readable after the other member's org switches DMs off (A23).**
  `messages.py:65-107, 132-159`. `can_reply` correctly turns false, but the inbox keeps showing the
  last message and `GET /conversations/<id>` keeps returning 200. A23 says DMs to or from X's
  members are hidden when `dms` is off at X.
  - **Probe result:** `P8 B inbox after A dms off: [('secret-ish', False)] 200`.
  - **Note:** the content is the viewer's own conversation, so this is a spec gap, not
    disclosure. Fix it if A23 is meant literally: filter the inbox and the conversation read on
    `pillar_on_for(other.org_id, "dms")`.

- **F7 [fix] LOW: the checkout link renders without the `rel` that A10 requires.**
  `hub-pages.js:319` passes `href: Hub.safeHref(o.checkout_url)` into `Hub.actions`
  (`hub-core.js:251-252`), which builds `<a href>` with no `rel`. A10 requires
  `rel="noopener noreferrer nofollow"`.
  - **Impact:** small. The link opens in the same tab, and the browser's default referrer policy
    sends only the origin, because the main app sets no `Referrer-Policy` header. It is still a
    stated spec control, and the member-supplied link goes to an arbitrary `https` host.
  - **Fix:** let action buttons carry `rel` and `target`, and set
    `rel: 'noopener noreferrer nofollow'` and `target: '_blank'` on this button. The business
    `website` link (`hub-pages.js:447`) already does this.

- **F8 [fix] LOW: reports accept removed or unreadable targets and act as an existence oracle.**
  Already fixed, `moderation.py:_target_text` (verified 2026-12-07 by findings-sweep): each target type goes through its readable lookup (`readable_comment`, `events._readable`, `profiles.get_member`) and answers 404. Pinned by `test_f8_reports_only_on_what_the_reporter_can_see`.
  `moderation.py:95-124`.
  - **Removed comments:** a `comment` report checks the parent post but not
    `comment.removed_at` or the comment author's block state.
  - **Events:** an `event` report skips `_readable` (switch and block filters).
  - **Members:** a `member` report accepts any member row, including non-live ones.
  - **Oracle:** a 201 against a 404 shows whether an id exists. The ids are UUIDs, so the value to
    an attacker is low.
  - **Probe result:** `P7 report on removed comment: 201`.
  - **Fix:** route each target through its normal readable lookup (`events._readable`, a comment
    lookup that filters `removed_at`, and `live_member_ids` for members).

- **F9 [accepted-risk candidate, needs human] LOW: a story can be edited while it waits for approval.**
  `stories.py:394-415`. `update()` resets to `awaiting_approval` only from `approved`/`published`.
  An edit made during `awaiting_approval`, including `visibility: members → public`, keeps the
  status. A manager who loaded the page earlier then approves a version they never saw.
  - **Probe result:** `P9 edit while awaiting: 200 awaiting_approval`.
  - **Risk:** platform admins are trusted Biz-e staff, so this is approval integrity, not
    escalation.
  - **Fix:** either refuse edits in `awaiting_approval` (409), or have `decide` take a version or
    `updated_at` precondition. Recommend the 409.

- **F10 [false-positive] semgrep `route-missing-requires-auth`, `app/features/hub/routes/pages.py:209`.**
  `public_story_page` is the one deliberately public page. It is classified
  `("hub_public.*", None, PUBLIC)` in `access_policy.py`, serves only `published` + `public` stories
  whose org has the stories switch on (`stories.py:528-537`), and the template is autoescaped.
  Suggest a scoped `# nosemgrep: route-missing-requires-auth`, with the justification "spec AC27:
  the public story page". The orchestrator adds it; this stage did not.

- **F11 [false-positive for security; perf note] semgrep `sqlalchemy-query-in-for-loop` (7 hits).**
  - **`membership_hook.py:57-70`:** loops only over the user, role and org ids changed in one
    flush. Bounded and fine.
  - **`messages.py:83, 88`:** a real N+1, and it costs more than the scanner shows. The Hub
    shell polls `GET /api/hub/unread` every 60s, which calls `unread_total` → `inbox()`. For up to
    100 conversations, that runs per conversation: the last message, the unread count and
    `can_message`, which itself does `db.get`, `live_member_ids`, `pillar_on_for` and
    `is_blocked_between`. That is roughly 600+ queries per poll per open tab. Not a vulnerability,
    but a cheap self-inflicted load amplifier. Hand it to perf-guardrails: one aggregate query for
    unread counts, and compute `can_reply` only on the inbox page.

- **F12 [informational] `embed_url` Vimeo id check uses `str.isdigit()`.**
  Already fixed, `stories.py:65` (verified 2026-12-07 by findings-sweep): the Vimeo id check is `re.fullmatch(r"[0-9]{1,15}", ...)`. Pinned by `test_f12_vimeo_id_must_be_ascii_digits` (added by findings-sweep 2026-12-07).
  `stories.py:264`. `isdigit()` accepts non-ASCII digits (`'²'`, `'١٢٣'`). The output host is
  fixed (`player.vimeo.com`), so the worst case is a broken embed, not an injection. Use
  `re.fullmatch(r"[0-9]{1,15}", ...)`.

suppressed (prior verdict): none. `finding_history.py decide` returned `new` for the classes I
checked. Verdicts were **not** recorded with `finding_history.py record`, because this stage may
write only this report. The orchestrator should record F1 and F2 as `confirmed` once it has read
them.

## Attempted but clean

- **Operational data / account fields (AC34, AC6, AC7b):**
  - Every response is built from `member_card` and `business_card` (`common.py:92-125`) or
    explicit dicts. No `org_id`, email, phone or role.
  - `org_members` (own org only, needs `users.manage`) adds only `status`/`last_seen_at`.
  - Moderation output is admin-only.
  - The raw `table()` reads in `liveness.py` appear only in WHERE/EXISTS clauses and project no
    columns.
  - The AC34 walk test passes.
- **IDOR, for every id-taking route:**
  - **Offers:** edit, status and withdraw go through `_own` (org). `get` hides others' drafts,
    withdrawn, scheduled, removed and switched-off offers.
  - **Order requests:** PATCH checks `seller_org_id` and then publisher rights. Listing is scoped
    to the requester or the seller org.
  - **Posts and comments:** edit and delete check the author. Read, react and comment go through
    `_visible_posts` + `readable_group`.
  - **Conversations:** participant check gives 404, platform admins included (tested).
  - **Groups:** decide and archive are admin-only. Proposed groups are 404 to others.
  - **Events:** edit and cancel check the host.
  - **Stories:** reads go through `_readable`. `decide` and `withdraw` need the featured org
    (404 otherwise) plus `hub.manage` plus no end date.
  - **Reports:** the queue and resolve are admin-only.
  - **Org suspension:** same org (404), `hub.manage` + `users.manage`, never yourself. Restore
    leaves a platform suspension in place.
  - **Platform suspension:** admin only, never yourself.
  - **Notifications:** scoped by `member_id`.
  - **Blocks:** keyed on the blocker.
- **DM confidentiality:**
  - Messages are never readable outside the two participants.
  - A reported message shows only that one message, and only to admins.
  - `message_for_report` requires the reporter to be a participant.
- **Blocks both ways:** applied to the feed, comments, comment counts, reactions, the directory,
  business members, event attendees, events, DMs (start and send) and the inbox. Gaps are F4 and F5.
- **Stories via `/stories/<slug>`:** drafts, awaiting, approved, withdrawn and members-only stories
  are 404. So is any story whose org has stories off or has left Hub. The page shows only the
  business name and initials. No offers.
- **Live-membership gate and cut-off:**
  - `resolve_viewer` runs on every Hub request with no cache across requests. The order matches
    A24.
  - Auditors are refused through `user.role`, which keeps the base role for custom roles, so
    Auditor-based custom roles are refused too.
  - The liveness SQL mirrors the same checks for other members: role != 'AUDITOR', `hub.access` on
    the custom role, org ACTIVE, active entitlement, master switch, not suspended, access end date.
  - The enum literals match the DB labels ('AUDITOR', 'ACTIVE'), and the migration's
    `base_role <> 'auditor'` matches the lowercase `org_roles.base_role` values.
- **Switches:** only the CLI writes `hub_org_settings` (`set_switch` is called only from
  `app/cli/hub.py`). A switched-off master gives 404. A pillar gives 404 per route.
- **Platform admin escalation:** `HubPlatformAdmin` is written only by `workflow hub grant-admin`.
  There is no web route and no admin-site path. `KNOWN_FEATURES` adds only the `hub` entitlement.
  Admin powers need a live, eligible member.
- **XSS:**
  - `hub-core.js` `h()` builds text nodes and setAttribute only. There is no
    innerHTML/insertAdjacentHTML/eval anywhere in hub JS.
  - Data-derived `href`/`src` go through `Hub.safeHref` (`/path` or `https://`) or fixed path
    prefixes with UUIDs. Notification links are built by the server.
  - The templates are autoescaped. `data-hub-pillars` uses `tojson|forceescape`.
  - `website`, `checkout_url` and media URLs must be `https://` with no whitespace
    (`payloads.py:33-38`).
  - Embed URLs are rebuilt from a parsed host and id. Userinfo tricks
    (`https://www.youtube.com@evil/`) are refused because `hostname` is checked.
- **CSP:** `frame-src` appears only when `g.csp_frame_src` is set (the Hub story page and the
  public story page), with exactly `EMBED_HOSTS`. It is popped per request. The iframes are
  sandboxed with `referrerpolicy` set.
- **CSRF:** app-wide Flask-WTF. No Hub endpoint is exempt. `Hub.api` sends `X-CSRFToken`. Tested
  in `test_ac33_csrf_enforced_on_writes`.
- **MCP bearer tokens:** the Hub overlay has no `x-bize.mcp`, so `token_access` refuses them.
- **Rate limits:** checked in the decorator wrapper. Flask-Limiter 3.5 skips routes in
  `_marked_for_limiting` in its middleware, so `rate_key` sees `g.current_user` and the limit is
  per user. Posts, comments, reactions, DMs, conversation starts, reports, order requests, events
  and proposals are limited. Posts are tested to the 429.
- **noindex:** `X-Robots-Tag` is set on every hub_api/hub_pages response, aborts and redirects
  included (blueprint `after_request` runs in `finalize_request`). The pages also carry
  `<meta name="robots">`, and the API sends `Cache-Control: private, no-store`. The public story
  page is indexable on purpose.
- **Mass assignment:** every body uses a `JsonInput` (extra=forbid). Services copy only the
  allow-listed `EDITABLE` / `BUSINESS_FIELDS` / `MEMBER_FIELDS`. `PostInput.kind` excludes `story`.
- **Injection:** the `text()` SQL in the hook and the migration uses bound parameters. `ilike`
  patterns escape `%` and `_`.
- **Secrets:** gitleaks found nothing on the 5 branch commits. No new config secrets.
- **Dependencies:** uv audit reports 0 vulnerabilities and 0 adverse statuses.

not_verified:
- The live dev server and e2e suites were not run (`live_server_tests=skip`). Browser-side CSP
  behaviour on boosted navigation into `/hub/stories/<id>` was not checked. If the page is swapped
  in without a fresh document, the embeds may be blocked; that is functional, not a security
  issue.
- semgrep only partly parsed `hub/page.html` and `sidebar-v2.html` (Jinja). I reviewed both by
  hand.
- `origin/main` could not be refreshed (SSH key rejected).
