from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from conftest import entry

from custom_components.sensus_analytics_electric import health as health_module
from custom_components.sensus_analytics_electric.coverage import day_hours
from custom_components.sensus_analytics_electric.health import DataHealthCoordinator, latest_due_day


def test_hourly_coverage_uses_local_dst_days():
    tz = ZoneInfo("America/Denver")
    assert len(day_hours(date(2026, 3, 8), tz)) == 23
    assert len(day_hours(date(2026, 11, 1), tz)) == 25
    assert len(day_hours(date(2026, 12, 1), tz)) == 24
    before = datetime(2026, 12, 11, 17, 59, tzinfo=tz)
    assert latest_due_day(before, 18) == date(2026, 12, 9)
    assert latest_due_day(before + timedelta(minutes=1), 18) == date(2026, 12, 10)


async def test_health_reports_missing_and_overdue_once_then_clears(hass, monkeypatch):
    current = datetime(2026, 12, 11, 20, tzinfo=ZoneInfo(hass.config.time_zone))

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return current.astimezone(tz)

    monkeypatch.setattr(health_module, "datetime", Clock)
    create = Mock()
    dismiss = Mock()
    monkeypatch.setattr(health_module.persistent_notification, "async_create", create)
    monkeypatch.setattr(health_module.persistent_notification, "async_dismiss", dismiss)
    incomplete = date(2026, 12, 10)
    summary = SimpleNamespace(settings={}, data={"latestReadTime": (current - timedelta(days=3)).timestamp() * 1000})
    importer = SimpleNamespace(
        costs=None, async_maintain=AsyncMock(return_value={incomplete: {current.astimezone(UTC)}})
    )
    monitor = DataHealthCoordinator(hass, entry(hass), summary, importer)
    result = await monitor._async_update_data()
    assert result["status"] == "overdue_and_incomplete"
    assert result["missing_hours_by_date"] == {"2026-12-10": 1}
    importer.async_maintain.assert_awaited_with(date(2026, 12, 4), incomplete, current)
    await monitor._async_update_data()
    create.assert_called_once()
    summary.data["latestReadTime"] = current.timestamp() * 1000
    importer.async_maintain.return_value = {incomplete: set()}
    result = await monitor._async_update_data()
    assert result["status"] == "complete"
    assert result["complete_dates"] == ["2026-12-10"]
    dismiss.assert_called_once()
