"""Async Open-Meteo and CAMS air quality connectors."""

from __future__ import annotations

import logging
import os
import time as time_mod
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field

from po_valley_meteo import HTTP_USER_AGENT
from po_valley_meteo.cache import (
    MAX_STALE_FORECAST_S,
    MAX_STALE_REALTIME_S,
    TTL_CAMS_AQ,
    TTL_OPEN_METEO_LONG,
    TTL_OPEN_METEO_PRESSURE,
    TTL_OPEN_METEO_SHORT,
    AsyncCache,
    normalize_coord_key,
)
from po_valley_meteo.models import AirQualityObservation, Coordinates, HourlyPoint, MinutelySlot
from po_valley_meteo.sources.http_logging import log_http_failure

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 6.0
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
AIR_QUALITY_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"


def _resolve_om_url(env_var: str, default: str) -> str:
    val = os.environ.get(env_var, "").strip()
    return val if val else default


def _inject_om_api_key(params: dict[str, Any]) -> dict[str, Any]:
    api_key = os.environ.get("OPEN_METEO_API_KEY", "").strip()
    if api_key:
        return {**params, "apikey": api_key}
    return params
TTL_GEOCODING = 30 * 24 * 3600  # 30 days
ROME_TZ = ZoneInfo("Europe/Rome")

LAM_MODELS = (
    "italia_meteo_arpae_icon_2i",
    "icon_d2",
    "meteofrance_arome_france_hd",
)
ECMWF_MODEL = "ecmwf_ifs025"
LONG_RANGE_MODELS: tuple[str, ...] = (
    "ecmwf_ifs025",
    "ecmwf_aifs025_single",
    "icon_global",
    "gfs_global",
)

MINUTELY_15_VARS = (
    "precipitation",
    "temperature_2m",
    "wind_gusts_10m",
    "weather_code",
)

HOURLY_SHORT_VARS = (
    "temperature_2m",
    "apparent_temperature",
    "dew_point_2m",
    "relative_humidity_2m",
    "precipitation",
    "rain",
    "wind_speed_10m",
    "wind_direction_10m",
    "wind_gusts_10m",
    "soil_temperature_0cm",
    "cloud_cover",
    "cloud_cover_low",
    "cloud_cover_mid",
    "cloud_cover_high",
    "cape",
    "sunshine_duration",
    "freezing_level_height",
    "weather_code",
)

PRESSURE_VARS = (
    "wind_speed_300hPa",
    "wind_speed_500hPa",
    "wind_speed_850hPa",
    "wind_direction_500hPa",
    "wind_direction_850hPa",
)

CAMS_VARS = (
    "pm2_5",
    "pm10",
    "nitrogen_dioxide",
    "ozone",
    "aerosol_optical_depth",
)

_HOURLY_VALUE_FIELDS = tuple(f for f in HourlyPoint.model_fields if f != "time")


FailureKind = Literal["transport", "contract"]


class LamForecastResult(BaseModel):
    """Short-range LAM multi-model forecast and 15-minute nowcast slots."""

    models: dict[str, list[HourlyPoint]] = Field(default_factory=dict)
    minutely_15: list[MinutelySlot] = Field(default_factory=list)
    degraded: bool = False
    failure_kind: FailureKind | None = None


class LongRangeDay(BaseModel):
    """Daily ECMWF medium/long-range summary."""

    date: str
    temp_min_c: float | None = None
    temp_max_c: float | None = None
    precip_sum_mm: float | None = None
    precip_prob_max_pct: float | None = None
    wind_max_kmh: float | None = None
    wind_gust_max_kmh: float | None = None
    weather_code: int | None = None


class LongRangeResult(BaseModel):
    """Multi-model global medium/long-range result (ECMWF + ICON Global + GFS)."""

    days: list[LongRangeDay] = Field(default_factory=list)
    hourly: list[HourlyPoint] = Field(default_factory=list)
    daily_models: dict[str, list[LongRangeDay]] = Field(default_factory=dict)
    hourly_models: dict[str, list[HourlyPoint]] = Field(default_factory=dict)
    degraded: bool = False
    failure_kind: FailureKind | None = None


class CamsAirQualityResult(BaseModel):
    """CAMS air quality and aerosol optical depth result."""

    current: AirQualityObservation | None = None
    hourly: list[HourlyPoint] = Field(default_factory=list)
    degraded: bool = False
    failure_kind: FailureKind | None = None


