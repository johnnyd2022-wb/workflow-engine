---
topic: "compliance.excise_periods"
title: "Excise periods and drafts"
domain: "compliance"
summary: "Excise is drafted per lodgement period from recorded removals from the licensed area, not from invoices. A lodged period is frozen."
related_topics:
  - compliance.excise_position
  - compliance.cca_movements
  - inventory.sites_and_locations
  - sales.fifo_matching
related_operations:
  - compliant_compliant_api_get_excise_period
  - compliant_compliant_api_list_excise_periods
  - compliant_compliant_api_get_excise_position
features:
  - compliant
---
# Excise periods and drafts

## What it means

NZ Customs taxes alcohol **removed from the Customs-controlled (licensed) area**, not alcohol invoiced. A period's lines are built from removals:

- a sale matched to a lot that was in the licensed area, counted on the invoice date;
- stock moved from the licensed area to an outside location, counted on the move date. A later sale of that stock is not counted again.

Stock moved back inside is listed separately as a possible credit to raise with Customs. It is never claimed automatically. A sale to another business's CCA is a transfer, listed apart from the duty lines.

Duty per line is litres of alcohol (litres x ABV) times the rate in force at the start of the period, or litres of drink times a rate for some bands. The rate is the organisation's own, else the built-in Customs guide.

Periods are monthly, six-monthly or twelve-monthly.

## How the records relate

- A **lodged** period is a stored snapshot. A removal recorded afterwards, such as a late invoice, is owed on the next entry lodged: an adjustment naming the period it belongs to, with its own entry line (marked `late`) and its duty in the totals, at the rate on the day it left. Every unlodged later draft shows it; the first one lodged carries it, and no other entry does.
- A person can leave a late sale out with a reason, because its duty was paid another way. It is then listed under `left_out`, counts as declared, and can be put back.
- Entries lodged before late sales were added to totals only listed them (no `duty` on the adjustment). Those are owed on the next entry.
- A sale that is smaller now than its entry declared is listed under `returns` as a possible credit, never deducted.
- Bottles that came back with their duty paid owe none when they next leave. They are listed under `duty_paid`, each with the `credit` it came back as, and are in no total. This covers customer returns, stock moved back in, bottles back from a tasting, and sales cut or voided after they were declared.
- Each row of `returns` has `duty`: `paid` (the default), `claimed` (a person said Customs refunded it, so its bottles owe duty again), `unpaid` (its sale never paid any) or `unknown` (no sale on record: owed until a person says it was paid). An answer changed after lodging never changes the lodged entry; what is then owed goes on the next one.
- With several sites, each CCA licence has its own entry, chosen with `cca`.
- A product a person has marked **Not alcohol** (a gift box, a tonic) owes nothing and doesn't stop an entry. Its removals are listed under `not_alcohol`. If the mark is undone after an entry was lodged without them, the next entry carries them as adjustments.
- A drink set up at 1.15% ABV or less with no tariff item is left out the same way, by itself, and listed under `not_alcohol` with `reason: low_strength` and its strength. Its batch must say 1.15% or less too. A stronger drink with no tariff item, one with no strength, or a batch that disagrees with its product still stops the entry.
- Lines with missing product setup appear as `problems`, and the entry is marked incomplete.

## Authoritative operations

- `compliant_compliant_api_get_excise_period`: one period's draft or lodged entry (`period` date, `cca`). Without `period` it returns the previous period.
- `compliant_compliant_api_list_excise_periods`: the current and last eleven periods with lodged status and due dates.
- `compliant_compliant_api_get_excise_position`: the wider position (see compliance.excise_position).

## Do not assume

- **Sales are not removals.** A sales-based excise estimate exists, but the period draft is the figure to lodge.
- **A draft is not tax advice and not lodged.** Check `status`.
- **An incomplete entry has no reliable total.** If `complete` is false or `problems` exist, say what is missing.
- **A nil return is not implied by no lines.**
