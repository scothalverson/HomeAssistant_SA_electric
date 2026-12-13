"""Native Home Assistant forms for meter prices and effective-dated schedules."""

from copy import deepcopy
from datetime import date, datetime
from functools import partial
from math import isfinite
from zoneinfo import ZoneInfo

import aiohttp
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.helpers.json import save_json
from homeassistant.util.json import load_json_object
from pypdf.errors import PyPdfError

from .const import DOMAIN
from .data import pricing_mode
from .dpu import RATE_FILE, ZONE, DpuTariffs, cycle_start, schedule
from .dpu_gas_schedule import async_download_schedule, effective_date, next_rate_date, profile_lock, read_pdf_rates

METERS = {"electric": "Electricity", "gas": "Natural gas", "water": "Water"}
MODES = {"simple": "Simple", "advanced": "Advanced", "dpu": "Los Alamos DPU"}
GAS_UPDATES = {
    "external": "Existing automation",
    "automatic": "Daily at 8:15 AM",
    "manual": "Manual only",
}
WEEKDAYS = {
    str(i): day for i, day in enumerate(("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"))
}
MONTHS = {str(i): date(2000, i, 1).strftime("%B") for i in range(1, 13)}
DATE = selector.DateSelector()


def amount(unit):
    return selector.NumberSelector({"mode": "box", "min": 0, "step": "any", "unit_of_measurement": unit})


def choices(items, multiple=False, *, mode="dropdown"):
    return selector.SelectSelector(
        {"options": [{"value": k, "label": v} for k, v in items.items()], "multiple": multiple, "mode": mode}
    )


def simple_schema(data, currency):
    utility = data["utility"]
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
    unit = data["unit_type"]

    def suffix(key):
        if key.endswith("service_fee"):
            return currency
        if key.endswith("_gallons"):
            return unit
        if key == "gas_heat_content_factor":
            return "therm/CCF"
        return f"{currency}/{unit}"

    return vol.Schema({vol.Required(k, default=data.get(k, v)): amount(suffix(k)) for k, v in fields.items()})


def preset(today):
    """Initial DPU residential defaults for a new installation, never a live quote."""
    start = cycle_start(today, 1, {})
    return {
        "start_date": start.isoformat(),
        "meter_read_day": 1,
        "electric": {"on_peak": 0.197, "off_peak": 0.11, "demand": 1.0, "service_fee": 22.50, "tax": 0.076875},
        "water": {
            "tax": 0.05,
            "rates": [
                {"start": "2026-10-01", "flat": 8.13, "peak": [8.13, 8.94, 9.84], "service_fee": 18.03},
                {"start": "2027-10-01", "flat": 8.78, "peak": [8.78, 9.66, 10.62], "service_fee": 19.47},
            ],
        },
        "gas": {
            "tax": 0.076875,
            "service_fee": 15.53,
            "elevation_factor": 0.78,
            "updates": "automatic",
            "rates": [],
            "rates_end": effective_date(today).isoformat(),
        },
    }


def price_unit(utility, dpu, meter_unit):
    if utility == "electric":
        return "kWh"
    if dpu:
        return "therm" if utility == "gas" else "1,000 gal"
    return meter_unit


