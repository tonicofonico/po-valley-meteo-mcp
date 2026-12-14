"""Deterministic Po Valley (Pianura Padana) microclimate rule detectors."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from padana_meteo.models import AirQualityObservation, DpcAlert, HourlyPoint

ROME_TZ = ZoneInfo("Europe/Rome")

_FOG_CODES = frozenset({45, 48})
_BLACK_ICE_CODES = frozenset({48, 56, 57, 66, 67})
_HAIL_CODES = frozenset({96, 99})
_STORM_CODES = frozenset({95, 96, 99})
_SNOW_CODES = frozenset({71, 73, 75, 77, 85, 86})


def _parse_hour_dt(raw: str) -> datetime | None:
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ROME_TZ)
    return dt


def _is_north_nw_wind(deg: float | None) -> bool:
    if deg is None:
        return False
    norm = deg % 360.0
    return norm >= 300.0 or norm <= 45.0


def _recent_precip_gt(
    point: HourlyPoint,
    history: list[HourlyPoint] | None,
    *,
    max_hours: float = 12.0,
    threshold_mm: float = 0.2,
) -> bool:
    if not history:
        return False
    curr_dt = _parse_hour_dt(point.time)
    for prev in history:
        precip = max(prev.precip_mm or 0.0, prev.rain_mm or 0.0)
        if precip <= threshold_mm:
            continue
        if curr_dt is not None:
            prev_dt = _parse_hour_dt(prev.time)
            if prev_dt is not None:
                diff_s = (curr_dt.astimezone(UTC) - prev_dt.astimezone(UTC)).total_seconds()
                diff_h = diff_s / 3600.0
                if not (0.0 < diff_h <= max_hours):
                    continue
        return True
    return False


def _check_foehn(point: HourlyPoint, history: list[HourlyPoint] | None) -> bool:
    if not _is_north_nw_wind(point.wind_dir_deg):
        return False
    if point.wind_gust_kmh is None or point.wind_gust_kmh < 25.0:
        return False
    if point.rh_pct is None or point.temp_c is None or not history:
        return False

    curr_dt = _parse_hour_dt(point.time)
    for prev in history:
        if prev.rh_pct is None or prev.temp_c is None:
            continue
        if curr_dt is not None:
            prev_dt = _parse_hour_dt(prev.time)
            if prev_dt is not None:
                diff_s = (curr_dt.astimezone(UTC) - prev_dt.astimezone(UTC)).total_seconds()
                diff_h = diff_s / 3600.0
                if not (0.5 <= diff_h <= 4.0):
                    continue
        rh_drop = prev.rh_pct - point.rh_pct
        temp_rise = point.temp_c - prev.temp_c
        if rh_drop >= 20.0 and temp_rise > 0.0:
            return True
    return False


def detect_padana_flags(
    point: HourlyPoint,
    *,
    aq: AirQualityObservation | None = None,
    history: list[HourlyPoint] | None = None,
    is_dark_or_morning: bool = False,
    dpc_alert: DpcAlert | None = None,
) -> list[str]:
    """Evaluate local Pianura Padana weather and air-quality hazard flags."""
    flags: list[str] = []
    precip = max(point.precip_mm or 0.0, point.rain_mm or 0.0)
    pm25 = aq.pm25 if (aq is not None and aq.pm25 is not None) else point.pm25
    pm10 = aq.pm10 if (aq is not None and aq.pm10 is not None) else None

    # 1. fog_risk: WMO fog code, classic dewpoint depression, or smog-assisted high PM2.5 + RH
    has_dew_dep = (
        point.temp_c is not None
        and point.dew_point_c is not None
        and (point.temp_c - point.dew_point_c) <= 1.5
    )
    smog_fog = (
        pm25 is not None
        and pm25 >= 50.0
        and point.rh_pct is not None
        and point.rh_pct >= 91.0
        and has_dew_dep
        and (point.wind_kmh is None or point.wind_kmh <= 6.0)
        and (point.precip_mm is None or point.precip_mm < 0.2)
    )
    if (point.precip_mm is None or point.precip_mm < 0.5) and (
        (point.weather_code in _FOG_CODES)
        or (has_dew_dep and (point.wind_kmh is None or point.wind_kmh <= 8.0))
        or smog_fog
    ):
        flags.append("fog_risk")

    # 2. black_ice vs frost_risk
    freezing_wet = (
        point.temp_c is not None
        and point.temp_c <= 0.5
        and point.rh_pct is not None
        and point.rh_pct >= 93.0
    ) or _recent_precip_gt(point, history)
    has_black_ice = (point.weather_code in _BLACK_ICE_CODES) or (
        point.soil_temp_0cm_c is not None and point.soil_temp_0cm_c <= 0.0 and freezing_wet
    )
    if has_black_ice:
        flags.append("black_ice")
    elif (
        point.temp_c is not None
        and point.soil_temp_0cm_c is not None
        and point.rh_pct is not None
        and point.temp_c <= 2.5
        and point.soil_temp_0cm_c <= 0.5
        and point.rh_pct >= 85.0
    ):
        flags.append("frost_risk")

    # 3. snow_risk: WMO snow code or freezing/near-freezing precipitation
    if (point.weather_code in _SNOW_CODES) or (
        point.temp_c is not None and point.temp_c <= 0.5 and precip >= 0.5
    ):
        flags.append("snow_risk")

    # 4. heat_stress: muggy dew point or high apparent temperature
    if (point.apparent_temp_c is not None and point.apparent_temp_c >= 32.0) or (
        point.dew_point_c is not None and point.dew_point_c >= 21.0
    ):
        flags.append("heat_stress")

    # 5. hail_risk / severe_storm
    hail_code = point.weather_code in _HAIL_CODES
    convective = (
        (point.precip_mm is not None and point.precip_mm >= 5.0)
        or (point.wind_gust_kmh is not None and point.wind_gust_kmh >= 50.0)
        or (point.weather_code in _STORM_CODES)
    )
    high_cape_storm = point.cape_j_kg is not None and point.cape_j_kg >= 1200.0 and convective
    if hail_code or high_cape_storm:
        flags.append("hail_risk")
    if high_cape_storm:
        flags.append("severe_storm")

    # 6. foehn: N/NW gusts >= 25 km/h + >=20% RH drop & warming over <= 3-4h
    if _check_foehn(point, history):
        flags.append("foehn")

    # 7. PM2.5 / PM10 high (prioritize live ARPA aq over model)
    if pm25 is not None and pm25 >= 35.0:
        flags.append("pm25_high")
    if pm10 is not None and pm10 >= 50.0:
        flags.append("pm10_high")

    # 8. DPC official criticality alert (never trigger on 'unknown')
    if dpc_alert is not None and dpc_alert.level in ("yellow", "orange", "red"):
        flags.append("dpc_alert")

    _ = is_dark_or_morning
    return flags