def _at(seq: list[Any] | None, idx: int) -> Any:
    if seq is None or idx >= len(seq):
        return None
    return seq[idx]


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def _normalize_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ROME_TZ).astimezone(UTC)
    return dt.astimezone(UTC)


def _parse_iso_utc(raw: str) -> datetime | None:
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ROME_TZ)
    return dt.astimezone(UTC)


async def _fetch_json_cached_detailed(
    url: str,
    params: dict[str, Any],
    *,
    cache_key: str,
    source: str,
    operation: str | None = None,
    ttl_seconds: int,
    max_stale_s: float = MAX_STALE_REALTIME_S,
    cache: AsyncCache | None,
    client: httpx.AsyncClient | None,
    timeout: float,
) -> tuple[dict[str, Any] | None, bool, FailureKind | None]:
    """Fetch JSON from URL returning (payload, degraded, failure_kind)."""
    if cache is not None:
        cached = await cache.get(cache_key)
        if cached is not None and isinstance(cached.value, dict):
            return cached.value, False, None

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout, headers={"User-Agent": HTTP_USER_AGENT})
    op_name = operation or source
    t0 = time_mod.perf_counter()
    failure_kind: FailureKind | None = None
    try:
        resp = await http.get(url, params=_inject_om_api_key(params), timeout=timeout)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            raise ValueError("Unexpected non-dict JSON response")
        if cache is not None:
            await cache.set(cache_key, payload, source=source, ttl_seconds=ttl_seconds)
        return payload, False, None
    except httpx.HTTPError as exc:
        failure_kind = "transport"
        log_http_failure(
            logger,
            source=source,
            operation=op_name,
            exc=exc,
            duration_ms=(time_mod.perf_counter() - t0) * 1000.0,
        )
    except ValueError as exc:
        failure_kind = "contract"
        log_http_failure(
            logger,
            source=source,
            operation=op_name,
            exc=exc,
            duration_ms=(time_mod.perf_counter() - t0) * 1000.0,
        )
    finally:
        if owns_client:
            await http.aclose()

    if cache is not None:
        stale = await cache.get(cache_key, allow_stale=True, max_stale_s=max_stale_s)
        if stale is not None and isinstance(stale.value, dict):
            return stale.value, True, failure_kind
    return None, True, failure_kind


async def _fetch_json_cached(
    url: str,
    params: dict[str, Any],
    *,
    cache_key: str,
    source: str,
    operation: str | None = None,
    ttl_seconds: int,
    max_stale_s: float = MAX_STALE_REALTIME_S,
    cache: AsyncCache | None,
    client: httpx.AsyncClient | None,
    timeout: float,
) -> tuple[dict[str, Any] | None, bool]:
    """Fetch JSON from URL with cache lookup and bounded stale fallback."""
    payload, degraded, _kind = await _fetch_json_cached_detailed(
        url,
        params,
        cache_key=cache_key,
        source=source,
        operation=operation,
        ttl_seconds=ttl_seconds,
        max_stale_s=max_stale_s,
        cache=cache,
        client=client,
        timeout=timeout,
    )
    return payload, degraded


def _normalize_om_time(ts: Any, payload: dict[str, Any]) -> str:
    text = str(ts).strip()
    if not text or text.endswith("Z") or "+" in text[10:] or "-" in text[10:]:
        return text
    tz_label = str(payload.get("timezone") or "").strip().upper()
    tz_abbr = str(payload.get("timezone_abbreviation") or "").strip().upper()
    if tz_label in ("UTC", "GMT") or tz_abbr in ("UTC", "GMT"):
        return f"{text}Z"
    return text


