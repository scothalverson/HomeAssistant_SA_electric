"""Manual refresh and historical import actions."""

from datetime import timedelta

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from .api import SensusAnalyticsApiClientError
from .const import DOMAIN, LOGGER
from .data import pricing_mode
from .dpu_gas_schedule import async_refresh_gas_schedule
from .health import COVERAGE_DAYS, DEFAULT_HOURLY_GRACE, latest_due_day
from .migration import async_restore_legacy


@callback
def async_setup_services(hass):
    """Register actions once, for any of the configured utilities."""

    def gas_meters():
        return [
            e.runtime_data.statistics
            for e in hass.config_entries.async_loaded_entries(DOMAIN)
            if e.runtime_data.statistics.costs is not None
            and e.runtime_data.statistics.settings["utility"] == "gas"
            and pricing_mode(e.runtime_data.statistics.settings) == "dpu"
        ]

    async def update_dpu_gas_rates(call):
        if not (importers := gas_meters()):
            raise ServiceValidationError("Enable Los Alamos DPU tariffs on a loaded Sensus gas meter first")
        return await async_refresh_gas_schedule(hass, importers, call.data["force"])

    async def scheduled_gas_update(now):
        if (meters := gas_meters()) and meters[0].costs.tariffs.gas.get("updates") == "automatic":
            try:
                await async_refresh_gas_schedule(hass, meters, False)
            except ServiceValidationError as err:
                LOGGER.warning("Will retry the DPU schedule tomorrow: %s", err)

    async_track_time_change(hass, scheduled_gas_update, hour=8, minute=15, second=0)

    async def manage_forecast(call):
        entry = hass.config_entries.async_get_entry(call.data["config_entry_id"])
        if (
            entry is None
            or entry.domain != DOMAIN
            or not hasattr(entry, "runtime_data")
            or not (forecast := entry.runtime_data.statistics.forecast)
        ):
            raise ServiceValidationError("Choose a loaded Sensus meter with shadow forecasting enabled")
        await forecast.refresh(call.data["action"])

    async_register_admin_service(
        hass,
        DOMAIN,
        "manage_forecast",
        manage_forecast,
        schema=vol.Schema(
            {
                vol.Required("config_entry_id"): str,
                vol.Required("action"): vol.In(["refresh", "retrain", "rollback", "reset"]),
            }
        ),
    )

    async def refresh(call):
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            if call.data.get("config_entry_id") in (None, entry.entry_id):
                await entry.runtime_data.coordinator.async_request_refresh()

    async def import_history(call):
        start = call.data["start_date"]
        today = dt_util.now().date()
        if not today - timedelta(days=3 * 366) <= start < today:
            raise ServiceValidationError("Choose a past date within the last three years")
        entries = [
            e
            for e in hass.config_entries.async_loaded_entries(DOMAIN)
            if call.data.get("config_entry_id") in (None, e.entry_id)
        ]
        if not entries:
            raise ServiceValidationError("No matching loaded Sensus entry")
        if any(
            e.runtime_data.statistics.history_task and not e.runtime_data.statistics.history_task.done()
            for e in entries
        ):
            raise ServiceValidationError("A history import is already running")
        for entry in entries:
            importer = entry.runtime_data.statistics
            importer.history_task = entry.async_create_background_task(
                hass, run_import(entry, start), f"{DOMAIN} historical import"
            )

    async def run_import(entry, start):
        try:
            count = await entry.runtime_data.statistics.async_import(start)
            message = f"Imported {count} hourly readings for {entry.title}."
        except SensusAnalyticsApiClientError:
            message = (
                f"History import for {entry.title} could not complete. No partial history was written; retry later."
            )
        persistent_notification.async_create(
            hass, message, title="Sensus Analytics history import", notification_id=f"{DOMAIN}_{entry.entry_id}_history"
        )

    async def retry_missing_hours(call):
        entries = [
            e
            for e in hass.config_entries.async_loaded_entries(DOMAIN)
            if call.data.get("config_entry_id") in (None, e.entry_id)
        ]
        if not entries:
            raise ServiceValidationError("No matching loaded Sensus entry")
        now = dt_util.now()
        tasks = []
        for entry in entries:
            importer = entry.runtime_data.statistics
            if importer.history_task and not importer.history_task.done():
                raise ServiceValidationError(f"A history job is already running for {entry.title}")
            grace = importer.settings.get("hourly_grace_hour", DEFAULT_HOURLY_GRACE)
            last = call.data.get("end_date", latest_due_day(now, grace))
            first = call.data.get("start_date", last - timedelta(days=COVERAGE_DAYS - 1))
            if not now.date() - timedelta(days=3 * 366) <= first <= last < now.date():
                raise ServiceValidationError("Choose an ordered range of past dates within the last three years")
            tasks.append((entry, first, last))
        for entry, first, last in tasks:
            entry.runtime_data.statistics.history_task = entry.async_create_background_task(
                hass, run_retry(entry, first, last), f"{DOMAIN} retry missing hours"
            )

    async def run_retry(entry, first, last):
        recovered, remaining, failures = await entry.runtime_data.statistics.async_retry_missing(first, last)
        lines = [f"Recovered {recovered} hourly readings for {entry.title} from {first} through {last}."]
        if remaining:
            lines.append(f"{sum(remaining.values())} hours are still missing across {len(remaining)} dates.")
        if failures:
            lines.append(f"Sensus could not be reached or returned an unusable response for {len(failures)} dates.")
        persistent_notification.async_create(
            hass,
            "\n\n".join(lines),
            title="Sensus Analytics missing readings",
            notification_id=f"{DOMAIN}_{entry.entry_id}_retry",
        )
        await entry.runtime_data.health.async_refresh()

    async def restore_legacy(call):
        entry = hass.config_entries.async_get_entry(call.data["config_entry_id"])
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError("Choose a replacement Sensus entry")
        await async_restore_legacy(hass, entry)

    hass.services.async_register(
        DOMAIN, "restore_legacy", restore_legacy, schema=vol.Schema({vol.Required("config_entry_id"): str})
    )
    hass.services.async_register(
        DOMAIN, "reload_data", refresh, schema=vol.Schema({vol.Optional("config_entry_id"): str})
    )
    hass.services.async_register(
        DOMAIN,
        "import_history",
        import_history,
        schema=vol.Schema({vol.Required("start_date"): cv.date, vol.Optional("config_entry_id"): str}),
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "update_dpu_gas_rates",
        update_dpu_gas_rates,
        schema=vol.Schema({vol.Optional("force", default=False): cv.boolean}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "retry_missing_hours",
        retry_missing_hours,
        schema=vol.Schema(
            {
                vol.Optional("start_date"): cv.date,
                vol.Optional("end_date"): cv.date,
                vol.Optional("config_entry_id"): str,
            }
        ),
    )