def rate_schema(utility, dpu, row, allow_delete, *, currency="USD", meter_unit="gal"):
    """The same fields are used for creating a rate and correcting an existing one."""
    fields = {vol.Required("start", default=row["start"]): DATE}

    unit = price_unit(utility, dpu, meter_unit)

    def number(key, default=0, suffix=None):
        field = amount(suffix if suffix is not None else f"{currency}/{unit}")
        if default is None and key not in row:
            fields[vol.Required(key)] = field
        else:
            fields[vol.Required(key, default=row.get(key, default))] = field

    number("service_fee", suffix=currency)
    number("tax_percent", round(row.get("tax", 0) * 100, 8), "%")
    if utility == "electric":
        number("demand", suffix=f"{currency}/kW")
        for key in ("off_peak", "on_peak", "export_credit"):
            number(key)
        for key, default in (("peak_start", 17), ("peak_end", 23)):
            fields[vol.Required(key, default=str(row.get(key, default)))] = choices(
                {str(i): f"{i:02d}:00" for i in range(24)}
            )
        fields[vol.Required("weekdays", default=row.get("weekdays", list(WEEKDAYS)))] = choices(WEEKDAYS, True)
    elif utility == "water":
        number("flat")
        number("first", 9000 if dpu else 0, meter_unit)
        number("second", 6000 if dpu else 0, meter_unit)
        for i, price in enumerate(row.get("peak", [0, 0, 0]), 1):
            number("tier_" + str(i), price)
    elif dpu:
        number("price", None)
        number("heat_content", None, "therm/CCF")
        number("elevation_factor", 1, "×")
    else:
        number("fixed_price")
        number("variable_price")
    if utility != "gas":
        for key, default in (
            ("first_month", 5 if dpu and utility == "water" else 1),
            ("last_month", 9 if dpu and utility == "water" else 12),
        ):
            fields[vol.Required(key, default=str(row.get(key, default)))] = choices(MONTHS)
    if allow_delete:
        fields[vol.Required("remove_rate", default=False)] = bool
    return vol.Schema(fields)


def numbers_valid(values):
    return all(isfinite(v) and v >= 0 for v in values.values() if isinstance(v, (int, float)))


def update_schedule(profile, utility, selected, values, dpu):
    """Apply a single validated change to a copy, retaining earlier and future prices."""
    updated = deepcopy(profile)
    section = updated.setdefault(utility, {})
    rows = {row["start"]: row for row in schedule(profile, utility)}
    old = rows.pop(selected, {})
    row = dict(values)
    if row.pop("remove_rate", False):
        if not old or not rows:
            raise ValueError("last_rate")
    else:
        if row["start"] in rows:
            raise ValueError("duplicate")
        if not numbers_valid(row) or row["tax_percent"] > 100:
            raise ValueError("invalid_rate")
        row["tax"] = round(row.pop("tax_percent") / 100, 10)
        for key in ("peak_start", "peak_end", "first_month", "last_month"):
            if key in row:
                row[key] = int(row[key])
        if utility == "electric":
            if not row["weekdays"] or row["peak_start"] == row["peak_end"]:
                raise ValueError("invalid_hours")
        elif utility == "water":
            row["peak"] = [row.pop("tier_" + str(i)) for i in (1, 2, 3)]
        elif dpu:
            if row["heat_content"] <= 0 or row["elevation_factor"] <= 0:
                raise ValueError("invalid_factor")
            if date.fromisoformat(row["start"]).day != 8:
                raise ValueError("gas_date")
        rows[row["start"]] = {**old, **row}
    if utility == "gas" and dpu:
        end = date.fromisoformat(section["rates_end"])
        if end.day != 8 or section["rates_end"] <= max(rows):
            raise ValueError("gas_end")
        cursor = date.fromisoformat(min(rows))
        while cursor < end:
            if cursor.isoformat() not in rows:
                raise ValueError("gas_gap")
            cursor = next_rate_date(cursor)
    elif min(rows) > profile["start_date"]:
        raise ValueError("coverage")
    if utility == "electric":
        # Single-rate profiles used to keep electric values at the top level.
        updated[utility] = section = {}
    section["rates"] = [rows[k] for k in sorted(rows)]
    return updated


async def save_profile(hass, previous, profile):
    """Reject stale forms instead of losing a concurrent edit or county update."""
    path = hass.config.path(RATE_FILE)
    async with profile_lock(hass):
        if await hass.async_add_executor_job(load_json_object, path) != previous:
            raise ValueError("stale")
        if previous == profile:
            return
        await hass.async_add_executor_job(partial(save_json, path, profile, atomic_writes=True))
    # A shared calendar may affect more than the entry being edited.
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        settings = entry.runtime_data.statistics.settings
        if pricing_mode(settings) != "dpu":
            continue
        utility = settings["utility"]
        if any(
            previous.get(k) != profile.get(k) for k in ("start_date", "meter_read_day", "actual_read_dates", utility)
        ):
            hass.config_entries.async_schedule_reload(entry.entry_id)


