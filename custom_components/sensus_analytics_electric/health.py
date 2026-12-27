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
        self._prior_mismatch = None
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
        coverage = await self.importer.async_maintain(start, end, now)
        missing = {day.isoformat(): len(hours) for day, hours in coverage.items() if hours and day >= start}
        historical = {day.isoformat(): len(hours) for day, hours in coverage.items() if hours and day < start}
        complete = [day.isoformat() for day, hours in coverage.items() if not hours and day >= start]
        data = self.summary.data or {}
        last_read = timestamp(data.get("latestReadTime"))
        overdue_hours = settings.get("meter_stale_hours", DEFAULT_METER_AGE)
        overdue = last_read is not None and now.astimezone(UTC) - last_read > timedelta(hours=overdue_hours)
        attributes = {
            "hourly_only": bool(data.get("hourly_only")),
            "complete_dates": complete,
            "missing_hours_by_date": missing,
            "historical_missing_hours_by_date": historical,
            "coverage_start": min(coverage).isoformat() if coverage else None,
            "coverage_end": end.isoformat(),
            "last_meter_read": last_read.isoformat() if last_read else None,
        }
        messages = []
        if overdue:
            messages.append(f"The last meter reading was more than {overdue_hours} hours ago.")
        if missing:
            messages.append(f"Recent readings are missing for {', '.join(missing)}.")
        if historical:
            dates = ", ".join(list(historical)[:6])
            if len(historical) > 6:
                dates += f" and {len(historical) - 6} other dates"
            messages.append(f"Older readings are missing for {dates}.")
        if missing or historical:
            messages.append(
                "Home Assistant retries gaps automatically. Use Retry missing hourly readings with a date range to check sooner."
            )

        costs = self.importer.costs
        if costs is not None:
            self._check_calendar(costs, attributes, messages)
            if costs.utility == "gas" and not costs.tariffs.advanced:
                gas_end = costs.tariffs.gas_end
                remaining = (gas_end - now.astimezone(costs.zone).date()).days
                attributes["gas_rates_end"] = gas_end.isoformat()
                attributes["gas_rate_status"] = (
                    "expired" if remaining <= 0 else "expiring" if remaining <= 2 else "current"
                )
                if remaining <= 2:
                    warning = "Gas pricing stopped" if remaining <= 0 else "Gas pricing will stop"
                    messages.append(
                        f"{warning} on {gas_end}. No verified price covers that date. "
                        "Run Update Los Alamos DPU gas rates or enter the published rate under Rates and billing."
                    )
        self._notify(messages if settings.get("data_alerts", True) else [])
        if overdue and missing:
            status = "overdue_and_incomplete"
        elif overdue:
            status = "overdue"
        elif missing:
            status = "incomplete"
        elif historical:
            status = "historical_gaps"
        elif attributes["hourly_only"]:
            status = "hourly_only"
        elif last_read is None:
            status = "unknown"
        else:
            status = "complete"
        return {"status": status, **attributes}

    def _check_calendar(self, costs, attributes, messages):
        """Warn only after the same distinct reset appears on two checks."""
        start = costs.billing_start
        configured = start.astimezone(costs.zone).date() if start else None
        observed = costs.portal_start
        mismatch = (configured, observed) if configured and observed and observed != configured else None
        confirmed = mismatch is not None and mismatch == self._prior_mismatch
        self._prior_mismatch = mismatch
        attributes["configured_cycle_start"] = configured.isoformat() if configured else None
        attributes["estimated_portal_cycle_start"] = observed.isoformat() if observed else None
        attributes["billing_date_mismatch"] = confirmed
        if confirmed:
            messages.append(
                f"Sensus usage suggests a cycle starting {observed}. Your calendar uses {configured}. "
                "Check your statement before changing the read dates under Rates and billing."
            )

    def _notify(self, messages):
        issues = tuple(messages)
        if issues == self._reported_issues:
            return
        if issues:
            persistent_notification.async_create(
                self.hass,
                "\n\n".join(messages),
                title=f"{self._title} data and billing alerts",
                notification_id=self._notification_id,
            )
        else:
            persistent_notification.async_dismiss(self.hass, self._notification_id)
        self._reported_issues = issues
