"""Utility sensors with stable IDs and explicit units."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.const import UnitOfPower
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .data import pricing_mode
from .dpu import COST_UPDATED, HOUR, ZONE
from .forecast import SIGNAL, ForecastSensor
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
DEMAND_SENSORS = (
    SensorEntityDescription(
        key="peak_demand",
        name="Peak Demand",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
        icon="mdi:chart-bell-curve",
    ),
    SensorEntityDescription(
        key="peak_demand_time",
        name="Peak Demand Time",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:clock-outline",
    ),
    SensorEntityDescription(
        key="demand_charge",
        name="Demand Charge",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="USD",
        suggested_display_precision=2,
        icon="mdi:cash",
    ),
    SensorEntityDescription(
        key="demand_headroom",
        name="Demand Headroom",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
        icon="mdi:arrow-expand-vertical",
    ),
)


def unique_id(entry, key):
    """Keep electric IDs, and reuse imported water/gas registry identities."""
    if key in entry.data.get("legacy_unique_ids", {}):
        return entry.data["legacy_unique_ids"][key]
    suffix = "last_hour_electric_usage" if key == "last_hour_usage" else key
    return f"{DOMAIN}_{entry.entry_id}_{suffix}"


async def async_setup_entry(hass, entry, async_add_entities):
    """Create meter sensors and the optional DPU billing total."""
    coordinator = entry.runtime_data.coordinator
    sensors = [
        SensusSensor(coordinator, entry, key)
        for key in FIELDS | FRESHNESS_FIELDS
        if key != "last_hour_rainfall" or coordinator.settings["utility"] == "water"
    ]
    sensors.append(SensusDataHealthSensor(entry))
    if coordinator.settings["utility"] == "electric" and entry.runtime_data.statistics.costs is not None:
        sensors.append(SensusBillingTotal(coordinator, entry))
        sensors.extend(SensusDemandSensor(coordinator, entry, description) for description in DEMAND_SENSORS)
    if forecast := getattr(entry.runtime_data.statistics, "forecast", None):
        sensors.append(ForecastSensor(forecast))
        if forecast.settings["utility"] == "electric":
            sensors.append(ForecastSensor(forecast, total=True))
    async_add_entities(sensors)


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
        if pricing_mode(self.settings) != "simple" and self.key in ("billing_cost", "daily_fee", "billing_usage"):
            costs = self.entry.runtime_data.statistics.costs
            if costs is not None:
                self.async_on_remove(async_dispatcher_connect(self.hass, costs.signal, self.async_write_ha_state))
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
        if pricing_mode(self.settings) != "simple" and self.key == "billing_cost" and self.utility == "water":
            costs = self.entry.runtime_data.statistics.costs
            return costs.billing_start if costs is not None else None
        tz = ZoneInfo(self.coordinator.hass.config.time_zone)
        now = datetime.now(tz)
        if self.key == "daily_usage" or (self.utility == "water" and self.key == "daily_fee"):
            return now.replace(hour=0, minute=0, second=0, microsecond=0)
        if self.key == "billing_usage" and pricing_mode(self.settings) != "simple":
            costs = self.entry.runtime_data.statistics.costs
            if costs is not None:
                return costs.billing_start
        if self.key == "billing_usage" or (self.utility == "water" and self.key == "billing_cost"):
            return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if self.key == "last_hour_usage":
            return now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        return None

    @property
    def native_value(self):
        if pricing_mode(self.settings) != "simple" and self.key in ("billing_cost", "daily_fee"):
            costs = self.entry.runtime_data.statistics.costs
            if costs is None:
                return None
            estimate = costs.billing if self.key == "billing_cost" else costs.daily
            return round(estimate, 2) if estimate is not None else None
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


class SensusDemandSensor(CoordinatorEntity, SensorEntity):
    """Show the active DPU electric billing period's measured demand."""

    def __init__(self, coordinator, entry, description):
        super().__init__(coordinator)
        self.entity_description = description
        self.costs = entry.runtime_data.statistics.costs
        if description.key == "demand_charge":
            self._attr_native_unit_of_measurement = self.costs.currency
        self._attr_unique_id = unique_id(entry, description.key)
        self._attr_name = f"Sensus Analytics Electric {description.name}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, self.costs.signal, self.async_write_ha_state))

    @property
    def native_value(self):
        if (demand := self.costs.demand) is None:
            return None
        return {
            "peak_demand": round(demand.peak_kw, 6),
            "peak_demand_time": demand.peak_hour,
            "demand_charge": round(demand.charge, 2),
            "demand_headroom": round(demand.headroom_kw, 6),
        }[self.entity_description.key]

    @property
    def extra_state_attributes(self):
        if (demand := self.costs.demand) is None:
            return {}
        attrs = {
            "billing_period_start": self.costs.billing_start.astimezone(self.costs.zone).date().isoformat(),
            "billing_period_end": self.costs.billing_end.astimezone(self.costs.zone).date().isoformat(),
        }
        if self.entity_description.key == "demand_charge":
            attrs.update(rate_per_kw=demand.rate, charge_with_tax=round(demand.charge * (1 + demand.tax), 2))
        elif self.entity_description.key == "demand_headroom":
            attrs.update(
                latest_hour_start=demand.latest_hour.isoformat(),
                latest_hour_end=(demand.latest_hour + HOUR).isoformat(),
                latest_hour_kw=round(demand.latest_kw, 6),
            )
        return attrs


