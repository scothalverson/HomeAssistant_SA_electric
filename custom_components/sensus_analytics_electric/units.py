"""Lossless utility conversions and tariff estimates, independent of Home Assistant."""

from math import isfinite


def as_float(value):
    """Return a finite numeric value, preserving missing readings."""
    try:
        result = float(value)
    except TypeError, ValueError:
        return None
    return result if isfinite(result) else None


def normalized_unit(unit):
    """Normalize portal spellings to Home Assistant units."""
    return {
        "KWH": "kWh",
        "MWH": "MWh",
        "GAL": "gal",
        "GALLONS": "gal",
        "CF": "ft³",
        "FT3": "ft³",
        "M3": "m³",
        "THERM": "therm",
        "THERMS": "therm",
    }.get(str(unit).upper(), unit)


def convert_usage(value, source, target, heat_factor=1.0):
    """Convert volumes, energy or gas heat content; never relabel unknown units."""
    value = as_float(value)
    source, target = normalized_unit(source), normalized_unit(target)
    if value is None or source is None or target is None:
        return None
    if source == target:
        return value
    energy = {"kWh": 1, "MWh": 1000}
    volume = {"gal": 0.003785411784, "CCF": 2.8316846592, "ft³": 0.028316846592, "m³": 1}
    if source in energy and target in energy:
        return value * energy[source] / energy[target]
    if source == "therm" or target == "therm":
        if not heat_factor or heat_factor <= 0:
            return None
        if source == "therm" and target in volume:
            return value / heat_factor * volume["CCF"] / volume[target]
        if target == "therm" and source in volume:
            return value * volume[source] / volume["CCF"] * heat_factor
        return None
    if source in volume and target in volume:
        return value * volume[source] / volume[target]
    return None


def convert_volume(value, source, target):
    """Volume conversion used by the water history importer."""
    if normalized_unit(source) not in ("gal", "CCF", "ft³", "m³"):
        return None
    return convert_usage(value, source, target)


def estimate_cost(usage, utility, settings, include_service_fee=False):
    """Estimate charges in configured tariff units (not rounded display units)."""
    usage = as_float(usage)
    if usage is None:
        return None
    fee_key = "service_fee" if utility == "water" else f"{utility}_service_fee"
    cost = float(settings.get(fee_key, 0)) if include_service_fee else 0
    if utility == "electric":
        price = (
            settings.get("electric_commodity_price", 0)
            if usage >= 0
            else settings.get("electric_solar_credit_price", 0)
        )
        cost += usage * float(price)
    elif utility == "gas":
        cost += usage * (
            float(settings.get("gas_commodity_fixed_price", 0)) + float(settings.get("gas_commodity_variable_price", 0))
        )
    else:
        first, second = float(settings.get("tier1_gallons", 0)), float(settings.get("tier2_gallons", 0))
        p1, p2, p3 = (float(settings.get(k, 0)) for k in ("tier1_price", "tier2_price", "tier3_price"))
        if first == 0:
            cost += usage * p1
        else:
            cost += min(usage, first) * p1
            remaining = max(0, usage - first)
            cost += remaining * p2 if second == 0 else min(remaining, second) * p2 + max(0, remaining - second) * p3
    return round(cost, 2)
