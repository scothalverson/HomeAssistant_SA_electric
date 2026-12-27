"""Opt-in per-meter forecast controls."""

from datetime import date

import voluptuous as vol
from homeassistant.helpers import selector

from .rate_flow import DATE, choices

SOURCES = {"off": "Off", "ha": "Use a Home Assistant weather entity", "open_meteo": "Open-Meteo · 16 days"}
EFFECT = {"auto": "Learn automatically", "on": "Include when supported by data", "off": "Ignore"}


def optional(data, key):
    return vol.Optional(key, description={"suggested_value": data[key]}) if key in data else vol.Optional(key)


class ForecastFlow:
    async def async_step_forecast(self, user_input=None):
        old = self._data.get("forecast", {})
        if user_input is not None:
            if user_input["source"] == "off":
                return self.finish_rates({"forecast": {"source": "off"}})
            self._source = user_input["source"]
            return await self.async_step_model()
        return self.async_show_form(
            step_id="forecast",
            last_step=False,
            data_schema=vol.Schema(
                {vol.Required("source", default=old.get("source", "off")): choices(SOURCES, mode="list")}
            ),
        )

    async def async_step_model(self, user_input=None):
        old = self._data.get("forecast", {})
        water = self._data["utility"] == "water"
        unit = str(self.hass.config.units.temperature_unit)
        errors = {}
        if user_input is not None:
            values = dict(user_input, source=self._source)
            for key in ("window", "cadence"):
                values[key] = int(values[key])
            for key in ("heat_point", "cool_point"):
                if key in values and unit == "°F":
                    values[key] = round((values[key] - 32) / 1.8, 4)
            if values.get("heat_point", -100) > values.get("cool_point", 100):
                errors["cool_point"] = "thresholds"
            try:
                values["exclude"] = sorted(
                    {
                        date.fromisoformat(s.strip()).isoformat()
                        for s in values.get("exclude", "").split(",")
                        if s.strip()
                    }
                )
            except ValueError:
                errors["exclude"] = "invalid_dates"
            if not errors:
                return self.finish_rates({"forecast": values})
        fields = {
            vol.Required("mode", default=old.get("mode", "shadow")): choices(
                {"shadow": "Shadow · compare only", "primary": "Primary · use the weather estimate"}, mode="list"
            )
        }
        if self._source == "ha":
            entities = self.hass.states.async_entity_ids("weather")
            defaults = (
                {"default": old["entity"]}
                if "entity" in old
                else {"default": entities[0]}
                if len(entities) == 1
                else {}
            )
            fields[vol.Required("entity", **defaults)] = selector.EntitySelector({"domain": "weather"})
        else:
            location = {"latitude": self.hass.config.latitude, "longitude": self.hass.config.longitude}
            fields[vol.Required("location", default=old.get("location", location))] = selector.LocationSelector(
                {"radius": False}
            )
        for name, low, high, default in (("window", 30, 730, 365), ("cadence", 1, 90, 7)):
            fields[vol.Required(name, default=old.get(name, default))] = selector.NumberSelector(
                {"mode": "box", "min": low, "max": high, "step": 1, "unit_of_measurement": "days"}
            )
        for key in ["cool"] if water else ["heat", "cool"]:
            fields[vol.Required(key, default=old.get(key, "auto"))] = choices(EFFECT)
            point = key + "_point"
            default = dict(old)
            if point in old and unit == "°F":
                default[point] = round(old[point] * 1.8 + 32, 2)
            fields[optional(default, point)] = selector.NumberSelector(
                {
                    "mode": "box",
                    "step": "any",
                    "min": -60,
                    "max": 130 if unit == "°F" else 55,
                    "unit_of_measurement": unit,
                }
            )
        fields[optional(old, "since")] = DATE
        fields[optional({"exclude": ", ".join(old["exclude"])} if old.get("exclude") else {}, "exclude")] = (
            selector.TextSelector()
        )
        return self.async_show_form(step_id="model", last_step=True, errors=errors, data_schema=vol.Schema(fields))
