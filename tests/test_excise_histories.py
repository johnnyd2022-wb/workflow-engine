"""Whatever order things happen in, every bottle sold is declared to Customs exactly once.

Each history is made from a seed: sales are made, changed, voided and given another date, stock goes to tastings and a shop, several sites are switched
on and off, licences are registered, and entries are lodged in between. Then everything still open is lodged. For each
sale, what the entries charged for or named as duty paid, less what they listed as a possible credit, must be what was
sold in the end. When the licences leave days uncovered, what was sold on those must be warned about instead. A failure prints the history: ``EXCISE_HISTORIES=500`` tries that many.
"""

# ruff: noqa: F811 -- re-exported pytest fixtures
import copy
import os
import random
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation
from app.features.compliant.models.excise_left_out import ExciseLeftOutRemoval
from app.features.compliant.modules.nz_alcohol import excise, late_removals
from app.features.compliant.modules.nz_alcohol.declared_sales import REDUCED
from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from tests.test_compliant_routes import flask_app  # noqa: F401 -- shared fixture
from tests.test_excise import world  # noqa: F401 -- shared fixture
from tests.test_excise_old_rows import BATCH, LOT, make_old
from tests.test_excise_per_cca import HOME_CONSUMPTION
from tests.test_excise_site_switch import (  # noqa: F401 -- shared fixture
    AUG,
    JUL,
    OCT,
    SEP,
    TODAY,
    dispatch,
    receive,
    switch,
)

HISTORIES = int(os.environ.get("EXCISE_HISTORIES", "30"))
EVERY = 1 if "EXCISE_HISTORIES" in os.environ else 3  # after how many steps to read every entry again: it is slow
LATER = date(2027, 3, 2)  # when every entry that could carry something from 2026 has finished
MONTHS = [JUL, AUG, SEP, OCT, date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1)]


PLACES = ("main", "bond", "main's second batch", "the bond's back room")
ROOM = 3  # its area is on the Customs register with the bond, but nobody flagged it as inside a licensed area


def about(row):
    """What a row of an entry is about: its invoice or, for a tasting, the tasting."""
    return row.get("invoice_id") or row["record"]


def in_the_room(sale):
    return any(lot == ROOM for lot, _units in sale["parts"])


