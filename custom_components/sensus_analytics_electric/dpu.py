"""Price Sensus recorder hours using a local Los Alamos DPU rate schedule."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import floor
from zoneinfo import ZoneInfo

from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import DOMAIN, LOGGER
from .coverage import day_hours, day_start
from .units import as_float, convert_usage

RATE_FILE = "sensus_dpu_rates.json"
COST_UPDATED = f"{DOMAIN}_dpu_cost_updated"
ZONE = ZoneInfo("America/Denver")
HOUR = timedelta(hours=1)


def reading_date(month, read_day, overrides):
    """Clamp late read days to the end of short months."""
    return overrides.get(month, month.replace(day=min(read_day, monthrange(month.year, month.month)[1])))


def cycle_start(day, read_day, overrides):
    """Find the last reading date, allowing for holiday and other read-date changes."""
    month = day.replace(day=1)
    current = reading_date(month, read_day, overrides)
    if day >= current:
        return current
    month = (month - timedelta(days=1)).replace(day=1)
    return reading_date(month, read_day, overrides)


def next_cycle_start(start, read_day, overrides):
    """Return the first day of the following billing cycle."""
    month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return reading_date(month, read_day, overrides)


def portal_cycle_start(readings, today, zone, summary, settings):
    """Find a unique reset by comparing complete days with the portal's month-to-date usage."""
    billing, daily = as_float(summary.get("billingUsage")), as_float(summary.get("dailyUsage"))
    if billing is None or daily is None or billing <= daily or summary.get("hourly_only"):
        return None
    source = summary.get("usageUnit")

    def convert(value):
        return convert_usage(value, source, settings["unit_type"], float(settings.get("gas_heat_content_factor", 1)))

    target = convert(billing - daily)
    if target is None:
        return None
    # Summary and hourly values can differ by rounding in the portal's native unit.
    tolerance = convert(0.1)
    total = 0
    match = None
    for offset in range(1, 33):
        day = today - timedelta(days=offset)
        hours = day_hours(day, zone)
        if not hours.issubset(readings) or any(readings[h] < 0 for h in hours):
            return None
        total += sum(readings[h] for h in hours)
        if total > target + tolerance:
            return match
        if abs(total - target) <= tolerance:
            if match is not None:
                return None
            match = day
    return None


@dataclass(frozen=True, slots=True)
class HourCharges:
    """Tax-inclusive components at the time of pricing, before rounding."""

    usage: float
    service: float
    demand: float


def recent_costs(hourly: dict[datetime, HourCharges], today, zone=ZONE):
    """Summarize completed local days and keep missing hours visible."""
    result = {}
    expected = set()
    for offset in range(1, 8):
        expected.update(day_hours(today - timedelta(days=offset), zone))
        if offset in (1, 7):
            reported = [hourly[h] for h in sorted(expected & hourly.keys())]
            result["yesterday" if offset == 1 else "last_week"] = {
                "cost": round(sum(row.usage for row in reported), 2) if reported else None,
                "service_fee": round(sum(row.service for row in reported), 2) if reported else None,
                "demand_charge": round(sum(row.demand for row in reported), 2) if reported else None,
                "total": round(sum(row.usage + row.service + row.demand for row in reported), 2) if reported else None,
                "hours_reported": len(reported),
                "hours_expected": len(expected),
            }
    return result


def project_billing_cost(billed, fixed, hours_reported, hours_expected):
    """Extend the observed commodity-cost pace and count fixed charges once."""
    if billed is None or hours_reported < 24:
        return None
    average = max(0, billed - fixed) / hours_reported
    return round(billed + average * (hours_expected - hours_reported), 2)


def electric_kwh(usage, unit):
    """Delivered kWh in a one-hour interval also gives its average kW."""
    return max(0, usage) * (1000 if unit == "MWh" else 1)


@dataclass(frozen=True)
class DemandSummary:
    """Billing peak and latest reported average over completed meter hours."""

    peak_kw: float
    peak_hour: datetime
    latest_kw: float
    latest_hour: datetime
    rate: float
    tax: float

    @property
    def charge(self):
        return self.peak_kw * self.rate

    @property
    def headroom_kw(self):
        return self.peak_kw - self.latest_kw


def demand_summary(readings, unit, start, end, rate):
    """Use the first occurrence of a tied peak, recomputing after corrections."""
    hours = sorted(hour for hour in readings if start <= hour < end)
    if not hours:
        return None
    peak = max(hours, key=lambda hour: electric_kwh(readings[hour], unit))
    latest = hours[-1]
    return DemandSummary(
        electric_kwh(readings[peak], unit),
        peak,
        electric_kwh(readings[latest], unit),
        latest,
        rate["demand"],
        rate["tax"],
    )


