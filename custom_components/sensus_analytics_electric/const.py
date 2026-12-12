"""Constants shared by all three Sensus utility types."""

from logging import getLogger

DOMAIN = "sensus_analytics_electric"  # Keep existing electric config entries and statistics.
DEFAULT_NAME = "Sensus Analytics"
LOGGER = getLogger(__package__)
CONF_BASE_URL = "base_url"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"  # nosec
CONF_ACCOUNT_NUMBER = "account_number"
CONF_METER_NUMBER = "meter_number"
CONF_ELECTRIC_METER_NUMBER = "electric_meter_number"
CONF_UNIT_TYPE = "unit_type"
DEFAULT_UNIT_TYPE = "gal"
UNIT_CCF = "CCF"
UNIT_GALLONS = "gal"
UTILITIES = ("electric", "gas", "water")
UNITS = {"electric": ("kWh", "MWh"), "gas": ("CCF", "ft³", "m³", "therm"), "water": ("gal", "CCF", "ft³", "m³")}
LEGACY_DOMAINS = {"sensus_analytics_gas": "gas", "sensus_analytics": "water"}
