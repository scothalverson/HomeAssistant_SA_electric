from datetime import date, datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from conftest import entry
from homeassistant.helpers.json import save_json
from homeassistant.util.json import load_json

from custom_components.sensus_analytics_electric import config_flow, rate_flow
from custom_components.sensus_analytics_electric.dpu import RATE_FILE, DpuTariffs, cycle_start
from custom_components.sensus_analytics_electric.dpu_gas_schedule import (
    async_refresh_gas_schedule,
    effective_date,
    merge_rates,
)
from custom_components.sensus_analytics_electric.rate_flow import preset, rate_schema, update_schedule


def meter(utility, **extra):
    return {
        "utility": utility,
        "unit_type": {"water": "gal", "gas": "CCF", "electric": "kWh"}[utility],
        "base_url": "https://example.org/",
        "meter_number": "m",
        "account_number": "a",
        "username": "test",
        "password": "secret",
        **extra,
    }


async def options(hass, utility="electric", **extra):
    item = entry(hass, data=meter(utility, **extra))
    flow = config_flow.SensusAnalyticsOptionsFlow()
    flow.hass = hass
    flow.handler = item.entry_id
    init = await flow.async_step_init()
    assert init["type"] == "form"
    assert (await flow.async_step_init(input_for(init)))["step_id"] == "rates"
    return flow


def input_for(form, **values):
    return form["data_schema"](values)


@pytest.mark.parametrize("utility", ["electric", "gas", "water"])
async def test_simple_preserves_other_options(hass, utility):
    f = await options(hass, utility, dpu_tariffs=True)
    hass.config_entries.async_update_entry(f.config_entry, options={"hourly_grace_hour": 17})
    assert input_for(await f.async_step_rates())["pricing_mode"] == "dpu"
    form = await f.async_step_rates({"pricing_mode": "simple"})
    data = input_for(form)
    assert "password" not in data
    result = await f.async_step_simple(data)
    assert result["data"] == {**data, "hourly_grace_hour": 17, "pricing_mode": "simple", "dpu_tariffs": False}


@pytest.mark.parametrize("utility", ["electric", "gas", "water"])
async def test_advanced_editor(hass, utility):
    f = await options(hass, utility)
    form = await f.async_step_rates({"pricing_mode": "advanced"})
    data = input_for(form, start_date="2026-01-01", meter_read_day="31")
    assert data["period"] == "new"
    form = await f.async_step_schedule(data)
    rate = input_for(form, service_fee=2.5, tax_percent=7.6875)
    review = await f.async_step_tariff(rate)
    assert review["step_id"] == "review"
    result = await f.async_step_review({})
    assert result["data"]["pricing_mode"] == "advanced"
    profile = result["data"]["advanced_profile"]
    assert profile[utility]["rates"][0]["tax"] == 0.076875
    assert await hass.async_add_executor_job(load_json, hass.config.path(RATE_FILE)) == {}
    assert cycle_start(date(2026, 2, 28), 31, {}) == date(2026, 2, 28)
    assert DpuTariffs(profile, advanced=True).read_day == 31


def example():
    profile = preset(date(2026, 12, 12))
    profile.update(start_date="2026-10-22", meter_read_day=22, actual_read_dates=["2026-10-22", "2026-11-22"])
    profile["gas"].update(
        rates=[{"start": "2026-12-08", "price": 0.76, "heat_content": 1.0069}], rates_end="2027-01-08"
    )
    return profile


async def test_schedule_preserves_history_and_is_atomic(hass):
    old = example()
    path = hass.config.path(RATE_FILE)
    await hass.async_add_executor_job(save_json, path, old)
    f = await options(hass, dpu_tariffs=True)
    form = await f.async_step_rates({"pricing_mode": "dpu"})
    invalid = input_for(form, actual_read_dates="2026-11-22, 2026-11-23")
    assert (await f.async_step_schedule(invalid))["errors"] == {"actual_read_dates": "invalid_dates"}
    form = await f.async_step_schedule(
        input_for(form, period="new", actual_read_dates=", ".join(old["actual_read_dates"]))
    )
    assert input_for(form)["tax_percent"] == 7.6875
    assert (await f.async_step_tariff(input_for(form, start="2026-10-22")))["errors"] == {"base": "duplicate"}
    assert (await f.async_step_tariff(input_for(form, peak_end="17")))["errors"] == {"base": "invalid_hours"}
    review = await f.async_step_tariff(input_for(form, start="2027-01-01", on_peak=0.25, demand=2))
    assert review["step_id"] == "review"
    assert await hass.async_add_executor_job(load_json, path) == old
    result = await f.async_step_review({})
    assert result["data"] == {}
    new = await hass.async_add_executor_job(load_json, path)
    assert (
        new["gas"] == old["gas"]
        and new["water"] == old["water"]
        and new["actual_read_dates"] == old["actual_read_dates"]
    )
    t = DpuTariffs(new)
    assert t.rate_on("electric", date(2026, 12, 31))["on_peak"] == 0.197
    assert t.rate_on("electric", date(2027, 1, 1))["on_peak"] == 0.25
    assert t.cycle_rate("electric", date(2026, 12, 22))["demand"] == 1
    assert t.cycle_rate("electric", date(2027, 1, 22))["demand"] == 2
    with pytest.raises(ValueError, match="stale"):
        await rate_flow.save_profile(hass, old, old)
    assert await hass.async_add_executor_job(load_json, path) == new


