"""Transfer legacy sensors using Home Assistant's supported registry API."""

from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, LEGACY_DOMAINS
from .sensor import FIELDS


def legacy_sensor_key(entity):
    """Map gas's historical usage suffix and water's current sensor keys."""
    for key in sorted(FIELDS, key=len, reverse=True):
        if entity.unique_id.endswith("_" + key):
            return key
    if entity.unique_id.endswith("_last_hour_gas_usage"):
        return "last_hour_usage"
    return None


def transfer(hass, snapshots, device_snapshots, target, platform, *, restore=False):
    """Detach entities before moving devices so registry cleanup cannot delete them."""
    registry, devices = er.async_get(hass), dr.async_get(hass)
    for item in snapshots:
        entity = registry.async_get(item["entity_id"])
        if entity is None:
            raise ConfigEntryError("A migration sensor is missing from the registry")
        registry.async_update_entity_platform(
            entity.entity_id, platform, new_config_entry_id=target.entry_id, new_device_id=None
        )
    for item in device_snapshots:
        if devices.async_get(item["id"]) is None:
            raise ConfigEntryError("A migration device is missing from the registry")
        identifiers = {tuple(identifier) for identifier in item["identifiers"]}
        if not restore:
            identifiers.add((DOMAIN, target.entry_id))
        devices.async_update_device(item["id"], new_config_entry_id=target.entry_id, new_identifiers=identifiers)
    for item in snapshots:
        if item["device_id"]:
            registry.async_update_entity(item["entity_id"], device_id=item["device_id"])


async def async_migrate_legacy(hass, entry):
    """Called only after the new meter has successfully returned readings."""
    source_id = entry.data.get("legacy_entry_id")
    if not source_id or entry.data.get("legacy_migrated"):
        return
    source = hass.config_entries.async_get_entry(source_id)
    if source is None or source.domain not in LEGACY_DOMAINS:
        raise ConfigEntryError("Legacy source entry is missing")
    if "legacy_entities" not in entry.data:
        registry, devices = er.async_get(hass), dr.async_get(hass)
        entities = er.async_entries_for_config_entry(registry, source_id)
        if any(legacy_sensor_key(e) is None for e in entities):
            raise ConfigEntryError("Legacy entry has unsupported sensors; migration stopped")
        ids = {legacy_sensor_key(e): e.unique_id for e in entities}
        if not entities or len(ids) != len(entities):
            raise ConfigEntryError("Legacy sensor identities are missing or ambiguous")
        snapshots = [{"entity_id": e.entity_id, "device_id": e.device_id} for e in entities]
        device_snapshots = [
            {"id": d.id, "identifiers": list(d.identifiers)}
            for d in dr.async_entries_for_config_entry(devices, source_id)
        ]
        # Snapshot before any changes, so a failed or interrupted transfer can be retried.
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                "legacy_unique_ids": ids,
                "legacy_entities": snapshots,
                "legacy_devices": device_snapshots,
            },
        )
    if source.state.value == "loaded" and not await hass.config_entries.async_unload(source_id):
        raise ConfigEntryError("Unable to unload the legacy integration")
    transfer(hass, entry.data["legacy_entities"], entry.data["legacy_devices"], entry, DOMAIN)
    await hass.config_entries.async_set_disabled_by(source_id, ConfigEntryDisabler.USER)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "legacy_migrated": True})


async def async_restore_legacy(hass, entry):
    """Restore original registry ownership and re-enable the old integration."""
    source = hass.config_entries.async_get_entry(entry.data.get("legacy_entry_id", ""))
    if source is None or not entry.data.get("legacy_entities"):
        raise ConfigEntryError("No saved migration is available to restore")
    if not await hass.config_entries.async_unload(entry.entry_id):
        raise ConfigEntryError("Unable to unload replacement integration")
    transfer(hass, entry.data["legacy_entities"], entry.data["legacy_devices"], source, source.domain, restore=True)
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "legacy_migrated": False})
    await hass.config_entries.async_set_disabled_by(source.entry_id, None)
