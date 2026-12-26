"""Poll one utility meter without blocking Home Assistant."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AuthenticationError, MeterSummaryUnavailable, SensusAnalyticsApiClientError
from .const import DOMAIN, LOGGER
from .coverage import day_hours
from .data import settings
from .sensor import timestamp
from .units import as_float, normalized_unit

HOUR = timedelta(hours=1)
HOURLY_RETRY = timedelta(minutes=15)


class SensusAnalyticsDataUpdateCoordinator(DataUpdateCoordinator):
    """Each meter fails independently and owns its own portal session."""

    def __init__(self, hass, entry, client):
        self.settings = settings(entry)
        self.client = client
        self._hourly_day = None
        self._hourly_rows = []
        self._hourly_attempt_day = None
        self._next_hourly_poll = None
        self._provisional_day = None
        self._provisional_rows = {}
        self._next_provisional_poll = None
        super().__init__(
            hass,
            LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(minutes=self.settings.get("update_interval_minutes", 5)),
        )

    async def _async_update_data(self):
        meter = {key: self.settings[key] for key in ("account_number", "meter_number")}
        try:
            data = await self.client.async_get_data(**meter)
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed("Portal credentials rejected") from err
        except MeterSummaryUnavailable:
            # Only existing entries can use this path. Setup still validates the summary.
            data = {"hourly_only": True}
            meter["require_meter_id"] = True
        except SensusAnalyticsApiClientError as err:
            raise UpdateFailed(str(err)) from err
        now = datetime.now(UTC)
        local_now = now.astimezone(ZoneInfo(self.hass.config.time_zone))
        target = local_now - timedelta(days=1)
        day = target.date()
        if day != self._hourly_attempt_day or now >= self._next_hourly_poll:
            self._hourly_attempt_day = day
            self._next_hourly_poll = now + HOURLY_RETRY
            try:
                rows = await self.client.async_get_hourly_data(**meter, target_date=target)
            except AuthenticationError as err:
                raise ConfigEntryAuthFailed("Portal credentials rejected") from err
            except SensusAnalyticsApiClientError:
                LOGGER.debug("Hourly data unavailable for %s meter", self.settings["utility"])
            else:
                if data.get("hourly_only"):
                    expected_hours = day_hours(day, local_now.tzinfo)
                    rows = [row for row in rows if timestamp(row.get("timestamp")) in expected_hours]
                if self._hourly_day != day:
                    if any(row.get("usage") is not None for row in rows):
                        self._hourly_day, self._hourly_rows = day, rows
                else:
                    merged = {row["timestamp"]: row for row in self._hourly_rows}
                    for row in rows:
                        if row.get("usage") is not None or row["timestamp"] not in merged:
                            merged[row["timestamp"]] = row
                    self._hourly_rows = list(merged.values())
                if self._hourly_day == day:
                    midnight = target.replace(hour=0, minute=0, second=0, microsecond=0)
                    next_midnight = midnight + timedelta(days=1)
                    expected = int((next_midnight.timestamp() - midnight.timestamp()) // 3600)
                    if sum(row.get("usage") is not None for row in self._hourly_rows) >= expected:
                        self._next_hourly_poll = now + HOUR
        data["hourly_usage_data"] = self._hourly_rows
        data["hourly_usage_day"] = self._hourly_day
        same_day_import = self.settings["utility"] in ("electric", "gas")
        if same_day_import or data.get("hourly_only"):
            await self._update_provisional(meter, now, local_now, timestamp(data.get("latestReadTime")))
        if same_day_import:
            data["provisional_usage_data"] = list(self._provisional_rows.values())
        if data.get("hourly_only"):
            self._fill_from_hours(data, day, local_now)
        return data

    def _fill_from_hours(self, data, yesterday, local_now):
        """Use reported hours only. Never synthesize an odometer, read time or billing usage."""
        current = self._provisional_rows
        previous = self._hourly_rows if self._hourly_day == yesterday else []
        if not current and not previous:
            raise UpdateFailed("Meter summary empty and no recent hourly data available")
        if not (self.data or {}).get("hourly_only"):
            LOGGER.warning("Sensus %s summary empty, using hourly readings", self.settings["utility"])
        rows = current.values() if current else previous
        units = {normalized_unit(row.get("usage_unit")) for row in rows}
        if len(units) != 1 or None in units:
            return
        data["usageUnit"] = units.pop()
        if current:
            # Today's trailing zero placeholders are excluded by _update_provisional.
            through = max(current)
            expected = {hour for hour in day_hours(local_now.date(), local_now.tzinfo) if hour <= through}
            if expected == current.keys():
                data["dailyUsage"] = sum(float(row["usage"]) for row in current.values())

    async def _update_provisional(self, meter, now, local_now, meter_read):
        """Cache today's completed hours with evidence that the portal has reported them."""
        day = local_now.date()
        if day != self._provisional_day:
            self._provisional_day = day
            self._provisional_rows.clear()
            self._next_provisional_poll = now
        if now < self._next_provisional_poll:
            return
        self._next_provisional_poll = now + HOURLY_RETRY
        completed = {start for start in day_hours(day, local_now.tzinfo) if start + HOUR <= now}
        if not completed:
            return
        try:
            rows = await self.client.async_get_hourly_data(**meter, target_date=local_now)
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed("Portal credentials rejected") from err
        except SensusAnalyticsApiClientError:
            LOGGER.debug("Same-day hourly data unavailable for %s meter", self.settings["utility"])
            return

        readings = {}
        reported_through = None
        for row in rows:
            start, value = timestamp(row.get("timestamp")), as_float(row.get("usage"))
            if start not in completed or value is None:
                continue
            readings[start] = row
            # Sensus pads today's unpublished tail with zeroes. A nonzero hour or
            # a meter read after the interval gives us evidence of coverage.
            if value or (meter_read is not None and start + HOUR <= meter_read <= now):
                if reported_through is None or reported_through < start:
                    reported_through = start
        if reported_through is not None:
            self._provisional_rows.update({start: row for start, row in readings.items() if start <= reported_through})
