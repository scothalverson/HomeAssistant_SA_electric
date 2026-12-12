"""Import delayed usage at its actual hour, with correction-safe running sums."""

import asyncio
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.core import callback
from homeassistant.helpers.recorder import get_instance
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .api import SensusAnalyticsApiClientError
from .const import DOMAIN, LOGGER
from .coverage import day_hours, day_start, days_in_range
from .data import settings
from .sensor import timestamp
from .units import convert_usage

IMPORT_CHUNK_HOURS = 31 * 24


def hourly_usage(rows, data):
    """Convert actual portal hours; skip missing values and reject incompatible units."""
    result = {}
    for row in rows:
        start = timestamp(row.get("timestamp"))
        if start is None or start.minute or start.second or start.microsecond or row.get("usage") is None:
            continue
        value = convert_usage(
            row["usage"], row.get("usage_unit"), data["unit_type"], float(data.get("gas_heat_content_factor", 1))
        )
        if value is None:
            raise SensusAnalyticsApiClientError("Unsupported historical usage unit")
        result[start] = value
    return result


class StatisticsImporter:
    """Keep separate statistics per meter/unit; continue migrated water's existing series."""

    def __init__(self, hass, entry):
        self.hass, self.entry = hass, entry
        self.settings = data = settings(entry)
        self.lock = asyncio.Lock()
        self.task = None
        self.history_task = None
        self.fingerprint = None
        self.source = "sensus_analytics" if data["utility"] == "water" and data.get("legacy_entry_id") else DOMAIN
        self.statistic_id = f"{self.source}:{slugify(str(data['account_number']))}_{slugify(str(data['meter_number']))}_{data['utility']}_{slugify(data['unit_type'])}"

    @callback
    def async_updated(self):
        """Schedule imports without delaying meter updates."""
        if self.entry.runtime_data.coordinator.last_update_success and (self.task is None or self.task.done()):
            self.task = self.entry.async_create_background_task(
                self.hass, self.async_import(), f"{DOMAIN} hourly import"
            )

    async def async_import(self, start_date=None):
        """Fetch a complete range before enqueueing any recorder writes."""
        async with self.lock:
            try:
                return await self._import(start_date)
            except SensusAnalyticsApiClientError:
                LOGGER.warning("Sensus hourly import incomplete; will retry without writing partial history")
                if start_date is not None:
                    raise
                return 0

    async def _import(self, start_date):
        data = self.entry.runtime_data.coordinator.data or {}
        yesterday = hourly_usage(data.get("hourly_usage_data", []), self.settings)
        if not yesterday and start_date is None:
            return 0
        fingerprint = tuple(sorted(yesterday.items()))
        if start_date is None and fingerprint == self.fingerprint:
            return 0
        recorder = get_instance(self.hass)
        last = await recorder.async_add_executor_job(
            get_last_statistics, self.hass, 1, self.statistic_id, False, {"sum"}
        )
        latest = last.get(self.statistic_id, [])
        last_start = dt_util.utc_from_timestamp(latest[-1]["start"]) if latest else None
        last_sum = (latest[-1].get("sum") or 0) if latest else 0
        tz = ZoneInfo(self.hass.config.time_zone)
        end_day = min(yesterday).astimezone(tz).date() if yesterday else datetime.now(tz).date() - timedelta(days=1)
        if start_date is None:
            if last_start is not None:
                last_day = last_start.astimezone(tz).date()
                if last_day > end_day:
                    return 0
                start_date = last_day
            else:
                start_date = end_day - timedelta(days=30)
        if start_date > end_day:
            return 0
        usage = {}
        day = start_date
        while day < end_day:
            rows = await self.entry.runtime_data.client.async_get_hourly_data(
                account_number=self.settings["account_number"],
                meter_number=self.settings["meter_number"],
                target_date=datetime.combine(day, time.min, tzinfo=tz),
            )
            usage.update(hourly_usage(rows, self.settings))
            await asyncio.sleep(0.5)
            day += timedelta(days=1)
        usage.update(yesterday)
        if not usage:
            return 0
        count = await self._write_usage(recorder, usage, last_start, last_sum)
        self.fingerprint = fingerprint
        return count

    async def missing_hours(self, first, last):
        """Find missing readings in an inclusive local date range."""
        tz = ZoneInfo(self.hass.config.time_zone)
        rows = await self._rows(
            get_instance(self.hass), day_start(first, tz), day_start(last + timedelta(days=1), tz), {"state"}
        )
        present = {dt_util.utc_from_timestamp(row["start"]) for row in rows if row.get("state") is not None}
        return {day: day_hours(day, tz) - present for day in days_in_range(first, last)}

    async def async_retry_missing(self, first, last):
        """Request only incomplete days and add only previously missing hours."""
        async with self.lock:
            missing = await self.missing_hours(first, last)
            tz = ZoneInfo(self.hass.config.time_zone)
            recovered = {}
            failures = []
            for day, hours in missing.items():
                if not hours:
                    continue
                try:
                    rows = await self.entry.runtime_data.client.async_get_hourly_data(
                        account_number=self.settings["account_number"],
                        meter_number=self.settings["meter_number"],
                        target_date=datetime.combine(day, time.min, tzinfo=tz),
                    )
                    for hour, value in hourly_usage(rows, self.settings).items():
                        if hour in hours:
                            recovered[hour] = value
                except SensusAnalyticsApiClientError:
                    failures.append(day)
                await asyncio.sleep(0.5)
            if recovered:
                recorder = get_instance(self.hass)
                result = await recorder.async_add_executor_job(
                    get_last_statistics, self.hass, 1, self.statistic_id, False, {"sum"}
                )
                latest = result.get(self.statistic_id, [])
                last_start = dt_util.utc_from_timestamp(latest[-1]["start"]) if latest else None
                last_sum = (latest[-1].get("sum") or 0) if latest else 0
                await self._write_usage(recorder, recovered, last_start, last_sum)
            remaining = {
                day: len(hours - recovered.keys()) for day, hours in missing.items() if hours - recovered.keys()
            }
            return len(recovered), remaining, failures

    async def _write_usage(self, recorder, usage, last_start, last_sum):
        """Merge new readings with recorded hours and rebuild the affected running sums."""
        first = min(usage)
        total = 0
        if last_start is not None and last_start < first:
            total = last_sum
        elif last_start is not None:
            total = await self._sum_before(recorder, first)
            # Keep hours the portal omits, including any newer tail after a correction.
            stored = await self._rows(recorder, first, last_start + timedelta(hours=1), {"state"})
            merged = {
                dt_util.utc_from_timestamp(row["start"]): row["state"] for row in stored if row.get("state") is not None
            }
            merged.update(usage)
            usage = merged
        statistics = []
        for start, value in sorted(usage.items()):
            total += value
            statistics.append(StatisticData(start=start, state=round(value, 6), sum=round(total, 6)))
        unit = self.settings["unit_type"]
        unit_class = "energy" if unit in ("kWh", "MWh", "therm") else "volume"
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"Sensus Analytics {self.settings['utility']} usage",
            source=self.source,
            statistic_id=self.statistic_id,
            unit_class=unit_class,
            unit_of_measurement=unit,
        )
        for index in range(0, len(statistics), IMPORT_CHUNK_HOURS):
            async_add_external_statistics(self.hass, metadata, statistics[index : index + IMPORT_CHUNK_HOURS])
        await recorder.async_block_till_done()
        return len(statistics)

    async def _rows(self, recorder, start, end, types):
        response = await recorder.async_add_executor_job(
            statistics_during_period, self.hass, start, end, {self.statistic_id}, "hour", None, types
        )
        return response.get(self.statistic_id, [])

    async def _sum_before(self, recorder, first):
        for start in (first - timedelta(days=1), datetime(1970, 1, 1, tzinfo=UTC)):
            rows = await self._rows(recorder, start, first, {"sum"})
            if rows:
                return rows[-1].get("sum") or 0
        return 0
