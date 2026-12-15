# SPEC: producer_hub
status: built (approved-unattended; assumptions lead the MR)
name: Producer Hub
slug: producer_hub (package `app/features/hub/`, the name the brief asks for)
blueprint: app/features/hub/
url_prefix: pages `/hub/*`, API `/api/hub/*`, the one public page `/stories/<slug>`
source: founder brief, relayed by the orchestrator on 2026-11-28 (`.agents/tmp/briefs/producer-hub-20261128.md`)
board: wb area `HUB` (HUB-00, HUB-OFFERS, HUB-FEED, HUB-DM, HUB-GROUPS, HUB-EVENTS, HUB-STORIES, HUB-SAFETY)

## Description

Producer Hub is a private network for Biz-e producers and their employees. It helps members sell
to each other (member offers), build relationships (newsfeed, DMs, groups, events) and raise
awareness of their brands (producer stories). It is reached from a new main tab, **Hub**, in the
left sidebar rail and the phone tab bar. It is the first surface in the app where people from
different organisations see each other's content, so its boundary is the riskiest part of the work:
Hub owns its tables. The offer adapter reads the publishing business’s product photo and
stock for linked offers only (A5). Buyers cannot query the producer’s operational records.

Hub pages use a Hub-only port of the trial glass theme (frosted, translucent bars with buttons
inside, pills, cards, aurora, dark mode), scoped under one root class, so nothing outside Hub
changes. Mobile first: a thumb-reach bottom action bar on phones, bottom-sheet dialogs everywhere.

Phases are slices of one MR, built in order: HUB-00 foundation, HUB-OFFERS, HUB-FEED, HUB-DM,
HUB-GROUPS, HUB-EVENTS, HUB-STORIES, HUB-SAFETY.

## Assumptions (approved-unattended: these lead the MR description)

- ASSUMPTION A1 (permissions): three new permissions, separate from every operational one:
  `hub.access` (take part: feed, offers, DMs, groups, events, stories), `hub.publish` (publish
  offers and handle order requests for your business), `hub.manage` (edit your business's Hub
  profile). Per the founder, **all three are on for every built-in role except Auditor**, and a
  migration adds them to every existing custom role except Auditor-based ones. **Founder decision
  (2026-11-28): Auditors get no Hub access at all**: no `hub.*` permissions, no Hub tab, and every
  Hub page and API refuses a user whose role is Auditor, including a custom role cloned from
  Auditor even if an admin ticks `hub.*` on it. They are grantable in custom roles, so an org can make a "Hub only"
  custom role that gives an employee Hub and nothing operational. Rejected: a new built-in
  `user_role` enum value (an enum value can't be removed in a downgrade, so the migration would not
  be reversible).
- ASSUMPTION A2 (who manages members): suspending or restoring a colleague's Hub access needs
  `hub.manage` **and** `users.manage`, the same bar as removing someone from the org. Reason: with
  `hub.manage` on every role, a Sales or Auditor user could otherwise cut off colleagues. Rejected:
  `hub.manage` alone.
- ASSUMPTION A3 (entitlement): the org-level flag is a `feature_subscriptions` row with key `hub`
  (the existing per-org entitlement, granted from the admin site or
  `uv run workflow grant-feature --org-id … --feature hub`). **Off for every org until granted**, so
  merging changes nothing for existing tenants. The Hub tab shows only when it is on. Rejected:
  granting it to every org in the migration (Hub content is cross-org; the founder should choose who
  joins first).
- ASSUMPTION A4 (platform Hub admin): a new table `hub_platform_admins` (one row per user). Granted
  only by CLI, `uv run workflow hub grant-admin --email …` / `revoke-admin`; there is no web route
  that grants it and no row exists by default. A platform admin manages groups, stories and
  moderation across Hub. They must still be an eligible member themselves.
