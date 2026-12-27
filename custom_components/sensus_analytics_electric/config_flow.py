"""Configure a meter or migrate an installed gas/water integration."""

from urllib.parse import urlsplit

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import AuthenticationError, SensusAnalyticsApiClient, SensusAnalyticsApiClientError
from .const import DOMAIN, LEGACY_DOMAINS, UNITS
from .data import pricing_mode, settings
from .forecast_flow import ForecastFlow
from .health import DEFAULT_HOURLY_GRACE, DEFAULT_METER_AGE
from .rate_flow import METERS, MODES, RateFlow, choices

SETTINGS = {
    "forecast": "Weather and bill forecast",
    "rates": "Rates and billing",
    "alerts": "Data updates and alerts",
    "meter": "Meter and sign-in",
}
SETUP = {"utility": "Add a new meter", "migrate": "Replace a gas or water integration"}
PASSWORD = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))


def alert_fields(data):
    return {
        vol.Required("update_interval_minutes", default=data.get("update_interval_minutes", 5)): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=1440)
        ),
        vol.Required("data_alerts", default=data.get("data_alerts", True)): bool,
        vol.Required("hourly_grace_hour", default=str(data.get("hourly_grace_hour", DEFAULT_HOURLY_GRACE))): choices(
            {str(hour): f"{hour % 12 or 12}:00 {'AM' if hour < 12 else 'PM'} ({hour:02d}:00)" for hour in range(24)}
        ),
        vol.Required("meter_stale_hours", default=data.get("meter_stale_hours", DEFAULT_METER_AGE)): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=720)
        ),
    }


def meter_schema(data):
    utility = data.get("utility", "electric")
    schema = {
        vol.Required("base_url", default=data.get("base_url", "")): str,
        vol.Required("username", default=data.get("username", "")): str,
        (vol.Optional("password") if data.get("password") else vol.Required("password")): PASSWORD,
        vol.Required("account_number", default=data.get("account_number", "")): str,
        vol.Required("meter_number", default=data.get("meter_number", "")): str,
        vol.Required("unit_type", default=data.get("unit_type", UNITS[utility][0])): vol.In(UNITS[utility]),
        **alert_fields(data),
    }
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


class SensusAnalyticsConfigFlow(RateFlow, config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        if user_input is not None:
            if user_input["setup"] == "migrate":
                return await self.async_step_migrate()
            return await self.async_step_utility()
        return self.async_show_form(
            step_id="user",
            last_step=False,
            data_schema=vol.Schema({vol.Required("setup", default="utility"): choices(SETUP, mode="list")}),
        )

    async def async_step_utility(self, user_input=None):
        if user_input is not None:
            self._data = dict(user_input)
            return await self.async_step_meter()
        return self.async_show_form(
            step_id="utility",
            last_step=False,
            data_schema=vol.Schema({vol.Required("utility", default="electric"): choices(METERS, mode="list")}),
        )

    async def async_step_meter(self, user_input=None):
        errors = {}
        if user_input is not None:
            data = {**self._data, **user_input}
            if "hourly_grace_hour" in data:
                data["hourly_grace_hour"] = int(data["hourly_grace_hour"])
            if keep_password := self._data.get("password") and not user_input.get("password"):
                data["password"] = self._data["password"]
            if keep_password and data["base_url"].rstrip("/") != self._data["base_url"].rstrip("/"):
                errors["password"] = "portal_password"
            elif error := await validate(self.hass, data):
                errors["base"] = error
            else:
                await self.async_set_unique_id(meter_identity(data))
                self._abort_if_unique_id_configured()
                # Also detect older electric entries with their original unique ID.
                if any(meter_identity(settings(e)) == meter_identity(data) for e in self._async_current_entries()):
                    return self.async_abort(reason="already_configured")
                self._data = data
                return await self.async_step_rates()
        return self.async_show_form(
            step_id="meter",
            last_step=False,
            data_schema=meter_schema(self._data),
            errors=errors,
            description_placeholders={"utility": METERS[self._data["utility"]]},
        )

    def finish_rates(self, changes):
        data = {**self._data, **changes}
        return self.async_create_entry(title=f"Sensus Analytics ({data['utility'].title()})", data=data)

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
            last_step=False,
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
                # An old sign-in saved through Configure would otherwise override the new one.
                options = {k: v for k, v in self._reauth_entry.options.items() if k not in user_input}
                return self.async_update_reload_and_abort(self._reauth_entry, data_updates=user_input, options=options)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required("username", default=self._data["username"]): str,
                    vol.Required("password"): PASSWORD,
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


class SensusAnalyticsOptionsFlow(ForecastFlow, RateFlow, config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        self._data = settings(self.config_entry)
        if user_input is not None:
            if user_input["setting"] == "forecast":
                return await self.async_step_forecast()
            if user_input["setting"] == "alerts":
                return await self.async_step_alerts()
            if user_input["setting"] == "meter":
                return await self.async_step_meter()
            return await self.async_step_rates()
        return self.async_show_form(
            step_id="init",
            last_step=False,
            description_placeholders={
                "utility": METERS[self._data["utility"]],
                "mode": MODES[pricing_mode(self._data)],
                "unit": self._data["unit_type"],
            },
            data_schema=vol.Schema({vol.Required("setting", default="rates"): choices(SETTINGS, mode="list")}),
        )

    async def async_step_alerts(self, user_input=None):
        if user_input is not None:
            return self.finish_rates({**user_input, "hourly_grace_hour": int(user_input["hourly_grace_hour"])})
        return self.async_show_form(
            step_id="alerts",
            last_step=True,
            description_placeholders={"utility": METERS[self._data["utility"]]},
            data_schema=vol.Schema(alert_fields(self._data)),
        )

    def finish_rates(self, changes):
        return self.async_create_entry(title="", data={**self.config_entry.options, **changes})

    async def async_step_meter(self, user_input=None):
        current = settings(self.config_entry)
        errors = {}
        if user_input is not None:
            changes = {"username": user_input["username"]}
            if user_input.get("password"):
                changes["password"] = user_input["password"]
            if error := await validate(self.hass, {**current, **changes}):
                errors["base"] = error
            else:
                return self.finish_rates(changes)
        return self.async_show_form(
            step_id="meter",
            last_step=True,
            errors=errors,
            description_placeholders={
                "utility": METERS[current["utility"]],
                "unit": current["unit_type"],
                "portal": urlsplit(current["base_url"]).hostname,
                "account": str(current["account_number"])[-4:],
                "meter": str(current["meter_number"])[-4:],
            },
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "username", default=user_input["username"] if user_input else current["username"]
                    ): str,
                    vol.Optional("password"): PASSWORD,
                }
            ),
        )
