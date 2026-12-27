"""Shadow mode must neither change meter data nor score a retrospective fit as live."""

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.exceptions import ServiceValidationError
from test_rate_flow import example, input_for, options

from custom_components.sensus_analytics_electric import forecast, forecast_weather
from custom_components.sensus_analytics_electric.api import SensusAnalyticsApiClient
from custom_components.sensus_analytics_electric.coverage import day_hours
from custom_components.sensus_analytics_electric.dpu import DpuTariffs
from custom_components.sensus_analytics_electric.forecast import Forecast, combined, evaluate
from custom_components.sensus_analytics_electric.forecast_billing import score_bills
from custom_components.sensus_analytics_electric.forecast_model import DAY, score_days, train
from custom_components.sensus_analytics_electric.forecast_weather import ha_daily, portal_daily, refresh_weather

ZONE = ZoneInfo("America/Denver")
TODAY = date(2026, 12, 26)
OPTIONS = {"window": 365, "cadence": 7, "source": "open_meteo", "location": {"latitude": 0, "longitude": 0}}
SETTINGS = {
    "base_url": "https://example.org/",
    "utility": "gas",
    "unit_type": "CCF",
    "forecast": OPTIONS,
    "pricing_mode": "dpu",
}


def sample(days=180):
    rows = []
    for i in range(days, 0, -1):
        t = i * 9 % 40
        rows.append((TODAY - i * DAY, [t, 0], 10 + 2 * max(0, 16 - t) + max(0, t - 24)))
    return rows


def history():
    rows = sample()
    return (
        {h: v / len(day_hours(d, ZONE)) for d, _, v in rows for h in day_hours(d, ZONE)},
        {
            "weather": {
                "issues": [],
                "history": {str(d): wx for d, wx, _ in rows},
                "forecast": {str(TODAY + DAY * i): [5, 0] for i in range(16)},
            }
        },
    )


def test_dual_source_and_overrides():
    rows = sample()
    assert train(rows[:27], {}) is None
    model = train(rows, {})
    assert model["heat"] == 16 and model["cool"] == 24
    assert model["weights"][1:3] == pytest.approx([2, 1], abs=0.15)
    manual = train(rows, {"heat": "off", "cool": "on", "cool_point": 22})
    assert manual["weights"][1] == 0 and manual["cool"] == 22
    flat = train([(d, wx, 10) for d, wx, _ in rows], {})
    assert flat["heat"] is None and flat["cool"] is None


def test_scores_freeze_both_horizons_and_rescore_corrections():
    journal = {}
    values = {1: [11, 8], 7: [20, 12]}
    assert score_days(journal, {}, TODAY, values)["shadow_error_1d_pct"] is None
    score_days(journal, {}, TODAY, {1: [4, 4], 7: [4, 4]})
    actual = {TODAY + DAY: 10, TODAY + 7 * DAY: 20}
    s = score_days(journal, actual, TODAY + 8 * DAY, values)
    assert (s["shadow_error_1d_pct"], s["recent_error_1d_pct"], s["shadow_error_7d_pct"]) == (10, 20, 0)
    assert score_days(journal, {TODAY + DAY: 11}, TODAY + 8 * DAY, values)["shadow_error_1d_pct"] == 0


def test_projection_keeps_closed_hours_and_published_rates_intact():
    usage, state = history()
    usage.pop(next(iter(day_hours(TODAY - 2 * DAY, ZONE))))
    tariffs = DpuTariffs({**example(), "meter_read_day": 25})
    before = usage.copy()
    result = evaluate(SETTINGS, tariffs, 125, ZONE, TODAY, usage, state)
    assert result["observed_hours"] == 24 and result["modeled_hours"] == 720
    assert result["training_days"] == 179
    assert result["low"] <= result["bill"] <= result["high"]
    assert result["forecast_days"] == 16 and result["seasonal_days"] == 14
    assert result["gas_rate_assumed_from"] == "2027-01-08"
    assert usage == before and tariffs.rate_on("gas", date(2027, 1, 8)) is None
    assert result["scored_cycles"] == result["scored_1d"] == 0
    old = state["model"]
    evaluate(SETTINGS, tariffs, 300, ZONE, TODAY + DAY, usage, state)
    assert state["model"] is old
    evaluate(SETTINGS, tariffs, 300, ZONE, TODAY + DAY, usage, state, "retrain")
    assert state["previous"] is old
    evaluate(SETTINGS, tariffs, 300, ZONE, TODAY + DAY, usage, state, "rollback")
    assert state["model"] is old
    assert state["bills"][str(TODAY)]["standard"] == 125