- A5 (HUB-CORE-LINK). Manual offers remain available. A publisher with inventory access
  may choose a terminal output from their own workflows. The publisher reviews the name
  and description before saving. The current workflow photo and usable quantity are read
  through the Hub adapter. Members see stock status by default (low at five units or fewer),
  exact availability by opt-in, or no stock figure. At zero, ordering stops and the listing
  shows sold out or paused until replenishment. Requests do not reserve stock. The Hub
  response never exposes the seller's workflow, lot records, identifiers or costs to buyers.
- ASSUMPTION A6 (departed members, revised after spec-critic G2): whether a member is *live* is
  evaluated in SQL on every read that shows or targets other members (directory, DM recipient,
  feed authors, order-request notifications): the member row is active and not suspended, and a
  narrow account-status check passes: the user is active with no passed access end date, their
  custom role (if any) holds `hub.access`, their org is not suspended, and the org holds an active
  `hub` entitlement. This reads only account-status columns of `users`, `org_roles`,
  `organisations` and `feature_subscriptions` (through Core table objects, never the tenant-scoped
  ORM), never operational data. A flush hook also marks the member row inactive when those writes
  happen, as a belt. Departed members' posts stay but show as "Former member". Their own access is
  checked live on every request.
- ASSUMPTION A7 (stories): stories are written by platform admins (Biz-e staff) about a featured
  business. Media are embeds from an allow-list of hosts (YouTube, Vimeo, Spotify, Apple Podcasts,
  SoundCloud) rendered as sandboxed iframes; there are no uploads. A story can be published only
  after someone with `hub.manage` at the featured business approves it. `visibility=public` makes
  `/stories/<slug>` readable signed out; members-only stories need sign-in. Offers are never on the
  public page.
- ASSUMPTION A8 (DMs): one-to-one conversations only. No group DMs, attachments or read receipts
  beyond "unread".
- A9 (delivery): a visible Hub page fetches updates on load, then refreshes on Pulse hints with
  a timer for missed events or a disconnected stream (AC44). Notifications are in-app only; preferences choose which kinds are created. No email
  is sent (the brief forbids external comms, and there's no Hub email template yet).
- ASSUMPTION A10 (checkout links): a checkout link must be `https://`, at most 500 characters, and is
  shown with `rel="noopener noreferrer nofollow"`. No payment is handled in Biz-e.
- ASSUMPTION A11 (groups): platform admins create groups directly. Members propose groups, which
  stay `proposed` (invisible to others) until a platform admin approves or rejects them, and a
  member can have at most 3 open proposals. Any member may join an active group. Group posts show in
  the group and, for members of that group, in the main feed.
- ASSUMPTION A12 (rate limits): posts 30/hour, comments 60/hour, DMs 60/hour, reports 20/hour,
  order requests 20/hour, group proposals 5/day, per user. They use the existing Flask-Limiter.
- ASSUMPTION A13 (time): stored in UTC and shown in the browser's local time. Offer expiry is a
  timestamp. An offer past `expires_at` reads as expired with no job needed.

- ASSUMPTION A14 (rollout switches, founder addendum 2026-11-28): a master switch and one switch per
  pillar (`offers`, `feed`, `dms`, `groups`, `events`, `stories`). Platform defaults live in the
  `[features]` section of each ini, following `crm_enabled` / `compliant_enabled`:
  `hub_enabled`, `hub_offers_enabled`, `hub_feed_enabled`, `hub_dms_enabled`, `hub_groups_enabled`,
  `hub_events_enabled`, `hub_stories_enabled`. The code default is **off**, `prod.ini` sets them
  off, `local.ini` and `test.ini` set them on. Per-org overrides live in a new table
  `hub_org_settings` (one row per org, one nullable boolean per switch, null = platform default),
  set by `uv run workflow hub switch --org-id … --switch offers --on|--off|--default` (platform
  operators; audit-logged). Unlike `crm_enabled`, the Hub blueprints are always mounted and
  gated per request, so an override can pilot Hub for one org in production while the platform
  default stays off. Effective Hub = entitlement (A3) AND master switch; effective pillar =
  effective Hub AND pillar switch. Rejected: not mounting the blueprint when the platform flag is
  off (then no per-org pilot is possible).
- ASSUMPTION A15 (feed off): `/hub` is the feed when the feed pillar is on; when it is off, `/hub`
  redirects to the first enabled pillar's page (offers, groups, events, stories, messages in that
  order) and, with none on, shows the member's profile page.