async def test_new_dpu_gas_preview_and_manual_mode(hass, monkeypatch):
    f = await options(hass, "gas")
    form = await f.async_step_rates({"pricing_mode": "dpu"})
    monkeypatch.setattr(rate_flow, "async_download_schedule", AsyncMock(return_value=b"pdf"))
    today = effective_date(f._today)
    row = {"start": today.isoformat(), "price": 0.61, "heat_content": 1.0069}
    monkeypatch.setattr(rate_flow, "read_pdf_rates", lambda doc, required: {today: row})
    form = await f.async_step_schedule(input_for(form, updates="manual"))
    values = input_for(form)
    assert values["price"] == 0.61
    result = await f.async_step_tariff(values)
    assert result["step_id"] == "review"
    assert (await f.async_step_review({}))["data"]["dpu_tariffs"]
    assert (await async_refresh_gas_schedule(hass, [], False))["manual"]


def test_county_refresh_retains_manual_fee_and_tax():
    gas = example()["gas"]
    gas["rates"][0].update(service_fee=17, tax=0.10)
    for start in (date(2026, 12, 8), date(2027, 1, 8)):
        result = merge_rates(gas, {start: {"start": start.isoformat(), "price": 0.5, "heat_content": 1.1}}, start)
        assert result["rates"][-1]["service_fee"] == 17 and result["rates"][-1]["tax"] == 0.10


def test_overnight_and_seasonal_charges_in_local_time():
    zone = ZoneInfo("America/New_York")
    start = "2026-01-01"
    p = {"start_date": start, "meter_read_day": 1}
    electric = rate_schema("electric", False, {"start": start}, False)(
        dict(
            peak_start="22",
            peak_end="6",
            weekdays=["0"],
            first_month="11",
            last_month="2",
            on_peak=0.4,
            off_peak=0.1,
            demand=2,
            service_fee=1,
            export_credit=0.03,
        )
    )
    t = DpuTariffs(update_schedule(p, "electric", "new", electric, False), advanced=True, zone=zone)

    def stamp(month, day, h):
        return datetime(2026, month, day, h, tzinfo=zone)

    reads = {stamp(12, 7, 23): 2, stamp(12, 7, 5): 1, stamp(12, 7, 6): 1, stamp(12, 8, 4): 1, stamp(12, 9, 1): -1}
    _, _, billing, fixed = t.calculate("electric", "kWh", reads, date(2026, 12, 9))
    assert fixed == 5
    assert billing == pytest.approx(5 + 1.2 + 0.2 - 0.03)
    water = rate_schema("water", False, {"start": start}, False)(
        dict(first=2, second=3, flat=0.5, tier_1=1, tier_2=2, tier_3=3, first_month="11", last_month="2")
    )
    t = DpuTariffs(update_schedule(p, "water", "new", water, False), advanced=True, zone=zone)
    costs, *_ = t.calculate("water", "CCF", {stamp(12, 1, 0): 6, stamp(5, 1, 0): 6}, date(2026, 12, 7))
    assert list(costs.values()) == [3, 11]


async def test_meter_setup_and_gas_rates(hass, monkeypatch):
    f = config_flow.SensusAnalyticsConfigFlow()
    f.hass = hass
    f._data = {"utility": "gas"}
    monkeypatch.setattr(config_flow, "validate", AsyncMock(return_value=None))
    monkeypatch.setattr(f, "async_set_unique_id", AsyncMock())
    monkeypatch.setattr(f, "_abort_if_unique_id_configured", lambda: None)
    monkeypatch.setattr(f, "_async_current_entries", lambda: [])
    assert (await f.async_step_meter(meter("gas")))["step_id"] == "rates"
    s = await f.async_step_rates({"pricing_mode": "advanced"})
    r = await f.async_step_schedule(input_for(s, start_date="2026-01-01"))
    await f.async_step_tariff(input_for(r, fixed_price=0.4, variable_price=0.2))
    result = await f.async_step_review({})
    assert result["data"]["meter_number"] == "m"
    t = DpuTariffs(result["data"]["advanced_profile"], advanced=True)
    assert t.calculate("gas", "CCF", {datetime(2026, 12, 7, 15, tzinfo=t.zone): 2}, date(2026, 12, 7))[
        2
    ] == pytest.approx(1.2)


