"""Independent, opt-in meter forecasts with persisted as-issued comparisons."""

import asyncio
from datetime import date
from math import isfinite
from statistics import fmean
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, LOGGER, UTILITIES
from .coverage import day_hours, day_start, days_in_range
from .data import pricing_mode
from .dpu import HOUR
from .forecast_billing import period, projection, score_bills
from .forecast_model import DAY, MIN_DAYS, normal, predict, score_days, update_model
from .forecast_weather import refresh_weather

SIGNAL = f"{DOMAIN}_forecast_changed"


def evaluate(settings, tariffs, standard, zone, today, usage, state, action=None):
    options = dict(settings["forecast"])
    water = settings["utility"] == "water"
    if water:
        options["heat"] = "off"
    history = {date.fromisoformat(d): v for d, v in state["weather"]["history"].items() if d < str(today)}
    outlook = {date.fromisoformat(d): v for d, v in state["weather"]["forecast"].items() if d >= str(today)}
    start = max(today - options["window"] * DAY, date.fromisoformat(options.get("since", "0001-01-01")))
    actual = {}
    rows = []
    for d in days_in_range(min(today - 90 * DAY, start), today - DAY):
        hours = day_hours(d, zone)
        if hours.issubset(usage):
            actual[d] = sum(usage[h] for h in hours)
            if d >= start and d in history and str(d) not in options.get("exclude", []):
                rows.append((d, history[d], actual[d]))
    attrs = {
        "mode": options.get("mode", "shadow"),
        "status": "Learning",
        "eligible_days": len(rows),
        "minimum_days": MIN_DAYS,
        "source": options.get("entity", options["source"]),
        "weather_issues": state["weather"]["issues"],
        "forecast_days": len(outlook),
        "forecast_through": str(max(outlook)) if outlook else None,
        "usage_unit": settings["unit_type"],
        "as_of": str(today),
    }
    if len(rows) < MIN_DAYS:
        return attrs
    update_model(state, rows, options, today, water, action)
    if not (model := state.get("model")):
        return {**attrs, "status": "Check thresholds"}
    recent = fmean(row[2] for row in rows[-7:])
    issued = {}
    for horizon in (1, 7):
        target = today + horizon * DAY
        wx = outlook.get(target) or normal(target, history)
        value = predict(model, target, wx)
        issued[horizon] = [value, recent]
        attrs[f"usage_{horizon}d"] = round(value, 3)
    attrs.update(score_days(state.setdefault("daily", {}), actual, today, issued))
    attrs.update(
        status="Ready" if outlook else "Seasonal only",
        trained=model["trained"],
        training_days=model["days"],
        training_result=state["training_result"],
        validation_mae=round(model["validation_mae"], 3),
        validation_days=model["validation_days"],
        validation_reference_mae=round(model["reference_mae"], 3),
        heating_below_c=model["heat"],
        hot_above_c=model["cool"],
        cold_usage_per_degree_c=round(model["weights"][1], 5),
        hot_usage_per_degree_c=round(model["weights"][2], 5),
    )
    cold, hot = model["weights"][1:3]
    attrs["weather_response"] = (
        "Cold and hot days"
        if cold and hot
        else "Cold days"
        if cold
        else "Hot days"
        if hot
        else "No clear temperature effect"
    )
    attrs["validation_signal"] = (
        "Limited"
        if model["days"] < 90
        else "Improved"
        if model["validation_mae"] < model["reference_mae"]
        else "No improvement"
    )
    if not tariffs and pricing_mode(settings) != "simple":
        return {**attrs, "status": "Missing rates"}
    attrs.update(projection(settings, tariffs, zone, today, usage, history, outlook, rows, model))
    journal = state.setdefault("bills", {})
    if attrs.get("bill") is not None:
        first, end = period(tariffs, today)
        journal.setdefault(
            str(today), {"first": str(first), "end": str(end), "shadow": attrs["bill"], "standard": standard}
        )
    attrs.update(score_bills(journal, settings, tariffs, zone, usage, today))
    return attrs


def forecast_store(hass, entry):
    return Store(hass, 1, f"{DOMAIN}.forecast.{entry.entry_id}", private=True, atomic_writes=True)


