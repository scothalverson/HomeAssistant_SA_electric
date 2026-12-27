"""Small local change-point models. All temperatures are daily highs in Celsius."""

from datetime import date, timedelta
from math import fsum
from statistics import fmean, median

DAY = timedelta(days=1)
MIN_DAYS = 28


def features(day, weather, heat, cool):
    high, rain = weather
    return (
        max(0, heat - high) if heat is not None else 0,
        max(0, high - cool) if cool is not None else 0,
        int(day.weekday() >= 5),
        min(10, rain or 0),
    )


def components(model, day, weather):
    cold, hot, weekend, rain = features(day, weather, model["heat"], model["cool"])
    base, h, c, w, r = model["weights"]
    return base + w * weekend + r * rain, cold * h, hot * c


def predict(model, day, weather):
    return max(0, sum(components(model, day, weather)))


def fit(rows, heat, cool, water):
    """Centered coordinate descent with modest shrinkage and directional constraints."""
    y = [v for _, _, v in rows]
    avg = fmean(y)
    columns = list(zip(*(features(d, wx, heat, cool) for d, wx, _ in rows), strict=True))
    means = list(map(fmean, columns))
    xs = [[v - m for v in col] for col, m in zip(columns, means, strict=True)]
    weights = [0.0] * 4
    residual = [v - avg for v in y]
    for _ in range(10):
        for i, x in enumerate(xs):
            if (i == 3 and not water) or not (norm := sum(v * v for v in x)):
                continue
            old = weights[i]
            new = (sum(v * e for v, e in zip(x, residual, strict=True)) / norm + old) / 1.025
            weights[i] = max(0, new) if i < 2 else min(0, new) if i == 3 else new
            residual = [e + (old - weights[i]) * v for e, v in zip(residual, x, strict=True)]
    base = avg - sum(v * w for v, w in zip(means, weights, strict=True))
    model = {"heat": heat, "cool": cool, "weights": [base, *weights]}
    # Follow sustained changes in occupancy or loads without chasing isolated spikes.
    offset = median(v - predict(model, d, wx) for d, wx, v in rows[-21:])
    model["weights"][0] += 0.75 * offset
    return model


def thresholds(rows, opts, key):
    mode = opts.get(key, "auto")
    if mode == "off":
        return [None]
    if (value := opts.get(key + "_point")) is not None:
        grid = [value]
    else:
        grid = [8, 12, 16, 20, 24] if key == "heat" else [16, 20, 24, 28, 32]
    candidates = []
    for t in grid:
        exposed = sum((wx[0] < t if key == "heat" else wx[0] > t) for _, wx, _ in rows)
        if exposed >= 7 and (mode == "on" or len(rows) - exposed >= 7):
            candidates.append(t)
    if mode == "auto" or not candidates:
        candidates.insert(0, None)
    return candidates


def mae(model, rows):
    return fmean(abs(v - predict(model, d, wx)) for d, wx, v in rows)


def train(rows, options, water=False):
    """Select breakpoints on interleaved whole weeks, reserve recent days for a check."""
    if len(rows) < MIN_DAYS:
        return None
    n = min(28, len(rows) // 5)
    earlier, recent = rows[:-n], rows[-n:]
    learn = [r for i, r in enumerate(earlier) if i // 7 % 4 != 1]
    check = [r for i, r in enumerate(earlier) if i // 7 % 4 == 1]
    candidates = []
    for h in thresholds(learn, options, "heat"):
        for c in thresholds(learn, options, "cool"):
            if h is not None and c is not None and h > c:
                continue
            model = fit(learn, h, c, water)
            # Require a meaningful improvement before attributing a weather effect.
            penalty = 1 + 0.055 * ((h is not None) + (c is not None))
            candidates.append((mae(model, check) * penalty, h, c))
    if not candidates:
        return None
    _, h, c = min(candidates, key=lambda v: v[0])
    trial = fit(earlier, h, c, water)
    error = mae(trial, recent)
    typical = fmean(r[2] for r in earlier[-7:])
    reference = fmean(abs(r[2] - typical) for r in recent)
    model = fit(rows, h, c, water)
    model.update(
        days=len(rows),
        validation_days=n,
        validation_mae=error,
        reference_mae=reference,
        scatter=median(abs(v - predict(model, d, wx)) for d, wx, v in rows),
    )
    return model


def update_model(state, rows, options, today, water, action):
    """Retain one compatible previous fit. Never let scheduled training erase a better fit."""
    current = state.get("model")
    if action == "rollback":
        state["model"], state["previous"] = state["previous"], current
        state["checked"] = today.isoformat()
        state["training_result"] = "Rolled back"
        return
    if current and action != "retrain" and (today - date.fromisoformat(state["checked"])).days < options["cadence"]:
        return
    candidate = train(rows, options, water)
    if not candidate:
        return
    state["checked"] = today.isoformat()
    candidate["trained"] = today.isoformat()
    if current:
        fresh = [row for row in rows if row[0] >= date.fromisoformat(current["trained"])]
        if action != "retrain" and len(fresh) >= 5 and len(rows) - len(fresh) >= MIN_DAYS:
            trial = fit(rows[: -len(fresh)], candidate["heat"], candidate["cool"], water)
            if mae(trial, fresh) > mae(current, fresh) * 1.05:
                state["training_result"] = "Kept previous fit"
                return
        state["previous"] = current
    state["model"] = candidate
    state["training_result"] = "Updated"


def normal(day, history):
    """Use observed weather around the same time of year, with a short-history fallback."""

    def nearby(d):
        delta = abs(d.timetuple().tm_yday - day.timetuple().tm_yday)
        return min(delta, 366 - delta) <= 15

    samples = [wx for d, wx in history.items() if nearby(d)]
    if len(samples) < 7:
        samples = [history[d] for d in sorted(history)[-14:]]
    return [fmean(wx[i] or 0 for wx in samples) for i in (0, 1)]


def score_days(journal, actual, today, issued):
    """Freeze first issue per target. Score only genuine forecasts against complete observations."""
    for horizon in (1, 7):
        target = today + horizon * DAY
        journal.setdefault(f"{horizon}/{target}", issued[horizon])
    result = {}
    for h in (1, 7):
        pairs = []
        for key, values in list(journal.items()):
            prefix, stamp = key.split("/")
            d = date.fromisoformat(stamp)
            if (today - d).days > 90:
                del journal[key]
            elif prefix == str(h) and d < today and d in actual:
                pairs.append((actual[d], *values))
        result[f"scored_{h}d"] = len(pairs)
        scale = fsum(abs(p[0]) for p in pairs)
        for i, name in enumerate(("shadow", "recent"), 1):
            error = fsum(abs(p[0] - p[i]) for p in pairs)
            result[f"{name}_error_{h}d_pct"] = round(100 * error / scale, 2) if scale else None
    return result
