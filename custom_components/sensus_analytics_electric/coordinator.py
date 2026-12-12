"""Poll one utility meter without blocking Home Assistant."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AuthenticationError, SensusAnalyticsApiClientError
from .const import DOMAIN, LOGGER
from .data import settings


class SensusAnalyticsDataUpdateCoordinator(DataUpdateCoordinator):
    """Each meter fails independently and owns its own portal session."""

    def __init__(self, hass, entry, client):
        self.settings = settings(entry)
        self.client = client
        self._hourly_day = None
        self._hourly_rows = []
        self._hourly_attempt_day = None
        self._next_hourly_poll = None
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
        except SensusAnalyticsApiClientError as err:
            raise UpdateFailed(str(err)) from err
        now = datetime.now(UTC)
        target = now.astimezone(ZoneInfo(self.hass.config.time_zone)) - timedelta(days=1)
        day = target.date()
        if day != self._hourly_attempt_day or now >= self._next_hourly_poll:
            self._hourly_attempt_day = day
            self._next_hourly_poll = now + timedelta(minutes=15)
            try:
                rows = await self.client.async_get_hourly_data(**meter, target_date=target)
            except SensusAnalyticsApiClientError:
                LOGGER.debug("Hourly data unavailable for %s meter", self.settings["utility"])
            else:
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
                        self._next_hourly_poll = now + timedelta(hours=1)
        data["hourly_usage_data"] = self._hourly_rows
        data["hourly_usage_day"] = self._hourly_day
        return data