- ASSUMPTION A16 (XSS, G3): every member-written string is rendered as text (`textContent` in JS,
  autoescaped in Jinja). The story body is plain text, paragraphs split on blank lines. No HTML or
  Markdown anywhere in Hub. `website` and `checkout_url` must be `https://`.
- ASSUMPTION A17 (G9): CSP: `frame-src` gains exactly the allow-listed embed hosts, only on
  responses from Hub story pages and `/stories/<slug>` (set in those views' response, not globally).
  Embeds use `sandbox="allow-scripts allow-same-origin allow-presentation allow-popups"`,
  `referrerpolicy="strict-origin-when-cross-origin"` and `loading="lazy"`, and the embed URL is
  rebuilt by the server from the parsed host and media id, never echoed raw.
- DECISION A18 (G11, founder 2026-11-28): Auditors get no Hub at all (A1). For everyone else two
  guards stay: managing colleagues needs `users.manage` too (A2), and any user with an access end
  date can't publish offers or approve or withdraw stories, because those speak for the business.
- ASSUMPTION A19 (G1): a platform suspension is separate from an org suspension; an org admin's
  restore never clears it. Only a platform admin lifts it.
- ASSUMPTION A20 (caps): titles 140, names 120, tagline 160, bios 1,000, post/comment/message bodies
  5,000 (messages 2,000), offer text fields 2,000, reasons from a fixed list. Prices `Numeric(12,2)`,
  0 to 1,000,000, currency one of NZD, AUD, USD, GBP, EUR (default NZD). Quantities 1 to 100,000.
- ASSUMPTION A21 (admin site): `hub` is added to the admin site's `KNOWN_FEATURES`, so it can be
  granted there as well as by CLI.
- ASSUMPTION A22 (boundary claim, revised): Hub code reads only Hub tables plus these, for these
  reasons: `users` (own org, to set up the member; account-status columns cross-org through A6),
  `org_roles` (permissions, A6), `organisations` (name on first profile, status), and
  `feature_subscriptions` (entitlement). AC34 carries the proof.

- ASSUMPTION A23 (round-2 N1, cross-org effect of switches): an org whose effective Hub is off
  (master switch, entitlement or org status) is not live for anyone: its members leave every
  other org's directory and can't be messaged, its business and offers are hidden, and its old
  posts show "Former member". A pillar switched off at org X hides X-owned content of that kind
  from every viewer and refuses writes that target X: X's offers (offers), posts and comments by
  X's members (feed), DMs to or from X's members (dms), events hosted by X (events), stories
  featuring X (stories). Groups are platform-wide spaces, so `groups` off at X only removes Groups
  for X's members; the groups themselves stay. Both directions are tested.
- ASSUMPTION A24 (N4, order of checks): signed out → 401; inactive user or passed access end date →
  401 (session ended by the policy hook); Auditor → 403; org suspended → 403; Hub switched off for
  the org → 404; no `hub` entitlement → 403; no `hub.access` → 403; suspended in Hub → 403. So an org
  that is both unentitled and switched off gets 404. A pillar switched off → 404 for that pillar's
  routes only.
- ASSUMPTION A25 (N3, end-date guard scope): a user with an access end date can read and take part
  (post, comment, DM, RSVP, request orders) but can't create, edit, relist or withdraw offers,
  update received order requests, edit the business profile, or approve, request changes on or
  withdraw a story (403).
- ASSUMPTION A26 (L3): drafts and awaiting stories are readable by platform admins and by
  `hub.manage` holders of the featured org only. `withdrawn` can be reopened by a platform admin as
  `draft`, which needs approval again.
- ASSUMPTION A27 (L2): `workflow hub switch --org-id --switch <name> --on|--off|--default` sets or
  clears an override, prints the effective switches, and records a Hub audit event; tested.

## Users & permissions
- roles: every built-in role except Auditor gets `hub.access`, `hub.publish`, `hub.manage` (A1).
  Custom roles may hold any of them; an Auditor-based role is refused Hub regardless.
- member (eligible) = an active user whose access end date (if any) hasn't passed, of an org that is
  not suspended and holds an active `hub` feature subscription with the master switch on (A14),
  holding `hub.access` (from their role), whose Hub membership is suspended neither by their org
  nor platform-wide. It is evaluated live on every Hub request.
- platform Hub admin = an eligible member with a `hub_platform_admins` row (A4).
- tenant_scoped: **no, by design.** Hub tables are cross-org. Every Hub row records its author's
  `org_id`. Hub models do not inherit `TenantScoped`, because a member must see other orgs' Hub
  posts. Instead, every Hub repository method takes the viewing member and applies the Hub rules
  (eligibility, blocks, visibility, participants). The tables Hub may read besides its own are listed in A22.

## Acceptance criteria

### HUB-00 Foundation
- AC1: `/hub` renders for an eligible member and is the Hub tab's page. The Hub link appears in the
  sidebar and on the phone tab bar only when the org has the `hub` entitlement **and** the user holds
  `hub.access`. It is absent otherwise.
- AC2: `hub.access`, `hub.publish` and `hub.manage` exist in `PERMISSIONS`, are in every built-in
  role's set except Auditor's, and are in `GRANTABLE`. A custom role holding only `hub.access` reaches every Hub
  endpoint whose rule needs only `hub.access`, gets 403 on offer create and profile edit. After sign-in
  it lands on `/core/dashboard` like every role, whose sidebar shows Hub. It is still denied `/core`, `/core/inventory/view`, `/crm`, `/compliant` and
  `/api/core/inventory`. The migration adds all three to every existing custom role, and its
  downgrade removes them.
- AC2b (founder decision): an Auditor, and a user on an Auditor-based custom role that an admin
  gave `hub.*`, sees no Hub tab, and every Hub page redirects and every Hub API returns 403. The
  migration leaves Auditor-based custom roles without `hub.*`.
- AC3: every `/hub*` and `/api/hub/*` endpoint is classified in `POLICY` (the coverage test passes).
  A user without `hub.access`, an org without the entitlement, an org marked suspended, a Hub-suspended member (by their org or platform-wide) each get **403**
  from every Hub API endpoint, and every Hub page **redirects to `/core/dashboard?denied=1`** (the
  policy hook's own behaviour). A switched-off Hub or pillar is **404** instead (AC36-AC38).
  A user whose access end date has passed gets 401 (the policy hook ends the session, A24).
  A signed-out request gets 401 (API) or the sign-in redirect (page). MCP bearer tokens get 403
  `insufficient_scope` on every Hub route (Hub routes get no `x-bize.mcp` overlay entry).
- AC4: cut-off is immediate, for the API and pages alike. In one test session: a member reads
  `/api/hub/feed` and `/hub` (200), then each of these cuts them off on the next request: (a) an
  admin deactivates them (session ends), (b) their role is changed to a custom role without
  `hub.access` (403), (c) their custom role is *edited* to drop `hub.access` (403), (d) the org's
  `hub` subscription is revoked (403), (e) the org admin suspends their Hub membership (403),
  (f) a platform admin suspends them (403), (g) their access end date passes (session ends),
  (h) they are moved to Auditor or to an Auditor-based custom role with `hub.*` ticked (403), (i) Hub
  is switched off for their org (404). In
  each case they drop out of `/api/hub/members` for others *on that same request* (liveness is
  evaluated in SQL on read, A6), can no longer be messaged (403), and their existing posts stay in
  the feed with the author shown as "Former member" and no member link. Undoing the change makes
  them a member again on their next Hub request (reactivation is lazy).
- AC5: business profile: a `hub.manage` holder edits their own org's profile (display name, tagline,
  about, region, industry, website). Nobody can edit another org's profile (404). Every member can
  read any active business profile. It shows only Hub fields, never operational data.
- AC6: member profile: each member edits their own display name, job title and bio. Others read it
  through `/api/hub/members/<id>`. The response has no email, phone, role or operational field.
- AC7: org admins with `hub.manage` + `users.manage` list their own org's Hub members and suspend or
  restore one (A2). They get 404 for a member of another org. A user without `users.manage` gets 403.
  Restore clears only the org's suspension, never a platform suspension.
- AC7b: the member directory `/api/hub/members` lists live members of live businesses (A6), 30 per
  page, searchable by name, job title or business name, excluding members blocked either way. Each
  row has only id, display name, job title, initials and the business card; the business card has
  only id, name, tagline, region, industry and initials.
- AC8: every Hub page and API response carries `X-Robots-Tag: noindex, nofollow` and Hub pages carry
  `<meta name="robots" content="noindex,nofollow">`. The only exception is a public story page,
  which is indexable.
- AC9: Hub pages load `hub-glass.css`. Every rule in it is scoped under `.hub` (a test parses the
  file and fails on an unscoped selector), and only Hub templates link it (a test greps every
  non-Hub template). `/core/dashboard` is shot before and after for an org without `hub` (no
  visible change) and with it (only the Hub tab added); both pairs go in the MR.

- AC36 (switches): with the master switch off for an org (override or platform default), the Hub
  tab is absent from the sidebar and phone tab bar and every `/hub*` page and `/api/hub/*` endpoint
  returns 404 for its members; with it on (and entitled), they work. Tested in both states.
- AC37: for each pillar (`offers`, `feed`, `dms`, `groups`, `events`, `stories`), switched off: its
  sub-nav entry is gone, its pages and API return 404, and it leaves no trace elsewhere (no offer
  posts or offer links in the feed, no message buttons on profiles or the directory, no group posts
  or group pickers, no events on the home rail, no story posts, no notifications of its kinds, no
  story card on the business profile). Switched on, they reappear. A parametrised test covers both
  states for all six.
- AC38: the platform defaults come from `[features]` in the ini: `local.ini` and `test.ini` on,
  `prod.ini` off, and the code default off. A per-org override beats the platform default both ways.
  `/stories/<slug>` returns 404 when the featured org's Hub or stories pillar is off.
- AC39 (platform admin, G10): `workflow hub grant-admin --email` / `revoke-admin` add and remove a
  `hub_platform_admins` row, audit-logged. No row exists after the migration. A platform admin who
  stops being an eligible member loses admin powers with their membership. No HTTP route grants it.
- AC40 (XSS, G3): a post, comment, message, profile, offer, event and story containing
  `<script>`/`<img onerror>` renders as literal text on every Hub page and the public story page
  (e2e), and `javascript:`/`http:` website or checkout URLs are refused (400).
- AC41 (CSP, G9): Hub story pages and `/stories/<slug>` send a CSP whose `frame-src` lists exactly
  the allow-listed hosts; every other page's CSP is unchanged.

### HUB-OFFERS Member offers
- AC10: a `hub.publish` holder creates an offer for their own org with: title, kind
  (`member_price | surplus | limited_release | early_access | bundle`), product name, product
  details, pack size, price + currency, optional regular price, availability text and optional
  quantity, eligibility (`all_members` or a free-text note), optional starts/expires, ordering
  terms, delivery terms, and either an `https://` checkout link or order requests. A user with an access end date gets 403 (A25). Invalid input
  (http link, negative price, expiry before start, unknown kind, extra field) → 400 with field
  errors.
- AC11: the producer edits, withdraws and relists their own offers. Another org's member gets 404
  on edit or withdraw. A withdrawn offer, a draft or one past `expires_at` is not in other members'
  browse results. A direct read of an expired offer shows it as expired and refuses order requests
  (409).
- AC12: members browse live offers newest first, filtered by kind, by business, and by a text query
  over title and product name. Pages of 20 with a cursor. Offers from orgs that lost the
  entitlement are hidden.
- AC13: an order request (quantity, message) on an order-request offer notifies the producer's
  `hub.publish` holders in-app, and the producer sees and updates it (`new → accepted | declined |
  fulfilled`). The requester sees only their own requests. Another org's member can't read or
  update a request they aren't party to (404). A checkout-link offer refuses order requests (409).
- AC14: offers and member pricing are served only to eligible members. A signed-out request to
  `/api/hub/offers` gets 401, and no offer field appears on any public page.

### HUB-FEED Newsfeed
- AC15: members post `update | launch | question | offer` items (an `offer` post must link one of
  the author's own org's live offers). `story` items are created only by the system when a story
  is published (one feed item per story, authored by the platform admin who published it). The feed is strictly chronological (newest first),
  paged by cursor.
- AC16: members comment and react (`like | celebrate | insightful`, one of each per member per
  post, toggled). Authors edit or delete their own posts and comments. Others get 404 or 403.
- AC17: posts and comments from members the viewer has blocked, or who have blocked the viewer, are
  not in the viewer's feed, comment lists or counts.

### HUB-DM Direct messages
- AC18: a member starts or continues a one-to-one conversation with another active member. Messages
  are listed oldest to newest for participants only. A non-participant (same or other org) gets 404
  for the conversation and its messages.
- AC19: messaging is refused (403) when either side has blocked the other, or when the recipient is
  inactive. An existing conversation with a blocked member is hidden from the blocker's inbox.
- AC20: the inbox shows each conversation's last message and an unread count. Opening it marks it
  read.

### HUB-GROUPS Groups
- AC21: a platform admin creates a group (name, category `industry | region | interest |
  collaboration`, description). It is active at once. A non-admin create becomes `proposed`, is
  visible only to its proposer and platform admins, and is limited to 3 open proposals per member.
- AC22: platform admins approve or reject proposals. Members list active groups, join and leave
  them, and post in groups they belong to. Posting in a group you haven't joined → 403. Reading a
  proposed group's posts as a non-admin, non-proposer → 404. A group post appears in a group
  member's `/api/hub/feed` and not in a non-member's; any member may read an active group's posts
  from the group page.

### HUB-EVENTS Meetups and events
- AC23: a member creates an event (title, kind `tasting | visit | workshop | social | other`,
  description, starts/ends, location, optional capacity, optional group). Ends before starts → 400.
  The host edits or cancels their own event. Others get 404. An event tied to a group is visible
  to, and can be RSVP'd by, every member (the group is a label for discovery, A11).
- AC24: members RSVP `going | maybe | not_going`. `going` past capacity → 409. Upcoming events list
  in start order with going counts. Cancelled events refuse RSVPs.

### HUB-STORIES Producer stories
- AC25: a platform admin creates a story for a featured business (title, summary, body, media embeds
  from the allow-list, visibility `members | public`). It starts as `draft`. Non-admins can't
  create, edit or publish (403).
- AC26: the admin asks for approval (`awaiting_approval`). A `hub.manage` holder at the featured
  business approves it or requests changes. Only an approved story can be published, and editing it
  afterwards returns it to `awaiting_approval`. A member of another org can't approve (404). The
  featured business can withdraw consent at any time (`withdrawn`): the story leaves Hub and its
  public URL at once.
- AC27: `/stories/<slug>` serves only published `public` stories, to anyone; every other story is
  404 there whoever asks (members read members-only stories inside Hub at `/hub/stories/<id>`). A
  published `public` story is readable signed out at `/stories/<slug>` with its embeds and
  the business's public name. The page links to sign in to Hub but shows no offers, prices or member
  data. A `members` story, or one not published, is 404 at that URL when signed out. Embed URLs off
  the allow-list are refused at write time (400).

### HUB-SAFETY Safety
- AC28: members set notification preferences per kind (`comment`, `reaction`, `dm`, `order_request`,
  `event`, `story`, `group`). A kind switched off creates no notification. The notifications list
  and unread count are per member, and members see only their own.
- AC29: block and unblock a member: content hides in both directions (AC17), DMs stop (AC19), and
  the blocked member gets no indication beyond the refusal. A member can't block themself. Nothing a
  blocked member does (comment, reaction, RSVP, DM) creates a notification for the blocker.
- AC30: members report a post, comment, message (their own conversation only), offer, event or
  member, with a reason. Reports land in the moderation queue, visible only to platform admins.
  A non-admin listing the queue → 403. The queue shows the reported item's text only (for a
  message, that one message, never the conversation); platform admins get 404 on DMs they aren't
  party to.
