"""Multi-model weighted blending and spread-based confidence calculation."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from po_valley_meteo.models import BlendedForecast, BlendedLongRangeDay, HourlyPoint
from po_valley_meteo.sources.open_meteo import LongRangeDay

ROME_TZ = ZoneInfo("Europe/Rome")

DEFAULT_MODEL_WEIGHTS: dict[str, float] = {
    "italia_meteo_arpae_icon_2i": 0.45,
    "icon_d2": 0.35,
    "meteofrance_arome_france_hd": 0.20,
}

LONG_RANGE_MODEL_WEIGHTS: dict[str, float] = {
    "ecmwf_ifs025": 0.35,
    "ecmwf_aifs025_single": 0.25,
    "icon_global": 0.25,
    "gfs_global": 0.15,
}

_SCALAR_FIELDS: tuple[str, ...] = (
    "temp_c",
    "apparent_temp_c",
    "dew_point_c",
    "rh_pct",
    "precip_mm",
    "rain_mm",
    "precip_prob_pct",
    "wind_kmh",
    "wind_gust_kmh",
    "soil_temp_0cm_c",
    "cloud_cover_pct",
    "cloud_low_pct",
    "cloud_mid_pct",
    "cloud_high_pct",
    "cape_j_kg",
    "sunshine_sec",
    "freezing_level_m",
    "wind_300hpa_ms",
    "wind_500hpa_ms",
    "wind_850hpa_ms",
    "aod",
    "pm25",
)

_DIRECTION_FIELDS: tuple[str, ...] = (
    "wind_dir_deg",
    "wind_dir_500hpa_deg",
    "wind_dir_850hpa_deg",
)

_CRITICAL_WMO_GROUPS: tuple[tuple[frozenset[int], bool], ...] = (
    (frozenset({96, 99}), False),             # hail
    (frozenset({95}), False),                 # thunderstorm
    (frozenset({56, 57, 66, 67}), False),     # freezing precip
    (frozenset({71, 73, 75, 77, 85, 86}), False),  # snow
    (frozenset({45, 48}), True),              # fog (only if blended precip < 1.0 mm/h)
)


def _select_weather_code(
    entries: list[tuple[str, HourlyPoint, float]],
    blended_precip: float,
) -> int | None:
    codes = [pt.weather_code for _, pt, _ in entries if pt.weather_code is not None]
    if not codes:
        return None

    for group, skip_on_heavy_precip in _CRITICAL_WMO_GROUPS:
        if skip_on_heavy_precip and blended_precip >= 1.0:
            continue
        matching = [c for c in codes if c in group]
        if matching:
            return max(matching)

    return next(
        (
            pt.weather_code
            for _, pt, _ in sorted(entries, key=lambda e: e[2], reverse=True)
            if pt.weather_code is not None
        ),
        None,
    )


def _weighted_mean(values_weights: list[tuple[float, float]]) -> float | None:
    if not values_weights:
        return None
    total_w = sum(w for _, w in values_weights)
    if total_w <= 0.0:
        return sum(v for v, _ in values_weights) / len(values_weights)
    return sum(v * w for v, w in values_weights) / total_w


def _weighted_circular_mean(angles_weights: list[tuple[float, float]]) -> float | None:
    if not angles_weights:
        return None
    sin_sum = sum(w * math.sin(math.radians(a)) for a, w in angles_weights)
    cos_sum = sum(w * math.cos(math.radians(a)) for a, w in angles_weights)
    if abs(sin_sum) < 1e-9 and abs(cos_sum) < 1e-9:
        return angles_weights[0][0] % 360.0
    angle = math.degrees(math.atan2(sin_sum, cos_sum)) % 360.0
    return round(angle, 1)


def _parse_utc(raw: str, prev_utc: datetime | None = None) -> datetime | None:
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(UTC)
    u0 = dt.replace(tzinfo=ROME_TZ, fold=0).astimezone(UTC)
    u1 = dt.replace(tzinfo=ROME_TZ, fold=1).astimezone(UTC)
    if u0 != u1 and prev_utc is not None and u0 <= prev_utc:
        return u1
    return u0


def blend_forecasts(
    models: dict[str, list[HourlyPoint]],
    weights: dict[str, float] | None = None,
) -> BlendedForecast:
    """Blend multi-model hourly forecasts in UTC with dynamic weight renormalization."""
    active_models = {name: pts for name, pts in models.items() if pts}
    if not active_models:
        return BlendedForecast(points=[], models_used=[], confidence=0.0)

    weight_map = weights or DEFAULT_MODEL_WEIGHTS
    by_time: dict[datetime, list[tuple[str, HourlyPoint, float]]] = {}
    labels: dict[datetime, str] = {}
    for model_name, pts in active_models.items():
        w = weight_map.get(model_name, 0.15)
        prev_utc: datetime | None = None
        for pt in pts:
            dt_utc = _parse_utc(pt.time, prev_utc=prev_utc)
            if dt_utc is None:
                continue
            prev_utc = dt_utc
            by_time.setdefault(dt_utc, []).append((model_name, pt, w))
            if dt_utc not in labels or pt.time.endswith("Z") or "+" in pt.time[10:]:
                labels[dt_utc] = pt.time

    if not by_time:
        return BlendedForecast(points=[], models_used=[], confidence=0.0)

    blended_points: list[HourlyPoint] = []
    precip_spreads: list[float] = []
    temp_spreads: list[float] = []
    overlap_hours = 0

    for dt_utc in sorted(by_time):
        entries = by_time[dt_utc]
        if len(entries) >= 2:
            overlap_hours += 1
        kwargs: dict[str, object] = {"time": labels[dt_utc]}

        for field in _SCALAR_FIELDS:
            pairs = [
                (float(val), w)
                for _, pt, w in entries
                if (val := getattr(pt, field)) is not None
            ]
            avg = _weighted_mean(pairs)
            if avg is not None:
                kwargs[field] = round(avg, 2 if field == "aod" else 1)

        for field in _DIRECTION_FIELDS:
            pairs = [
                (float(val), w)
                for _, pt, w in entries
                if (val := getattr(pt, field)) is not None
            ]
            c_avg = _weighted_circular_mean(pairs)
            if c_avg is not None:
                kwargs[field] = c_avg

        raw_precip = kwargs.get("precip_mm")
        blended_precip = float(raw_precip) if isinstance(raw_precip, (int, float)) else 0.0
        best_code = _select_weather_code(entries, blended_precip)
        if best_code is not None:
            kwargs["weather_code"] = best_code

        blended_points.append(HourlyPoint(**kwargs))  # type: ignore[arg-type]

        p_vals = [pt.precip_mm for _, pt, _ in entries if pt.precip_mm is not None]
        if len(p_vals) >= 2:
            precip_spreads.append(max(p_vals) - min(p_vals))

        t_vals = [pt.temp_c for _, pt, _ in entries if pt.temp_c is not None]
        if len(t_vals) >= 2:
            temp_spreads.append(max(t_vals) - min(t_vals))

    models_used = list(active_models.keys())
    if len(models_used) == 1 or overlap_hours == 0:
        return BlendedForecast(
            points=blended_points,
            models_used=models_used,
            confidence=0.70,
            divergence_note=None,
        )

    eff_p_spread = (
        0.4 * (sum(precip_spreads) / len(precip_spreads)) + 0.6 * max(precip_spreads)
        if precip_spreads
        else 0.0
    )
    eff_t_spread = (
        0.5 * (sum(temp_spreads) / len(temp_spreads)) + 0.5 * max(temp_spreads)
        if temp_spreads
        else 0.0
    )

    base_conf = 0.70 + 0.30 * (overlap_hours / len(by_time))
    p_pen = min(0.55, max(0.0, (eff_p_spread - 0.3) * 0.16))
    t_pen = min(0.35, max(0.0, (eff_t_spread - 1.5) * 0.08))
    confidence = round(max(0.10, min(1.0, base_conf - p_pen - t_pen)), 2)

    divergence_note: str | None = None
    if confidence < 0.65:
        reasons: list[str] = []
        if precip_spreads and max(precip_spreads) > 0.5:
            reasons.append(f"rain (max spread {max(precip_spreads):.1f} mm/h)")
        if temp_spreads and max(temp_spreads) > 2.0:
            reasons.append(f"temperature (max spread {max(temp_spreads):.1f} °C)")
        detail = ", ".join(reasons) if reasons else "inter-model variability"
        divergence_note = f"Models diverge on {detail}"

    return BlendedForecast(
        points=blended_points,
        models_used=models_used,
        confidence=confidence,
        divergence_note=divergence_note,
    )


def _select_daily_weather_code(
    entries: list[tuple[str, LongRangeDay, float]],
    blended_rain_mm: float,
) -> int | None:
    codes = [day.weather_code for _, day, _ in entries if day.weather_code is not None]
    if not codes:
        return None

    for group, skip_on_heavy_precip in _CRITICAL_WMO_GROUPS:
        if skip_on_heavy_precip and blended_rain_mm >= 2.0:
            continue
        matching = [c for c in codes if c in group]
        if matching:
            return max(matching)

    return next(
        (
            day.weather_code
            for _, day, _ in sorted(entries, key=lambda e: e[2], reverse=True)
            if day.weather_code is not None
        ),
        None,
    )


def blend_daily_long_range(
    models: dict[str, LongRangeDay],
    weights: dict[str, float] | None = None,
) -> BlendedLongRangeDay:
    """Blend multi-model global daily forecasts with spread-based confidence."""
    weight_map = weights or LONG_RANGE_MODEL_WEIGHTS
    entries = [
        (name, day, weight_map.get(name, 0.15))
        for name, day in models.items()
        if any(v is not None for v in (day.temp_min_c, day.temp_max_c, day.precip_sum_mm))
    ]
    if not entries:
        return BlendedLongRangeDay(date="", confidence=0.0)

    def _mean(attr: str) -> float | None:
        pairs = [
            (float(val), w)
            for _, day, w in entries
            if (val := getattr(day, attr)) is not None
        ]
        return _weighted_mean(pairs)

    t_min_raw = _mean("temp_min_c")
    t_max_raw = _mean("temp_max_c")
    rain_raw = _mean("precip_sum_mm")
    prob_raw = _mean("precip_prob_max_pct")
    wind_raw = _mean("wind_max_kmh")
    gust_raw = _mean("wind_gust_max_kmh")

    blended_rain = round(rain_raw, 1) if rain_raw is not None else None
    best_code = _select_daily_weather_code(entries, blended_rain or 0.0)
    models_used = [name for name, _, _ in entries]
    day_date = entries[0][1].date

    if len(models_used) == 1:
        confidence = 0.70
        divergence_note: str | None = None
    else:
        p_vals = [day.precip_sum_mm for _, day, _ in entries if day.precip_sum_mm is not None]
        tmax_vals = [day.temp_max_c for _, day, _ in entries if day.temp_max_c is not None]
        tmin_vals = [day.temp_min_c for _, day, _ in entries if day.temp_min_c is not None]

        precip_spread = max(p_vals) - min(p_vals) if len(p_vals) >= 2 else 0.0
        tmax_spread = max(tmax_vals) - min(tmax_vals) if len(tmax_vals) >= 2 else 0.0
        tmin_spread = max(tmin_vals) - min(tmin_vals) if len(tmin_vals) >= 2 else 0.0
        temp_spread = max(tmax_spread, tmin_spread)

        base_conf = 1.0 if len(models_used) >= 3 else 0.85
        p_pen = min(0.55, max(0.0, (precip_spread - 2.0) * 0.035))
        t_pen = min(0.35, max(0.0, (temp_spread - 2.0) * 0.07))
        confidence = round(max(0.10, min(1.0, base_conf - p_pen - t_pen)), 2)

        divergence_note = None
        if confidence < 0.65:
            reasons: list[str] = []
            if precip_spread > 3.0:
                reasons.append(f"rain (max spread {precip_spread:.1f} mm/day)")
            if temp_spread > 2.5:
                reasons.append(f"temperature (max spread {temp_spread:.1f} °C)")
            detail = ", ".join(reasons) if reasons else "inter-model variability"
            divergence_note = f"Models diverge on {detail}"

    return BlendedLongRangeDay(
        date=day_date,
        t_min_c=round(t_min_raw, 1) if t_min_raw is not None else None,
        t_max_c=round(t_max_raw, 1) if t_max_raw is not None else None,
        rain_mm=blended_rain,
        rain_prob_pct=int(round(prob_raw)) if prob_raw is not None else None,
        wind_max_kmh=round(wind_raw, 1) if wind_raw is not None else None,
        wind_gust_max_kmh=round(gust_raw, 1) if gust_raw is not None else None,
        weather_code=best_code,
        models_used=models_used,
        confidence=confidence,
        divergence_note=divergence_note,
    )