def rate_summary(row, currency, unit, meter_unit):
    """Keep units and time windows visible on the final confirmation screen."""
    if row.get("remove_rate"):
        return "The remaining dates will determine prices for this period."
    lines = [f"Service fee {row['service_fee']} {currency} per cycle · Tax {row['tax_percent']}%"]
    if "on_peak" in row:
        days = (
            "Every day"
            if set(row["weekdays"]) == WEEKDAYS.keys()
            else ", ".join(name[:3] for key, name in WEEKDAYS.items() if key in row["weekdays"])
        )
        lines.extend(
            [
                f"Off-peak {row['off_peak']} · Peak {row['on_peak']} {currency}/kWh",
                f"{days} from {int(row['peak_start']):02d}:00 until {int(row['peak_end']):02d}:00",
                f"Demand {row['demand']} {currency}/kW · Export credit {row['export_credit']} {currency}/kWh",
            ]
        )
    elif "flat" in row:
        lines.append(f"Off-season {row['flat']} {currency}/{unit}")
        for i, width in enumerate((row["first"], row["second"], 0), 1):
            size = f"{width} {meter_unit}" if width else "unlimited"
            lines.append(f"Tier {i} ({size}) at {row[f'tier_{i}']} {currency}/{unit}")
            if not width:
                break
    elif "heat_content" in row:
        lines.extend(
            [
                f"Gas {row['price']} {currency}/therm",
                f"Heat content {row['heat_content']} therm/CCF · Elevation factor {row['elevation_factor']}",
            ]
        )
    else:
        lines.append(f"Fixed {row['fixed_price']} + variable {row['variable_price']} {currency}/{unit}")
    if "first_month" in row:
        lines.append(f"Peak season runs from {MONTHS[row['first_month']]} through {MONTHS[row['last_month']]}.")
    return "\n\n".join(lines)