async def test_alerts_and_sign_in_are_independent(hass, monkeypatch):
    f = await options(hass, dpu_tariffs=True)
    old = {"pricing_mode": "dpu", "password": "existing"}
    hass.config_entries.async_update_entry(f.config_entry, options=old)
    validate = AsyncMock(return_value=None)
    monkeypatch.setattr(config_flow, "validate", validate)
    alerts = await f.async_step_init({"setting": "alerts"})
    assert input_for(alerts)["hourly_grace_hour"] == "18"
    data = input_for(alerts, hourly_grace_hour="17")
    assert set(data) == {"hourly_grace_hour", "meter_stale_hours", "update_interval_minutes", "data_alerts"}
    assert (await f.async_step_alerts(data))["data"] == {**old, **data, "hourly_grace_hour": 17}
    validate.assert_not_called()
    sign_in = await f.async_step_init({"setting": "meter"})
    assert input_for(sign_in) == {"username": "test"}
    saved = await f.async_step_meter(input_for(sign_in, username="new"))
    assert saved["data"] == {**old, "username": "new"}
    assert validate.await_args.args[1]["password"] == "existing"
    saved = await f.async_step_meter(input_for(sign_in, password="new"))
    assert saved["data"]["password"] == "new"


async def test_migration_protects_stored_password(hass, monkeypatch):
    f = config_flow.SensusAnalyticsConfigFlow()
    f.hass = hass
    f._data = meter("water")
    validate = AsyncMock(return_value="invalid_auth")
    monkeypatch.setattr(config_flow, "validate", validate)
    form = await f.async_step_meter()
    assert "password" not in input_for(form)
    failed = await f.async_step_meter(input_for(form, base_url="https://other.example.org/"))
    assert failed["errors"] == {"password": "portal_password"}
    validate.assert_not_called()
    await f.async_step_meter(input_for(form))
    assert validate.await_args.args[1]["password"] == "secret"


async def test_reauth_replaces_previous_login_overrides(hass, monkeypatch):
    f = config_flow.SensusAnalyticsConfigFlow()
    f.hass = hass
    item = entry(hass, data=meter("electric"))
    hass.config_entries.async_update_entry(item, options={"password": "old", "data_alerts": False})
    f._reauth_entry = item
    f._data = config_flow.settings(item)
    monkeypatch.setattr(config_flow, "validate", AsyncMock(return_value=None))
    monkeypatch.setattr(f, "async_update_reload_and_abort", lambda e, **kwargs: kwargs)
    login = {"username": "test", "password": "updated"}
    changes = await f.async_step_reauth_confirm(login)
    assert changes == {"data_updates": login, "options": {"data_alerts": False}}


@pytest.mark.parametrize("utility", ["electric", "gas", "water"])
async def test_mobile_form_labels_and_units(hass, utility):
    import json
    from pathlib import Path

    directory = Path(config_flow.__file__).parent
    strings = json.loads((directory / "strings.json").read_text())
    assert strings == json.loads((directory / "translations/en.json").read_text())

    def check(form, section="options"):
        step = strings[section]["step"][form["step_id"]]
        assert step["title"] and step["description"].format(**(form.get("description_placeholders") or {}))
        schema = form["data_schema"].schema
        for field in schema:
            assert step["data"][str(field)].strip()
            assert step["data_description"][str(field)].strip()
        return schema

    onboard = config_flow.SensusAnalyticsConfigFlow()
    onboard.hass = hass
    check(await onboard.async_step_user(), "config")
    check(await onboard.async_step_user({"setup": "utility"}), "config")
    check(await onboard.async_step_utility({"utility": utility}), "config")
    f = await options(hass, utility, dpu_tariffs=True)
    selector = check(await f.async_step_init())["setting"].config
    assert selector["mode"] == "list"
    assert {item["value"]: item["label"] for item in selector["options"]} == config_flow.SETTINGS
    for choice in config_flow.SETTINGS:
        check(await f.async_step_init({"setting": choice}))
    check(await f.async_step_rates({"pricing_mode": "simple"}))
    await hass.async_add_executor_job(save_json, hass.config.path(RATE_FILE), example())
    for mode in ("advanced", "dpu"):
        schedule = await f.async_step_rates({"pricing_mode": mode})
        check(schedule)
        data = input_for(schedule)
        if mode == "dpu" and utility == "gas":
            data.update(period="2026-12-08", rates_end="2027-01-08", download_gas=False)
        tariff = await f.async_step_schedule(data)
        fields = check(tariff)

        def suffix(key):
            return fields[key].config["unit_of_measurement"]

        assert suffix("service_fee") == "USD" and suffix("tax_percent") == "%"
        if utility == "electric":
            assert suffix("on_peak") == "USD/kWh" and suffix("demand") == "USD/kW"
        elif utility == "water":
            assert suffix("first") == "gal"
            assert suffix("tier_1") == ("USD/1,000 gal" if mode == "dpu" else "USD/gal")
        elif mode == "dpu":
            assert suffix("price") == "USD/therm"
        else:
            assert suffix("fixed_price") == "USD/CCF"
        review = await f.async_step_tariff(input_for(tariff))
        check(review)
        assert "USD/" in review["description_placeholders"]["summary"]