def test_bill_scores_wait_for_complete_dst_cycle():
    first = date(2026, 11, 1)
    today = date(2026, 12, 1)
    journal = {str(first): {"first": str(first), "end": str(today), "standard": 700, "shadow": 710}}
    settings = {"utility": "electric", "electric_commodity_price": 1}
    readings = {h: 1 for i in range(30) for h in day_hours(first + DAY * i, ZONE)}
    assert len(readings) == 721
    result = score_bills(journal, settings, None, ZONE, readings, today)
    assert result["standard_bill_mae"] == 21 and result["shadow_bill_mae"] == 11
    readings.popitem()
    assert score_bills(journal, settings, None, ZONE, readings, today)["scored_cycles"] == 0


def test_combination_rejects_mismatched_periods_and_missing_meters():
    value = dict(bill=20, low=15, high=25, period_start="a", period_end="b", as_of="c", forecast_through="d")
    items = [(u, value.copy()) for u in ("electric", "water", "gas")]
    assert combined(items)["bill"] == 60
    assert not combined(items[:2])
    assert not combined(items + [items[0]])
    items[0][1]["period_end"] = "x"
    assert not combined(items)


async def test_flow_explicit_consent_and_default_location(hass):
    flow = await options(hass)
    assert input_for(await flow.async_step_forecast()) == {"source": "off"}
    form = await flow.async_step_forecast({"source": "open_meteo"})
    data = input_for(form)
    assert data["location"] == {"latitude": hass.config.latitude, "longitude": hass.config.longitude}
    assert (await flow.async_step_model({**data, "exclude": "oops"}))["errors"]
    assert (await flow.async_step_model({**data, "heat_point": 25, "cool_point": 10}))["errors"]
    result = await flow.async_step_model(data)
    assert result["data"]["forecast"]["cadence"] == 7
    hass.states.async_set("weather.local", "sunny")
    form = await flow.async_step_forecast({"source": "ha"})
    data = input_for(form)
    assert "location" not in data and data["entity"] == "weather.local"


async def test_ha_daily_high_and_sensus_history(hass):
    hass.states.async_set("weather.local", "sunny", {"temperature_unit": "°F", "precipitation_unit": "in"})
    fake = SimpleNamespace(
        states=hass.states,
        services=SimpleNamespace(
            async_call=AsyncMock(
                return_value={
                    "weather.local": {
                        "forecast": [{"datetime": "2026-11-01T00:00:00Z", "temperature": 68, "precipitation": 1}]
                    }
                }
            )
        ),
    )
    assert await ha_daily(fake, "weather.local") == {"2026-11-01": [20, 25.4]}
    client = SensusAnalyticsApiClient(None, {"utility": "water"})
    stamp = int(datetime(2026, 11, 1, tzinfo=ZONE).timestamp() * 1000)
    client.request = AsyncMock(
        return_value={
            "operationSuccess": True,
            "data": {"deviceId": "m", "usage": [["GAL", "INCHES", "FAHRENHEIT"], [stamp, 101, 1, 68]]},
        }
    )
    wx = await portal_daily(
        client,
        {"utility": "water", "account_number": "a", "meter_number": "m"},
        ZONE,
        date(2026, 11, 1),
        date(2026, 11, 2),
    )
    assert wx == {"2026-11-01": [20, 25.4]}


async def test_api_failure_keeps_cached_days(hass, monkeypatch):
    importer = SimpleNamespace(hass=hass, settings=SETTINGS)
    _, state = history()
    before = json.dumps(state["weather"]["forecast"])
    mock = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(forecast_weather, "open_meteo", mock)
    await refresh_weather(importer, state, ZONE, datetime(2026, 12, 26, tzinfo=ZONE))
    assert mock.await_count == 2
    assert state["weather"]["issues"] and json.dumps(state["weather"]["forecast"]) == before