class RateFlow:
    """Rate editor shared by onboarding and the per-meter options menu."""

    async def async_step_rates(self, user_input=None):
        errors = {}
        if user_input is not None:
            self._mode = user_input["pricing_mode"]
            self._utility = self._data["utility"]
            self._dpu = self._mode == "dpu"
            if self._mode == "simple":
                return await self.async_step_simple()
            if self._dpu and (
                self.hass.config.currency != "USD"
                or self._data["unit_type"]
                not in {"electric": ("kWh", "MWh"), "water": ("gal",), "gas": ("CCF",)}[self._utility]
            ):
                errors["base"] = "dpu_unit"
            else:
                try:
                    self._today = datetime.now(ZONE if self._dpu else ZoneInfo(self.hass.config.time_zone)).date()
                    if self._dpu:
                        self._original = await self.hass.async_add_executor_job(
                            load_json_object, self.hass.config.path(RATE_FILE)
                        )
                        self._profile = deepcopy(self._original) or preset(self._today)
                        DpuTariffs(self._profile)
                    else:
                        self._profile = deepcopy(self._data.get("advanced_profile")) or {
                            "start_date": self._today.replace(day=1).isoformat(),
                            "meter_read_day": 1,
                        }
                    return await self.async_step_schedule()
                except HomeAssistantError, KeyError, TypeError, ValueError, AttributeError:
                    errors["base"] = "profile"
        return self.async_show_form(
            step_id="rates",
            description_placeholders={"utility": METERS[self._data["utility"]]},
            errors=errors,
            last_step=False,
            data_schema=vol.Schema(
                {vol.Required("pricing_mode", default=pricing_mode(self._data)): choices(MODES, mode="list")}
            ),
        )

    async def async_step_simple(self, user_input=None):
        errors = {}
        if user_input is not None:
            if not numbers_valid(user_input) or user_input.get("gas_heat_content_factor", 1) <= 0:
                errors["base"] = "invalid_rate"
            else:
                return self.finish_rates({**user_input, "pricing_mode": "simple", "dpu_tariffs": False})
        return self.async_show_form(
            step_id="simple",
            last_step=True,
            data_schema=self.add_suggested_values_to_schema(
                simple_schema(self._data, self.hass.config.currency), user_input
            ),
            errors=errors,
            description_placeholders={"unit": self._data["unit_type"], "currency": self.hass.config.currency},
        )

    async def async_step_schedule(self, user_input=None):
        errors = {}
        profile = self._profile
        rows = schedule(profile, self._utility)
        today = self._today.isoformat()
        dates = {r["start"]: r["start"] for r in reversed(rows)}
        current = next((d for d in dates if d <= today), min(dates, default="new"))
        if (
            current != "new"
            and current <= today
            and (self._utility != "gas" or not self._dpu or today < profile["gas"]["rates_end"])
        ):
            dates[current] += " · Current"
        dates["new"] = "Add a new effective date"
        gas = self._dpu and self._utility == "gas"
        if gas and today >= profile["gas"]["rates_end"]:
            current = "new"
        fields = {
            vol.Required("period", default=current): choices(dates),
            vol.Required("start_date", default=profile["start_date"]): DATE,
            vol.Required("meter_read_day", default=str(profile["meter_read_day"])): choices(
                {str(day): f"Day {day} of each month" for day in ((1, 8, 15, 22) if self._dpu else range(1, 32))}
            ),
            vol.Optional("actual_read_dates", default=", ".join(profile.get("actual_read_dates", []))): str,
        }
        if profile.get("actual_read_dates"):
            fields[vol.Required("clear_dates", default=False)] = bool
        if gas:
            section = profile["gas"]
            fields[vol.Required("updates", default=section.get("updates", "external"))] = choices(
                GAS_UPDATES, mode="list"
            )
            fields[
                vol.Required(
                    "rates_end",
                    default=max(section["rates_end"], next_rate_date(effective_date(self._today)).isoformat()),
                )
            ] = DATE
            fields[vol.Required("download_gas", default=not rows)] = bool
        if user_input is not None:
            try:
                actual = [
                    date.fromisoformat(v.strip())
                    for v in user_input.get("actual_read_dates", "").split(",")
                    if v.strip()
                ]
                if user_input.get("clear_dates"):
                    actual = []
                if len({d.replace(day=1) for d in actual}) != len(actual):
                    raise ValueError
            except ValueError:
                errors["actual_read_dates"] = "invalid_dates"
            published = {}
            if gas and user_input["download_gas"] and not errors:
                # Preview a verified rate without modifying the file or calling the service.
                requested = (
                    effective_date(self._today)
                    if user_input["period"] == "new"
                    else date.fromisoformat(user_input["period"])
                )
                try:
                    pdf = await async_download_schedule(self.hass)
                    published = (await self.hass.async_add_executor_job(read_pdf_rates, pdf, {requested}))[requested]
                except aiohttp.ClientError, TimeoutError, PyPdfError, ValueError:
                    errors["base"] = "county_unavailable"
            if not errors:
                self._selected = user_input["period"]
                self._draft = deepcopy(profile)
                if self._utility == "electric" and rows:
                    self._draft["electric"] = {"rates": rows}
                self._draft.update(
                    start_date=user_input["start_date"],
                    meter_read_day=int(user_input["meter_read_day"]),
                    actual_read_dates=[d.isoformat() for d in sorted(actual)],
                )
                if gas:
                    self._draft["gas"].update(updates=user_input["updates"], rates_end=user_input["rates_end"])
                values = {r["start"]: r for r in rows}
                section = profile.get(self._utility, {})
                row = {**section, **values.get(self._selected, values.get(current, rows[-1] if rows else {}))}
                if self._selected == "new":
                    row["start"] = (
                        effective_date(self._today).isoformat()
                        if gas
                        else (today if rows else user_input["start_date"])
                    )
                row.update(published)
                self._schema = rate_schema(
                    self._utility,
                    self._dpu,
                    row,
                    len(rows) > 1 and self._selected != "new",
                    currency=self.hass.config.currency,
                    meter_unit=self._data["unit_type"],
                )
                return await self.async_step_tariff()
        return self.async_show_form(
            step_id="schedule",
            errors=errors,
            last_step=False,
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), user_input),
            description_placeholders={
                "utility": METERS[self._utility],
                "mode": MODES[self._mode],
                "scope": "All DPU meters share these billing dates. Prices apply to this utility."
                if self._dpu
                else "These dates and prices apply only to this meter.",
            },
        )

    async def async_step_tariff(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                self._updated = update_schedule(self._draft, self._utility, self._selected, user_input, self._dpu)
                DpuTariffs(self._updated, advanced=not self._dpu)
            except ValueError as err:
                errors["base"] = str(err) if str(err).isidentifier() else "profile"
            else:
                action = "Remove" if user_input.get("remove_rate") else ("Add" if self._selected == "new" else "Edit")
                meter_unit = self._data["unit_type"]
                self._summary = rate_summary(
                    user_input, self.hass.config.currency, price_unit(self._utility, self._dpu, meter_unit), meter_unit
                )
                if self._dpu and self._utility == "gas":
                    gas = self._updated["gas"]
                    self._summary += (
                        f"\n\nGas updates · {GAS_UPDATES[gas['updates']]} · Coverage ends before {gas['rates_end']}."
                    )
                self._change = f"{action} {METERS[self._utility].lower()} rates effective {self._selected if action == 'Remove' else user_input['start']}"
                return await self.async_step_review()
        unit = price_unit(self._utility, self._dpu, self._data["unit_type"])
        return self.async_show_form(
            step_id="tariff",
            errors=errors,
            last_step=False,
            description_placeholders={
                "unit": unit,
                "currency": self.hass.config.currency,
                "utility": METERS[self._utility],
                "zone": "Mountain time" if self._dpu else self.hass.config.time_zone,
                "timing": (
                    "Service and demand fees use the rate at the start of the cycle."
                    if self._utility == "electric"
                    else "Gas prices start on the 8th. The service fee uses the rate at the start of the cycle."
                    if self._utility == "gas" and self._dpu
                    else "The service fee uses the rate at the start of the cycle."
                ),
            },
            data_schema=self.add_suggested_values_to_schema(self._schema, user_input),
        )

    async def async_step_review(self, user_input=None):
        errors = {}
        if user_input is not None:
            changes = {"pricing_mode": self._mode, "dpu_tariffs": self._dpu}
            if self._dpu:
                try:
                    await save_profile(self.hass, self._original, self._updated)
                    if pricing_mode(self._data) == "dpu":
                        # Shared-file edits already schedule the affected entries for reload.
                        changes = {}
                except ValueError:
                    return self.async_abort(reason="stale")
                except HomeAssistantError, OSError:
                    errors["base"] = "write_failed"
            else:
                changes["advanced_profile"] = self._updated
            if not errors:
                return self.finish_rates(changes)
        return self.async_show_form(
            step_id="review",
            data_schema=vol.Schema({}),
            errors=errors,
            last_step=True,
            description_placeholders={
                "change": self._change,
                "mode": MODES[self._mode],
                "summary": self._summary,
                "scope": "This changes the shared DPU schedule." if self._dpu else "This changes one meter.",
                "exceptions": ", ".join(self._updated["actual_read_dates"]) or "None",
                "day": str(self._updated["meter_read_day"]),
                "start": self._updated["start_date"],
            },
        )
