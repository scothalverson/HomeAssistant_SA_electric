"""Configure a meter or migrate an installed gas/water integration."""

from urllib.parse import urlsplit

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import AuthenticationError, SensusAnalyticsApiClient, SensusAnalyticsApiClientError
from .const import DOMAIN, LEGACY_DOMAINS, UNITS, UTILITIES
from .data import settings
from .health import DEFAULT_HOURLY_GRACE, DEFAULT_METER_AGE


def meter_schema(data):
    utility = data.get("utility", "electric")
    schema = {
        vol.Required("base_url", default=data.get("base_url", "")): str,
        vol.Required("username", default=data.get("username", "")): str,
        vol.Required("password", default=data.get("password", "")): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        ),
        vol.Required("account_number", default=data.get("account_number", "")): str,
        vol.Required("meter_number", default=data.get("meter_number", "")): str,
        vol.Required("unit_type", default=data.get("unit_type", UNITS[utility][0])): vol.In(UNITS[utility]),
        vol.Required("update_interval_minutes", default=data.get("update_interval_minutes", 5)): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=1440)
        ),
        vol.Required("data_alerts", default=data.get("data_alerts", True)): bool,
        vol.Required("hourly_grace_hour", default=data.get("hourly_grace_hour", DEFAULT_HOURLY_GRACE)): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=23)
        ),
        vol.Required("meter_stale_hours", default=data.get("meter_stale_hours", DEFAULT_METER_AGE)): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=720)
        ),
    }
    fields = {
        "electric": {"electric_commodity_price": 0, "electric_solar_credit_price": 0, "electric_service_fee": 0},
        "gas": {
            "gas_commodity_fixed_price": 0,
            "gas_commodity_variable_price": 0,
            "gas_service_fee": 0,
            "gas_heat_content_factor": 1,
        },
        "water": {
            "service_fee": 0,
            "tier1_gallons": 0,
            "tier1_price": 0,
            "tier2_gallons": 0,
            "tier2_price": 0,
            "tier3_price": 0,
        },
    }[utility]
    for key, default in fields.items():
        validator = (
            vol.All(vol.Coerce(float), vol.Range(min=0.000001))
            if key == "gas_heat_content_factor"
            else cv.positive_float
        )
        schema[vol.Required(key, default=data.get(key, default))] = validator
    return vol.Schema(schema)


async def validate(hass, data):
    """Test the actual selected meter, not just the login redirect."""
    url = urlsplit(data["base_url"])
    if (
        url.scheme not in ("http", "https")
        or not url.netloc
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        return "invalid_url"
    data["base_url"] = data["base_url"].rstrip("/") + "/"
    session = async_create_clientsession(hass, auto_cleanup=False, cookie_jar=aiohttp.CookieJar())
    try:
        from datetime import timedelta

        from homeassistant.util import dt as dt_util

        await SensusAnalyticsApiClient(session, data).async_get_data(
            account_number=data["account_number"],
            meter_number=data["meter_number"],
            target_date=dt_util.now() - timedelta(days=1),
        )
    except AuthenticationError:
        return "invalid_auth"
    except SensusAnalyticsApiClientError:
        return "cannot_connect"
    finally:
        session.detach()
    return None


def meter_identity(data):
    """Portals may reuse account and meter numbers across utilities."""
    return f"{data['base_url'].rstrip('/').lower()}|{data['utility']}|{data['account_number']}|{data['meter_number']}"


class SensusAnalyticsConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id="user", menu_options=["utility", "migrate"])

    async def async_step_utility(self, user_input=None):
        if user_input is not None:
            self._data = dict(user_input)
            return await self.async_step_meter()
        return self.async_show_form(
            step_id="utility", data_schema=vol.Schema({vol.Required("utility", default="electric"): vol.In(UTILITIES)})
        )

    async def async_step_meter(self, user_input=None):
        errors = {}
        if user_input is not None:
            data = {**self._data, **user_input}
            if error := await validate(self.hass, data):
                errors["base"] = error
            else:
                await self.async_set_unique_id(meter_identity(data))
                self._abort_if_unique_id_configured()
                # Also detect older electric entries with their original unique ID.
                if any(meter_identity(settings(e)) == meter_identity(data) for e in self._async_current_entries()):
                    return self.async_abort(reason="already_configured")
                return self.async_create_entry(title=f"Sensus Analytics ({data['utility'].title()})", data=data)
        return self.async_show_form(step_id="meter", data_schema=meter_schema(self._data), errors=errors)

    async def async_step_migrate(self, user_input=None):
        sources = {
            e.entry_id: e
            for e in self.hass.config_entries.async_entries()
            if e.domain in LEGACY_DOMAINS and not e.disabled_by
        }
        imported = {e.data.get("legacy_entry_id") for e in self._async_current_entries()}
        sources = {key: e for key, e in sources.items() if key not in imported}
        if not sources:
            return self.async_abort(reason="no_legacy_entries")
        errors = {}
        if user_input is not None:
            source = sources.get(user_input["legacy_entry_id"])
            if source is None:
                return self.async_abort(reason="no_legacy_entries")
            self._data = {**settings_legacy(source), "legacy_entry_id": source.entry_id}
            return await self.async_step_meter()
        return self.async_show_form(
            step_id="migrate",
            data_schema=vol.Schema(
                {vol.Required("legacy_entry_id"): vol.In({key: e.title for key, e in sources.items()})}
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data):
        self._reauth_entry = self._get_reauth_entry()
        self._data = settings(self._reauth_entry)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        errors = {}
        if user_input is not None:
            data = {**self._data, **user_input}
            if error := await validate(self.hass, data):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(self._reauth_entry, data_updates=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required("username", default=self._data["username"]): str,
                    vol.Required("password"): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return SensusAnalyticsOptionsFlow()


def settings_legacy(entry):
    """Normalize old gas and water data with options taking precedence."""
    from types import SimpleNamespace

    return settings(
        SimpleNamespace(data={**entry.data, "utility": LEGACY_DOMAINS[entry.domain]}, options=entry.options)
    )


class SensusAnalyticsOptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        current = settings(self.config_entry)
        errors = {}
        if user_input is not None:
            data = {**current, **user_input}
            if error := await validate(self.hass, data):
                errors["base"] = error
            elif any(
                e.entry_id != self.config_entry.entry_id and meter_identity(settings(e)) == meter_identity(data)
                for e in self.hass.config_entries.async_entries(DOMAIN)
            ):
                errors["base"] = "already_configured"
            elif any(data[key] != current[key] for key in ("base_url", "account_number", "meter_number", "unit_type")):
                # Statistics and tariffs depend on these identities and units. Add another entry instead.
                errors["base"] = "identity_change"
            else:
                return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(step_id="init", data_schema=meter_schema(current), errors=errors)