async def test_persistent_model_and_no_import_writes(hass, monkeypatch):
    usage, state = history()
    now = datetime(2026, 12, 26, 18, tzinfo=UTC)
    monkeypatch.setattr(forecast.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(forecast, "get_instance", lambda _: None)

    async def fake_weather(importer, storage, zone, now):
        storage["weather"] = state["weather"]

    monkeypatch.setattr(forecast, "refresh_weather", fake_weather)
    importer = SimpleNamespace(
        hass=hass,
        entry=SimpleNamespace(entry_id="meter"),
        statistic_id="demo",
        settings=SETTINGS,
        costs=SimpleNamespace(zone=ZONE, tariffs=DpuTariffs(example()), projected_billing=120),
        _rows=AsyncMock(return_value=[{"start": h.timestamp(), "state": v} for h, v in usage.items()]),
    )
    f = Forecast(importer)
    with pytest.raises(ServiceValidationError):
        await f.refresh("rollback")
    await f.refresh()
    saved = await Forecast(importer).store.async_load()
    assert saved["model"]["days"] == 180 and saved["bills"][str(TODAY)]["standard"] == 120
    assert "password" not in json.dumps(saved)
    assert f.result["mode"] == "shadow"
    importer.settings = {**SETTINGS, "forecast": {**OPTIONS, "mode": "primary"}}
    importer.costs.projected_billing = 250
    promoted = Forecast(importer)
    await promoted.refresh()
    assert promoted.result["mode"] == "primary"
    after = await Forecast(importer).store.async_load()
    for key in ("model", "daily", "bills"):
        assert after[key] == saved[key]


async def test_automatic_retraining_and_exclusions():
    usage, state = history()
    opts = {**OPTIONS, "since": str(TODAY - 60 * DAY), "exclude": [str(TODAY - 2 * DAY)]}
    settings = {**SETTINGS, "forecast": opts, "pricing_mode": "simple", "gas_commodity_fixed_price": 1}
    result = evaluate(settings, None, None, ZONE, TODAY, usage, state)
    assert result["training_days"] == 59 and result["bill"] > 0
    old = state["model"]
    evaluate(settings, None, None, ZONE, TODAY + 7 * DAY, usage, state)
    assert state["previous"] is old and state["model"]["trained"] == str(TODAY + 7 * DAY)
    opts["since"] = str(TODAY - 14 * DAY)
    assert evaluate(settings, None, None, ZONE, TODAY, usage, state)["status"] == "Learning"


async def test_open_meteo_requests_only_location_and_weather(hass, monkeypatch):
    calls = []

    class Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        async def json(self):
            return {
                "daily": {
                    "time": [str(TODAY + i * DAY) for i in range(16)],
                    "temperature_2m_max": [10] * 16,
                    "precipitation_sum": [0] * 16,
                }
            }

    def get(url, params, **kwargs):
        calls.append((url, params))
        return Response()

    monkeypatch.setattr(forecast_weather, "async_get_clientsession", lambda _: SimpleNamespace(get=get))
    for _ in range(3):
        results = await forecast_weather.open_meteo(hass, OPTIONS["location"], ZONE)
        assert len(results) == 16
    assert len(calls) == 1
    assert set(calls[0][1]) == {"latitude", "longitude", "timezone", "daily", "past_days", "forecast_days"}


def test_graph_crosses_read_date_without_changing_cycle_total():
    usage, state = history()
    profile = example()
    profile["meter_read_day"] = 31
    rates = DpuTariffs(profile)
    settings = {**SETTINGS, "utility": "electric", "unit_type": "kWh"}
    result = evaluate(settings, rates, None, ZONE, TODAY, usage, state)
    series = result["daily_forecast"]
    assert result["period_end"] == "2026-12-30"
    assert len(series) == 16 and series[-1]["date"] == "2027-01-10"
    assert series[0]["high_c"] == 5 and series[0]["cost"] > 0
    assert result["observed_hours"] + result["modeled_hours"] == 39 * 24
    rate = rates.cycle_rate("electric", TODAY)
    assert rate["service_fee"] and rate["demand"]
    changed = {**rate, "service_fee": rate["service_fee"] + 100, "demand": rate["demand"] + 3}
    rates.rates["electric"] = [(rates.start, changed)]
    other = evaluate(settings, rates, None, ZONE, TODAY, usage, state)
    assert other["bill"] > result["bill"] + 100
    assert other["daily_forecast"] == series


def test_primary_per_meter_falls_back_without_changing_standard():
    from custom_components.sensus_analytics_electric.sensor import bill_projection

    meters = []
    for u in ("gas", "electric", "water"):
        result = {
            "mode": "primary",
            "bill": 10,
            "as_of": str(TODAY),
            "period_start": "2026-12-25",
            "period_end": "2027-01-24",
        }
        meter = SimpleNamespace(
            importer=SimpleNamespace(forecast=SimpleNamespace(result=result)),
            billing_start=datetime(2026, 12, 25, tzinfo=ZONE),
            billing_end=datetime(2027, 1, 25, tzinfo=ZONE),
            projected_billing=12,
            utility=u,
        )
        meters.append(meter)
    assert bill_projection(meters, ZONE, TODAY) == {
        "projected_billing_cost": 30,
        "standard_projected_billing_cost": 36,
        "weather_projected_utilities": ["electric", "gas", "water"],
    }
    meters[0].importer.forecast.result["mode"] = "shadow"
    meters[1].importer.forecast.result["period_start"] = "2026-12-24"
    assert bill_projection(meters, ZONE, TODAY)["projected_billing_cost"] == 34
    meters[2].importer.forecast = None
    assert bill_projection(meters, ZONE, TODAY)["projected_billing_cost"] == 36
    assert all(m.projected_billing == 12 for m in meters)


async def test_shadow_default_and_primary_opt_in(hass):
    f = await options(hass)
    form = await f.async_step_forecast({"source": "open_meteo"})
    assert input_for(form)["mode"] == "shadow"
    result = await f.async_step_model(input_for(form, mode="primary"))
    assert result["data"]["forecast"]["mode"] == "primary"