def _extract_model_hourly(
    hourly_dict: dict[str, Any],
    model: str | None,
    *,
    payload: dict[str, Any] | None = None,
) -> list[HourlyPoint]:
    times = hourly_dict.get("time") or []
    if not times:
        return []
    pl = payload or {}

    def col(var: str) -> list[Any] | None:
        if model is not None:
            suffixed = f"{var}_{model}"
            if suffixed in hourly_dict:
                raw_col = hourly_dict[suffixed]
                return raw_col if isinstance(raw_col, list) else None
            return None
        raw_col = hourly_dict.get(var)
        return raw_col if isinstance(raw_col, list) else None

    points: list[HourlyPoint] = []
    has_numeric = False
    for i, ts in enumerate(times):
        pt = HourlyPoint(
            time=_normalize_om_time(ts, pl),
            temp_c=_to_float(_at(col("temperature_2m"), i)),
            apparent_temp_c=_to_float(_at(col("apparent_temperature"), i)),
            dew_point_c=_to_float(_at(col("dew_point_2m"), i)),
            rh_pct=_to_float(_at(col("relative_humidity_2m"), i)),
            precip_mm=_to_float(_at(col("precipitation"), i)),
            rain_mm=_to_float(_at(col("rain"), i)),
            precip_prob_pct=_to_float(_at(col("precipitation_probability"), i)),
            wind_kmh=_to_float(_at(col("wind_speed_10m"), i)),
            wind_dir_deg=_to_float(_at(col("wind_direction_10m"), i)),
            wind_gust_kmh=_to_float(_at(col("wind_gusts_10m"), i)),
            soil_temp_0cm_c=_to_float(_at(col("soil_temperature_0cm"), i)),
            cloud_cover_pct=_to_float(_at(col("cloud_cover"), i)),
            cloud_low_pct=_to_float(_at(col("cloud_cover_low"), i)),
            cloud_mid_pct=_to_float(_at(col("cloud_cover_mid"), i)),
            cloud_high_pct=_to_float(_at(col("cloud_cover_high"), i)),
            cape_j_kg=_to_float(_at(col("cape"), i)),
            sunshine_sec=_to_float(_at(col("sunshine_duration"), i)),
            freezing_level_m=_to_float(_at(col("freezing_level_height"), i)),
            weather_code=_to_int(_at(col("weather_code"), i)),
        )
        if not has_numeric and any(getattr(pt, f) is not None for f in _HOURLY_VALUE_FIELDS):
            has_numeric = True
        points.append(pt)

    return points if has_numeric else []


def _extract_minutely(
    minutely_dict: dict[str, Any],
    *,
    payload: dict[str, Any] | None = None,
    strict_precip: bool = False,
) -> list[MinutelySlot]:
    times = minutely_dict.get("time") or []
    if not times:
        return []
    pl = payload or {}

    def pick(var: str, idx: int) -> Any:
        if var in minutely_dict:
            val = _at(minutely_dict[var], idx)
            if val is not None:
                return val
        for model in ("icon_d2", "meteofrance_arome_france_hd", "italia_meteo_arpae_icon_2i"):
            key = f"{var}_{model}"
            if key in minutely_dict:
                val = _at(minutely_dict[key], idx)
                if val is not None:
                    return val
        return None

    slots: list[MinutelySlot] = []
    for i, ts in enumerate(times):
        raw_precip = pick("precipitation", i)
        precip = (
            None if strict_precip and isinstance(raw_precip, bool) else _to_float(raw_precip)
        )
        slots.append(
            MinutelySlot(
                time=_normalize_om_time(ts, pl),
                precip_mm=precip,
                temp_c=_to_float(pick("temperature_2m", i)),
                wind_gust_kmh=_to_float(pick("wind_gusts_10m", i)),
                weather_code=_to_int(pick("weather_code", i)),
            )
        )
    return slots


async def fetch_short_range_lam(
    lat: float,
    lon: float,
    *,
    forecast_days: int = 3,
    past_days: int = 0,
    include_minutely: bool = True,
    strict_precip: bool = False,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> LamForecastResult:
    """Fetch 0-72h LAM multi-model forecast and optional 15-minute slots."""
    cache_key = normalize_coord_key(
        "open_meteo_lam",
        lat,
        lon,
        extra=f"d{forecast_days}_p{past_days}_m{int(include_minutely)}",
    )
    params: dict[str, Any] = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "models": ",".join(LAM_MODELS),
        "hourly": ",".join(HOURLY_SHORT_VARS),
        "forecast_days": forecast_days,
        "wind_speed_unit": "kmh",
        "timezone": "UTC",
    }
    if past_days > 0:
        params["past_days"] = past_days
    if include_minutely:
        params["minutely_15"] = ",".join(MINUTELY_15_VARS)

    payload, degraded, failure_kind = await _fetch_json_cached_detailed(
        _resolve_om_url("OPEN_METEO_API_URL", FORECAST_URL),
        params,
        cache_key=cache_key,
        source="open_meteo_lam",
        ttl_seconds=TTL_OPEN_METEO_SHORT,
        max_stale_s=MAX_STALE_FORECAST_S,
        cache=cache,
        client=client,
        timeout=timeout,
    )
    if payload is None:
        return LamForecastResult(degraded=True, failure_kind=failure_kind)

    hourly_dict = payload.get("hourly") or {}
    models: dict[str, list[HourlyPoint]] = {}
    has_suffixed = any(
        f"temperature_2m_{m}" in hourly_dict or f"precipitation_{m}" in hourly_dict
        for m in LAM_MODELS
    )
    if has_suffixed:
        for model in LAM_MODELS:
            pts = _extract_model_hourly(hourly_dict, model, payload=payload)
            if pts:
                models[model] = pts
    else:
        pts = _extract_model_hourly(hourly_dict, None, payload=payload)
        if pts:
            models[LAM_MODELS[0]] = pts

    minutely_slots = _extract_minutely(
        payload.get("minutely_15") or {}, payload=payload, strict_precip=strict_precip
    )
    return LamForecastResult(models=models, minutely_15=minutely_slots, degraded=degraded)


