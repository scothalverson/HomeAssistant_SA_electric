from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.sensor import SensorDeviceClass

from custom_components.sensus_analytics_electric import dpu as dpu_module
from custom_components.sensus_analytics_electric.dpu import (
    ZONE,
    DpuCostImporter,
    DpuTariffs,
    HourCharges,
    cycle_start,
    demand_summary,
    next_cycle_start,
    project_billing_cost,
    recent_costs,
)
from custom_components.sensus_analytics_electric.sensor import DEMAND_SENSORS, SensusBillingTotal, SensusDemandSensor


@pytest.fixture
def tariffs():
    return DpuTariffs(
        {
            "start_date": "2026-11-25",
            "meter_read_day": 22,
            "actual_read_dates": ["2026-11-25"],
            "electric": {
                "on_peak": 0.197,
                "off_peak": 0.11,
                "demand": 1,
                "service_fee": 22.50,
                "tax": 0.076875,
            },
            "gas": {
                "service_fee": 15.53,
                "elevation_factor": 0.78,
                "tax": 0.076875,
                "rates": [
                    {"start": "2026-11-08", "price": 0.60, "heat_content": 1.0179},
                    {"start": "2026-12-08", "price": 0.76, "heat_content": 1.0069},
                ],
                "rates_end": "2027-01-08",
            },
            "water": {
                "tax": 0.05,
                "rates": [{"start": "2026-10-01", "service_fee": 18.03, "flat": 8.13, "peak": [8.13, 8.94, 9.84]}],
            },
        }
    )


def hour(month, day, hour, year=2026):
    return datetime(year, month, day, hour, tzinfo=ZONE)


def test_electric_tou_boundaries_and_highest_hour_in_each_billing_period(tariffs):
    readings = {hour(12, 12, 16): 2, hour(12, 12, 17): 3, hour(12, 12, 22): 1, hour(12, 12, 23): 4}
    _, daily, billing, fixed = tariffs.calculate("electric", "kWh", readings, date(2026, 12, 12))
    assert daily == pytest.approx((6 * 0.11 + 4 * 0.197) * 1.076875)
    assert fixed == pytest.approx((22.50 + 4) * 1.076875)
    assert billing == pytest.approx(daily + fixed)
    readings[hour(12, 22, 0)] = 1
    _, daily, billing, _ = tariffs.calculate("electric", "kWh", readings, date(2026, 12, 22))
    assert daily == pytest.approx(0.11 * 1.076875)
    assert billing == pytest.approx((22.50 + 1 + 0.11) * 1.076875)
    assert cycle_start(date(2026, 11, 24), tariffs.read_day, tariffs.overrides) == date(2026, 10, 22)


def test_demand_ties_units_boundaries_and_net_export(tariffs):
    start, end = hour(11, 25, 0), hour(12, 22, 0)
    readings = {hour(11, 24, 23): 0.09, end: 0.1}
    assert demand_summary(readings, "MWh", start, end, tariffs.electric) is None
    readings[start] = -0.001
    zero = demand_summary(readings, "MWh", start, end, tariffs.electric)
    assert zero.peak_kw == zero.headroom_kw == zero.charge == 0
    readings.update({hour(12, 3, 18): 0.005, hour(12, 1, 2): 0.005})
    demand = demand_summary(readings, "MWh", start, end, tariffs.electric)
    assert demand.peak_hour == hour(12, 1, 2)
    assert demand.latest_hour == hour(12, 3, 18)
    assert demand.peak_kw == demand.charge == 5
    assert demand.headroom_kw == 0


