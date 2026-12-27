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
HISTORY_DAYS = 90
RETRY_BATCH = 3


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
        self.provisional_fingerprint = None
        self.costs = None
        self.forecast = None
        self.next_retry = {}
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
        """Serialize automatic and manual imports for the meter."""
        async with self.lock:
            try:
                count = await self._import(start_date)
            except SensusAnalyticsApiClientError:
                LOGGER.warning("Sensus hourly import incomplete; will retry without writing partial history")
                if start_date is not None:
                    raise
                count = 0
            if self.costs is not None:
                await self.costs.async_refresh(get_instance(self.hass), bool(count))
            return count

    async def _import(self, start_date):
        data = self.entry.runtime_data.coordinator.data or {}
        yesterday = hourly_usage(data.get("hourly_usage_data", []), self.settings)
        fingerprint = tuple(sorted(yesterday.items()))
        import_history = start_date is not None or (yesterday and fingerprint != self.fingerprint)
        provisional = {}
        provisional_fingerprint = None
        if start_date is None:
            provisional = hourly_usage(data.get("provisional_usage_data", []), self.settings)
            provisional_fingerprint = tuple(sorted(provisional.items()))
            if provisional_fingerprint == self.provisional_fingerprint:
                provisional = {}
        if not import_history and not provisional:
            return 0
        recorder = get_instance(self.hass)
        last = await recorder.async_add_executor_job(
            get_last_statistics, self.hass, 1, self.statistic_id, False, {"sum"}
        )
        latest = last.get(self.statistic_id, [])
        last_start = dt_util.utc_from_timestamp(latest[-1]["start"]) if latest else None
        last_sum = (latest[-1].get("sum") or 0) if latest else 0
        history = {}
        if import_history:
            try:
                history = await self._history(recorder, yesterday, start_date, last_start)
            except SensusAnalyticsApiClientError:
                if not provisional:
                    raise
                LOGGER.warning("Sensus historical hours unavailable; importing same-day readings and retrying history")
        usage = {**history, **provisional}
        if not usage:
            return 0
        count = await self._write_usage(recorder, usage, last_start, last_sum)
        if history:
            self.fingerprint = fingerprint
        if provisional:
            self.provisional_fingerprint = provisional_fingerprint
        return count

    async def _history(self, recorder, yesterday, start_date, last_start):
        """Fetch the historical range before making any changes to it."""
        tz = ZoneInfo(self.hass.config.time_zone)
        end_day = min(yesterday).astimezone(tz).date() if yesterday else datetime.now(tz).date() - timedelta(days=1)
        if start_date is None:
            last_day = last_start.astimezone(tz).date() if last_start is not None else None
            if last_day is not None and last_day > end_day:
                # Today may already be recorded while yesterday is still arriving.
                # Find the historical tail so provisional hours cannot skip a gap.
                end = day_start(end_day + timedelta(days=1), tz)
                rows = await self._rows(recorder, day_start(end_day, tz), end, {"state"})
                if not rows:
                    rows = await self._rows(recorder, datetime(1970, 1, 1, tzinfo=UTC), end, {"state"})
                last_day = dt_util.utc_from_timestamp(rows[-1]["start"]).astimezone(tz).date() if rows else None
            start_date = last_day or end_day - timedelta(days=30)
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
        if start_date <= end_day:
            usage.update(yesterday)
        return usage

    async def missing_hours(self, first, last, *, recent_start=None):
        """Find missing readings in an inclusive local date range."""
        tz = ZoneInfo(self.hass.config.time_zone)
        rows = await self._rows(
            get_instance(self.hass), day_start(first, tz), day_start(last + timedelta(days=1), tz), {"state"}
        )
        present = {dt_util.utc_from_timestamp(row["start"]) for row in rows if row.get("state") is not None}
        if recent_start is not None:
            # Do not invent gaps before the meter's first imported day.
            earliest = min(present).astimezone(tz).date() if present else recent_start
            first = max(first, min(recent_start, earliest))
        return {day: day_hours(day, tz) - present for day in days_in_range(first, last)}

    async def async_maintain(self, recent_start, last, now):
        """Audit historical coverage, retry a bounded batch, and verify recorded costs."""
        first = last - timedelta(days=HISTORY_DAYS - 1)
        async with self.lock:
            missing = await self.missing_hours(first, last, recent_start=recent_start)
            self.next_retry = {d: t for d, t in self.next_retry.items() if missing.get(d) and t > now}
            candidates = sorted((d for d, gaps in missing.items() if gaps and d not in self.next_retry), reverse=True)
            batch = {d: missing[d] for d in candidates[:RETRY_BATCH]}
            if batch:
                for day in batch:
                    self.next_retry[day] = now + timedelta(hours=6 if day >= recent_start else 24)
                recovered, _, _ = await self._retry_hours(batch, automatic=True)
                if recovered:
                    missing = await self.missing_hours(first, last, recent_start=recent_start)
            if self.costs is not None:
                await self.costs.async_refresh(get_instance(self.hass), False, reconcile=True)
            return missing

    async def async_retry_missing(self, first, last):
        """Request only incomplete days and add only previously missing hours."""
        async with self.lock:
            missing = await self.missing_hours(first, last)
            return await self._retry_hours(missing, automatic=False)

    async def _retry_hours(self, missing, *, automatic):
        """Fill only gaps while holding the importer lock."""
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
                    require_meter_id=automatic,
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
            if self.costs is not None and not automatic:
                await self.costs.async_refresh(recorder, True)
        remaining = {day: len(hours - recovered.keys()) for day, hours in missing.items() if hours - recovered.keys()}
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

    async def _rows(self, recorder, start, end, types, *, statistic_id=None):
        statistic_id = statistic_id or self.statistic_id
        response = await recorder.async_add_executor_job(
            statistics_during_period, self.hass, start, end, {statistic_id}, "hour", None, types
        )
        return response.get(statistic_id, [])

    async def _sum_before(self, recorder, first):
        for start in (first - timedelta(days=1), datetime(1970, 1, 1, tzinfo=UTC)):
            rows = await self._rows(recorder, start, first, {"sum"})
            if rows:
                return rows[-1].get("sum") or 0
        return 0
