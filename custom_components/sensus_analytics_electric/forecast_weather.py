"""Daily highs and precipitation. No Sensus identifiers go to a weather service."""

import asyncio
from datetime import date, datetime
from math import isfinite
from time import monotonic
from urllib.parse import quote

import aiohttp
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SensusAnalyticsApiClientError
from .const import DOMAIN
from .coverage import day_start
from .forecast_model import DAY

FORECAST = "https://api.open-meteo.com/v1/forecast"
ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
ERRORS = (
    HomeAssistantError,
    SensusAnalyticsApiClientError,
    aiohttp.ClientError,
    TimeoutError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
)


def weather(high, rain, fahrenheit=False, inches=False):
    if high is None:
        return None
    high = float(high)
    if fahrenheit:
        high = (high - 32) / 1.8
    if not -90 <= high <= 65:
        return None
    rain = float(rain or 0) * (25.4 if inches else 1)
    return [round(high, 2), round(rain, 2) if isfinite(rain) and rain > 0 else 0]


async def open_meteo(hass, location, zone, first=None, last=None):
    params = {
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "timezone": str(zone),
        "daily": "temperature_2m_max,precipitation_sum",
    }
    if first:
        params.update(start_date=first.isoformat(), end_date=last.isoformat())
    else:
        params.update(past_days=12, forecast_days=16)
    # Identical requests from several meters share a response, including on first setup.
    lock, cache = hass.data.setdefault(f"{DOMAIN}_open_meteo", (asyncio.Lock(), {}))
    key = tuple(params.items())
    async with lock:
        for old in list(cache):
            if monotonic() - cache[old][0] > 3600:
                del cache[old]
        if key not in cache:
            async with async_get_clientsession(hass).get(
                ARCHIVE if first else FORECAST,
                params=params,
                timeout=aiohttp.ClientTimeout(total=30),
                allow_redirects=False,
            ) as response:
                response.raise_for_status()
                daily = (await response.json())["daily"]
            values = {}
            for stamp, high, rain in zip(
                daily["time"], daily["temperature_2m_max"], daily["precipitation_sum"], strict=True
            ):
                if wx := weather(high, rain):
                    values[date.fromisoformat(stamp).isoformat()] = wx
            if not values:
                raise ValueError("No forecast data")
            cache[key] = (monotonic(), values)
        return cache[key][1]


async def ha_daily(hass, entity):
    result = await hass.services.async_call(
        "weather", "get_forecasts", {"type": "daily"}, target={"entity_id": entity}, blocking=True, return_response=True
    )
    state = hass.states.get(entity)
    if not state or not result or not result.get(entity):
        return {}
    attrs = state.attributes
    values = {}
    for row in result[entity]["forecast"]:
        # Daily products commonly encode the nominal forecast date at midnight UTC.
        stamp = date.fromisoformat(row["datetime"][:10])
        if wx := weather(
            row.get("temperature"),
            row.get("precipitation"),
            attrs.get("temperature_unit") == "°F",
            attrs.get("precipitation_unit") == "in",
        ):
            values[stamp.isoformat()] = wx
    return values


async def portal_daily(client, settings, zone, first, end):
    account, meter = (quote(str(settings[k]), safe="") for k in ("account_number", "meter_number"))
    payload = await client.request(
        "GET",
        f"{settings['utility']}/usage/{account}/{meter}",
        params={
            "start": int(day_start(first, zone).timestamp() * 1000),
            "end": int(day_start(end, zone).timestamp() * 1000) - 1,
            "zoom": "month",
            "page": "null",
            "weather": "1",
        },
    )
    if str(payload["data"].get("deviceId")) != str(settings["meter_number"]):
        raise ValueError("Meter mismatch")
    values = {}
    for row in client.parse_hourly(payload):
        unit = str(row["temp_unit"]).upper()
        if unit not in ("F", "FAHRENHEIT", "C", "CELSIUS", "°C", "°F"):
            continue
        stamp = datetime.fromtimestamp(row["timestamp"] / 1000, zone).date()
        if first <= stamp < end and (
            wx := weather(row["temp"], row["rain"], "F" in unit, str(row["rain_unit"]).upper() in ("INCHES", "IN"))
        ):
            values[stamp.isoformat()] = wx
    return values


async def refresh_weather(importer, state, zone, now):
    """Store successful days independently. Retry failed requests on the next refresh."""
    options = importer.settings["forecast"]
    today = now.date()
    cache = state.setdefault("weather", {})
    if cache.get("day") == str(today) and now.timestamp() - cache.get("updated", 0) < 6 * 3600:
        return
    past = cache.setdefault("history", {})
    outlook = cache.setdefault("forecast", {})
    cutoff = today - max(366, options["window"]) * DAY
    archive_end = today - 7 * DAY
    issues = []
    if options["source"] == "open_meteo":
        cutoff = today - 1096 * DAY
        location = options["location"]
        start = max(cutoff, date.fromisoformat(cache.get("archive_end", str(cutoff))))
        if start <= archive_end:
            try:
                past.update(await open_meteo(importer.hass, location, zone, start, archive_end))
                cache["archive_end"] = str(archive_end + DAY)
            except ERRORS:
                issues.append("Archive unavailable")
        try:
            values = await open_meteo(importer.hass, location, zone)
            past.update({k: v for k, v in values.items() if k < str(today) and k > str(archive_end)})
            outlook = values
        except ERRORS:
            issues.append("Open-Meteo unavailable")
    else:
        if cache.get("portal_day") != str(today):
            end = today
            try:
                while end > cutoff:
                    first = max(cutoff, end - 28 * DAY)
                    chunk = await portal_daily(importer.entry.runtime_data.client, importer.settings, zone, first, end)
                    past.update(chunk)
                    if not chunk and not past:
                        raise ValueError("Sensus weather unavailable")
                    if not chunk or first.isoformat() <= cache.get("portal_day", ""):
                        break
                    end = first
                    await asyncio.sleep(0.25)
                cache["portal_day"] = str(today)
            except ERRORS:
                issues.append("Sensus weather unavailable")
        try:
            values = await ha_daily(importer.hass, options["entity"])
            if not values:
                raise ValueError("No daily forecast")
            outlook = values
        except ERRORS:
            issues.append("Daily weather entity unavailable")
    cache["day"] = str(today)
    cache["issues"] = issues
    cache["history"] = {k: v for k, v in past.items() if str(cutoff) <= k < str(today)}
    cache["forecast"] = {k: v for k, v in outlook.items() if k >= str(today)}
    cache["updated"] = now.timestamp() if not issues else 0
