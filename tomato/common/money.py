from datetime import UTC, datetime, timedelta, timezone

MICRO = 1_000_000
IST = timezone(timedelta(hours=5, minutes=30))


def to_micro(inr: float) -> int:
    return round(inr * MICRO)


def to_inr(micro: int | None) -> float | None:
    return None if micro is None else micro / MICRO


def period_start(period: str, now: datetime | None = None) -> datetime:
    """Budgets reset at midnight in India."""
    now = (now or datetime.now(UTC)).astimezone(IST)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start if period == "day" else start.replace(day=1)
