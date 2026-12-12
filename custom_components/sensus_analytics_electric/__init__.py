"""Set up electric, gas and water Sensus utility meters."""

import aiohttp
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import SensusAnalyticsApiClient
from .const import DOMAIN
from .coordinator import SensusAnalyticsDataUpdateCoordinator
from .data import RuntimeData, settings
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
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    importer = entry.runtime_data.statistics = StatisticsImporter(hass, entry)
    entry.async_on_unload(coordinator.async_add_listener(importer.async_updated))
    importer.async_updated()
    return True


async def async_reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    if await hass.config_entries.async_unload_platforms(entry, ["sensor"]):
        hass.data[DOMAIN].pop(entry.entry_id, None)
        return True
    return False