- AC31: a platform admin resolves a report (`dismissed | actioned`). Actioning can remove the
  reported content (soft delete, hidden from everyone but admins) or suspend the member from Hub
  platform-wide. Every action is audit-logged with the admin's user id.
- AC32: posts, comments, DMs, reports, order requests and group proposals are rate-limited (A12). A
  request over the limit gets 429.

### Cross-cutting
- AC33: every write endpoint is CSRF-protected (a POST without the token → 400 with CSRF on) and
  every JSON body goes through `read_json` with a `JsonInput` schema (`extra="forbid"`, length caps,
  enum values). Every endpoint has a negative authorisation test (not a member, another org, blocked
  user or DM outsider, as applies).
- AC34: no Hub response includes an operational field. A test seeds inventory, a process and an
  execution in org A, then walks every Hub GET as a member of org B and asserts none of org A's
  operational identifiers or names appear.
- AC35: Hub pages work at 390×844, 1280×800 and 1440×900 in light and dark, with no horizontal page
  scroll, a bottom action bar on phones, and dialogs as bottom sheets. Playwright tests cover
  create-offer, post-and-comment, DM, RSVP and block.

## Data model
- changes (all new tables, migration `hub_001`, additive; the custom-role grant below is `hub_002`):
  - `hub_org_settings` (org_id PK FK organisations, hub/offers/feed/dms/groups/events/stories
    nullable booleans, updated_at, updated_by) (A14)
  - `hub_business_profiles` (org_id unique FK organisations, display_name, tagline, about, region,
    industry, website, is_active, timestamps)
  - `hub_members` (user_id unique FK users ON DELETE CASCADE, org_id, display_name, job_title, bio,
    is_active, org_suspended_at/by, platform_suspended_at/by, notification_prefs jsonb, last_seen_at,
    timestamps)
  - `hub_platform_admins` (user_id PK FK users, org_id, granted_at, granted_by)
  - `hub_offers`, `hub_order_requests`
  - `hub_posts`, `hub_comments`, `hub_reactions`
  - `hub_conversations` (member_low_id, member_high_id unique pair), `hub_messages`
  - `hub_groups`, `hub_group_members`
  - `hub_events`, `hub_event_rsvps`
  - `hub_stories`
  - `hub_blocks`, `hub_reports`, `hub_notifications`, `hub_audit_events`
  - Every table has a non-null `org_id` (the author's or owner's org, for org-level management and the
    test purge). FKs between Hub tables are `ON DELETE CASCADE`.
