"""Set up electric, gas and water Sensus utility meters."""

import asyncio
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.util.json import load_json

from .api import SensusAnalyticsApiClient
from .const import DOMAIN, LOGGER
from .coordinator import SensusAnalyticsDataUpdateCoordinator
from .data import RuntimeData, pricing_mode, settings
from .dpu import RATE_FILE, DpuCostImporter, DpuTariffs
from .forecast import Forecast, forecast_store
from .health import DataHealthCoordinator
from .migration import async_migrate_legacy
from .services import async_setup_services
from .statistics import StatisticsImporter


async def async_setup(hass, config):
    async_setup_services(hass)
    return True


async def async_setup_entry(hass, entry):
    session = async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar())
    client = SensusAnalyticsApiClient(session, settings(entry))
    coordinator = SensusAnalyticsDataUpdateCoordinator(hass, entry, client)
    entry.runtime_data = RuntimeData(client, coordinator)
    await coordinator.async_config_entry_first_refresh()
    await async_migrate_legacy(hass, entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    importer = entry.runtime_data.statistics = StatisticsImporter(hass, entry)
    mode = pricing_mode(importer.settings)
    if mode != "simple":
        try:
            if mode == "advanced":
                tariffs = DpuTariffs(
                    importer.settings["advanced_profile"], advanced=True, zone=ZoneInfo(hass.config.time_zone)
                )
            else:
                tariffs = DpuTariffs(await hass.async_add_executor_job(load_json, hass.config.path(RATE_FILE)))
            importer.costs = DpuCostImporter(importer, tariffs)
        except (HomeAssistantError, KeyError, TypeError, ValueError) as err:
            LOGGER.error("Could not configure %s costs: %s", mode, err)
    if importer.settings.get("forecast", {}).get("source", "off") != "off":
        importer.forecast = Forecast(importer)
    health = entry.runtime_data.health = DataHealthCoordinator(hass, entry, coordinator, importer)
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    entry.async_on_unload(coordinator.async_add_listener(importer.async_updated))
    importer.async_updated()

    async def refresh_health_after_initial_import():
        if importer.task is not None:
            await asyncio.wait((importer.task,))
        await health.async_refresh()
        if importer.forecast:
            await importer.forecast.start()

    entry.async_create_background_task(hass, refresh_health_after_initial_import(), f"{DOMAIN} check data health")
    return True


async def async_reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    if await hass.config_entries.async_unload_platforms(entry, ["sensor"]):
        hass.data[DOMAIN].pop(entry.entry_id, None)
        return True
    return False


async def async_remove_entry(hass, entry):
    await forecast_store(hass, entry).async_remove()
