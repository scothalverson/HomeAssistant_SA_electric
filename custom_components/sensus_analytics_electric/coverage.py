"""Expected recorder hours for each local utility day."""

from datetime import UTC, datetime, time, timedelta


def day_start(day, tz):
    """Return the start of a local calendar day in UTC."""
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)


def days_in_range(first, last):
    """Yield local dates in an inclusive range."""
    for offset in range((last - first).days + 1):
        yield first + timedelta(days=offset)


def day_hours(day, tz):
    """Return the recorder hour boundaries in a local day, including DST days."""
    start = day_start(day, tz)
    end = day_start(day + timedelta(days=1), tz)
    hour = start.replace(minute=0, second=0, microsecond=0)
    if hour < start:
        hour += timedelta(hours=1)
    hours = set()
    while hour < end:
        hours.add(hour)
        hour += timedelta(hours=1)
    return hours
