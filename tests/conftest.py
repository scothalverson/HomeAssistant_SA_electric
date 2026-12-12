from types import MappingProxyType

import pytest_asyncio
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant


@pytest_asyncio.fixture
async def hass(tmp_path):
    instance = HomeAssistant(str(tmp_path))
    instance.config.time_zone = "America/Denver"
    instance.config.currency = "USD"
    instance.config_entries = ConfigEntries(instance, {})
    await instance.config_entries.async_initialize()
    yield instance
    await instance.async_stop(force=True)


def entry(hass, domain="sensus_analytics_electric", data=None, **kwargs):
    result = ConfigEntry(
        version=1,
        minor_version=1,
        domain=domain,
        title=domain,
        data=data or {},
        options={},
        source="user",
        unique_id=None,
        discovery_keys=MappingProxyType({}),
        subentries_data=[],
        **kwargs,
    )
    hass.config_entries._entries[result.entry_id] = result
    return result
