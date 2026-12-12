from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import entry

from custom_components.sensus_analytics_electric.api import SensusAnalyticsApiClientError
from custom_components.sensus_analytics_electric.statistics import StatisticsImporter


def row(day, value):
    return {
        "timestamp": datetime(2026, 12, day, 12, tzinfo=UTC).timestamp() * 1000,
        "usage": value,
        "usage_unit": "KWH",
    }


@pytest.mark.asyncio
async def test_statistics_corrections_keep_prior_sum_and_repeat_is_noop(hass, monkeypatch):
    from custom_components.sensus_analytics_electric import statistics as module

    config = entry(
        hass,
        data={
            "utility": "electric",
            "base_url": "https://example.test/",
            "account_number": "account",
            "meter_number": "meter",
            "unit_type": "kWh",
        },
    )
    config.runtime_data = SimpleNamespace(coordinator=SimpleNamespace(data={"hourly_usage_data": [row(10, 3)]}))
    importer = StatisticsImporter(hass, config)
    recorder = SimpleNamespace(
        async_add_executor_job=AsyncMock(
            side_effect=[
                {importer.statistic_id: [{"start": datetime(2026, 12, 10, 12, tzinfo=UTC).timestamp(), "sum": 103}]},
                {},
                {importer.statistic_id: [{"start": datetime(2026, 12, 6, 11, tzinfo=UTC).timestamp(), "sum": 100}]},
                {importer.statistic_id: [{"start": datetime(2026, 12, 10, 13, tzinfo=UTC).timestamp(), "state": 4}]},
            ]
        ),
        async_block_till_done=AsyncMock(),
    )
    monkeypatch.setattr(module, "get_instance", lambda hass: recorder)
    write = MagicMock()
    monkeypatch.setattr(module, "async_add_external_statistics", write)
    assert await importer.async_import() == 2
    assert [sample["sum"] for sample in write.call_args.args[2]] == [103, 107]
    assert await importer.async_import() == 0
    assert write.call_count == 1


@pytest.mark.asyncio
async def test_failed_history_fetch_writes_no_partial_range(hass, monkeypatch):
    from custom_components.sensus_analytics_electric import statistics as module

    config = entry(
        hass,
        data={
            "utility": "electric",
            "base_url": "https://example.test/",
            "account_number": "account",
            "meter_number": "meter",
            "unit_type": "kWh",
        },
    )
    config.runtime_data = SimpleNamespace(
        coordinator=SimpleNamespace(data={"hourly_usage_data": [row(10, 3)]}),
        client=SimpleNamespace(
            async_get_hourly_data=AsyncMock(side_effect=SensusAnalyticsApiClientError("unavailable"))
        ),
    )
    importer = StatisticsImporter(hass, config)
    monkeypatch.setattr(
        module, "get_instance", lambda hass: SimpleNamespace(async_add_executor_job=AsyncMock(return_value={}))
    )
    write = MagicMock()
    monkeypatch.setattr(module, "async_add_external_statistics", write)
    assert await importer.async_import() == 0
    write.assert_not_called()
    assert importer.fingerprint is None


@pytest.mark.asyncio
async def test_migrated_water_keeps_statistic_identity(hass):
    config = entry(
        hass,
        data={
            "utility": "water",
            "base_url": "https://example.test/",
            "account_number": "account",
            "meter_number": "water",
            "unit_type": "gal",
            "legacy_entry_id": "original",
        },
    )
    importer = StatisticsImporter(hass, config)
    assert importer.statistic_id == "sensus_analytics:account_water_water_gal"