def water_cost(volume, prices, first=9000, second=6000, scale=1000):
    """Charge marginal rates using two tier widths and a final unlimited tier."""
    if first == 0:
        return volume * prices[0] / scale
    remaining = max(volume - first, 0)
    middle = min(remaining, second) if second else remaining
    return (min(volume, first) * prices[0] + middle * prices[1] + (remaining - middle) * prices[2]) / scale


def in_window(value, start, end):
    """Half-open range, including overnight and year-crossing seasons."""
    return start <= value < end if start < end else value >= start or value < end


def schedule(profile, utility):
    """Read original single electric tariffs and newer dated schedules."""
    section = profile.get(utility, {})
    if utility == "electric" and "rates" not in section and section:
        return [{"start": profile["start_date"], **section}]
    return sorted(section.get("rates", []), key=lambda row: row["start"])


class DpuTariffs:
    """Price completed hours in the schedule's local time."""

    def __init__(self, profile, *, advanced=False, zone=ZONE):
        self.zone = zone
        self.advanced = advanced
        self.start = date.fromisoformat(profile["start_date"])
        self.read_day = profile["meter_read_day"]
        if not 1 <= self.read_day <= 31:
            raise ValueError("Invalid meter read day")
        self.overrides = {
            stamp.replace(day=1): stamp for stamp in map(date.fromisoformat, profile.get("actual_read_dates", []))
        }
        self.electric = profile.get("electric", {})
        self.gas = profile.get("gas", {})
        self.water = profile.get("water", {})
        self.gas_end = date.max if advanced else date.fromisoformat(self.gas["rates_end"])
        self.rates = {}
        for utility in ("electric", "gas", "water"):
            defaults = {k: v for k, v in profile.get(utility, {}).items() if k != "rates"}
            self.rates[utility] = [
                (date.fromisoformat(row["start"]), {**defaults, **row}) for row in schedule(profile, utility)
            ]
        self.gas_rates = self.rates["gas"]

    def rate_on(self, utility, day):
        if utility == "gas" and day >= self.gas_end:
            return None
        return next((row for start, row in reversed(self.rates[utility]) if start <= day), None)

    def cycle_rate(self, utility, cycle):
        # A mid-cycle price change must not reprice an earlier peak or add a second fee.
        return self.rate_on(utility, max(cycle, self.start))

    def calculate(self, utility, unit, readings, today, *, breakdown=None):
        """Price hours using effective rates and one service and demand fee per cycle."""
        active_cycle = cycle_start(today, self.read_day, self.overrides)
        hourly = {}
        billing, daily = None, None
        billing_fixed = 0.0
        period = None
        for start, usage in sorted(readings.items()):
            local = start.astimezone(self.zone)
            day = local.date()
            rate = self.rate_on(utility, day)
            if rate is None:
                continue
            period_start = cycle_start(day, self.read_day, self.overrides)
            first = period_start != period
            if first:
                period, demand, volume, therms, prior_gas_rate = period_start, 0, 0, 0, None
                fixed_rate = self.cycle_rate(utility, period) or rate
            demand_fee = 0
            delivered = max(0, usage)
            if utility == "electric":
                kwh = electric_kwh(usage, unit)
                peak = (
                    in_window(local.hour, rate.get("peak_start", 17), rate.get("peak_end", 23))
                    and str(local.weekday()) in rate.get("weekdays", "0123456")
                    and in_window(day.month, rate.get("first_month", 1), rate.get("last_month", 12) + 1)
                )
                commodity = kwh * rate["on_peak" if peak else "off_peak"]
                if usage < 0:
                    commodity = -electric_kwh(-usage, unit) * rate.get("export_credit", 0)
                demand_fee = max(kwh - demand, 0) * fixed_rate["demand"]
                demand = max(kwh, demand)
            elif utility == "gas":
                if self.advanced:
                    commodity = delivered * (rate["fixed_price"] + rate["variable_price"])
                else:
                    if rate != prior_gas_rate:
                        therms, prior_gas_rate = 0, rate
                    new_therms = therms + delivered * rate["elevation_factor"] * rate["heat_content"]
                    commodity = (floor(new_therms + 0.5) - floor(therms + 0.5)) * rate["price"]
                    therms = new_therms
            else:
                peak = in_window(day.month, rate.get("first_month", 5), rate.get("last_month", 9) + 1)
                prices = rate["peak"] if peak else [rate["flat"]] * 3
                tiers = (prices, rate.get("first", 9000), rate.get("second", 6000), 1 if self.advanced else 1000)
                commodity = water_cost(volume + delivered, *tiers) - water_cost(volume, *tiers)
                volume += delivered
            service_fee = fixed_rate["service_fee"] if first else 0
            fixed = (demand_fee + service_fee) * (1 + fixed_rate["tax"])
            variable = commodity * (1 + rate["tax"])
            hourly[start] = variable + fixed
            if breakdown is not None:
                multiplier = 1 + fixed_rate["tax"]
                breakdown[start] = HourCharges(variable, service_fee * multiplier, demand_fee * multiplier)
            if period_start == active_cycle:
                billing = (billing or 0) + hourly[start]
                billing_fixed += fixed
            if day == today:
                daily = (daily or 0) + variable
        if utility == "gas" and today >= self.gas_end:
            billing = None
        return hourly, daily, billing, billing_fixed