- data: migration adds `hub.access`, `hub.publish` and `hub.manage` to every `org_roles.permissions`
  array. The downgrade removes exactly those three.
- destructive: **DESTRUCTIVE ON DOWNGRADE** (repo precedent `feature_subscriptions_001.py`): the
  downgrade drops the new Hub tables with their rows, and removes the three permission strings. The
  upgrade is additive and changes no existing column.
- cascades (G7): users are only ever soft-deleted in the app (`is_active = false`), and Hub keeps
  their rows. `ON DELETE CASCADE` fires only when a user or org row is hard-deleted (the test purge,
  an org deletion), where removing that person's Hub rows is the intent.

## External surfaces
- Sandboxed iframes for story media from the allow-listed hosts. CSP `frame-src` gains exactly
  those hosts, and only on Hub/story pages.
- Outbound checkout links are member-supplied `https` URLs, rendered as links (no fetch).
- No email, webhooks, uploads or background jobs.

## Out of scope
- Integrated checkout or payments.
- Real-time delivery (websockets), push or email notifications (A9).
- Group DMs, attachments, image uploads, avatars (initials only).
- Public offer pages or search-engine exposure of anything but approved public stories.
- Restyling anything outside Hub; merging `proto/glass-theme`.
- An admin web UI to grant platform Hub admin (CLI only, A4).
- Short clips for social channels, reusable promotional assets and any asset export; a weekly
  series cadence. Stories hold embeds of media made elsewhere.

