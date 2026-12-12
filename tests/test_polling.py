from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from conftest import entry

from custom_components.sensus_analytics_electric import coordinator as coordinator_module
from custom_components.sensus_analytics_electric.api import AuthenticationError, SensusAnalyticsApiClient
from custom_components.sensus_analytics_electric.coordinator import SensusAnalyticsDataUpdateCoordinator
from custom_components.sensus_analytics_electric.sensor import SensusSensor


async def test_portal_session_reused_and_expired_session_retried(monkeypatch):
    client = SensusAnalyticsApiClient(None, {"utility": "water"})
    login = AsyncMock()
    request = AsyncMock(side_effect=[{}, {}, AuthenticationError("expired"), {}, {}])
    monkeypatch.setattr(client, "async_authenticate", login)
    monkeypatch.setattr(client, "_async_request_json", request)
    for _ in range(4):
        assert await client.request("GET", "water/usage/meter") == {}
    assert login.await_count == 2
    assert request.await_count == 5


async def test_summary_polls_reuse_complete_hours_and_keep_previous_day_until_published(hass, monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 12, 10, 17, tzinfo=UTC)

        @classmethod
        def now(cls, tz):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(coordinator_module, "datetime", Clock)
    config = entry(
        hass,
        data={
            "base_url": "https://example.test/",
            "utility": "water",
            "account_number": "account",
            "meter_number": "meter",
            "unit_type": "gal",
        },
    )
    meter_time = datetime(2026, 12, 9, 12, tzinfo=UTC)
    summary = {"latestReadTime": meter_time.timestamp() * 1000}
    hour_zero = datetime(2026, 12, 9, 7, tzinfo=UTC)
    rows = [{"timestamp": (hour_zero + timedelta(hours=hour)).timestamp() * 1000, "usage": 0} for hour in range(24)]
    client = AsyncMock()
    client.async_get_data.side_effect = lambda **kwargs: summary.copy()
    client.async_get_hourly_data.side_effect = [rows, rows, []]
    coordinator = SensusAnalyticsDataUpdateCoordinator(hass, config, client)
    coordinator.data = await coordinator._async_update_data()
    assert SensusSensor(coordinator, config, "latest_meter_read").native_value == meter_time
    assert SensusSensor(coordinator, config, "hourly_data_date").native_value == hour_zero.date()
    Clock.current += timedelta(minutes=5)
    await coordinator._async_update_data()
    assert client.async_get_hourly_data.await_count == 1
    Clock.current += timedelta(hours=1)
    await coordinator._async_update_data()
    assert client.async_get_hourly_data.await_count == 2
    Clock.current += timedelta(days=1)
    data = await coordinator._async_update_data()
    assert client.async_get_data.await_count == 4
    assert client.async_get_hourly_data.await_count == 3
    assert data["hourly_usage_day"] == hour_zero.date()
    assert "provisional_usage_data" not in data


@pytest.mark.parametrize("utility", ["electric", "gas"])
async def test_same_day_poll_ignores_unpublished_and_open_hours(hass, monkeypatch, utility):
    class Clock(datetime):
        current = datetime(2026, 12, 12, 12, 17, tzinfo=UTC)

        @classmethod
        def now(cls, tz):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(coordinator_module, "datetime", Clock)
    config = entry(
        hass,
        data={
            "base_url": "https://example.test/",
            "utility": utility,
            "account_number": "account",
            "meter_number": "meter",
        },
    )
    midnight = datetime(2026, 12, 12, 7, tzinfo=UTC)
    readings = [0, 1, 1, 0, 0, 5, 6]
    rows = [
        {"timestamp": (midnight + timedelta(hours=hour)).timestamp() * 1000, "usage": value}
        for hour, value in enumerate(readings)
    ]
    summary = {"latestReadTime": rows[2]["timestamp"]}
    client = AsyncMock()
    client.async_get_data.side_effect = lambda **kwargs: summary.copy()
    client.async_get_hourly_data.side_effect = [[], rows, [], [], [], rows, []]
    coordinator = SensusAnalyticsDataUpdateCoordinator(hass, config, client)
    data = await coordinator._async_update_data()
    assert data["provisional_usage_data"] == rows[:3]
    Clock.current += timedelta(minutes=5)
    assert (await coordinator._async_update_data())["provisional_usage_data"] == rows[:3]
    assert client.async_get_hourly_data.await_count == 2
    Clock.current += timedelta(minutes=10)
    assert (await coordinator._async_update_data())["provisional_usage_data"] == rows[:3]
    summary["latestReadTime"] = rows[4]["timestamp"]
    Clock.current += timedelta(minutes=15)
    assert (await coordinator._async_update_data())["provisional_usage_data"] == rows[:4]
    Clock.current = midnight + timedelta(days=1)
    assert (await coordinator._async_update_data())["provisional_usage_data"] == []
