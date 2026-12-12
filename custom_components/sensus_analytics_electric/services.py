"""Manual refresh and historical import actions."""

from datetime import timedelta

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .api import SensusAnalyticsApiClientError
from .const import DOMAIN
from .migration import async_restore_legacy


@callback
def async_setup_services(hass):
    """Register actions once, for any of the configured utilities."""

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
