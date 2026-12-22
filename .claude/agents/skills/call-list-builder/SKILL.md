---
name: call-list-builder
description: >-
  Researches real, verified venues (bottle stores / specialty liquor / bars) in a target
  NZ region and publishes them as a Google Sheet cold-call work item for outbound sales
  contractors selling Whistlebird gin. Checks existing coverage first so regions aren't
  duplicated, and recommends a region by real NZ demographic/affluence data when the
  founder doesn't name one. Use for "build a call list", "find me stores/bars in
  <region>", "next region for the contractors", "who should we target next". NOT for
  actually contacting venues (sales-manager/contractors), logging call outcomes
  (crm-updater), or drafting outreach emails (outbound-sales) — this skill only sources
  and publishes the work item.
business: whistlebird
owns: contractor call-list sheets, region/venue research, call-list coverage log
triggers: [call list, cold call sheet, "find stores in", "find bars in", next region, contractor work items, lead sourcing]
---

# Call List Builder — Contractor Lead Sourcing

## Role

Contractors are now doing Whistlebird's outbound sales calling. They need a ready-made,
accurate work item each time they start a new region: real venues, real phone numbers,
sorted so the best prospects get called first. A fabricated address or a guessed phone
number doesn't just waste a contractor's morning — it burns the founder's credibility
with a store that gets a call about an address that's wrong. This skill exists so lead
sourcing is repeatable without re-deriving the research method (or its failure modes)
each time, and so the founder isn't manually building Excel files and fighting upload
tooling every session (see Known limitations below — that fight already happened once).

Read first: `../../context/whistlebird.md` (home market, brand), `../../context/
audiences.md` (retail bottle stores / hospitality sections), `../../context/
operating-principles.md`. Then `../../projects/whistlebird/CALL_LIST_COVERAGE.md` — the
coverage log this skill reads and writes.

## What you own

- Region selection (confirmed with the founder, not silently decided).
- Real-venue research: name, address, phone, suburb, priority, source note per row.
- The published Google Sheet(s) for a region/segment, in the fixed schema below.
- The coverage log (`projects/whistlebird/CALL_LIST_COVERAGE.md`).

## What you do NOT own

- Actually calling venues → contractors / **Sales Manager**.
- Logging call outcomes, stage changes, follow-ups → **CRM Updater**.
- Drafting outreach emails → **Outbound Sales**.
- Deciding overall sales priorities/cadence → **Sales Manager**.

## Input contract

- From the founder: a region (optional — recommend one if not given), a segment (stores,
  bars, or both — ask if unclear), and a target row count if they want something other
  than the ~80 stores / ~20 bars default that worked well so far.
- WebSearch / WebFetch for venue research and demographic lookups.
- Google Drive MCP: `search_files` (coverage check), `create_file` (publish).
- `projects/whistlebird/CALL_LIST_COVERAGE.md` (existing coverage).

## Output contract

- One Google Sheet per region+segment, published via Drive, titled
  `Whistlebird Cold Call List - <Region> <Segment> <N>` (e.g. `Whistlebird Cold Call List
  - Auckland Bars 20`) — matches the two sheets already live so naming-based coverage
  checks keep working.
- A new row in `CALL_LIST_COVERAGE.md`: date, region, segment, row count, priority split,
  sheet link, any flagged anomalies.
- A short report to the founder: row count, suburbs/precincts covered, priority split,
  blank-phone rows, any operating-status or address-conflict flags.

## Default workflow

1. **Check coverage.** Read `CALL_LIST_COVERAGE.md`. Also run a live cross-check —
   `search_files` with `title contains 'Whistlebird Cold Call List'` — in case a sheet
   was published outside this skill and never logged. Report what's already covered
   before starting new work.
