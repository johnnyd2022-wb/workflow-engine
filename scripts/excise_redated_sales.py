#!/usr/bin/env python3
"""List sales dated in an excise period already lodged, that no entry has: their invoice's date was changed after the
period was lodged (EXCISE-REDATED-SALE-LOST). Each comes with the duty it owes (the levy is extra), which the next entry carries.

Read-only: the transaction refuses any write. Uses the configured database (ENVIRONMENT, as the app does).

    uv run python scripts/excise_redated_sales.py [--org <organisation id>]
"""

import argparse
import sys
from decimal import Decimal
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402


def redated_sales(session: Session, org_id: UUID) -> list[dict]:
    """The rows of the next entry's late sales that are there only because an invoice's date changed."""
    from app.features.compliant.modules.nz_alcohol import excise
    from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid

    paid = DutyPaid(session, org_id)
    found = []
    for licence in dict.fromkeys(entry.licence_id for entry in paid.entries):
        for row, removal in paid.late(licence).owed:
            for entry in paid.entries:
                if entry.licence_id == licence and entry.period_start <= removal.occurred_on <= entry.period_end:
                    if removal.record in excise.redated_since(session, org_id, entry, [removal], paid.old_rows):
                        found.append({**row, "lodged": entry.period_start.isoformat()})
    return found


def main() -> int:
    from app.core.db import engine
    from app.features.compliant.models.excise import ExciseLodgement

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--org", type=UUID)
    wanted = parser.parse_args().org
    with Session(engine) as session:
        session.execute(text("SET TRANSACTION READ ONLY"))
        orgs = [wanted] if wanted else [org for (org,) in session.query(ExciseLodgement.org_id).distinct()]
        total, count = Decimal("0"), 0
        for org_id in orgs:
            for row in redated_sales(session, org_id):
                duty = row.get("duty")
                total, count = total + Decimal(duty or "0"), count + 1
                owed = f"${duty}" if duty is not None else f"duty not known: {row.get('reason')}"
                print(f"{org_id}  {row['reference']}  {row['date']}  {row['product']}  {row['quantity']}  {owed}")
        print(f"{count} sales on no entry, in {len(orgs)} organisations with lodged entries: ${total:.2f} duty")
        session.rollback()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