def _extract_model_daily(
    daily_dict: dict[str, Any],
    model: str | None,
) -> list[LongRangeDay]:
    daily_times = daily_dict.get("time") or []
    if not daily_times:
        return []

    def col(var: str) -> list[Any] | None:
        if model is not None:
            suffixed = f"{var}_{model}"
            if suffixed in daily_dict:
                raw_col = daily_dict[suffixed]
                return raw_col if isinstance(raw_col, list) else None
            return None
        raw_col = daily_dict.get(var)
        return raw_col if isinstance(raw_col, list) else None

    days: list[LongRangeDay] = []
    for i, day_str in enumerate(daily_times):
        t_min = _to_float(_at(col("temperature_2m_min"), i))
        t_max = _to_float(_at(col("temperature_2m_max"), i))
        p_sum = _to_float(_at(col("precipitation_sum"), i))
        if t_min is None and t_max is None and p_sum is None:
            continue
        days.append(
            LongRangeDay(
                date=str(day_str),
                temp_min_c=t_min,
                temp_max_c=t_max,
                precip_sum_mm=p_sum,
                precip_prob_max_pct=_to_float(_at(col("precipitation_probability_max"), i)),
                wind_max_kmh=_to_float(_at(col("wind_speed_10m_max"), i)),
                wind_gust_max_kmh=_to_float(_at(col("wind_gusts_10m_max"), i)),
                weather_code=_to_int(_at(col("weather_code"), i)),
            )
        )
    return days


async def fetch_long_range_global(
    lat: float,
    lon: float,
    *,
    forecast_days: int = 10,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> LongRangeResult:
    """Fetch 3-10 day multi-model global forecast (ECMWF IFS + ICON Global + GFS)."""
    cache_key = normalize_coord_key(
        "open_meteo_global4",
        lat,
        lon,
        extra=f"d{forecast_days}",
    )
    params: dict[str, Any] = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "models": ",".join(LONG_RANGE_MODELS),
        "daily": ",".join(
            (
                "temperature_2m_min",
                "temperature_2m_max",
                "precipitation_sum",
                "precipitation_probability_max",
                "wind_speed_10m_max",
                "wind_gusts_10m_max",
                "weather_code",
            )
        ),
        "hourly": ",".join(
            (
                "temperature_2m",
                "apparent_temperature",
                "dew_point_2m",
                "relative_humidity_2m",
                "precipitation",
                "precipitation_probability",
                "wind_speed_10m",
                "wind_gusts_10m",
                "cloud_cover",
                "cloud_cover_low",
                "cloud_cover_mid",
                "cloud_cover_high",
                "sunshine_duration",
                "weather_code",
            )
        ),
        "forecast_days": forecast_days,
        "wind_speed_unit": "kmh",
        "timezone": "UTC",
    }

    payload, degraded, failure_kind = await _fetch_json_cached_detailed(
        _resolve_om_url("OPEN_METEO_API_URL", FORECAST_URL),
        params,
        cache_key=cache_key,
        source="open_meteo_global",
        ttl_seconds=TTL_OPEN_METEO_LONG,
        max_stale_s=MAX_STALE_FORECAST_S,
        cache=cache,
        client=client,
        timeout=timeout,
    )
    if payload is None:
        return LongRangeResult(degraded=True, failure_kind=failure_kind)

    daily_dict = payload.get("daily") or {}
    hourly_dict = payload.get("hourly") or {}

    daily_suffixed = any(
        f"temperature_2m_max_{m}" in daily_dict or f"precipitation_sum_{m}" in daily_dict
        for m in LONG_RANGE_MODELS
    )
    daily_models: dict[str, list[LongRangeDay]] = {}
    if daily_suffixed:
        for model in LONG_RANGE_MODELS:
            model_days = _extract_model_daily(daily_dict, model)
            if model_days:
                daily_models[model] = model_days
    else:
        model_days = _extract_model_daily(daily_dict, None)
        if model_days:
            daily_models[ECMWF_MODEL] = model_days

    hourly_suffixed = any(
        f"temperature_2m_{m}" in hourly_dict or f"precipitation_{m}" in hourly_dict
        for m in LONG_RANGE_MODELS
    )
    hourly_models: dict[str, list[HourlyPoint]] = {}
    if hourly_suffixed:
        for model in LONG_RANGE_MODELS:
            pts = _extract_model_hourly(hourly_dict, model, payload=payload)
            if pts:
                hourly_models[model] = pts
    else:
        pts = _extract_model_hourly(hourly_dict, None, payload=payload)
        if pts:
            hourly_models[ECMWF_MODEL] = pts

    days = (
        daily_models.get(ECMWF_MODEL)
        or (next(iter(daily_models.values())) if daily_models else [])
    )
    hourly = (
        hourly_models.get(ECMWF_MODEL)
        or (next(iter(hourly_models.values())) if hourly_models else [])
    )
    return LongRangeResult(
        days=days,
        hourly=hourly,
        daily_models=daily_models,
        hourly_models=hourly_models,
        degraded=degraded,
    )


