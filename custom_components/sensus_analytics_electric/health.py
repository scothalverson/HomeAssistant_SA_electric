"""Report overdue meter readings and incomplete hourly coverage."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.components import persistent_notification
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN, LOGGER
from .sensor import timestamp

COVERAGE_DAYS = 7
DEFAULT_HOURLY_GRACE = 18
DEFAULT_METER_AGE = 48


def latest_due_day(now, grace_hour):
    """Give the portal until the configured local hour to finish yesterday."""
    return now.date() - timedelta(days=1 if now.hour >= grace_hour else 2)


class DataHealthCoordinator(DataUpdateCoordinator):
    """Track recorder coverage independently of portal poll success."""

    def __init__(self, hass, entry, summary, importer):
        self.summary = summary
        self.importer = importer
        self._title = entry.title
        self._notification_id = f"{DOMAIN}_{entry.entry_id}_data_health"
        self._reported_issues = None
        super().__init__(
            hass,
            LOGGER,
            name=f"{entry.title} data health",
            config_entry=entry,
            update_interval=timedelta(minutes=30),
            always_update=False,
        )

    async def _async_update_data(self):
        now = datetime.now(ZoneInfo(self.hass.config.time_zone))
        settings = self.summary.settings
        end = latest_due_day(now, settings.get("hourly_grace_hour", DEFAULT_HOURLY_GRACE))
        start = end - timedelta(days=COVERAGE_DAYS - 1)
        coverage = await self.importer.missing_hours(start, end)
        missing = {day.isoformat(): len(hours) for day, hours in coverage.items() if hours}
        complete = [day.isoformat() for day, hours in coverage.items() if not hours]
        last_read = timestamp((self.summary.data or {}).get("latestReadTime"))
        overdue_hours = settings.get("meter_stale_hours", DEFAULT_METER_AGE)
        overdue = last_read is not None and now.astimezone(UTC) - last_read > timedelta(hours=overdue_hours)
        issues = (overdue, tuple(missing))
        if not settings.get("data_alerts", True) or issues == (False, ()):
            if self._reported_issues != (False, ()):
                persistent_notification.async_dismiss(self.hass, self._notification_id)
                self._reported_issues = (False, ())
        elif issues != self._reported_issues:
            message = []
            if overdue:
                message.append(f"The last meter reading was more than {overdue_hours} hours ago.")
            if missing:
                dates = ", ".join(missing)
                message.append(
                    f"Hourly readings are missing for {dates}. Use the Retry missing hourly readings action to check those dates again."
                )
            persistent_notification.async_create(
                self.hass,
                "\n\n".join(message),
                title=f"{self._title} data delayed or incomplete",
                notification_id=self._notification_id,
            )
            self._reported_issues = issues
        if overdue and missing:
            status = "overdue_and_incomplete"
        elif overdue:
            status = "overdue"
        elif missing:
            status = "incomplete"
        elif (self.summary.data or {}).get("hourly_only"):
            status = "hourly_only"
        elif last_read is None:
            status = "unknown"
        else:
            status = "complete"
        return {
            "status": status,
            "hourly_only": bool((self.summary.data or {}).get("hourly_only")),
            "complete_dates": complete,
            "missing_hours_by_date": missing,
            "last_meter_read": last_read.isoformat() if last_read else None,
        }