class Forecast:
    """Run off the polling path. A failed forecast cannot interrupt imports."""

    def __init__(self, importer):
        self.importer = importer
        self.hass = importer.hass
        self.entry = importer.entry
        self.settings = importer.settings
        self.store = forecast_store(self.hass, self.entry)
        self.lock = asyncio.Lock()
        self.result = {}
        self.zone = importer.costs.zone if importer.costs else ZoneInfo(self.hass.config.time_zone)

    async def start(self):
        @callback
        def schedule_tick(now):
            if not self.lock.locked():
                self.entry.async_create_background_task(self.hass, self.tick(now), f"{DOMAIN} weather forecast")

        self.entry.async_on_unload(async_track_time_interval(self.hass, schedule_tick, HOUR))
        self.entry.async_on_unload(self.stop)
        await self.tick(None)

    @callback
    def stop(self):
        self.result = {}
        async_dispatcher_send(self.hass, SIGNAL)

    async def tick(self, now):
        try:
            await self.refresh()
        except Exception as exc:  # Weather and recorder outages must stay isolated.
            LOGGER.warning("Weather forecast failed for %s (%s)", self.settings["utility"], type(exc).__name__)
            self.result = {"status": "Refresh failed"}
            async_dispatcher_send(self.hass, SIGNAL)

    async def refresh(self, action=None):
        async with self.lock:
            now = dt_util.utcnow().astimezone(self.zone)
            options = self.settings["forecast"]
            state = await self.store.async_load() or {}
            identity = [
                self.importer.statistic_id,
                self.settings["base_url"],
                str(self.zone),
                {k: v for k, v in options.items() if k != "mode"},
                pricing_mode(self.settings),
            ]
            if state.get("identity") != identity or action == "reset":
                state = {"identity": identity}
            if action == "rollback" and not state.get("previous"):
                raise ServiceValidationError("No previous compatible model is available yet")
            await refresh_weather(self.importer, state, self.zone, now)
            start = day_start(now.date() - max(430, options["window"]) * DAY, self.zone)
            rows = await self.importer._rows(get_instance(self.hass), start, now, {"state"})
            usage = {
                hour: r["state"]
                for r in rows
                if r.get("state") is not None
                and isfinite(r["state"])
                and (hour := dt_util.utc_from_timestamp(r["start"])) + HOUR <= now
            }
            costs = self.importer.costs
            result = await self.hass.async_add_executor_job(
                evaluate,
                self.settings,
                costs.tariffs if costs else None,
                costs.projected_billing if costs else None,
                self.zone,
                now.date(),
                usage,
                state,
                action,
            )
            await self.store.async_save(state)
            self.result = result
            async_dispatcher_send(self.hass, SIGNAL)


def combined(items):
    if len(items) != 3 or {k for k, _ in items} != set(UTILITIES):
        return {}
    results = dict(items)
    if any(r.get("bill") is None for r in results.values()):
        return {}
    if len({(r["as_of"], r["period_start"], r["period_end"]) for r in results.values()}) != 1:
        return {}
    first = results["electric"]
    result = {k: first[k] for k in ("as_of", "period_start", "period_end")}
    for key in ("bill", "low", "high"):
        result[key] = round(sum(r[key] for r in results.values()), 2)
    result.update({u: r["bill"] for u, r in results.items()})
    through = [r["forecast_through"] for r in results.values()]
    result["forecast_through"] = min(through) if all(through) else None
    result["weather_issues"] = sorted({issue for row in results.values() for issue in row.get("weather_issues", [])})
    result["gas_rate_assumed_from"] = results["gas"].get("gas_rate_assumed_from")
    return result


class ForecastSensor(SensorEntity):
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:chart-timeline-variant-shimmer"

    def __init__(self, forecast, total=False):
        self.forecast = forecast
        self.total = total
        label = "Total" if total else forecast.settings["utility"].title()
        self._attr_name = f"Sensus Analytics {label} Weather Forecast"
        self._attr_unique_id = f"{DOMAIN}_{forecast.entry.entry_id}_forecast_{label.lower()}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, forecast.entry.entry_id)})
        self._attr_native_unit_of_measurement = forecast.hass.config.currency

    async def async_added_to_hass(self):
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL, self.async_write_ha_state))

    @property
    def extra_state_attributes(self):
        if not self.total:
            return self.forecast.result
        own = self.forecast.settings
        items = []
        for entry in self.hass.config_entries.async_loaded_entries(DOMAIN):
            importer = entry.runtime_data.statistics
            other = importer.settings
            if (
                other["base_url"] == own["base_url"]
                and str(other["account_number"]) == str(own["account_number"])
                and pricing_mode(other) == pricing_mode(own)
            ):
                items.append((other["utility"], importer.forecast.result if importer.forecast else {}))
        return combined(items)

    @property
    def native_value(self):
        return self.extra_state_attributes.get("bill")
