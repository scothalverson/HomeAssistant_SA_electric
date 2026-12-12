"""Utility sensors with stable IDs and explicit units."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.core import callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .units import as_float, convert_usage, estimate_cost, normalized_unit

FIELDS = {
    "daily_usage": "dailyUsage",
    "usage_unit": "usageUnit",
    "meter_address": "meterAddress1",
    "last_read": "lastRead",
    "meter_longitude": "meterLong",
    "meter_id": "meterId",
    "meter_latitude": "meterLat",
    "meter_odometer": "latestReadUsage",
    "billing_usage": "billingUsage",
    "billing_cost": "billingUsage",
    "daily_fee": "dailyUsage",
    "last_hour_usage": "usage",
    "last_hour_temperature": "temp",
    "last_hour_timestamp": "timestamp",
    "last_hour_rainfall": "rain",
}
FRESHNESS_FIELDS = {"latest_meter_read": "latestReadTime", "hourly_data_date": "hourly_usage_day"}
USAGE_KEYS = {"daily_usage", "meter_odometer", "billing_usage", "last_hour_usage"}


def unique_id(entry, key):
    """Keep electric IDs, and reuse imported water/gas registry identities."""
    if key in entry.data.get("legacy_unique_ids", {}):
        return entry.data["legacy_unique_ids"][key]
    suffix = "last_hour_electric_usage" if key == "last_hour_usage" else key
    return f"{DOMAIN}_{entry.entry_id}_{suffix}"


async def async_setup_entry(hass, entry, async_add_entities):
    """Create the original meter sensors and two freshness sensors."""
    coordinator = entry.runtime_data.coordinator
    sensors = [
        SensusSensor(coordinator, entry, key)
        for key in FIELDS | FRESHNESS_FIELDS
        if key != "last_hour_rainfall" or coordinator.settings["utility"] == "water"
    ]
    async_add_entities([*sensors, SensusDataHealthSensor(entry)])


def timestamp(value):
    """Return a timezone-aware UTC timestamp or no reading."""
    value = as_float(value)
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, UTC)
    except ValueError, OverflowError, OSError:
        return None


class SensusSensor(CoordinatorEntity, SensorEntity):
    """A summary, cost estimate or delayed hourly reading."""

    def __init__(self, coordinator, entry, key):
        super().__init__(coordinator)
        self._attr_device_class = None
        self.entry, self.key = entry, key
        self.settings = coordinator.settings
        self.utility = self.settings["utility"]
        self._attr_unique_id = unique_id(entry, key)
        label = "Native Usage Unit" if key == "usage_unit" else key.replace("_", " ").title()
        self._attr_name = f"Sensus Analytics {self.utility.title()} {label}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=f"Sensus Analytics {self.utility.title()}",
            manufacturer="Sensus",
            model=f"{self.utility.title()} Utility Meter",
        )
        if key in USAGE_KEYS:
            self._attr_state_class = (
                SensorStateClass.TOTAL_INCREASING if key == "meter_odometer" else SensorStateClass.TOTAL
            )
        if self.utility == "water" and key in ("billing_cost", "daily_fee"):
            self._attr_state_class = SensorStateClass.TOTAL
            self._attr_device_class = SensorDeviceClass.MONETARY
        if key in ("last_read", "last_hour_timestamp", "latest_meter_read"):
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        if key == "hourly_data_date":
            self._attr_device_class = SensorDeviceClass.DATE
        if key == "last_hour_temperature":
            self._attr_device_class = SensorDeviceClass.TEMPERATURE

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self.key.startswith("last_hour_"):
            self.async_on_remove(async_track_time_change(self.hass, self._hour_changed, minute=0, second=0))

    @callback
    def _hour_changed(self, now):
        self.async_write_ha_state()

    @property
    def device_class(self):
        if self.key in USAGE_KEYS:
            if self.utility == "electric" or (self.utility == "gas" and self.settings["unit_type"] == "therm"):
                return SensorDeviceClass.ENERGY
            return SensorDeviceClass.WATER if self.utility == "water" else SensorDeviceClass.GAS
        return self._attr_device_class

    def hourly_entry(self):
        """The current local hour on yesterday's portal data (legacy behavior)."""
        tz = ZoneInfo(self.coordinator.hass.config.time_zone)
        target = datetime.now(tz) - timedelta(days=1)
        candidates = []
        for row in self.coordinator.data.get("hourly_usage_data", []):
            stamp = timestamp(row.get("timestamp"))
            if stamp and stamp.astimezone(tz).date() == target.date() and stamp.astimezone(tz).hour == target.hour:
                candidates.append(row)
        return candidates[-1] if candidates else {}

    @property
    def native_unit_of_measurement(self):
        if self.key in USAGE_KEYS:
            return self.settings["unit_type"]
        if self.key in ("billing_cost", "daily_fee"):
            return self.coordinator.hass.config.currency
        if self.key in ("meter_latitude", "meter_longitude"):
            return "°"
        if self.key == "last_hour_temperature":
            return {"FAHRENHEIT": "°F", "CELSIUS": "°C", "°F": "°F", "°C": "°C"}.get(
                self.hourly_entry().get("temp_unit")
            )
        if self.key == "last_hour_rainfall":
            return {"IN": "in", "INCH": "in", "INCHES": "in", "MM": "mm"}.get(
                str(self.hourly_entry().get("rain_unit")).upper()
            )
        return None

    @property
    def last_reset(self):
        """Retain legacy daily/billing statistic behavior during migration."""
        tz = ZoneInfo(self.coordinator.hass.config.time_zone)
        now = datetime.now(tz)
        if self.key == "daily_usage" or (self.utility == "water" and self.key == "daily_fee"):
            return now.replace(hour=0, minute=0, second=0, microsecond=0)
        if self.key == "billing_usage" or (self.utility == "water" and self.key == "billing_cost"):
            return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if self.key == "last_hour_usage":
            return now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        return None

    @property
    def native_value(self):
        data = self.hourly_entry() if self.key.startswith("last_hour_") else self.coordinator.data
        value = data.get(FIELDS.get(self.key, FRESHNESS_FIELDS.get(self.key)))
        if self.key in ("last_read", "last_hour_timestamp", "latest_meter_read"):
            return timestamp(value)
        if self.key == "usage_unit":
            return normalized_unit(value)
        if self.key in USAGE_KEYS or self.key in ("billing_cost", "daily_fee"):
            source = data.get("usage_unit", data.get("usageUnit"))
            converted = convert_usage(
                value, source, self.settings["unit_type"], float(self.settings.get("gas_heat_content_factor", 1))
            )
            if self.key in ("billing_cost", "daily_fee"):
                return estimate_cost(converted, self.utility, self.settings, self.key == "billing_cost")
            return round(converted, 6) if converted is not None else None
        return value


class SensusDataHealthSensor(CoordinatorEntity, SensorEntity):
    """Show which recent days have usable archived readings."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["complete", "overdue", "incomplete", "overdue_and_incomplete", "unknown"]

    def __init__(self, entry):
        super().__init__(entry.runtime_data.health)
        utility = self.coordinator.summary.settings["utility"].title()
        self._attr_name = f"Sensus Analytics {utility} Data Health"
        self._attr_unique_id = unique_id(entry, "data_health")
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @property
    def native_value(self):
        return (self.coordinator.data or {}).get("status")

    @property
    def extra_state_attributes(self):
        return {key: val for key, val in (self.coordinator.data or {}).items() if key != "status"}
