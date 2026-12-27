"""Billing reconciliation and automatic recovery without live portal calls."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from conftest import entry

from custom_components.sensus_analytics_electric import dpu, health, statistics
from custom_components.sensus_analytics_electric import dpu_gas_schedule as schedule
from custom_components.sensus_analytics_electric.coverage import day_hours
from custom_components.sensus_analytics_electric.dpu import (
    ZONE,
    DpuCostImporter,
    DpuTariffs,
    cycle_start,
    portal_cycle_start,
)
from custom_components.sensus_analytics_electric.health import DataHealthCoordinator
from custom_components.sensus_analytics_electric.rate_flow import preset
from custom_components.sensus_analytics_electric.statistics import StatisticsImporter


class Clock(datetime):
    current = datetime(2026, 12, 26, 20, tzinfo=ZONE)

    @classmethod
    def now(cls, tz):
        return cls.current.astimezone(tz)


def water(hass):
    item = entry(
        hass,
        data={
            "base_url": "https://example.test/",
            "utility": "water",
            "meter_number": "water",
            "unit_type": "gal",
            "account_number": "account",
        },
    )
    item.runtime_data = SimpleNamespace(
        coordinator=SimpleNamespace(data={}, last_update_success=True), client=AsyncMock()
    )
    return StatisticsImporter(hass, item)


async def test_correct_stored_cost_and_all_following_sums_without_new_usage(hass, monkeypatch):
    monkeypatch.setattr(dpu, "datetime", Clock)
    write = Mock()
    monkeypatch.setattr(dpu, "async_add_external_statistics", write)
    profile = preset(date(2026, 12, 26))
    profile["meter_read_day"] = 25
    importer = water(hass)
    costs = DpuCostImporter(importer, DpuTariffs(profile))

    def row(hour, value, **kv):
        return {"start": datetime(2026, 12, 25, hour, tzinfo=ZONE).timestamp(), "state": value, **kv}

    usage = [row(0, 0), row(10, 100), row(19, 100), row(22, 100), row(23, 0)]
    stored = [
        row(0, 18.9315, sum=18.9315),
        row(10, 0.85365, sum=19.78515),
        row(19, 0.85365, sum=20.6388),
        row(22, 0, sum=20.6388),
        row(23, 0, sum=20.6388),
    ]
    recorder = AsyncMock()
    importer._rows = AsyncMock(return_value=usage)
    await costs.async_refresh(recorder, True)
    write.reset_mock()
    importer._rows.side_effect = [usage, stored]
    await costs.async_refresh(recorder, False, reconcile=True)
    assert importer._rows.await_args.kwargs["statistic_id"] == costs.statistic_id
    assert [(s["state"], s["sum"]) for s in write.call_args.args[2]] == [(0.85365, 21.49245), (0, 21.49245)]
    assert round(costs.billing, 2) == 21.49
    write.reset_mock()
    stored[-2].update(state=0.85365, sum=21.49245)
    stored[-1].update(sum=21.49245)
    importer._rows.side_effect = [usage, stored]
    await costs.async_refresh(recorder, False, reconcile=True)
    write.assert_not_called()


async def test_history_starts_at_first_import_and_keeps_old_holes(hass, monkeypatch):
    importer = water(hass)
    monkeypatch.setattr(statistics, "get_instance", lambda hass: None)
    first = date(2026, 11, 1)
    end = date(2026, 12, 25)
    gap = date(2026, 11, 5)
    rows = [
        {"start": h.timestamp(), "state": 0}
        for i in range(55)
        if (d := first + timedelta(days=i)) != gap
        for h in day_hours(d, ZONE)
    ]
    importer._rows = AsyncMock(return_value=rows)
    coverage = await importer.missing_hours(date(2026, 10, 1), end, recent_start=end - timedelta(days=6))
    assert min(coverage) == first
    assert not coverage[first]  # the DST day has 25 explicit zeroes
    assert {day: len(gaps) for day, gaps in coverage.items() if gaps} == {gap: 24}


async def test_retries_throttled_and_recovery_rechecks_recorder(hass, monkeypatch):
    importer = water(hass)
    monkeypatch.setattr(statistics, "get_instance", lambda hass: None)
    importer.costs = AsyncMock()
    now = Clock.current
    end = now.date() - timedelta(days=1)
    start = end - timedelta(days=6)
    old = end - timedelta(days=50)
    gaps = {d: day_hours(d, ZONE) for d in (old, end)}
    importer.missing_hours = AsyncMock(return_value=gaps)
    importer._retry_hours = AsyncMock(return_value=(0, {}, []))
    for offset, count in [(0, 1), (1, 1), (6, 2)]:
        got = await importer.async_maintain(start, end, now + timedelta(hours=offset))
        assert got == gaps and importer._retry_hours.await_count == count
    assert list(importer._retry_hours.await_args.args[0]) == [end]
    importer._retry_hours.return_value = (48, {}, [])
    importer.missing_hours.side_effect = [gaps, {old: set(), end: set()}]
    assert not any((await importer.async_maintain(start, end, now + timedelta(days=1))).values())
    assert set(importer._retry_hours.await_args.args[0]) == {end, old}
    assert importer.costs.async_refresh.await_count == 4
    assert importer.costs.async_refresh.await_args.kwargs["reconcile"]


async def test_retry_only_a_small_batch_and_rotate(hass):
    importer = water(hass)
    last = date(2026, 12, 25)
    gaps = {last - timedelta(days=i): {i} for i in range(10)}
    importer.missing_hours = AsyncMock(return_value=gaps)
    importer._retry_hours = AsyncMock(return_value=(0, {}, []))
    for _ in range(2):
        await importer.async_maintain(last - timedelta(days=6), last, Clock.current)
    batches = [set(call.args[0]) for call in importer._retry_hours.await_args_list]
    assert all(len(batch) == 3 for batch in batches)
    assert not (batches[0] & batches[1])


def test_calendar_uses_unique_complete_days_only():
    today = date(2026, 12, 26)
    previous = date(2026, 12, 25)
    prior = date(2026, 12, 24)
    usage = {h: 1.0 for d in (previous, prior) for h in day_hours(d, ZONE)}
    summary = {"dailyUsage": 4.1, "billingUsage": 28.07, "usageUnit": "KWH"}

    def estimate():
        return portal_cycle_start(usage, today, ZONE, summary, {"unit_type": "kWh"})

    assert estimate() == previous
    summary["hourly_only"] = True
    assert estimate() is None
    summary.clear()
    summary.update(dailyUsage=4.1, billingUsage=28.07, usageUnit="KWH")
    usage.update({h: 0 for h in day_hours(prior, ZONE)})
    assert estimate() is None
    usage.pop(next(iter(day_hours(previous, ZONE))))
    assert estimate() is None
    overrides = {date(2026, 11, 1): date(2026, 11, 22)}
    assert cycle_start(prior, 25, overrides) == date(2026, 11, 22)
    assert cycle_start(today, 25, overrides) == previous


async def test_warn_on_repeat_mismatch_and_clear_after_calendar_fix(hass, monkeypatch):
    create, dismiss = Mock(), Mock()
    monkeypatch.setattr(health.persistent_notification, "async_create", create)
    monkeypatch.setattr(health.persistent_notification, "async_dismiss", dismiss)
    costs = SimpleNamespace(
        utility="electric",
        zone=ZONE,
        billing_start=datetime(2026, 12, 22, tzinfo=ZONE),
        portal_start=date(2026, 12, 25),
    )
    importer = SimpleNamespace(costs=costs, async_maintain=AsyncMock(return_value={}))
    monitor = DataHealthCoordinator(hass, entry(hass), SimpleNamespace(settings={}, data={}), importer)
    assert not (await monitor._async_update_data())["billing_date_mismatch"]
    assert (await monitor._async_update_data())["billing_date_mismatch"]
    await monitor._async_update_data()
    create.assert_called_once()
    assert "2026-12-25" in create.call_args.args[1]
    costs.billing_start = datetime(2026, 12, 25, tzinfo=ZONE)
    assert not (await monitor._async_update_data())["billing_date_mismatch"]
    assert dismiss.call_count == 2


async def test_gas_warning_before_expiry_then_clear(hass, monkeypatch):
    create, dismiss = Mock(), Mock()
    monkeypatch.setattr(health.persistent_notification, "async_create", create)
    monkeypatch.setattr(health.persistent_notification, "async_dismiss", dismiss)
    monkeypatch.setattr(health, "datetime", Clock)
    monkeypatch.setattr(Clock, "current", datetime(2027, 1, 6, 12, tzinfo=ZONE))
    costs = SimpleNamespace(
        utility="gas",
        zone=ZONE,
        billing_start=None,
        portal_start=None,
        tariffs=SimpleNamespace(advanced=False, gas_end=date(2027, 1, 8)),
    )
    importer = SimpleNamespace(costs=costs, async_maintain=AsyncMock(return_value={}))
    monitor = DataHealthCoordinator(hass, entry(hass), SimpleNamespace(settings={}, data={}), importer)
    assert (await monitor._async_update_data())["gas_rate_status"] == "expiring"
    await monitor._async_update_data()
    create.assert_called_once()
    assert "2027-01-08" in create.call_args.args[1]
    Clock.current += timedelta(days=2)
    assert (await monitor._async_update_data())["gas_rate_status"] == "expired"
    assert create.call_count == 2
    costs.tariffs.gas_end = date(2027, 2, 8)
    assert (await monitor._async_update_data())["gas_rate_status"] == "current"
    dismiss.assert_called_once()


async def test_gas_early_check_preserves_current_price(hass, monkeypatch):
    monkeypatch.setattr(schedule, "datetime", Clock)
    monkeypatch.setattr(Clock, "current", datetime(2027, 1, 5, 9, tzinfo=ZONE))
    profile = preset(date(2026, 12, 26))
    profile["gas"].update(rates_end="2027-01-08", rates=[{"start": "2026-12-08", "price": 0.76, "heat_content": 1.01}])
    path = hass.config.path(schedule.RATE_FILE)
    await hass.async_add_executor_job(schedule.save_json, path, profile)
    download = AsyncMock(return_value=b"pdf")
    monkeypatch.setattr(schedule, "async_download_schedule", download)

    def parsed(doc, required):
        assert required == {date(2027, 1, 8)}
        return {date(2027, 1, 8): dict(start="2027-01-08", price=0.55, heat_content=1.0)}

    monkeypatch.setattr(schedule, "read_pdf_rates", parsed)
    result = await schedule.async_refresh_gas_schedule(hass, [], False)
    assert result["updated"] and result["rates_end"] == "2027-02-08" and result["price"] == 0.76
    assert not (await schedule.async_refresh_gas_schedule(hass, [], False))["checked_published"]
    download.assert_awaited_once()


async def test_older_missing_water_stays_visible_with_recent_data_complete(hass, monkeypatch):
    create = Mock()
    monkeypatch.setattr(health.persistent_notification, "async_create", create)
    monkeypatch.setattr(health, "datetime", Clock)
    recent = date(2026, 12, 25)
    missing = date(2026, 11, 5)
    importer = SimpleNamespace(
        costs=None, async_maintain=AsyncMock(return_value={missing: day_hours(missing, ZONE), recent: set()})
    )
    summary = SimpleNamespace(settings={}, data={"latestReadTime": Clock.current.timestamp() * 1000})
    monitor = DataHealthCoordinator(hass, entry(hass), summary, importer)
    data = await monitor._async_update_data()
    assert data["status"] == "historical_gaps"
    assert data["historical_missing_hours_by_date"] == {"2026-11-05": 24}
    assert data["missing_hours_by_date"] == {}
    assert data["complete_dates"] == ["2026-12-25"]
    assert "2026-11-05" in create.call_args.args[1]


async def test_automatic_recovery_ignores_already_recorded_samples(hass, monkeypatch):
    importer = water(hass)
    day = date(2026, 11, 5)
    hour = min(day_hours(day, ZONE))
    client = importer.entry.runtime_data.client
    client.async_get_hourly_data.return_value = [
        dict(timestamp=hour.timestamp() * 1000, usage=100, usage_unit="GAL"),
        dict(timestamp=(hour + timedelta(hours=1)).timestamp() * 1000, usage=900, usage_unit="GAL"),
    ]
    recorder = SimpleNamespace(async_add_executor_job=AsyncMock(return_value={}))
    monkeypatch.setattr(statistics, "get_instance", lambda hass: recorder)
    importer.missing_hours = AsyncMock(side_effect=[{day: {hour}}, {day: set()}])
    importer._write_usage = AsyncMock()
    importer.costs = AsyncMock()
    result = await importer.async_maintain(date(2026, 12, 19), date(2026, 12, 25), Clock.current)
    assert result == {day: set()}
    assert client.async_get_hourly_data.await_args.kwargs["require_meter_id"] is True
    importer._write_usage.assert_awaited_once_with(recorder, {hour: 100}, None, 0)
    importer.costs.async_refresh.assert_awaited_once_with(recorder, False, reconcile=True)