async def test_demand_sensors_use_completed_hours_and_reset_after_corrections(hass, monkeypatch, tariffs):
    class Clock(datetime):
        current = hour(12, 12, 15)

        @classmethod
        def now(cls, tz):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(dpu_module, "datetime", Clock)
    monkeypatch.setattr(dpu_module, "async_add_external_statistics", lambda *args: None)
    rows = [
        {"start": hour(11, 22, 0).timestamp(), "state": 20},
        {"start": hour(11, 29, 12).timestamp(), "state": 4.392},
        {"start": hour(12, 12, 12).timestamp(), "state": 1.7},
        {"start": hour(12, 12, 15).timestamp(), "state": 9},
    ]
    entry = SimpleNamespace(entry_id="electric-entry", data={})
    importer = SimpleNamespace(
        settings={"utility": "electric", "unit_type": "kWh", "account_number": "account"},
        entry=entry,
        hass=hass,
        statistic_id="test:electric",
        source="test",
        _rows=AsyncMock(return_value=rows),
    )
    entry.runtime_data = SimpleNamespace(statistics=importer)
    importer.costs = DpuCostImporter(importer, tariffs)
    recorder = AsyncMock()
    sensors = {desc.key: SensusDemandSensor(SimpleNamespace(), entry, desc) for desc in DEMAND_SENSORS}
    assert len({s.unique_id for s in sensors.values()}) == 4
    assert all(s.native_value is None for s in sensors.values())
    await importer.costs.async_refresh(recorder, True)
    assert sensors["peak_demand"].native_unit_of_measurement == "kW"
    assert sensors["peak_demand"].native_value == 4.392
    assert sensors["peak_demand_time"].device_class == SensorDeviceClass.TIMESTAMP
    assert sensors["peak_demand_time"].native_value == hour(11, 29, 12)
    assert sensors["demand_charge"].native_value == 4.39
    assert sensors["demand_charge"].extra_state_attributes["charge_with_tax"] == 4.73
    assert sensors["demand_headroom"].native_value == 2.692
    attrs = sensors["demand_headroom"].extra_state_attributes
    assert attrs["billing_period_start"] == "2026-11-25"
    assert attrs["latest_hour_kw"] == 1.7
    assert datetime.fromisoformat(attrs["latest_hour_end"]) == hour(12, 12, 13)
    rows[1]["state"] = 1
    await importer.costs.async_refresh(recorder, True)
    assert sensors["peak_demand"].native_value == 1.7
    assert sensors["demand_headroom"].native_value == 0
    Clock.current = hour(12, 22, 0)
    await importer.costs.async_refresh(recorder, False)
    assert all(s.native_value is None and not s.extra_state_attributes for s in sensors.values())


def test_gas_uses_effective_rate_and_its_heat_factor_within_a_bill(tariffs):
    readings = {hour(12, 7, 23): 2, hour(12, 8, 0): 2, hour(12, 8, 1): 1}
    _, daily, billing, _ = tariffs.calculate("gas", "CCF", readings, date(2026, 12, 8))
    assert daily == pytest.approx(2 * 0.76 * 1.076875)
    assert billing == pytest.approx((15.53 + 2 * 0.60 + 2 * 0.76) * 1.076875)
    expired = hour(1, 8, 0, year=2027)
    readings[expired] = 2
    costs, daily, billing, _ = tariffs.calculate("gas", "CCF", readings, expired.date())
    assert expired not in costs
    assert daily is None and billing is None


def test_water_rates_are_flat_in_winter_and_marginal_above_each_summer_threshold(tariffs):
    for month, year, commodity in [(12, 2026, 16 * 8.13), (5, 2027, 9 * 8.13 + 6 * 8.94 + 9.84)]:
        readings = {hour(month, 22, 0, year): 8500, hour(month, 23, 0, year): 7500}
        _, daily, billing, _ = tariffs.calculate("water", "gal", readings, date(year, month, 23))
        assert daily == pytest.approx((commodity - 8.5 * 8.13) * 1.05)
        assert billing == pytest.approx((18.03 + commodity) * 1.05)


def test_combined_bill_requires_three_matching_meter_periods(monkeypatch):
    reset = hour(11, 25, 0)
    end = hour(12, 22, 0)
    meters = [
        SimpleNamespace(
            utility=utility,
            billing=billing,
            billing_start=reset,
            billing_end=end,
            projected_billing=150,
            recent_costs={"last_week": {"cost": 5}},
        )
        for utility, billing in [("electric", 141.044), ("gas", 98.654), ("water", 36.864)]
    ]
    entries = [
        SimpleNamespace(
            runtime_data=SimpleNamespace(
                statistics=SimpleNamespace(settings={"account_number": "account"}, costs=meter)
            )
        )
        for meter in meters
    ]
    entry = SimpleNamespace(entry_id="electric-entry", data={})
    coordinator = SimpleNamespace(settings={"account_number": "account"})
    entity = SensusBillingTotal(coordinator, entry)
    entity.hass = SimpleNamespace(config_entries=SimpleNamespace(async_loaded_entries=lambda domain: entries))
    assert entity.native_value == 276.55
    assert entity.last_reset == reset
    assert entity.extra_state_attributes["billing_period_start"] == "2026-11-25"
    assert entity.extra_state_attributes["projected_billing_cost"] == 450
    monkeypatch.setattr(meters[1], "billing_start", hour(12, 22, 0))
    assert entity.native_value is None
    assert entity.last_reset is None
    assert entity.extra_state_attributes["recent_costs"]["gas"] == {"last_week": {"cost": 5}}