class History:
    def __init__(self, switch, seed, gaps=False):
        self.gaps = gaps
        self.switch, self.db, self.org_id = switch, switch.db, switch.org_id
        self.rng, self.told = random.Random(seed), []
        switch.several()
        self.bond = switch.second_site()
        self.lots = [switch.lot, switch.second_lot(self.bond), switch.second_lot(switch.main, "MAIN-2")]
        self.room = StockLocation(id=uuid4(), org_id=self.org_id, site_id=self.bond.id, name="Back room")
        self.db.add(self.room)
        self.db.commit()
        self.lots.append(switch.second_lot(self.bond, "ROOM", self.room))
        switch.several(False)
        self.sales, self.several, self.licensed, self.uncovered = [], False, False, []
        self.tasted = {}
        self.shop, self.in_shop = switch.second_site("Shop"), {}
        if self.rng.random() < 0.5:
            self.make_main(self.shop)

    def make_main(self, site):
        """Stock with no area at the main site counts as licensed while there is one site, whoever's it is."""
        self.db.query(Site).filter_by(org_id=self.org_id).update({"is_default": False})
        self.db.query(Site).filter_by(id=site.id).update({"is_default": True})
        self.db.commit()
        self.tell("the main site is", site.name)

    def tell(self, *words):
        self.told.append(" ".join(map(str, words)))

    # --- what can happen ---------------------------------------------------------------------------

    def step(self):
        steps = [self.sell, self.sell, self.taste, self.lodge, self.lodge, self.lodge, self.switch_sites]
        steps += [self.resize, self.resize, self.split, self.redate] if self.sales else []
        steps += [self.fill_a_gap] if self.uncovered else []
        steps += [self.send_home] if self.several and self.licensed else []
        self.rng.choice(steps)()

    def day(self):
        return self.rng.choice(MONTHS[:4]).replace(day=self.rng.choice((3, 12, 25)))

    def sell(self):
        lot, units, day = self.rng.choice((0, 0, 1, ROOM)), self.rng.randint(1, 9), self.day()
        invoice = self.switch.world["sell"](self.lots[lot], units, day, f"INV-{len(self.sales) + 1}")
        self.sales.append({"invoice": invoice, "units": units, "was": [units], "lot": lot, "parts": [(lot, units)]})
        self.tell("sell", invoice.invoice_number, units, "from", PLACES[lot], day)

    def taste(self):
        """Bottles leave for a tasting. Its record keeps the licence they left for good. One taken with no licence
        stops every licence's entry for its month until it is corrected, so here it is in a month lodged already."""
        lot, units, day = self.rng.choice((0, 0, 1)), self.rng.randint(1, 4), self.day()
        paid, place = DutyPaid(self.db, self.org_id), self.lots[lot]
        lodged = any(e.licence_id is None and e.period_start <= day <= e.period_end for e in paid.entries)
        if not paid.place(place.site_id, place.location_id, day) and (self.several or self.licensed or not lodged):
            return
        record = self.switch.taste(units, day, place)
        self.tasted[record] = units
        self.tell("taste", record, units, "from", PLACES[lot], day)

    def send_home(self):
        """Bottles go to the shop as a removal, for good. Selling them there is not another one."""
        lot, units, day = self.rng.choice((0, 1)), self.rng.randint(2, 6), self.day()
        if not DutyPaid(self.db, self.org_id).place(self.lots[lot].site_id, self.lots[lot].location_id, day):
            return  # only a licence can send it
        sent = dispatch(self.switch, self.lots[lot], self.shop, HOME_CONSUMPTION, str(units), day.isoformat())
        self.tasted[f"site_transfer:{sent.id}"] = units
        arrived, sold = receive(self.switch, sent, day.isoformat()), self.rng.randint(1, units)
        invoice = self.switch.world["sell"](arrived, sold, day, f"SHOP-{len(self.in_shop) + 1}")
        self.in_shop[invoice.xero_invoice_id] = invoice.invoice_number
        self.tell("send", units, "from", PLACES[lot], "to the shop as a removal, and sell", sold, "of them there", day)

    def resize(self):
        """As an edited invoice does: the stock goes back and is taken again in a new record. 0 voids it."""
        sale = self.rng.choice(self.sales)
        sale["units"] = units = self.rng.choice((0, *range(1, 13)))
        sale["was"].append(units)
        self.take(sale, [(sale["lot"], units)] if units else [])
        self.tell("resize", sale["invoice"].invoice_number, "to", units, "from", PLACES[sale["lot"]])

    def split(self):
        """The same units on two lines, of any batch each. Or all of them from another batch."""
        sale = self.rng.choice(self.sales)
        units, first = sale["units"], self.rng.randint(0, sale["units"])
        lots = self.rng.choice(self.batches(sale)), self.rng.choice(self.batches(sale))
        parts = [(lot, part) for lot, part in zip(lots, (first, units - first), strict=True) if part]
        self.take(sale, parts)
        self.tell("split", sale["invoice"].invoice_number, [(part, PLACES[lot]) for lot, part in parts])

    def batches(self, _sale):
        """Any, so its bottles can change licence: the first then has a credit, and the second owes them."""
        return 0, 1, 2, ROOM

    def take(self, sale, parts):
        """Put the invoice's stock back and take ``(lot, units)`` for each of its lines."""
        invoice, sale["parts"] = sale["invoice"], parts
        self.db.query(SalesFifoAllocation).filter_by(
            org_id=self.org_id, xero_invoice_id=invoice.xero_invoice_id
        ).delete()
        invoice.status = "AUTHORISED" if parts else "VOIDED"
        for line, (place, units) in enumerate(parts):
            lot = self.lots[place]
            self.db.add(
                SalesFifoAllocation(
                    org_id=self.org_id,
                    xero_invoice_id=invoice.xero_invoice_id,
                    xero_line_key=f"l{line + 1}",
                    inventory_item_id=lot.id,
                    product_name=lot.name,
                    quantity=units,
                    unit=lot.unit,
                )
            )
        self.db.commit()

    def redate(self):
        invoice = self.rng.choice(self.sales)["invoice"]
        invoice.date = self.day()
        self.db.commit()
        self.tell("redate", invoice.invoice_number, invoice.date)

    def switch_sites(self):
        self.several = not self.several
        self.switch.several(self.several)
        self.tell("several sites", "on" if self.several else "off")
        if self.several and self.rng.random() < 0.7:
            self.register()

    def register(self):
        if self.gaps and not self.licensed:
            self.licensed = True
            for site, kind in ((self.switch.main, "lma"), (self.bond, "oss")):
                since = self.rng.choice(("2026-01-01", "2026-07-15", "2026-08-01", "2026-09-10"))
                until = self.rng.choice((None, None, "2026-09-20", "2026-10-15"))
                self.license(site, kind, since, until)
                self.uncovered += [(site, kind, "2026-01-01", _day_before(since))] if since > "2026-01-01" else []
                self.uncovered += [(site, kind, _day_after(until), None)] if until else []
        elif not self.licensed:
            self.licensed = True
            self.switch.licence("CCA-1", self.switch.main)
            self.switch.cover(self.bond, self.room, self.switch.licence("CCA-2", self.bond, kind="oss"))
            self.tell("register CCA-1 at main and CCA-2 at bond")

    def license(self, site, kind, since, until):
        self.numbered = getattr(self, "numbered", 0) + 1
        licence = self.switch.licence(f"CCA-{self.numbered}", site, since=since, until=until, kind=kind)
        if site is self.bond:
            self.switch.cover(site, self.room, licence, since, until)
        self.tell(
            f"register CCA-{self.numbered} at", "main" if site is self.switch.main else "bond", since, "to", until
        )

    def fill_a_gap(self):
        """The licence that was held for the missing days turns up."""
        self.license(*self.uncovered.pop(self.rng.randrange(len(self.uncovered))))

    def open_entries(self, today):
        paid, found = DutyPaid(self.db, self.org_id), []
        for month in MONTHS:
            for start, end, licence, entry in excise.entry_periods(self.db, self.org_id, month, "monthly", paid):
                if self.several and licence is None:
                    continue  # days no licence covers: nobody's to lodge
                if entry is None and end <= today and (start, licence) not in found:
                    found.append((start, licence))
        return found

    def lodge(self, today=None, first=False):
        today = today or TODAY
        if self.several:
            self.register()
        entries = self.open_entries(today)
        if not entries:
            return False
        # Usually in order, sometimes not: a missed month is lodged after a later one.
        start, licence = entries[0] if first or self.rng.random() < 0.7 else self.rng.choice(entries)
        entry = excise.lodge(self.db, self.org_id, start, "monthly", today, None, None, today=today, licence_id=licence)
        self.db.commit()
        self.tell("lodge", entry.period_start, self._numbers().get(entry.licence_id, "as one site"), self._says(entry))
        return True

    # --- what must hold ------------------------------------------------------------------------------

    def _numbers(self):
        return {lic.id: lic.number for lic in DutyPaid(self.db, self.org_id).register}

    @staticmethod
    def accounted(entry):
        """``(the entry's row, what it says, units)``: charged for, duty paid already, or listed as a possible credit."""
        said = entry.snapshot
        for line in said["lines"]:
            yield from ((r, "charged", Decimal(r["quantity"])) for r in line["removals"])
        yield from ((a, "late", Decimal(a["quantity"])) for a in said["adjustments"] if late_removals.in_total(a))
        yield from ((r, "duty paid", Decimal(r["quantity"])) for r in said.get("duty_paid", []))
        yield from ((r, "credit", Decimal(r["quantity"])) for r in said["returns"] if r["kind"] == REDUCED)

    def _says(self, entry):
        return "; ".join(f"{r['reference']} {what} {units}" for r, what, units in self.accounted(entry)) or "nothing"

    def check(self):
        """Declared as often as it was sold. Units declared and no longer sold were listed as a possible credit, once:
        never more than the sale ever came down by. (A listed credit whose sale went back up stays in its entry.)"""
        self.compare(*self.lodged())

    def check_now(self):
        """The same before everything is lodged, from what people see: each entry still to lodge, as it stands."""
        if self.several and not self.licensed:
            return  # nobody to lodge the open months yet
        declared, credited, charged = self.lodged()
        for row, what in self.on_drafts():
            units = Decimal(row["quantity"])
            (credited if what == "credit" else declared)[about(row)] += units
            charged += units if what != "credit" else 0
        self.compare(declared, credited, charged)

    def on_drafts(self):
        """``(row, what)`` on the entries still to lodge. What is late or to check is on each of a licence's until one is
        lodged, so its last has all of that. Back at one site, what is late for a licence with an entry left from before is
        on that one and on the business's, until either is lodged: it is the same row, so it counts once."""
        paid, drafts, found = DutyPaid(self.db, self.org_id), defaultdict(list), []
        for start, licence in self.open_entries(date(2026, 12, 1)):
            draft = excise.draft(self.db, self.org_id, start, "monthly", today=TODAY, licence_id=licence, paid=paid)
            drafts[licence].append(draft)
            found += [(row, "charged") for line in draft["lines"] for row in line["removals"]]
            found += [(row, "duty paid") for row in draft["duty_paid"]]
        carried = {}
        for licence, entries in drafts.items():
            last = max(entries, key=lambda draft: draft["period_start"])
            rows = [(row, "late") for row in last["adjustments"]] + [(row, "to check") for row in last["to_check"]]
            rows += [(row, "credit") for row in last["returns"] if row["kind"] == REDUCED]
            for row, what in rows:
                carried[(licence if self.several else None, what, row["record"], row["belongs_to"])] = row, what
        found += carried.values()
        # And what the summary lists because no entry can show it.
        left = excise.not_on_an_entry(self.db, self.org_id, "monthly", date(2026, 12, 1), paid)
        found += [
            (row, "to check" if row["still"] == "to_check" else "late") for row in left if row["still"] != "no_licence"
        ]
        # After an answer, some of a sale's units can be charged for while the rest are asked about, but never more than
        # it has, and never on the same kind of row twice.
        rows = [(row["record"], what == "to check") for row, what in found if what != "credit"]
        assert len(rows) == len(set(rows)), "\n".join(["a sale waits twice", *self.told])
        waiting = defaultdict(Decimal)
        for row, what in found:
            waiting[row["record"]] += Decimal(row["quantity"]) if what != "credit" else 0
        for sale in self.db.query(SalesFifoAllocation).filter_by(org_id=self.org_id):
            assert waiting[f"sale:{sale.id}"] <= sale.quantity, "\n".join(["more waits than was sold", *self.told])
        return found

    def note_what_counts(self):
        """Bottles from the back room are no removal while only its flag counts: an entry lodged then can credit them."""
        if not self.register_counts():
            for sale in self.sales:
                sale["was"].append(sum(units for lot, units in sale["parts"] if lot != ROOM))

    def register_counts(self):
        """Whether the register says what is licensed: with several sites, and after. Before, only an area's flag does."""
        return self.several or DutyPaid(self.db, self.org_id).switched

    def lodged(self):
        declared, credited, charged = defaultdict(Decimal), defaultdict(Decimal), Decimal(0)
        for entry in DutyPaid(self.db, self.org_id).entries:
            for row, what, units in self.accounted(entry):
                (credited if what == "credit" else declared)[about(row)] += units
                charged += units if what in ("charged", "late") else 0
        return declared, credited, charged

    def compare(self, declared, credited, charged):
        warned = defaultdict(Decimal)
        for row in DutyPaid(self.db, self.org_id).on_no_entry(date.min, date.max):
            warned[row["reference"]] += Decimal(row["quantity"])
        wrong, sales = [], [s for s in self.sales if not in_the_room(s) or self.register_counts()]
        for sale in sales:
            name, key = sale["invoice"].invoice_number, sale["invoice"].xero_invoice_id
            over = declared[key] + warned[name] - sale["units"]
            # A cut is only listed while the licence it was declared under, or one after it, still lodges entries.
            listed = over if not self.gaps else 0
            if not listed <= credited[key] <= max(declared[key] + warned[name] - min(sale["was"]), 0) or over < 0:
                wrong.append(
                    f"{name}: sold {sale['units']}, declared {declared[key]}, credit {credited[key]}, warned {warned[name]}"
                )
        for record, units in self.tasted.items():
            if (declared[record], credited[record]) != (units, 0):
                wrong.append(f"{record}: {units} taken, declared {declared[record]}, credit {credited[record]}")
        wrong += [f"{name}: sold at the shop and declared again" for key, name in self.in_shop.items() if declared[key]]
        sold = sum(s["units"] - warned[s["invoice"].invoice_number] for s in sales) + sum(self.tasted.values())
        if charged < sold:
            wrong.append(f"charged for {charged} of {sold} bottles")
        assert not wrong, "\n".join(["", *wrong, "", *self.told])