fetch_long_range_ecmwf = fetch_long_range_global


async def fetch_pressure_levels(
    lat: float,
    lon: float,
    *,
    forecast_days: int = 3,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[HourlyPoint]:
    """Fetch upper-air pressure level winds (300/500/850 hPa, m/s) for astronomy seeing."""
    cache_key = normalize_coord_key(
        "open_meteo_pressure",
        lat,
        lon,
        extra=f"d{forecast_days}",
    )
    params: dict[str, Any] = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "hourly": ",".join(PRESSURE_VARS),
        "forecast_days": forecast_days,
        "wind_speed_unit": "ms",
        "timezone": "UTC",
    }

    payload, _ = await _fetch_json_cached(
        _resolve_om_url("OPEN_METEO_API_URL", FORECAST_URL),
        params,
        cache_key=cache_key,
        source="open_meteo_pressure",
        ttl_seconds=TTL_OPEN_METEO_PRESSURE,
        max_stale_s=MAX_STALE_FORECAST_S,
        cache=cache,
        client=client,
        timeout=timeout,
    )
    if payload is None:
        return []

    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    return [
        HourlyPoint(
            time=_normalize_om_time(ts, payload),
            wind_300hpa_ms=_to_float(_at(hourly.get("wind_speed_300hPa"), i)),
            wind_500hpa_ms=_to_float(_at(hourly.get("wind_speed_500hPa"), i)),
            wind_850hpa_ms=_to_float(_at(hourly.get("wind_speed_850hPa"), i)),
            wind_dir_500hpa_deg=_to_float(_at(hourly.get("wind_direction_500hPa"), i)),
            wind_dir_850hpa_deg=_to_float(_at(hourly.get("wind_direction_850hPa"), i)),
        )
        for i, ts in enumerate(times)
    ]


