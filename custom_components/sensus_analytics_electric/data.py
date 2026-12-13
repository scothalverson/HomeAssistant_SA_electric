"""Configuration normalization and runtime data."""

from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry

from .units import normalized_unit

type SensusAnalyticsConfigEntry = ConfigEntry


def get_config_value(entry, key, default=None):
    """Options override entry data."""
    return entry.options.get(key, entry.data.get(key, default))


def settings(entry):
    """Normalize old electric/gas/water configuration without losing tariffs."""
    data = {**entry.data, **entry.options}
    utility = data.setdefault("utility", "electric")
    data.setdefault("meter_number", data.get(f"{utility}_meter_number"))
    data.setdefault(
        "unit_type", data.get(f"{utility}_unit_type", {"electric": "kWh", "gas": "CCF", "water": "gal"}[utility])
    )
    data["unit_type"] = normalized_unit(data["unit_type"])
    data["base_url"] = data["base_url"].rstrip("/") + "/"
    return data


@dataclass
class RuntimeData:
    """Resources tied to a loaded config entry."""

    client: Any
    coordinator: Any
    statistics: Any = None
    health: Any = None


def pricing_mode(data):
    """Preserve pricing for entries created before the rate editor."""
    return data.get("pricing_mode", "dpu" if data.get("dpu_tariffs") else "simple")