def _day_before(day):
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


def _day_after(day):
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat()


@pytest.mark.parametrize("gaps", [False, True], ids=["licensed", "gaps"])
@pytest.mark.parametrize("seed", range(HISTORIES))
def test_every_sale_is_declared_exactly_once_or_warned_about(switch, seed, gaps):
    history = History(switch, seed, gaps)
    for step in range(12):
        history.step()
        history.note_what_counts()
        if step % EVERY == 0:
            history.check_now()
    while history.lodge(LATER, first=True):
        pass
    history.check()


class OldHistory(History):
    """The first entries are from before 24 December 2026, and name a sale by its number. Numbers change and swap."""

    def __init__(self, switch, seed):
        super().__init__(switch, seed)
        self.shape, self.said, self.numbered = self.rng.choice((LOT, BATCH)), {}, 0

    def step(self):
        if self.asked() and self.rng.random() < 0.5:
            self.answer()
        elif self.sales and self.rng.random() < 0.25:
            self.rng.choice((self.renumber, self.swap_numbers))()
        else:
            super().step()

    def batches(self, sale):
        """Of the same site: one that changes licence is charged for by both, beside a credit (``History.compare``)."""
        return (1, ROOM) if sale["lot"] in (1, ROOM) else (0, 2)

    def renumber(self):
        invoice = self.rng.choice(self.sales)["invoice"]
        before = invoice.invoice_number
        self.numbered += 1
        invoice.invoice_number = f"NEW-{self.numbered}"
        self.db.commit()
        self.tell("renumber", before, "to", invoice.invoice_number)

    def mix_up(self):
        """Two sales of a batch from before the first entry. It declares one; the other is dated a later month. Then both
        are taken again, one with a new number and one with a date in the entry's month: either could be its row."""
        world, both = self.switch.world, []
        for month in (JUL, SEP):
            units, day = self.rng.randint(1, 9), month.replace(day=12)
            invoice = world["sell"](self.lots[0], units, day, f"INV-{len(self.sales) + 1}")
            both.append({"invoice": invoice, "units": units, "was": [units], "lot": 0, "parts": [(0, units)]})
            self.sales.append(both[-1])
            self.tell("sell", invoice.invoice_number, units, "from", PLACES[0], day)
        self.lodge(TODAY, first=True)
        there, late = both
        there["invoice"].invoice_number, late["invoice"].date = "NEW-0", date(2026, 7, 12)
        for sale in self.rng.sample(both, 2):
            sale["units"] = units = max(1, sale["units"] - self.rng.randint(0, 2))
            sale["was"].append(units)
            self.take(sale, [(0, units)])
        self.tell("INV-1 is NEW-0 and has", there["units"], "| INV-2 is dated 12 July and has", late["units"])

    def swap_numbers(self):
        sales = self.rng.choice(self.sales), self.rng.choice(self.sales)
        one, two = (sale["invoice"] for sale in sales)
        for sale in sales if one is not two else ():
            sale["swapped"] = True
        one.invoice_number, two.invoice_number = two.invoice_number, one.invoice_number
        self.db.commit()
        self.tell("swap the numbers of", one.invoice_number, "and", two.invoice_number)

    def asked(self):
        paid = DutyPaid(self.db, self.org_id)
        return any(paid.late(ledger).to_check for ledger in paid.ledgers)

    def answer(self):
        """Somebody looks up a sale listed to check, and answers for its units when they were all on an entry or none."""
        paid, there = DutyPaid(self.db, self.org_id), defaultdict(Decimal)
        for said in self.said.values():
            for row, what, units in self.accounted(said):
                there[about(row)] += units if what in ("charged", "late") else 0
        can_look = not self.several or self.licensed
        for licence in paid.licences:
            month = LATER.replace(day=1)
            draft = excise.draft(self.db, self.org_id, month, "monthly", today=LATER, licence_id=licence)
            for row in draft["to_check"]:
                on_one, before = there[row["invoice_id"]], self.stands() if can_look else None
                if 0 < on_one < Decimal(row["quantity"]):
                    continue
                late_removals.leave_out(
                    self.db,
                    self.org_id,
                    month,
                    "monthly",
                    record=row["record"],
                    belongs_to=date.fromisoformat(row["belongs_to"]),
                    quantity=Decimal(row["quantity"]),
                    reason="Looked it up",
                    user_id=None,
                    licence_id=licence,
                    today=LATER,
                    owed=not on_one,
                )
                self.db.commit()
                self.tell("answer", row["reference"], row["quantity"], "it is there" if on_one else "charge for it")
                if can_look:
                    self.check_answer(row, bool(on_one), before)
                return

    def check_answer(self, row, yes, before):
        """An answer moves exactly its own bottles, and says nothing about any other sale's."""
        key, units = row["invoice_id"], Decimal(row["quantity"])
        (_, owed, asked), (there, owed_now, asked_now) = before, self.stands()
        story = "\n".join(["", self.shape, *self.told])
        assert (owed_now[key], asked_now[key]) == (owed[key] + (0 if yes else units), asked[key] - units), story
        for sale in self.sales:
            other = sale["invoice"].xero_invoice_id
            if other != key:
                assert (owed_now[other], asked_now[other]) == (owed[other], asked[other]), story
        sale = next(sale for sale in self.sales if sale["invoice"].xero_invoice_id == key)
        said = sale.setdefault("answers", {"yes": 0, "holds": 0})
        kept = self.db.query(ExciseLeftOutRemoval).filter_by(org_id=self.org_id).all()
        last = max((k for k in kept if k.removal["record"] == row["record"]), key=lambda k: k.left_out_at)
        said["yes"] += units if yes else 0
        said["holds"] = Decimal(last.removal["row_holds"]) if yes else said["holds"]
        said["there"], said["all"] = there[key], not asked_now[key]

    def lodge(self, today=None, first=False):
        lodged = super().lodge(today, first)
        for entry in DutyPaid(self.db, self.org_id).entries:
            if entry.id not in self.said:
                self.said[entry.id] = SimpleNamespace(snapshot=copy.deepcopy(entry.snapshot))
                if len(self.said) <= 2:
                    make_old(entry, self.shape)
                    self.db.commit()
                    self.tell("  an old entry:", self.shape)
        return lodged

    def check_now(self):
        """After every step, exactly, for every sale: the bottles that left are on an entry, charged for on one still to
        lodge, or asked about there, and none is two of these.

        What was lodged is known here (``said``), though the entries no longer say it for sure. So nothing on one may be
        charged for again, and all that isn't must be charged for or asked about. When nothing is asked, that leaves one
        right number. After an answer, ``answered`` says how many are left to ask about and to charge for."""
        if self.several and not self.licensed:
            return
        on_one, charged, asked = self.stands()
        for sale in self.sales:
            if in_the_room(sale) and not self.register_counts():
                continue
            key, left = sale["invoice"].xero_invoice_id, sale["units"]
            there, owed, open_ones = on_one[key], charged[key], asked[key]
            counts = f"{sale['invoice'].invoice_number}: {left} left, {there} on an entry, {owed} charged for now, "
            story = "\n".join(["", counts + f"{open_ones} asked about", self.shape, *self.told])
            missing = max(left - there, 0)
            assert owed <= missing <= owed + open_ones and owed + open_ones <= left, story
            if (expected := self.after_answers(sale, there)) is not None:
                assert (owed, open_ones) == expected, f"after the answers it should be {expected}" + story

    def stands(self):
        """``(on entries, charged for on drafts, asked about on drafts)``, each ``{invoice: units}``."""
        on_one, charged, asked = defaultdict(Decimal), defaultdict(Decimal), defaultdict(Decimal)
        for said in self.said.values():
            for row, what, units in self.accounted(said):
                on_one[about(row)] += units if what != "credit" else 0
        for row, what in self.on_drafts():
            if what != "credit":
                (asked if what == "to check" else charged)[about(row)] += Decimal(row["quantity"])
        return on_one, charged, asked

    def after_answers(self, sale, there):
        """``(charged for, asked about)`` once every bottle of a sale has been answered for. After "No" all are charged
        for, once. After "Yes" to some, more of them can be on the entry's row, up to what that has; the rest can't."""
        said = sale.get("answers")
        if not said or not said["all"]:
            return None
        since = there - said["there"]  # lodged after the answer: those it was charged for
        if not said["yes"]:
            return max(sale["units"] - there, 0), 0
        open_ones = max(min(sale["units"] - since, said["holds"]) - said["yes"], 0)
        return max(sale["units"] - since - max(said["holds"], said["yes"]), 0), open_ones

    def to_check(self):
        """The sales the next entries list to check."""
        found = {}
        for licence in DutyPaid(self.db, self.org_id).licences:
            draft = excise.draft(self.db, self.org_id, LATER.replace(day=1), "monthly", today=LATER, licence_id=licence)
            for row in draft["to_check"]:
                assert row["record"] not in found, "\n".join(["listed to check twice", *self.told])
                found[row["record"]] = row
        return found.values()

    def check(self):
        """No sale is charged for more units than it ever had, and none is lost without a word."""
        charged, doubtful = defaultdict(Decimal), defaultdict(Decimal)
        for said in self.said.values():
            for row, what, units in self.accounted(said):
                charged[about(row)] += units if what in ("charged", "late") else 0
        for row in self.to_check():
            doubtful[row["invoice_id"]] += Decimal(row["quantity"])
        for sale in self.sales:
            key = sale["invoice"].xero_invoice_id
            self.tell(sale["invoice"].invoice_number, sale["was"], "charged", charged[key], "to check", doubtful[key])
        story = "\n".join(["", self.shape, *self.told])
        for sale in self.sales:
            assert charged[sale["invoice"].xero_invoice_id] <= max(sale["was"]), story
        assert {record: charged[record] for record in self.tasted} == self.tasted, story
        assert not any(charged[key] or doubtful[key] for key in self.in_shop), story
        sales = [s for s in self.sales if not in_the_room(s) or self.register_counts()]
        sold = sum(sale["units"] for sale in sales) + sum(self.tasted.values())
        assert sum(charged.values()) + sum(doubtful.values()) >= sold, story


@pytest.mark.parametrize("mixed_up", [False, True], ids=["", "mixed up"])
@pytest.mark.parametrize("seed", range(HISTORIES))
def test_a_sale_on_an_old_entry_is_never_charged_for_again(switch, seed, mixed_up):
    history = OldHistory(switch, seed)
    if mixed_up:
        history.mix_up()
    for step in range(14):
        history.step()
        if step % EVERY == 0:
            history.check_now()
    while history.lodge(LATER, first=True):
        pass
    history.check()