def _parse_cams_payload(
    payload: dict[str, Any],
    *,
    degraded: bool,
    now_dt: datetime,
) -> CamsAirQualityResult:
    hourly_dict = payload.get("hourly") or {}
    times = hourly_dict.get("time") or []
    hourly: list[HourlyPoint] = []
    candidates: list[tuple[datetime | None, AirQualityObservation]] = []

    for i, ts in enumerate(times):
        pm25 = _to_float(_at(hourly_dict.get("pm2_5"), i))
        pm10 = _to_float(_at(hourly_dict.get("pm10"), i))
        no2 = _to_float(_at(hourly_dict.get("nitrogen_dioxide"), i))
        o3 = _to_float(_at(hourly_dict.get("ozone"), i))
        aod = _to_float(_at(hourly_dict.get("aerosol_optical_depth"), i))

        ts_str = _normalize_om_time(ts, payload)
        hourly.append(HourlyPoint(time=ts_str, pm25=pm25, aod=aod))
        if any(v is not None for v in (pm25, pm10, no2, o3, aod)):
            obs = AirQualityObservation(
                observed_at=ts_str,
                pm25=pm25,
                pm10=pm10,
                no2=no2,
                o3=o3,
                aod=aod,
                src="cams",
            )
            candidates.append((_parse_iso_utc(ts_str), obs))

    current: AirQualityObservation | None = None
    if candidates:
        best_obs = min(
            candidates,
            key=lambda item: (
                abs((item[0] - now_dt).total_seconds()) if item[0] is not None else float("inf")
            ),
        )
        current = best_obs[1]

    return CamsAirQualityResult(current=current, hourly=hourly, degraded=degraded)


async def fetch_cams_air_quality(
    lat: float,
    lon: float,
    *,
    forecast_days: int = 3,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> CamsAirQualityResult:
    """Fetch CAMS air quality pollutants and aerosol optical depth (AOD)."""
    cache_key = normalize_coord_key(
        "cams_aq",
        lat,
        lon,
        extra=f"d{forecast_days}",
    )
    params: dict[str, Any] = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "hourly": ",".join(CAMS_VARS),
        "forecast_days": forecast_days,
        "timezone": "UTC",
    }

    aq_url = _resolve_om_url("OPEN_METEO_AIR_QUALITY_URL", AIR_QUALITY_URL)
    payload, degraded, failure_kind = await _fetch_json_cached_detailed(
        aq_url,
        params,
        cache_key=cache_key,
        source="cams_aq",
        ttl_seconds=TTL_CAMS_AQ,
        cache=cache,
        client=client,
        timeout=timeout,
    )
    if payload is None:
        return CamsAirQualityResult(degraded=True, failure_kind=failure_kind)

    now_dt = _normalize_utc(now)
    result = _parse_cams_payload(payload, degraded=degraded, now_dt=now_dt)

    pm25_vals = [pt.pm25 for pt in result.hourly if pt.pm25 is not None]
    if pm25_vals and all(val <= 0.0 for val in pm25_vals):
        logger.warning(
            "CAMS default domain returned all-zero PM2.5, retrying with domains=cams_global"
        )
        global_payload, global_degraded = await _fetch_json_cached(
            aq_url,
            {**params, "domains": "cams_global"},
            cache_key=f"{cache_key}_global",
            source="cams_aq",
            ttl_seconds=TTL_CAMS_AQ,
            cache=cache,
            client=client,
            timeout=timeout,
        )
        if global_payload is not None:
            global_result = _parse_cams_payload(
                global_payload, degraded=global_degraded, now_dt=now_dt
            )
            if any(pt.pm25 is not None and pt.pm25 > 0.0 for pt in global_result.hourly):
                return global_result

    return result


async def geocode_lombardia(
    query: str,
    *,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Coordinates | None:
    """Resolve an Italian municipality name via Open-Meteo Geocoding, preferring Lombardia."""
    cleaned = query.strip()
    if not cleaned:
        return None

    cache_key = f"geocode:{cleaned.lower()}"
    params = {
        "name": cleaned,
        "count": 10,
        "language": "it",
        "format": "json",
        "countryCode": "IT",
    }
    payload, _ = await _fetch_json_cached(
        _resolve_om_url("OPEN_METEO_GEOCODING_URL", GEOCODING_URL),
        params,
        cache_key=cache_key,
        source="open_meteo_geocode",
        ttl_seconds=TTL_GEOCODING,
        max_stale_s=MAX_STALE_FORECAST_S,
        cache=cache,
        client=client,
        timeout=timeout,
    )
    if payload is None:
        return None

    results = payload.get("results")
    if not isinstance(results, list) or not results:
        return None

    chosen = next(
        (
            r
            for r in results
            if isinstance(r, dict) and "lombard" in str(r.get("admin1") or "").lower()
        ),
        results[0] if isinstance(results[0], dict) else None,
    )
    if chosen is None:
        return None

    lat = _to_float(chosen.get("latitude"))
    lon = _to_float(chosen.get("longitude"))
    if lat is None or lon is None:
        return None

    return Coordinates(
        lat=lat,
        lon=lon,
        name=str(chosen.get("name") or cleaned),
    )