def bill_projection(meters, zone, today):
    """Select only explicitly promoted forecasts matching the live billing cycle."""
    standard = [meter.projected_billing for meter in meters]
    selected = standard.copy()
    promoted = []
    for index, meter in enumerate(meters):
        forecast = getattr(getattr(meter, "importer", None), "forecast", None)
        result = forecast.result if forecast else {}
        if (
            result.get("mode") == "primary"
            and result.get("bill") is not None
            and result.get("as_of") == str(today)
            and result.get("period_start") == str(meter.billing_start.astimezone(zone).date())
            and result.get("period_end") == str(meter.billing_end.astimezone(zone).date() - timedelta(days=1))
        ):
            selected[index] = result["bill"]
            promoted.append(meter.utility)
    attrs = {}
    if None not in standard:
        attrs["standard_projected_billing_cost"] = round(sum(standard), 2)
    if None not in selected:
        attrs["projected_billing_cost"] = round(sum(selected), 2)
        attrs["weather_projected_utilities"] = sorted(promoted)
    return attrs


class SensusBillingTotal(CoordinatorEntity, SensorEntity):
    """The combined electricity, gas and water cost for one DPU account."""

    _attr_name = "Sensus Analytics Total Billing Cost"
    _attr_has_entity_name = False
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self.portal = coordinator.settings.get("base_url")
        self.account = str(coordinator.settings["account_number"])
        self.mode = pricing_mode(coordinator.settings)
        self.zone = ZoneInfo(coordinator.hass.config.time_zone) if self.mode == "advanced" else ZONE
        if self.mode == "advanced":
            self._attr_native_unit_of_measurement = coordinator.hass.config.currency
        self._attr_unique_id = unique_id(entry, "total_billing_cost")
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, COST_UPDATED, self._cost_updated))
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL, self.async_write_ha_state))

    @callback
    def _cost_updated(self, account):
        if account == self.account:
            self.async_write_ha_state()

    def _cost_importers(self):
        meters = []
        for entry in self.hass.config_entries.async_loaded_entries(DOMAIN):
            importer = entry.runtime_data.statistics
            if (
                importer.costs is not None
                and importer.settings.get("base_url") == self.portal
                and str(importer.settings["account_number"]) == self.account
                and pricing_mode(importer.settings) == self.mode
            ):
                meters.append(importer.costs)
        return meters

    def _billing_period(self, meters):
        if len(meters) != 3 or {meter.utility for meter in meters} != {"electric", "gas", "water"}:
            return None
        start = meters[0].billing_start
        if start is None or any(meter.billing is None or meter.billing_start != start for meter in meters):
            return None
        return start, {f"{meter.utility}_cost": round(meter.billing, 2) for meter in meters}

    @property
    def native_value(self):
        if period := self._billing_period(self._cost_importers()):
            return round(sum(period[1].values()), 2)
        return None

    @property
    def last_reset(self):
        if period := self._billing_period(self._cost_importers()):
            return period[0]
        return None

    @property
    def extra_state_attributes(self):
        meters = self._cost_importers()
        attributes = {"recent_costs": {meter.utility: meter.recent_costs for meter in meters}}
        if period := self._billing_period(meters):
            start, costs = period
            attributes.update(billing_period_start=start.astimezone(self.zone).date().isoformat(), **costs)
            end = meters[0].billing_end
            if end is not None and all(meter.billing_end == end for meter in meters):
                attributes["billing_period_end"] = end.astimezone(self.zone).date().isoformat()
                attributes.update(bill_projection(meters, self.zone, datetime.now(self.zone).date()))
        return attributes


class SensusDataHealthSensor(CoordinatorEntity, SensorEntity):
    """Show which recent days have usable archived readings."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        "complete",
        "hourly_only",
        "historical_gaps",
        "overdue",
        "incomplete",
        "overdue_and_incomplete",
        "unknown",
    ]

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