class DpuCostImporter:
    """Keep USD statistics synchronized with delayed and corrected usage."""

    def __init__(self, importer, tariffs):
        self.importer, self.tariffs = importer, tariffs
        self.utility = importer.settings["utility"]
        self.unit = importer.settings["unit_type"]
        self.zone = tariffs.zone
        self.currency = importer.hass.config.currency
        if (
            not tariffs.advanced
            and self.unit not in {"electric": {"kWh", "MWh"}, "gas": {"CCF"}, "water": {"gal"}}[self.utility]
        ):
            raise ValueError("Unsupported recorder unit for DPU tariffs")
        if not tariffs.advanced and self.currency != "USD":
            raise ValueError("DPU tariffs require USD")
        suffix = "advanced_cost" if tariffs.advanced else "dpu_cost"
        self.statistic_id = f"{importer.statistic_id}_{suffix}"
        self.label = "Sensus" if tariffs.advanced else "Los Alamos DPU"
        self.signal = f"{DOMAIN}_dpu_cost_{importer.entry.entry_id}"
        self.day = None
        self.samples = {}
        self.portal_start = None
        self.daily = None
        self.billing = None
        self.billing_start = None
        self.billing_end = None
        self.projected_billing = None
        self.demand = None
        self.recent_costs = {}

    async def async_refresh(self, recorder, usage_changed, *, reconcile=False):
        """Recompute affected costs after recorder imports and on initial setup."""
        now = datetime.now(UTC)
        today = now.astimezone(self.zone).date()
        if not reconcile and not usage_changed and today == self.day:
            return
        start = day_start(self.tariffs.start, self.zone)
        rows = await self.importer._rows(recorder, start, now, {"state"})
        readings = {
            hour: row["state"]
            for row in rows
            if (hour := dt_util.utc_from_timestamp(row["start"])) + HOUR <= now and row.get("state") is not None
        }
        try:
            breakdown = {}
            hourly, daily, billing, fixed = self.tariffs.calculate(
                self.utility, self.unit, readings, today, breakdown=breakdown
            )
        except (KeyError, TypeError, ValueError) as err:
            LOGGER.error("Invalid %s DPU rate configuration: %s", self.utility, err)
            return
        if reconcile:
            summary = self.importer.entry.runtime_data.coordinator
            self.portal_start = portal_cycle_start(
                readings,
                today,
                self.zone,
                (summary.data or {}) if summary.last_update_success else {},
                self.importer.settings,
            )
        samples = {}
        total = 0
        for hour, cost in hourly.items():
            total += cost
            samples[hour] = StatisticData(start=hour, state=round(cost, 6), sum=round(total, 6))
        previous = self.samples
        if reconcile:
            # Compare against what HA actually stored, including cumulative cost after late corrections.
            stored = await self.importer._rows(recorder, start, now, {"state", "sum"}, statistic_id=self.statistic_id)
            previous = {}
            for row in stored:
                hour = dt_util.utc_from_timestamp(row["start"])
                previous[hour] = StatisticData(start=hour, state=row.get("state"), sum=row.get("sum"))
        changed = [sample for key, sample in samples.items() if previous.get(key) != sample]
        if changed:
            metadata = StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=f"{self.label} {self.utility} cost",
                source=self.importer.source,
                statistic_id=self.statistic_id,
                unit_class=None,
                unit_of_measurement=self.currency,
            )
            for start in range(0, len(changed), 31 * 24):
                async_add_external_statistics(self.importer.hass, metadata, changed[start : start + 31 * 24])
            await recorder.async_block_till_done()
        self.samples, self.day, self.daily, self.billing = samples, today, daily, billing
        cycle = cycle_start(today, self.tariffs.read_day, self.tariffs.overrides)
        next_cycle = next_cycle_start(cycle, self.tariffs.read_day, self.tariffs.overrides)
        self.billing_start = day_start(cycle, self.zone)
        self.billing_end = day_start(next_cycle, self.zone)
        if self.utility == "electric":
            self.demand = demand_summary(
                readings, self.unit, self.billing_start, self.billing_end, self.tariffs.cycle_rate("electric", cycle)
            )
        hours_reported = sum(self.billing_start <= hour < self.billing_end for hour in hourly)
        hours_expected = (self.billing_end - self.billing_start) // HOUR
        self.projected_billing = project_billing_cost(billing, fixed, hours_reported, hours_expected)
        self.recent_costs = recent_costs(breakdown, today, self.zone)
        async_dispatcher_send(self.importer.hass, self.signal)
        async_dispatcher_send(self.importer.hass, COST_UPDATED, str(self.importer.settings["account_number"]))
