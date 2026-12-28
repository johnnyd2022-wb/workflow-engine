"""Whatever order things happen in, every bottle sold is declared to Customs exactly once.

Each history is made from a seed: sales are made, changed, voided and given another date, several sites are switched
on and off, licences are registered, and entries are lodged in between. Then everything still open is lodged. For each
sale, what the entries charged for or named as duty paid, less what they listed as a possible credit, must be what was
sold in the end. When the licences leave days uncovered, what was sold on those must be warned about instead, also when the licences' dates are corrected. A failure prints the history: ``EXCISE_HISTORIES=500`` tries that many.
"""

# ruff: noqa: F811 -- re-exported pytest fixtures
import copy
import os
import random
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence
from app.features.compliant.modules.nz_alcohol import excise, late_removals, licence_dates
from app.features.compliant.modules.nz_alcohol.declared_sales import REDUCED
from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from tests.test_compliant_routes import flask_app  # noqa: F401 -- shared fixture
from tests.test_excise import world  # noqa: F401 -- shared fixture
from tests.test_excise_old_rows import BATCH, LOT, make_old
from tests.test_excise_site_switch import AUG, JUL, OCT, SEP, TODAY, switch  # noqa: F401 -- shared fixture

HISTORIES = int(os.environ.get("EXCISE_HISTORIES", "30"))
LATER = date(2027, 3, 2)  # when every entry that could carry something from 2026 has finished
MONTHS = [JUL, AUG, SEP, OCT, date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1)]


class History:
    def __init__(self, switch, seed, gaps=False, corrections=False):
        self.gaps, self.corrections = gaps, corrections
        self.switch, self.db, self.org_id = switch, switch.db, switch.org_id
        self.rng, self.told = random.Random(seed), []
        switch.several()
        self.bond = switch.second_site()
        self.lots = [switch.lot, switch.second_lot(self.bond)]
        switch.several(False)
        self.sales, self.several, self.licensed, self.uncovered = [], False, False, []

    def tell(self, *words):
        self.told.append(" ".join(map(str, words)))

    # --- what can happen ---------------------------------------------------------------------------

    def step(self):
        steps = [self.sell, self.sell, self.lodge, self.lodge, self.lodge, self.switch_sites]
        steps += [self.resize, self.resize, self.redate] if self.sales else []
        steps += [self.fill_a_gap] if self.uncovered else []
        steps += [self.correct_dates, self.correct_dates] if self.corrections and self.licensed else []
        self.rng.choice(steps)()

    def day(self):
        return self.rng.choice(MONTHS[:4]).replace(day=self.rng.choice((3, 12, 25)))

    def sell(self):
        lot, units, day = self.rng.choice((0, 0, 1)), self.rng.randint(1, 9), self.day()
        invoice = self.switch.world["sell"](self.lots[lot], units, day, f"INV-{len(self.sales) + 1}")
        self.sales.append({"invoice": invoice, "units": units, "was": [units], "lot": lot})
        self.tell("sell", invoice.invoice_number, units, "from", ("main", "bond")[lot], day)

    def resize(self):
        """As an edited invoice does: the stock goes back and is taken again in a new record. 0 voids it."""
        sale = self.rng.choice(self.sales)
        sale["units"] = units = self.rng.choice((0, *range(1, 13)))
        sale["was"].append(units)
        invoice, lot = sale["invoice"], self.lots[sale["lot"]]
        self.db.query(SalesFifoAllocation).filter_by(
            org_id=self.org_id, xero_invoice_id=invoice.xero_invoice_id
        ).delete()
        invoice.status = "AUTHORISED" if units else "VOIDED"
        if units:
            self.db.add(
                SalesFifoAllocation(
                    org_id=self.org_id,
                    xero_invoice_id=invoice.xero_invoice_id,
                    xero_line_key="l1",
                    inventory_item_id=lot.id,
                    product_name=lot.name,
                    quantity=units,
                    unit=lot.unit,
                )
            )
        self.db.commit()
        self.tell("resize", invoice.invoice_number, "to", units)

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
            self.switch.licence("CCA-2", self.bond, kind="oss")
            self.tell("register CCA-1 at main and CCA-2 at bond")

    def license(self, site, kind, since, until):
        self.numbered = getattr(self, "numbered", 0) + 1
        self.switch.licence(f"CCA-{self.numbered}", site, since=since, until=until, kind=kind)
        self.tell(
            f"register CCA-{self.numbered} at", "main" if site is self.switch.main else "bond", since, "to", until
        )

    def fill_a_gap(self):
        """The licence that was held for the missing days turns up."""
        gap = self.uncovered.pop(self.rng.randrange(len(self.uncovered)))
        try:
            self.license(*gap)
        except ValueError:  # a corrected licence covers some of those days now
            self.db.rollback()

    def correct_dates(self):
        """A licence's or an area's dates were typed wrong. Some changes are refused: then nothing changes."""
        kind, model = self.rng.choice((("licence", CustomsLicence), ("coverage", CustomsCoverage)))
        rows = self.db.query(model).filter_by(org_id=self.org_id).order_by(model.created_at, model.valid_from).all()
        row = self.rng.choice(rows)
        data = {
            "valid_from": self.rng.choice(("2026-01-01", "2026-07-10", "2026-08-01", "2026-09-10")),
            "valid_until": self.rng.choice((None, None, "2026-09-20", "2026-10-15")),
            "reason": "Typed wrong",
            "seen": {
                "valid_from": row.valid_from.isoformat(),
                "valid_until": row.valid_until and row.valid_until.isoformat(),
            },
        }
        said = f"{data['valid_from']} to {data['valid_until']}"
        try:
            effect = licence_dates.preview(self.db, self.org_id, kind, row.id, data, today=TODAY)
            self.db.rollback()
            data["effect"] = effect["effect_id"]
            licence_dates.save(self.db, self.org_id, kind, row.id, data, None, today=TODAY)
            self.db.commit()
            self.tell("correct a", kind, "from", data["seen"], "to", said)
        except ValueError as refused:
            self.db.rollback()
            self.tell("refused: a", kind, said, refused)

    def open_entries(self, today):
        paid, found = DutyPaid(self.db, self.org_id), []
        for month in MONTHS:
            for start, end, licence, entry in excise.entry_periods(self.db, self.org_id, month, "monthly", paid):
                if self.several and licence is None:
                    continue  # days no licence covers: nobody's to lodge
                if entry is None and end <= today and (start, licence) not in found:
                    found.append((start, licence))
        return found

    def lodge(self, today=TODAY, first=False):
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
        declared, credited, charged = defaultdict(Decimal), defaultdict(Decimal), Decimal(0)
        for entry in DutyPaid(self.db, self.org_id).entries:
            for row, what, units in self.accounted(entry):
                (credited if what == "credit" else declared)[row["invoice_id"]] += units
                charged += units if what in ("charged", "late") else 0
        warned = defaultdict(Decimal)
        for row in DutyPaid(self.db, self.org_id).on_no_entry(date.min, date.max):
            warned[row["reference"]] += Decimal(row["quantity"])
        wrong = []
        for sale in self.sales:
            name, key = sale["invoice"].invoice_number, sale["invoice"].xero_invoice_id
            over = declared[key] + warned[name] - sale["units"]
            # A cut is only listed while the licence it was declared under, or one after it, still lodges entries.
            listed = over if not self.gaps else 0
            if not listed <= credited[key] <= max(declared[key] - min(sale["was"]), 0) or over < 0:
                wrong.append(
                    f"{name}: sold {sale['units']}, declared {declared[key]}, credit {credited[key]}, warned {warned[name]}"
                )
        sold = sum(s["units"] - warned[s["invoice"].invoice_number] for s in self.sales)
        if charged < sold:
            wrong.append(f"charged for {charged} of {sold} bottles")
        assert not wrong, "\n".join(["", *wrong, "", *self.told])


