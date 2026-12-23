"""The two made-up businesses a demo can use. Names and words only: the history itself is built by
``scripts/demo_orgs.py``, and ``demo.py`` puts it behind the admin site's Demo page."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DemoCompany:
    key: str
    name: str
    title: str
    about: str
    email: str  # example.test never receives mail


NEW = DemoCompany(
    key="new",
    name="Demo · Kōwhai Distillery (new)",
    title="Kōwhai Distillery",
    about="Signed up a minute ago: no stock and no workflows. For showing how quickly a new customer gets going.",
    email="demo-kowhai@example.test",
)
ESTABLISHED = DemoCompany(
    key="established",
    name="Demo · Harbour Spirits (established)",
    title="Harbour Spirits",
    about="Months of stock, batches, sales, excise and checks. For answering specific questions.",
    email="demo-harbour@example.test",
)
COMPANIES = {company.key: company for company in (NEW, ESTABLISHED)}
