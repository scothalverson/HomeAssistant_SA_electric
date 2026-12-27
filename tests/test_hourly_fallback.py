"""Empty Sensus meter widgets must not interrupt verified hourly data."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from conftest import entry
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.sensus_analytics_electric import coordinator
from custom_components.sensus_analytics_electric.api import AuthenticationError, SensusAnalyticsApiClient
from custom_components.sensus_analytics_electric.health import DataHealthCoordinator
from custom_components.sensus_analytics_electric.sensor import SensusSensor
from custom_components.sensus_analytics_electric.statistics import hourly_usage

MIDNIGHT = datetime(2026, 12, 25, 7, tzinfo=UTC)
EMPTY = {
    "operationSuccess": True,
    "widgetList": [{"data": {"accountNumber": "account", "devices": [], "nodata": True, "error": ["error"]}}],
}


def make_meter(hass, monkeypatch, utility="electric"):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return (MIDNIGHT + timedelta(hours=5, minutes=10)).astimezone(tz)

    monkeypatch.setattr(coordinator, "datetime", Clock)
    config = entry(
        hass,
        data={
            "utility": utility,
            "base_url": "https://example.test/",
            "account_number": "account",
            "meter_number": "meter",
            "data_alerts": False,
        },
    )
    client = SensusAnalyticsApiClient(None, config.data)
    client.request = AsyncMock()
    return coordinator.SensusAnalyticsDataUpdateCoordinator(hass, config, client), config


def hours(day, values, unit="KWH", meter="meter"):
    labels = [unit, "INCHES", "FAHRENHEIT"] if unit == "GAL" else [unit, "FAHRENHEIT"]
    rows = [[(day + timedelta(hours=i)).timestamp() * 1000, v, 0, 45] for i, v in enumerate(values)]
    return {"operationSuccess": True, "data": {"deviceId": meter, "usage": [labels, *rows]}}


@pytest.mark.parametrize(("utility", "unit"), [("electric", "KWH"), ("gas", "CCF"), ("water", "GAL")])
async def test_empty_summary_imports_verified_hours_then_recovers(hass, monkeypatch, utility, unit):
    c, config = make_meter(hass, monkeypatch, utility)
    live = {
        "operationSuccess": True,
        "widgetList": [
            {
                "data": {
                    "devices": [
                        {
                            "meterId": "meter",
                            "dailyUsage": 9,
                            "usageUnit": unit,
                            "latestReadTime": MIDNIGHT.timestamp() * 1000,
                        }
                    ]
                }
            }
        ],
    }
    c.client.request.side_effect = [
        EMPTY,
        hours(MIDNIGHT - timedelta(days=1), [1] * 24, unit),
        hours(MIDNIGHT, [1, 0, 2, 0, 0, 30], unit),
        EMPTY,
        live,
    ]
    c.data = await c._async_update_data()
    assert len(hourly_usage(c.data["hourly_usage_data"], c.settings)) == 24
    if utility == "water":
        assert "provisional_usage_data" not in c.data
    else:
        assert len(c.data["provisional_usage_data"]) == 3
    assert SensusSensor(c, config, "daily_usage").native_value == 3
    for key in ("meter_odometer", "latest_meter_read", "last_read", "billing_usage"):
        assert SensusSensor(c, config, key).native_value is None
    importer = AsyncMock()
    importer.async_maintain.return_value = {}
    importer.costs = None
    health = DataHealthCoordinator(hass, config, c, importer)
    assert (await health._async_update_data())["status"] == "hourly_only"
    assert await c._async_update_data() == c.data
    assert c.client.request.await_count == 4
    c.data = await c._async_update_data()
    assert "hourly_only" not in c.data
    assert SensusSensor(c, config, "daily_usage").native_value == 9
    assert SensusSensor(c, config, "latest_meter_read").native_value == MIDNIGHT
    assert not (await health._async_update_data())["hourly_only"]


@pytest.mark.parametrize(
    "response",
    [
        {"operationSuccess": True, "widgetList": [{"data": {"devices": [{"meterId": "a"}, {"meterId": "b"}]}}]},
        {"operationSuccess": True, "widgetList": [{"data": {"accountNumber": "other", "nodata": True, "devices": []}}]},
        {"operationSuccess": False, "widgetList": EMPTY["widgetList"]},
    ],
)
async def test_unverified_summary_does_not_activate_fallback(hass, monkeypatch, response):
    c, _ = make_meter(hass, monkeypatch)
    c.client.request.return_value = response
    with pytest.raises(UpdateFailed, match="missing or ambiguous"):
        await c._async_update_data()
    c.client.request.assert_awaited_once()


@pytest.mark.parametrize(
    "missing",
    [
        hours(MIDNIGHT - timedelta(days=1), [3], meter="other"),
        hours(MIDNIGHT - timedelta(days=1), [3], meter=None),
        hours(MIDNIGHT - timedelta(days=3), [3]),
        {"operationSuccess": False},
    ],
)
async def test_fallback_rejects_wrong_meter_or_date_and_unpublished_zeros(hass, monkeypatch, missing):
    c, _ = make_meter(hass, monkeypatch)
    c.client.request.side_effect = [EMPTY, missing, hours(MIDNIGHT, [0] * 24)]
    with pytest.raises(UpdateFailed, match="no recent hourly data"):
        await c._async_update_data()


async def test_hourly_gap_does_not_invent_daily_total(hass, monkeypatch):
    c, _ = make_meter(hass, monkeypatch)
    c.client.request.side_effect = [EMPTY, hours(MIDNIGHT - timedelta(days=1), [1] * 24), hours(MIDNIGHT, [1, None, 2])]
    data = await c._async_update_data()
    assert len(data["provisional_usage_data"]) == 2
    assert "dailyUsage" not in data


async def test_authentication_failure_is_not_hidden(hass, monkeypatch):
    c, _ = make_meter(hass, monkeypatch)
    c.client.request.side_effect = [EMPTY, AuthenticationError()]
    with pytest.raises(ConfigEntryAuthFailed):
        await c._async_update_data()
