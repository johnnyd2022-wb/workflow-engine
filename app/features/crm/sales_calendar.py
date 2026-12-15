"""Calendar shared by sales figures and customer contact dates."""

from datetime import date
from zoneinfo import ZoneInfo

from app.core.utils.time import utc_now

SALES_TZ = ZoneInfo("Pacific/Auckland")


def sales_today() -> date:
    return utc_now().astimezone(SALES_TZ).date()
