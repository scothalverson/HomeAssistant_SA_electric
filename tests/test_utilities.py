from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from conftest import entry
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.sensus_analytics_electric.api import (
    AuthenticationError,
    SensusAnalyticsApiClient,
    SensusAnalyticsApiClientError,
)
from custom_components.sensus_analytics_electric.config_flow import meter_identity, settings_legacy
from custom_components.sensus_analytics_electric.data import settings
from custom_components.sensus_analytics_electric.migration import async_migrate_legacy
from custom_components.sensus_analytics_electric.sensor import SensusSensor, unique_id
from custom_components.sensus_analytics_electric.statistics import hourly_usage
from custom_components.sensus_analytics_electric.units import convert_usage, estimate_cost


@pytest.mark.parametrize(
    "value,source,target,expected",
    [
        (1000, "KWH", "MWh", 1),
        (1, "MWH", "kWh", 1000),
        (1, "CCF", "gal", 748.051948051948),
        (748.051948051948, "GAL", "CCF", 1),
        (1, "CCF", "therm", 0.82),
        (0.82, "therm", "CCF", 1),
        (None, "KWH", "kWh", None),
        (1, "unknown", "gal", None),
        (float("nan"), "KWH", "kWh", None),
        (1, "KWH", "gal", None),
    ],
)
def test_conversion(value, source, target, expected):
    result = convert_usage(value, source, target, 0.82)
    assert result is None if expected is None else result == pytest.approx(expected)


def test_tariffs_and_zero_rates():
    assert (
        estimate_cost(737.7, "electric", {"electric_commodity_price": 0.1463, "electric_service_fee": 17.6}, True)
        == 125.53
    )
    assert (
        estimate_cost(
            146,
            "gas",
            {"gas_commodity_fixed_price": 0.11, "gas_commodity_variable_price": 1, "gas_service_fee": 13},
            True,
        )
        == 175.06
    )
    water = {
        "tier1_gallons": 100,
        "tier1_price": 1,
        "tier2_gallons": 200,
        "tier2_price": 2,
        "tier3_price": 3,
        "service_fee": 15,
    }
    assert estimate_cost(350, "water", water, True) == 665
    assert estimate_cost(5, "electric", {}) == 0
    assert estimate_cost(-10, "electric", {"electric_solar_credit_price": 0.09}) == -0.9
    assert estimate_cost(None, "gas", {}) is None


@pytest.mark.parametrize(
    "utility,units,row,temp,rain",
    [
        ("electric", ["KWH", "FAHRENHEIT", "KWH"], [1000, 2.5, 44, None], 44, None),
        ("gas", ["CCF", "FAHRENHEIT"], [1000, 0.2, 44], 44, None),
        ("water", ["GAL", "INCHES", "FAHRENHEIT"], [1000, 7, 0.1, 44], 44, 0.1),
    ],
)
def test_hourly_weather_columns(utility, units, row, temp, rain):
    client = SensusAnalyticsApiClient(None, {"utility": utility})
    result = client.parse_hourly({"operationSuccess": True, "data": {"usage": [units, row]}})
    assert result[0]["temp"] == temp
    assert result[0]["rain"] == rain
    assert result[0]["usage"] == row[1]
    with pytest.raises(SensusAnalyticsApiClientError):
        client.parse_hourly({"operationSuccess": False})


def test_legacy_settings_options_and_identifiers():
    raw = SimpleNamespace(
        domain="sensus_analytics_gas",
        data={
            "base_url": "https://example.test",
            "gas_meter_number": "gas123",
            "gas_unit_type": "Therm",
            "gas_heat_content_factor": 0.82,
            "username": "user",
            "account_number": "account",
        },
        options={"gas_commodity_variable_price": 1.1},
    )
    result = settings_legacy(raw)
    assert result["unit_type"] == "therm"
    assert result["meter_number"] == "gas123"
    assert result["gas_commodity_variable_price"] == 1.1
    other = {**result, "utility": "water"}
    assert meter_identity(result) != meter_identity(other)


@pytest.mark.asyncio
async def test_sensors_preserve_electric_ids_and_convert_without_rounding(hass):
    config = entry(
        hass, data={"base_url": "https://example.test", "electric_meter_number": "123", "electric_unit_type": "MWh"}
    )
    data = settings(config)
    coordinator = SimpleNamespace(
        hass=hass, settings=data, data={"dailyUsage": 1500.123, "usageUnit": "KWH"}, last_update_success=True
    )
    sensor = SensusSensor(coordinator, config, "daily_usage")
    assert sensor.unique_id == f"sensus_analytics_electric_{config.entry_id}_daily_usage"
    assert sensor.native_value == 1.500123
    assert sensor.native_unit_of_measurement == "MWh"
    assert sensor.device_class == SensorDeviceClass.ENERGY


