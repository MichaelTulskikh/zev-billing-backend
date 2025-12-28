from datetime import datetime, timedelta
from decimal import Decimal


def parse_student_id(summary: str) -> str | None:
    if not summary or ":" not in summary:
        return None
    return summary.split(":", 1)[1].strip().lower()


def compute_blocks(start_dt, end_dt) -> Decimal:
    if isinstance(start_dt, str):
        start_dt = datetime.fromisoformat(start_dt)
    if isinstance(end_dt, str):
        end_dt = datetime.fromisoformat(end_dt)
    minutes = (end_dt - start_dt).total_seconds() / 60
    return (Decimal(minutes) / Decimal(50)).quantize(Decimal("0.01"))


def is_valid_lesson_event(e: dict) -> bool:
    summary = (e.get("summary") or "").strip()

    if not summary.startswith("C"):
        return False

    if ":" not in summary:
        return False

    # Ensure there is text AFTER the colon
    left, right = summary.split(":", 1)
    if not right.strip():
        return False

    return True

def billing_period(dt: datetime, company: str) -> str:
    """
    Returns billing period string like '2025-5'

    Rules:
    - ZevTheTutor: 3-week periods (21 days), reset every Jan 1
    - Thrive: 2-week periods (14 days), reset every Jan 1
    - Rockstar: monthly (calendar month)
    """

    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)

    year = dt.year

    if company == "Rockstar":
        # Monthly billing
        period = dt.month
        return f"{year}-{period}"

    # Start of the billing year
    year_start = datetime(year, 1, 1, tzinfo=dt.tzinfo)

    # Days since Jan 1
    days_elapsed = (dt - year_start).days

    if company == "ZevTheTutor":
        period_length_days = 21
    elif company == "Thrive":
        period_length_days = 14
    else:
        raise ValueError(f"Unknown company: {company}")

    period = (days_elapsed // period_length_days) + 1
    return f"{year}-{period}"

def parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))

from datetime import datetime, timedelta
from typing import Tuple

def billing_period_dates(
    year: int,
    period: int,
    company: str,
    tzinfo=None,
) -> Tuple[datetime, datetime]:
    """
    Returns (start_dt, end_dt) for a given billing period.

    - ZevTheTutor: 21-day periods, starting Jan 1
    - Thrive: 14-day periods, starting Jan 1
    - Rockstar: calendar months

    end_dt is exclusive.
    """

    if company == "Rockstar":
        if not (1 <= period <= 12):
            raise ValueError("Rockstar period must be between 1 and 12")

        start_dt = datetime(year, period, 1, tzinfo=tzinfo)

        if period == 12:
            end_dt = datetime(year + 1, 1, 1, tzinfo=tzinfo)
        else:
            end_dt = datetime(year, period + 1, 1, tzinfo=tzinfo)

        return start_dt, end_dt

    # Weekly-style billing
    if company == "ZevTheTutor":
        period_length_days = 21
    elif company == "Thrive":
        period_length_days = 14
    else:
        raise ValueError(f"Unknown company: {company}")

    year_start = datetime(year, 1, 1, tzinfo=tzinfo)

    start_dt = year_start + timedelta(days=(period - 1) * period_length_days)
    end_dt = start_dt + timedelta(days=period_length_days)

    # Clamp to year boundary
    year_end = datetime(year + 1, 1, 1, tzinfo=tzinfo)
    if end_dt > year_end:
        end_dt = year_end

    return start_dt, end_dt