## Founder follow-up (2026-11-29)

- AC42: On Hub pages the glass bar occupies the top of the viewport, with a continuous themed
  background and a Settings icon in the bar. Hub omits Settings from the rail. On phones the home
  link sits left, action buttons sit right with symmetric insets, and each target is at least 44px.
  Direct and boosted visits to non-Hub pages use their existing shell and navigation.
- AC43: A published public story has its own canonical URL, Open Graph and Twitter card metadata,
  and copy-link, LinkedIn, Facebook, X and email actions. On a supported browser the native share
  sheet can open apps installed on that device, including Instagram where the OS supports it.
  Instagram has no web share URL for this flow. YouTube embeds also link to their source video.
  Private stories and offers never get these public sharing surfaces.
- AC44: One `/api/hub/updates` poll per visible Hub page returns new messages from the viewer's
  visible conversations and both unread counts from one indexed database statement. Without a live Pulse grant it runs
  every five seconds while active and every thirty seconds while idle. A live grant for this
  member changes that interval to sixty seconds. Both modes pause while hidden, refresh on
  return and drain all pending pages. A cursor with no changes returns an empty message list.
  Committed DM and notification changes issue content-free `hub.message` and `hub.notification`
  hints to `user:<member_id>`. The page refetches updates through the same cursor after a
  hint or resync. Only an existing live member in the caller's organisation gets that topic.
  Disabling DM notifications leaves message delivery on. The open conversation appends its own messages
  and acknowledges the last one inserted. Blocks and pillar switches also apply to polling.