@pytest.mark.asyncio
async def test_registry_migration_preserves_entity_ids_and_customizations(hass, monkeypatch):
    source = entry(hass, "sensus_analytics_gas")
    target = entry(hass, data={"legacy_entry_id": source.entry_id})
    dr.async_setup(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=source.entry_id, identifiers={(source.domain, source.entry_id)}, name="Gas meter"
    )
    original = registry.async_get_or_create(
        "sensor",
        source.domain,
        "sensus_analytics_gas_old_daily_usage",
        config_entry=source,
        device_id=device.id,
        suggested_object_id="my_gas_usage",
    )
    registry.async_update_entity(original.entity_id, name="Custom gas name")
    disable = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_set_disabled_by", disable)
    await async_migrate_legacy(hass, target)
    migrated = registry.async_get(original.entity_id)
    assert migrated.entity_id == "sensor.my_gas_usage"
    assert migrated.name == "Custom gas name"
    assert migrated.platform == "sensus_analytics_electric"
    assert migrated.config_entry_id == target.entry_id
    assert unique_id(target, "daily_usage") == original.unique_id
    assert devices.async_get(device.id).config_entry_id == target.entry_id
    assert migrated.device_id == device.id
    assert target.data["legacy_migrated"] is True
    await async_migrate_legacy(hass, target)
    assert disable.await_count == 1


def test_hourly_statistics_preserve_dst_and_skip_missing():
    tz = ZoneInfo("America/Denver")
    first = datetime(2026, 11, 1, 1, tzinfo=tz, fold=0)
    second = datetime(2026, 11, 1, 1, tzinfo=tz, fold=1)
    rows = [{"timestamp": d.timestamp() * 1000, "usage": 1, "usage_unit": "KWH"} for d in (first, second)]
    rows.append({"timestamp": second.timestamp() * 1000 + 3600000, "usage": None, "usage_unit": "KWH"})
    assert len(hourly_usage(rows, {"unit_type": "kWh"})) == 2
    with pytest.raises(SensusAnalyticsApiClientError):
        hourly_usage(rows, {"unit_type": "gal"})


@pytest.mark.asyncio
async def test_migration_rolls_back_and_can_resume(hass, monkeypatch):
    from custom_components.sensus_analytics_electric.migration import async_restore_legacy

    source = entry(hass, "sensus_analytics")
    target = entry(hass, data={"legacy_entry_id": source.entry_id})
    dr.async_setup(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(config_entry_id=source.entry_id, identifiers={(source.domain, "water")})
    original = registry.async_get_or_create(
        "sensor", source.domain, "original_water_daily_usage", config_entry=source, device_id=device.id
    )
    disable = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_set_disabled_by", disable)
    monkeypatch.setattr(hass.config_entries, "async_unload", AsyncMock(return_value=True))
    move = devices.async_update_device
    monkeypatch.setattr(
        devices,
        "async_update_device",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("simulated interruption")),
    )
    with pytest.raises(RuntimeError):
        await async_migrate_legacy(hass, target)
    assert registry.async_get(original.entity_id).device_id is None
    monkeypatch.setattr(devices, "async_update_device", move)
    await async_migrate_legacy(hass, target)
    assert registry.async_get(original.entity_id).device_id == device.id
    await async_restore_legacy(hass, target)
    restored = registry.async_get(original.entity_id)
    assert restored.platform == source.domain
    assert restored.config_entry_id == source.entry_id
    assert restored.device_id == device.id
    assert devices.async_get(device.id).config_entry_id == source.entry_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,location,expected",
    [
        (302, "/home", None),
        (302, "/login?error", AuthenticationError),
        (302, "/#/failed", AuthenticationError),
        (200, "", AuthenticationError),
        (503, "", SensusAnalyticsApiClientError),
    ],
)
async def test_authentication_distinguishes_redirects(status, location, expected):
    from unittest.mock import MagicMock

    response = SimpleNamespace(status=status, headers={"Location": location})
    session = MagicMock()
    session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    client = SensusAnalyticsApiClient(
        session,
        {"utility": "electric", "base_url": "https://example.test/portal/", "username": "test", "password": "test"},
    )
    if expected:
        with pytest.raises(expected):
            await client.async_authenticate()
    else:
        await client.async_authenticate()
    assert session.post.call_args.args[0] == "https://example.test/portal/j_spring_security_check"


@pytest.mark.asyncio
@pytest.mark.parametrize("utility", ["electric", "gas", "water"])
async def test_every_sensor_can_prepare_for_home_assistant(hass, utility):
    from custom_components.sensus_analytics_electric.sensor import FIELDS

    dr.async_setup(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    config = entry(
        hass,
        data={
            "utility": utility,
            "base_url": "https://example.test/",
            "meter_number": "meter",
            "unit_type": {"electric": "kWh", "gas": "CCF", "water": "gal"}[utility],
        },
    )
    data = settings(config)
    coordinator = SimpleNamespace(
        hass=hass,
        settings=data,
        data={"usageUnit": {"electric": "KWH", "gas": "CCF", "water": "GAL"}[utility]},
        last_update_success=True,
    )
    for key in FIELDS:
        if key == "last_hour_rainfall" and utility != "water":
            continue
        sensor = SensusSensor(coordinator, config, key)
        sensor.hass = hass
        sensor.platform = SimpleNamespace(domain="sensor", platform_name="sensus_analytics_electric")
        await sensor.async_prepare_to_add_to_hass()
        assert sensor.native_value is None or key == "usage_unit"
        assert sensor.device_class is None or isinstance(sensor.device_class, str)