def _day_before(day):
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


def _day_after(day):
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat()


@pytest.mark.parametrize(
    "gaps, corrections", [(False, False), (True, False), (True, True)], ids=["licensed", "gaps", "corrected"]
)
@pytest.mark.parametrize("seed", range(HISTORIES))
def test_every_sale_is_declared_exactly_once_or_warned_about(switch, seed, gaps, corrections):
    history = History(switch, seed, gaps, corrections)
    for _ in range(12):
        history.step()
    while history.lodge(LATER, first=True):
        pass
    history.check()


class OldHistory(History):
    """The first entries are from before 24 December 2026, and name a sale by its number. Numbers change and swap."""

    def __init__(self, switch, seed):
        super().__init__(switch, seed)
        self.shape, self.said, self.numbered = self.rng.choice((LOT, BATCH)), {}, 0

    def step(self):
        if self.sales and self.rng.random() < 0.25:
            self.rng.choice((self.renumber, self.swap_numbers))()
        else:
            super().step()

    def renumber(self):
        invoice = self.rng.choice(self.sales)["invoice"]
        before = invoice.invoice_number
        self.numbered += 1
        invoice.invoice_number = f"NEW-{self.numbered}"
        self.db.commit()
        self.tell("renumber", before, "to", invoice.invoice_number)

    def swap_numbers(self):
        one, two = self.rng.choice(self.sales)["invoice"], self.rng.choice(self.sales)["invoice"]
        one.invoice_number, two.invoice_number = two.invoice_number, one.invoice_number
        self.db.commit()
        self.tell("swap the numbers of", one.invoice_number, "and", two.invoice_number)

    def lodge(self, today=TODAY, first=False):
        lodged = super().lodge(today, first)
        for entry in DutyPaid(self.db, self.org_id).entries:
            if entry.id not in self.said:
                self.said[entry.id] = SimpleNamespace(snapshot=copy.deepcopy(entry.snapshot))
                if len(self.said) <= 2:
                    make_old(entry, self.shape)
                    self.db.commit()
                    self.tell("  an old entry:", self.shape)
        return lodged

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
                charged[row["invoice_id"]] += units if what in ("charged", "late") else 0
        for row in self.to_check():
            doubtful[row["invoice_id"]] += Decimal(row["quantity"])
        for sale in self.sales:
            key = sale["invoice"].xero_invoice_id
            self.tell(sale["invoice"].invoice_number, sale["was"], "charged", charged[key], "to check", doubtful[key])
        story = "\n".join(["", self.shape, *self.told])
        for sale in self.sales:
            assert charged[sale["invoice"].xero_invoice_id] <= max(sale["was"]), story
        sold = sum(sale["units"] for sale in self.sales)
        assert sum(charged.values()) + sum(doubtful.values()) >= sold, story


@pytest.mark.parametrize("seed", range(HISTORIES))
def test_a_sale_on_an_old_entry_is_never_charged_for_again(switch, seed):
    history = OldHistory(switch, seed)
    for _ in range(14):
        history.step()
    while history.lodge(LATER, first=True):
        pass
    history.check()