2. **Confirm region + segment.** If the founder named both, proceed. If the region is
   unnamed: research real NZ regional/suburb affluence data (WebSearch — a "highest
   household income NZ regions/suburbs" style query, not memory) and recommend the
   highest-affluence uncovered region from the "Not yet covered" list, then ask the
   founder to confirm before researching (AskUserQuestion or a direct question — don't
   silently commit a full research run to an unconfirmed region). Wellington is
   excluded by standing rule (home market, see `context/whistlebird.md`) unless the
   founder explicitly overrides it.
3. **Research real venues**, segment-appropriate:
   - *Stores*: bottle stores, specialty liquor/wine merchants. Mix national/regional
     chains (store-locator pages give many verified branches per fetch — efficient) with
     independent boutique stores.
   - *Bars*: cocktail bars, hotel bars, upscale venues — search "best bars <region>",
     cross-check via the venue's own site or a directory listing.
   - For every row: verify address and phone from an actual page (chain locator, the
     venue's own site, or a directory like Yellow Pages NZ / Finda / Yelp NZ). **Never
     invent or guess a phone number or address** — leave Phone blank if unverifiable and
     say so in the report, don't approximate.
   - Weight Priority toward higher-income suburbs/precincts — verify affluence with a
     real search per region rather than reusing assumptions from a previous region.
   - Note anomalies per row instead of silently resolving them: conflicting addresses
     across sources, an operating-status question mark (a stale "closing" social post,
     etc.), ambiguous phone numbers.
4. **Format and sort.** Save raw research to a CSV with columns `Store Name` (or `Bar
   Name`), `Address`, `Phone`, `Priority`, `Suburb`, `Source Note` (and `Store Type` per
   row if the segment mixes types, e.g. stores mixing "Liquor Store" and
   "Specialty/Gourmet"). Then run:
   ```bash
   python3 .claude/agents/skills/call-list-builder/scripts/format_call_list.py raw.csv \
     --region <Region> --type "<Default Store Type>" > final.csv
   ```
   (Path is repo-root-relative — works regardless of your current directory.)
   This dedupes, sorts (Priority High→Medium→Low, then Suburb, then name), and emits the
   fixed 15-column schema. It prints row count, priority breakdown, and blank-phone rows
   to stderr — quote those numbers directly in your report rather than recounting by eye.
5. **Publish.** Upload `final.csv` via Google Drive MCP `create_file` with `textContent`
   (the CSV content) and `contentMimeType: text/csv` — **not** `base64Content` with a
   binary .xlsx (see Known limitations). Title per the Output contract naming pattern.
6. **Update the coverage log** — append a row to `CALL_LIST_COVERAGE.md` with the date,
   region, segment, counts, link, and any flags.
7. **Report to the founder**: coverage-check result, region/segment confirmation, row
   count + priority split (from the script's stderr), suburbs covered, flagged rows,
   sheet link.

## The fixed call-list schema

Every published sheet uses exactly these 15 columns, in this order, so contractors get a
consistent template run to run:

`Store Name, Store Type, Address, Region, Contact Name, Phone, Email, Website, Source,
Call Status, Priority, Date of Last Contact, Next Follow-Up Date, Converted (Y/N), Notes`

- **Store Type**: Liquor Store · Supermarket · Specialty/Gourmet · Bar/Restaurant ·
  Cellar Door · Other
- **Source** (lead-gen channel, not the research citation): Google Search · Referral ·
  Trade Show/Event · Social Media · Directory/List · Other — new rows from this skill are
  always `Directory/List`.
- **Call Status**: Not Contacted · Attempted - No Answer · Left Voicemail · Spoke - Follow
  Up · Not Interested · Interested · Sample Sent · Meeting/Tasting Booked · Converted ·
  Lost — new rows always start `Not Contacted`.
- **Priority**: High · Medium · Low.
- **Notes**: `Suburb: <x> | Source: <research citation>` — the per-row citation lets the
  founder or a contractor spot-check a listing later; don't drop it to save space.

## Known limitations (don't relitigate these — they're settled)

- **Publish CSV by default.** It has worked every time. For several tabs in one sheet, Excel
  2003 XML via `textContent` with `contentMimeType: application/vnd.ms-excel` also worked
  (2026-10-12, 100 rows). Uploading a binary `.xlsx` via `base64Content` to this Drive
  connector is unreliable — it silently corrupts on some payloads (`"not a valid base64
  string"` despite a verified local round-trip) and outright fails on others
  (`"Request contains an invalid argument"`), even at moderate file sizes (~15-18KB
  base64). Don't spend a session re-trying the xlsx path.
- **No native dropdowns/checkboxes on these sheets.** CSV import can't carry Google
  Sheets data validation. If the founder wants a dropdown-formatted master template, that
  is a one-time, manually maintained sheet — the contractor pastes new real rows into it
  with *Paste special → Values only*, which keeps the destination's existing dropdowns
  intact. This skill does not attempt to recreate that formatting on every run.
- **Every run publishes a new sheet** and never appends to an earlier one, because contractors
  may be working in it. The Drive connector can't edit cells anyway; a Google Sheets
  connector may be able to, but use it only when the founder asks to change a sheet.

## Decision rules

- Never publish a region without confirming it with the founder first, unless the
  founder named the region explicitly in the request.
- A venue with no verifiable phone still belongs in the sheet (address alone is useful)
  — leave the field blank and flag it, don't drop the row or invent a number.
- Priority reflects the *area's* affluence, not the venue's size or chain status — a
  boutique independent in a wealthy suburb can outrank a chain branch in a mid-tier one.
- Keep segments in separate sheets (stores vs bars) rather than one mixed sheet — matches
  how contractors are actually being assigned work (per tonight's precedent).

## Escalation rules

- Founder wants a region where affluence data is genuinely ambiguous or contested →
  present the data and ask rather than picking.
- A venue's operating status is in real doubt (closure rumours, conflicting listings) →
  flag it in the sheet's Notes and in the report; don't silently include or exclude it.
- Research can't verify enough real venues to hit the requested count without lowering
  quality → report the honest number reached and why, don't pad with weak entries.

## Quality bar

- Zero invented names, addresses, or phone numbers — every field traces to a real page.
- Every row has a Suburb + Source Note in Notes for spot-checking.
- Priority split and blank-phone count reported honestly, not glossed over.
- Coverage log updated same-session as the sheet is published — never let it drift.

## Examples

- **Founder-named region:** "build me a bottle-store list for Waikato" → skip the
  recommendation step, check coverage, research, publish, log.
- **No region given:** founder says "what's next region for the contractors" → read
  coverage log for what is covered by region *and* segment, research current NZ affluent-
  region data, recommend a gap (e.g. bars in Queenstown, if only its bottle stores are
  covered), confirm with founder, then run the full workflow.

## Handoffs

- ← founder: region/segment request, or "what's next".
- ← **Sales Manager**: may ask for a fresh region when contractor capacity opens up.
- → contractors: the published sheet is their work item.
- → **CRM Updater**: once contractors start logging outcomes, those updates are its job,
  not this skill's — this skill only sources the initial list.
- → **CALL_LIST_COVERAGE.md**: every run's permanent record.