def test_recent_costs_counts_both_repeated_hours_and_distinguishes_zero_from_missing():
    first = hour(11, 1, 1).astimezone(UTC)
    second = hour(11, 1, 1).replace(fold=1).astimezone(UTC)
    today = date(2026, 11, 2)
    zero = HourCharges(0, 0, 0)
    assert recent_costs({first: zero, second: zero, hour(11, 2, 0).astimezone(UTC): HourCharges(3, 0, 0)}, today) == {
        "yesterday": {
            "cost": 0,
            "service_fee": 0,
            "demand_charge": 0,
            "total": 0,
            "hours_reported": 2,
            "hours_expected": 25,
        },
        "last_week": {
            "cost": 0,
            "service_fee": 0,
            "demand_charge": 0,
            "total": 0,
            "hours_reported": 2,
            "hours_expected": 169,
        },
    }
    assert recent_costs({}, today)["yesterday"]["cost"] is None


def test_projection_extends_only_the_usage_portion_of_the_bill(tariffs):
    assert project_billing_cost(80, 30, 240, 720) == 180
    assert project_billing_cost(80, 30, 720, 720) == 80
    assert project_billing_cost(40, 30, 23, 720) is None
    assert next_cycle_start(date(2026, 10, 22), tariffs.read_day, tariffs.overrides) == date(2026, 11, 25)


@pytest.mark.parametrize(
    ("utility", "unit", "usage", "expected", "service", "demand"),
    [
        ("electric", "kWh", 4, 0.44, 22.5, 4),
        ("gas", "CCF", 14, 11 * 0.76, 15.53, 0),
        ("water", "gal", 300, 2.439, 18.03, 0),
    ],
)
def test_recent_costs_separate_first_day_charges(tariffs, utility, unit, usage, expected, service, demand):
    day = date(2026, 12, 22)
    h = hour(12, 22, 0).astimezone(UTC)
    breakdown = {}
    readings = {h: usage}
    original = tariffs.calculate(utility, unit, readings, day)
    priced = tariffs.calculate(utility, unit, readings, day, breakdown=breakdown)
    assert original == priced
    charges = recent_costs(breakdown, date(2026, 12, 23))["yesterday"]
    tax = 1 + tariffs.rate_on(utility, day)["tax"]
    assert charges["cost"] == round(expected * tax, 2)
    assert charges["service_fee"] == round(service * tax, 2)
    assert charges["demand_charge"] == round(demand * tax, 2)
    assert charges["total"] == round(original[2], 2)
    assert charges["hours_reported"] == 1


def test_recent_week_preserves_prior_peak_and_captures_increments_across_reset(tariffs):
    readings = {hour(12, 1, 0): 5, hour(12, 21, 17): 7, hour(12, 22, 0): 2, hour(12, 22, 17): 4, hour(12, 23, 5): 20}
    breakdown = {}
    hourly, *_ = tariffs.calculate("electric", "kWh", readings, date(2026, 12, 23), breakdown=breakdown)
    recent = recent_costs(breakdown, date(2026, 12, 23))
    assert recent["yesterday"]["demand_charge"] == round(4 * 1.076875, 2)
    week = recent["last_week"]
    assert week["hours_reported"] == 3
    assert week["cost"] == round((11 * 0.197 + 2 * 0.11) * 1.076875, 2)
    assert week["service_fee"] == round(22.50 * 1.076875, 2)
    assert week["demand_charge"] == round((7 - 5 + 4) * 1.076875, 2)
    assert week["total"] == round(sum(v for h, v in hourly.items() if h.day in (21, 22)), 2)
