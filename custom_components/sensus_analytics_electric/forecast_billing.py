"""Price synthetic hours in isolation. Never import them into utility statistics."""

from copy import copy
from datetime import date
from statistics import fmean

from .coverage import day_hours, days_in_range
from .dpu import cycle_start, next_cycle_start
from .forecast_model import DAY, components, normal
from .units import estimate_cost


def period(tariffs, today):
    read_day, overrides = (tariffs.read_day, tariffs.overrides) if tariffs else (1, {})
    first = cycle_start(today, read_day, overrides)
    return first, next_cycle_start(first, read_day, overrides)


def price(settings, tariffs, hours, first):
    utility = settings["utility"]
    if tariffs is None:
        return estimate_cost(sum(hours.values()), utility, settings, True)
    if first < tariffs.start or not tariffs.rate_on(utility, first):
        return None
    costs, _, bill, _ = tariffs.calculate(utility, settings["unit_type"], hours, first)
    return round(bill, 2) if bill is not None and len(costs) == len(hours) else None


def score_bills(journal, settings, tariffs, zone, usage, today):
    """Reprice complete cycles after corrections. Compare paired, as-issued estimates only."""
    pairs = []
    for stamp, record in list(journal.items()):
        day = date.fromisoformat(stamp)
        if (today - day).days > 365:
            del journal[stamp]
            continue
        first, end = period(tariffs, day)
        if end > today or record["first"] != str(first) or record["end"] != str(end) or record["standard"] is None:
            continue
        keys = (first, end)
        if pairs and pairs[-1][:2] == keys:
            actual = pairs[-1][2]
        else:
            hours = {h for d in days_in_range(first, end - DAY) for h in day_hours(d, zone)}
            if not hours.issubset(usage):
                continue
            actual = price(settings, tariffs, {h: usage[h] for h in hours}, first)
            if actual is None:
                continue
        pairs.append((first, end, actual, record))
    return {
        "scored_bill_forecasts": len(pairs),
        "scored_cycles": len({p[0] for p in pairs}),
        **{
            f"{k}_bill_mae": round(fmean(abs(actual - r[k]) for _, _, actual, r in pairs), 2) if pairs else None
            for k in ("shadow", "standard")
        },
    }


def profiles(rows, usage, zone):
    """Learn weekday and weekend time-of-use patterns from complete recent days."""
    shape = [[0.0] * 24 for _ in range(2)]
    for day, _, _ in rows[-84:]:
        totals = shape[int(day.weekday() >= 5)]
        for hour in sorted(day_hours(day, zone)):
            totals[hour.astimezone(zone).hour] += max(0, usage[hour])
    return shape


def daily_forecast(settings, tariffs, zone, hours, outlook, today):
    """Daily usage charges with local tariff tiers and TOU, excluding one-off cycle fees."""
    costs = {}
    utility = settings["utility"]
    if tariffs:
        breakdown = {}
        tariffs.calculate(utility, settings["unit_type"], hours, today, breakdown=breakdown)
        costs = {hour: charge.usage for hour, charge in breakdown.items()}
    else:
        volume = 0
        month = None
        for hour, amount in sorted(hours.items()):
            day = hour.astimezone(zone).date()
            if month != day.month:
                month = day.month
                volume = 0
            costs[hour] = estimate_cost(volume + amount, utility, settings) - estimate_cost(volume, utility, settings)
            volume += amount
    points = []
    for day in sorted(outlook):
        keys = day_hours(day, zone)
        if keys.issubset(costs):
            high, rain = outlook[day]
            points.append(
                {"date": str(day), "cost": round(sum(costs[k] for k in keys), 2), "high_c": high, "rain_mm": rain}
            )
    return points


def projection(settings, tariffs, zone, today, usage, history, outlook, rows, model):
    first, end = period(tariffs, today)
    chart_end = max(end, min(today + 16 * DAY, max(outlook, default=today) + DAY))
    attrs = {"period_start": str(first), "period_end": str(end - DAY)}
    if settings["utility"] == "gas" and tariffs and today < tariffs.gas_end < chart_end:
        # Only the local forecast copy carries a published price beyond its validity.
        attrs["gas_rate_assumed_from"] = str(tariffs.gas_end)
        tariffs = copy(tariffs)
        tariffs.gas_end = chart_end
    shape = profiles(rows, usage, zone)
    scenarios = {k: {} for k in ("low", "bill", "high", "baseline", "with_heat")}
    known = seasonal = 0
    chart = {}
    for day in days_in_range(first, chart_end - DAY):
        hours = sorted(day_hours(day, zone))
        wx = history.get(day) or outlook.get(day)
        if not wx:
            wx = normal(day, history)
            seasonal += int(today <= day < end)
        base, heat, cool = components(model, day, wx)
        value = max(0, base + heat + cool)
        # Illustrate daily residual sensitivity. These are not confidence limits.
        spread = model["scatter"]
        totals = {
            "low": max(0, value - spread),
            "bill": value,
            "high": value + spread,
            "baseline": max(0, base),
            "with_heat": max(0, base + heat),
        }
        weights = [shape[int(day.weekday() >= 5)][h.astimezone(zone).hour] for h in hours]
        scale = sum(weights)
        for hour, weight in zip(hours, weights, strict=True):
            fraction = weight / scale if scale else 1 / len(hours)
            chart[hour] = usage.get(hour, value * fraction)
            if day >= end:
                continue
            if hour in usage:
                known += 1
            for key, amount in totals.items():
                scenarios[key][hour] = usage.get(hour, amount * fraction)
    attrs["daily_forecast"] = daily_forecast(settings, tariffs, zone, chart, outlook, today)
    amounts = {k: price(settings, tariffs, hours, first) for k, hours in scenarios.items()}
    attrs.update(observed_hours=known, modeled_hours=len(scenarios["bill"]) - known, seasonal_days=seasonal)
    if any(v is None for v in amounts.values()):
        return {**attrs, "status": "Missing rates"}
    return {
        **attrs,
        "bill": amounts["bill"],
        "low": amounts["low"],
        "high": amounts["high"],
        "observed_and_base_cost": amounts["baseline"],
        "remaining_cold_cost": round(amounts["with_heat"] - amounts["baseline"], 2),
        "remaining_hot_cost": round(amounts["bill"] - amounts["with_heat"], 2),
    }