- AC45: Members can opt into anonymous feed posts, group posts and comments with their current
  login. Offers, offer posts, DMs, events and stories always have a real sender.
- AC46: Other members see “Anonymous member” without a name, business, avatar or profile link.
  The JSON identifies the content, without the author or precise timestamps. Pagination uses
  post IDs, and anonymous comments skip notifications that could expose the author or posting time.
- AC47: The author can edit and delete their anonymous posts and comments. Their own views show
  “Posted anonymously (only you and moderators can see it's you)”.
- AC48: A platform moderator sees the original author in the report queue. Reports, ordinary
  blocks, rate limits and suspensions still apply to the stored author. A block from anonymous
  content hides that author's anonymous posts and comments for the blocker. Named content and
  directory entries remain visible under the existing rules so the block cannot identify them.
- AC49: The `anonymous` rollout switch follows the master Hub switch and supports the normal
  organisation override. It defaults on in local and test and off in production. A disabled
  switch prevents new anonymous writing without changing the visibility of existing authors.

### Stock availability dependencies

The Hub adapter in `core_bridge.py` reuses Planning’s private read helpers
`_held`, `_ready_dates` and `_pending_inputs` so published quantities follow
the same availability rules. Keep this dependency inside the adapter and run
the bridge tests when changing Planning. Product discovery walks workflows
once per producer per listing request. Measure offers and feed latency with
multiple producers before wider rollout.
