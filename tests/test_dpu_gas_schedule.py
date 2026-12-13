from datetime import date

import pytest

from custom_components.sensus_analytics_electric import dpu_gas_schedule as schedule


def test_selects_residential_rate_and_validates_published_total():
    text = """
    December 2026   7L & 7N   1.0069   $0.43   $0.24    $0.04   $0.71
    November 2026   7A & 7E   1.0179   $0.48   $0.19   -$0.07   $0.60
    """
    november = date(2026, 11, 8)
    assert schedule.parse_residential_rates([text], {november}) == {
        november: {"start": "2026-11-08", "price": 0.60, "heat_content": 1.0179}
    }
    with pytest.raises(ValueError, match="no verified residential gas rate"):
        schedule.parse_residential_rates([text], {date(2026, 12, 8)})
    with pytest.raises(ValueError, match="inconsistent charges"):
        schedule.parse_residential_rates([text.replace("$0.60", "$0.67")], {november})


def test_gas_season_uses_eighth_and_keeps_existing_history():
    december, january, february = date(2026, 12, 8), date(2027, 1, 8), date(2027, 2, 8)
    assert schedule.effective_date(date(2027, 1, 7)) == december
    assert schedule.effective_date(date(2027, 1, 8)) == january
    previous = {"start": december.isoformat(), "price": 0.76, "heat_content": 1.0069}
    current = {"start": january.isoformat(), "price": 0.72, "heat_content": 1.011}
    gas = {"rates_end": january.isoformat(), "rates": [previous]}
    assert schedule.merge_rates(gas, {january: current}, january) == {
        "rates_end": february.isoformat(),
        "rates": [previous, current],
    }
    with pytest.raises(ValueError, match="schedule has a gap"):
        schedule.merge_rates(gas, {}, february)


async def test_monthly_update_persists_new_window_and_skips_redundant_requests(hass, monkeypatch):
    active = date(2027, 1, 8)
    gas = {
        "rates_end": active.isoformat(),
        "rates": [{"start": "2026-12-08", "price": 0.76, "heat_content": 1.0069}],
    }
    path = hass.config.path(schedule.RATE_FILE)
    profile = {"start_date": "2026-12-08", "meter_read_day": 22, "electric": {}, "gas": gas, "water": {"rates": []}}
    await hass.async_add_executor_job(schedule.save_json, path, profile)
    monkeypatch.setattr(schedule, "effective_date", lambda today: active)
    calls = []

    async def download(hass):
        calls.append(True)
        return b"PDF"

    monkeypatch.setattr(schedule, "async_download_schedule", download)
    monkeypatch.setattr(
        schedule,
        "read_pdf_rates",
        lambda document, required: {active: {"start": active.isoformat(), "price": 0.72, "heat_content": 1.011}},
    )
    assert (await schedule.async_refresh_gas_schedule(hass, [], False))["updated"]
    stored = await hass.async_add_executor_job(schedule.load_json, path)
    assert stored["gas"]["rates"][0] == gas["rates"][0]
    assert stored["gas"]["rates_end"] == "2027-02-08"
    result = await schedule.async_refresh_gas_schedule(hass, [], False)
    assert result["price"] == 0.72
    assert not result["checked_published"]
    assert calls == [True]
