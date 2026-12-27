"""Async ARPA Lombardia Socrata Open Data connector with Haversine selection and fallback."""

from __future__ import annotations

import asyncio
import logging
import math
import time as time_mod
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel

from po_valley_meteo import HTTP_USER_AGENT
from po_valley_meteo.cache import TTL_ARPA_OBS, TTL_ARPA_STATIONS, AsyncCache, normalize_coord_key
from po_valley_meteo.models import (
    AirQualityObservation,
    GroundObservation,
    HourlyPoint,
    PollutantSourceOrigin,
)
from po_valley_meteo.sources.http_logging import log_http_failure
from po_valley_meteo.sources.open_meteo import fetch_cams_air_quality, fetch_short_range_lam

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 6.0
ARPA_BASE_URL = "https://www.dati.lombardia.it/resource"
WEATHER_STATIONS_URL = f"{ARPA_BASE_URL}/nf78-nj6b.json"
WEATHER_OBS_URL = f"{ARPA_BASE_URL}/647i-nhxk.json"
AIR_STATIONS_URL = f"{ARPA_BASE_URL}/ib47-atvt.json"
AIR_OBS_URL = f"{ARPA_BASE_URL}/nicp-bhqi.json"

ROME_TZ = ZoneInfo("Europe/Rome")
# ARPA Lombardia telemetry publishes naive timestamps in fixed CET (UTC+1) year-round
ARPA_CET_TZ = timezone(timedelta(hours=1))
MAX_STATION_DISTANCE_KM = 15.0
MAX_WEATHER_AGE_MINUTES = 240.0
MAX_AIR_AGE_MINUTES = 54 * 60.0
TOP_CANDIDATE_STATIONS = 5

DIAGNOSTIC_REQUIRED_WEATHER_METRICS: frozenset[str] = frozenset({"temp_c", "rh_pct", "precip_mm"})
DIAGNOSTIC_STALE_WARN_MAX_MINUTES = 480.0
DIAGNOSTIC_LOOKBACK_MINUTES = 720.0
DIAGNOSTIC_OBS_LIMIT = 5000
DIAGNOSTIC_FOLLOWUP_LIMIT = 500
_FUTURE_TOLERANCE_MINUTES = -5.0
_DIAGNOSTIC_METRIC_ORDER: dict[str, int] = {"temp_c": 0, "rh_pct": 1, "precip_mm": 2}

ArpaContractStatus = Literal["ok", "warn", "fail"]
ArpaContractReason = Literal[
    "ok",
    "stale_upstream",
    "stale_excessive",
    "contract",
    "timestamp",
    "coverage",
    "no_data",
    "transport",
]


class ArpaWeatherContractResult(BaseModel):
    """Direct ARPA Lombardia weather diagnostic result without fallback or cache masking."""

    status: ArpaContractStatus
    reason: ArpaContractReason
    station_id: str | None = None
    station_name: str | None = None
    distance_km: float | None = None
    metric: str | None = None
    value: float | None = None
    observed_at: str | None = None
    age_minutes: float | None = None
    detail: str = ""


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two WGS84 points."""
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _parse_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= -999.0:
        return None
    return num


def _parse_station_coords(row: dict[str, Any]) -> tuple[float, float] | None:
    lat = _parse_float(row.get("lat") or row.get("latitudine"))
    lon = _parse_float(row.get("lng") or row.get("lon") or row.get("longitudine"))
    if lat is not None and lon is not None:
        return lat, lon
    loc = row.get("location")
    if isinstance(loc, dict):
        lat = _parse_float(loc.get("latitude"))
        lon = _parse_float(loc.get("longitude"))
        if lat is not None and lon is not None:
            return lat, lon
    return None


def _is_station_active(row: dict[str, Any]) -> bool:
    stop = row.get("datastop")
    return stop is None or str(stop).strip() == ""


def _parse_arpa_timestamp(raw: Any) -> datetime | None:
    """Parse ARPA timestamp assuming fixed CET (UTC+1) when naive, returning UTC."""
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ARPA_CET_TZ)
    return dt.astimezone(UTC)


def _parse_rome_timestamp(raw: Any) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ROME_TZ)
    return dt.astimezone(UTC)


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=ROME_TZ).astimezone(UTC)
    return now.astimezone(UTC)


def _is_fresh(obs_dt: datetime | None, now_dt: datetime, max_age_minutes: float) -> bool:
    if obs_dt is None:
        return False
    age_minutes = (now_dt - obs_dt).total_seconds() / 60.0
    return -5.0 <= age_minutes <= max_age_minutes


async def _fetch_socrata_raw(
    url: str,
    *,
    source: str,
    operation: str,
    params: dict[str, Any],
    client: httpx.AsyncClient | None,
    timeout: float,
) -> tuple[list[dict[str, Any]] | None, Literal["transport", "contract"] | None]:
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout, headers={"User-Agent": HTTP_USER_AGENT})
    t0 = time_mod.perf_counter()
    try:
        resp = await http.get(url, params=params, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            logger.warning("ARPA Socrata %s returned non-list payload", source)
            return None, "contract"
        limit_val = params.get("$limit")
        if limit_val is not None and len(data) >= int(limit_val):
            logger.warning(
                "ARPA Socrata %s returned %d rows hitting $limit=%s; data may be truncated",
                source,
                len(data),
                limit_val,
            )
        return data, None
    except httpx.HTTPError as exc:
        log_http_failure(
            logger,
            source=source,
            operation=operation,
            exc=exc,
            duration_ms=(time_mod.perf_counter() - t0) * 1000.0,
        )
        return None, "transport"
    except ValueError as exc:
        log_http_failure(
            logger,
            source=source,
            operation=operation,
            exc=exc,
            duration_ms=(time_mod.perf_counter() - t0) * 1000.0,
        )
        return None, "contract"
    finally:
        if owns_client:
            await http.aclose()


async def _fetch_socrata_list(
    url: str,
    *,
    cache_key: str,
    source: str,
    ttl_seconds: int,
    params: dict[str, Any],
    cache: AsyncCache | None,
    client: httpx.AsyncClient | None,
    timeout: float,
) -> list[dict[str, Any]] | None:
    if cache is not None:
        cached = await cache.get(cache_key)
        if cached is not None and isinstance(cached.value, list):
            return cached.value

    data, _err = await _fetch_socrata_raw(
        url,
        source=source,
        operation=source,
        params=params,
        client=client,
        timeout=timeout,
    )
    if data is not None and cache is not None:
        await cache.set(cache_key, data, source=source, ttl_seconds=ttl_seconds)
    return data


def _classify_weather_metric(row: dict[str, Any]) -> str | None:
    tip = str(row.get("tipologia") or row.get("nome_tipo_sensore") or "").lower()
    if "temp" in tip:
        return "temp_c"
    if "umid" in tip:
        return "rh_pct"
    if "veloc" in tip or ("vento" in tip and "direz" not in tip):
        return "wind_kmh"
    if "direz" in tip:
        return "wind_dir_deg"
    if "precip" in tip or "piogg" in tip:
        return "precip_mm"
    return None


def _classify_air_metric(row: dict[str, Any]) -> str | None:
    tip = str(row.get("nometiposensore") or row.get("tipologia") or "").lower()
    if "pm2.5" in tip or "pm25" in tip or "pm2_5" in tip:
        return "pm25"
    if "pm10" in tip:
        return "pm10"
    if "biossido di azoto" in tip or "no2" in tip:
        return "no2"
    if "ozono" in tip or "o3" in tip:
        return "o3"
    return None


def _build_station_candidates(
    stations: list[dict[str, Any]],
    lat: float,
    lon: float,
    max_distance_km: float,
    metric_classifier: Any,
) -> list[tuple[float, str, str | None, dict[str, str]]]:
    """Group active sensors within max_distance_km by station, sorted by distance."""
    grouped: dict[str, dict[str, Any]] = {}
    for row in stations:
        if not _is_station_active(row):
            continue
        coords = _parse_station_coords(row)
        if coords is None:
            continue
        dist = haversine_km(lat, lon, coords[0], coords[1])
        if dist > max_distance_km:
            continue

        station_id = str(
            row.get("idstazione") or row.get("nomestazione") or row.get("idsensore") or ""
        )
        sensor_id = str(row.get("idsensore") or "")
        if not station_id or not sensor_id:
            continue

        metric = metric_classifier(row)
        entry = grouped.setdefault(
            station_id,
            {
                "dist": dist,
                "name": row.get("nomestazione"),
                "sensors": {},
            },
        )
        entry["dist"] = min(entry["dist"], dist)
        if metric is not None:
            entry["sensors"][sensor_id] = metric

    candidates = [
        (info["dist"], sid, info["name"], info["sensors"])
        for sid, info in grouped.items()
        if info["sensors"]
    ]
    candidates.sort(key=lambda item: item[0])
    return candidates


def _build_sensor_where(
    candidates: list[tuple[float, str, str | None, dict[str, str]]],
    *,
    allowed_metrics: frozenset[str] | None = None,
    extra_clauses: tuple[str, ...] = (),
) -> str:
    sensor_ids: list[str] = []
    seen: set[str] = set()
    for _, _, _, sensors in candidates:
        for sid, metric in sensors.items():
            if allowed_metrics is not None and metric not in allowed_metrics:
                continue
            if sid not in seen:
                seen.add(sid)
                sensor_ids.append(sid)
    if not sensor_ids:
        return ""
    formatted = [f"'{sid}'" for sid in sensor_ids]
    clauses = [f"idsensore in ({','.join(formatted)})", "stato in ('VA','VV')", *extra_clauses]
    return " AND ".join(clauses)


def _arpa_cet_cutoff_iso(now_dt: datetime, lookback_minutes: float) -> str:
    cutoff_cet = (now_dt - timedelta(minutes=lookback_minutes)).astimezone(ARPA_CET_TZ)
    return cutoff_cet.strftime("%Y-%m-%dT%H:%M:%S.000")


def _index_latest_obs(
    obs_rows: list[dict[str, Any]],
    now_dt: datetime,
    max_age_minutes: float,
    *,
    split_operators: bool = False,
) -> dict[tuple[str, str], tuple[datetime, str, float]]:
    """Map (sensor_id, op) -> (obs_dt, iso_rome_ts, value) keeping latest valid VA/VV reading."""
    latest: dict[tuple[str, str], tuple[datetime, str, float]] = {}
    for row in obs_rows:
        stato = str(row.get("stato") or "").strip().upper()
        if stato and stato not in ("VA", "VV"):
            continue
        sensor_id = str(row.get("idsensore") or "")
        val = _parse_float(row.get("valore"))
        obs_dt = _parse_arpa_timestamp(row.get("data"))
        if not sensor_id or val is None or obs_dt is None:
            continue
        if not _is_fresh(obs_dt, now_dt, max_age_minutes):
            continue

        op = str(row.get("idoperatore") or "1").strip() if split_operators else "1"
        if split_operators and op not in ("1", "3", "4"):
            continue

        iso_rome = obs_dt.astimezone(ROME_TZ).isoformat()
        key = (sensor_id, op)
        prev = latest.get(key)
        if prev is None or obs_dt > prev[0]:
            latest[key] = (obs_dt, iso_rome, val)
    return latest


def _closest_hourly_point(points: list[HourlyPoint], now_dt: datetime) -> HourlyPoint:
    def distance_sec(pt: HourlyPoint) -> float:
        dt = _parse_rome_timestamp(pt.time)
        return abs((dt - now_dt).total_seconds()) if dt is not None else float("inf")

    return min(points, key=distance_sec)


async def _fallback_weather(
    lat: float,
    lon: float,
    *,
    now_dt: datetime,
    cache: AsyncCache | None,
    client: httpx.AsyncClient | None,
    timeout: float,
) -> GroundObservation:
    lam = await fetch_short_range_lam(
        lat,
        lon,
        forecast_days=1,
        include_minutely=False,
        cache=cache,
        client=client,
        timeout=timeout,
    )
    for pts in lam.models.values():
        if pts:
            p = _closest_hourly_point(pts, now_dt)
            return GroundObservation(
                observed_at=p.time,
                temp_c=p.temp_c,
                rh_pct=p.rh_pct,
                wind_kmh=p.wind_kmh,
                wind_dir_deg=p.wind_dir_deg,
                wind_gust_kmh=p.wind_gust_kmh,
                precip_mm=p.precip_mm,
                src="fallback",
            )
    return GroundObservation(src="fallback")


async def _fallback_air_quality(
    lat: float,
    lon: float,
    *,
    now_dt: datetime,
    cache: AsyncCache | None,
    client: httpx.AsyncClient | None,
    timeout: float,
) -> AirQualityObservation:
    cams = await fetch_cams_air_quality(
        lat,
        lon,
        forecast_days=1,
        cache=cache,
        client=client,
        now=now_dt,
        timeout=timeout,
    )
    if cams.current is not None:
        return cams.current.model_copy(
            update={
                "src": "fallback",
                "pm25_src": "cams_hourly" if cams.current.pm25 is not None else "fallback",
                "pm10_src": "cams_hourly" if cams.current.pm10 is not None else "fallback",
            }
        )
    return AirQualityObservation(src="fallback", pm25_src="fallback", pm10_src="fallback")


async def probe_arpa_weather_contract(
    lat: float,
    lon: float,
    *,
    max_distance_km: float = MAX_STATION_DISTANCE_KM,
    fresh_max_minutes: float = MAX_WEATHER_AGE_MINUTES,
    warn_max_minutes: float = DIAGNOSTIC_STALE_WARN_MAX_MINUTES,
    lookback_minutes: float = DIAGNOSTIC_LOOKBACK_MINUTES,
    obs_limit: int = DIAGNOSTIC_OBS_LIMIT,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> ArpaWeatherContractResult:
    """Directly verify ARPA weather Socrata contract and freshness without cache or fallback."""
    now_dt = _normalize_now(now)
    stations, st_err = await _fetch_socrata_raw(
        WEATHER_STATIONS_URL,
        source="arpa_weather",
        operation="stations",
        params={"$where": "datastop IS NULL", "$limit": 5000},
        client=client,
        timeout=timeout,
    )
    if st_err is not None or stations is None:
        reason: ArpaContractReason = "transport" if st_err == "transport" else "contract"
        return ArpaWeatherContractResult(
            status="fail",
            reason=reason,
            detail=f"weather stations request failed ({reason})",
        )
    if not stations:
        return ArpaWeatherContractResult(
            status="fail",
            reason="coverage",
            detail="no active weather stations returned",
        )

    all_candidates = _build_station_candidates(
        stations, lat, lon, max_distance_km, _classify_weather_metric
    )
    top_candidates = [
        cand
        for cand in all_candidates
        if any(m in DIAGNOSTIC_REQUIRED_WEATHER_METRICS for m in cand[3].values())
    ][:TOP_CANDIDATE_STATIONS]
    if not top_candidates:
        return ArpaWeatherContractResult(
            status="fail",
            reason="coverage",
            detail=f"no station with temp/rh/precip sensors within {max_distance_km:.0f} km",
        )

    effective_lookback = max(lookback_minutes, warn_max_minutes + 60.0)
    cutoff_iso = _arpa_cet_cutoff_iso(now_dt, effective_lookback)
    where_clause = _build_sensor_where(
        top_candidates,
        allowed_metrics=DIAGNOSTIC_REQUIRED_WEATHER_METRICS,
        extra_clauses=("idoperatore in ('1','4')", f"data >= '{cutoff_iso}'"),
    )
    if not where_clause:
        return ArpaWeatherContractResult(
            status="fail",
            reason="coverage",
            detail="no required weather sensor IDs found",
        )

    obs_rows, obs_err = await _fetch_socrata_raw(
        WEATHER_OBS_URL,
        source="arpa_weather",
        operation="observations",
        params={
            "$where": where_clause,
            "$order": "data DESC, idsensore ASC, idoperatore ASC",
            "$limit": obs_limit,
        },
        client=client,
        timeout=timeout,
    )
    if obs_err is not None or obs_rows is None:
        reason = "transport" if obs_err == "transport" else "contract"
        return ArpaWeatherContractResult(
            status="fail",
            reason=reason,
            detail=f"weather observations request failed ({reason})",
        )
    if not obs_rows:
        return ArpaWeatherContractResult(
            status="fail",
            reason="no_data",
            detail=f"no observations within {effective_lookback:.0f} min lookback",
        )

    sensor_meta: dict[str, tuple[float, str, str | None, str]] = {}
    for dist_km, station_id, station_name, sensors in top_candidates:
        for sensor_id, metric in sensors.items():
            if metric in DIAGNOSTIC_REQUIRED_WEATHER_METRICS and sensor_id not in sensor_meta:
                sensor_meta[sensor_id] = (dist_km, station_id, station_name, metric)

    # Bounded follow-up for uncovered required sensors if initial response hit $limit
    if len(obs_rows) >= obs_limit:
        seen_sensors = {
            str(r.get("idsensore") or "") for r in obs_rows if isinstance(r, dict)
        }
        missing_ids = sorted(sid for sid in sensor_meta if sid not in seen_sensors)
        if missing_ids:
            formatted = ",".join(f"'{sid}'" for sid in missing_ids)
            followup_where = (
                f"idsensore in ({formatted}) AND stato in ('VA','VV') "
                f"AND idoperatore in ('1','4') AND data >= '{cutoff_iso}'"
            )
            extra_rows, extra_err = await _fetch_socrata_raw(
                WEATHER_OBS_URL,
                source="arpa_weather",
                operation="observations_followup",
                params={
                    "$where": followup_where,
                    "$order": "data DESC, idsensore ASC, idoperatore ASC",
                    "$limit": DIAGNOSTIC_FOLLOWUP_LIMIT,
                },
                client=client,
                timeout=timeout,
            )
            if extra_err is not None or extra_rows is None:
                reason = "transport" if extra_err == "transport" else "contract"
                return ArpaWeatherContractResult(
                    status="fail",
                    reason=reason,
                    detail=f"targeted follow-up failed ({reason})",
                )
            obs_rows = [*obs_rows, *extra_rows]

    # Raw-first evaluation per (sensor_id, op) BEFORE discarding null/sentinel values
    latest_raw: dict[tuple[str, str], tuple[datetime, float | None]] = {}
    malformed_rows = 0
    saw_invalid_ts = False
    for row in obs_rows:
        if not isinstance(row, dict) or "idsensore" not in row or "data" not in row:
            malformed_rows += 1
            continue
        stato = str(row.get("stato") or "").strip().upper()
        if not stato or not str(row.get("idoperatore") or "").strip():
            malformed_rows += 1
            continue
        if stato not in ("VA", "VV"):
            continue
        sensor_id = str(row.get("idsensore") or "")
        meta = sensor_meta.get(sensor_id)
        if meta is None:
            continue
        metric = meta[3]
        op = str(row["idoperatore"]).strip()
        allowed_ops = ("4", "1") if metric == "precip_mm" else ("1",)
        if op not in allowed_ops:
            continue
        obs_dt = _parse_arpa_timestamp(row.get("data"))
        if obs_dt is None:
            saw_invalid_ts = True
            continue
        raw_value = row.get("valore")
        val = None if isinstance(raw_value, bool) else _parse_float(raw_value)
        key = (sensor_id, op)
        prev = latest_raw.get(key)
        if prev is None or obs_dt > prev[0] or (obs_dt == prev[0] and val is None):
            latest_raw[key] = (obs_dt, val)

    valid_candidates: list[
        tuple[bool, float, float, int, str, str | None, str, float, datetime]
    ] = []
    future_only = False
    saw_null_latest = False

    for sensor_id, (dist_km, station_id, station_name, metric) in sensor_meta.items():
        if metric == "precip_mm":
            reading = latest_raw.get((sensor_id, "4")) or latest_raw.get((sensor_id, "1"))
        else:
            reading = latest_raw.get((sensor_id, "1"))
        if reading is None:
            continue
        obs_dt, val = reading
        if val is None:
            saw_null_latest = True
            continue
        age_minutes = (now_dt - obs_dt).total_seconds() / 60.0
        if age_minutes < _FUTURE_TOLERANCE_MINUTES:
            future_only = True
            continue
        is_stale = age_minutes > fresh_max_minutes
        valid_candidates.append(
            (
                is_stale,
                age_minutes,
                dist_km,
                _DIAGNOSTIC_METRIC_ORDER.get(metric, 99),
                station_id,
                station_name,
                metric,
                val,
                obs_dt,
            )
        )

    if not valid_candidates:
        if future_only or (saw_invalid_ts and not saw_null_latest):
            return ArpaWeatherContractResult(
                status="fail",
                reason="timestamp",
                detail="only invalid or future-dated ARPA timestamps found",
            )
        if saw_null_latest or malformed_rows > 0:
            return ArpaWeatherContractResult(
                status="fail",
                reason="contract",
                detail="latest required ARPA measurements are all null/sentinel or malformed",
            )
        return ArpaWeatherContractResult(
            status="fail",
            reason="no_data",
            detail="no readings for required weather sensors",
        )

    valid_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    _is_stale, age_min, dist_km, _m_ord, st_id, st_name, metric, val, obs_dt = valid_candidates[0]
    observed_iso = obs_dt.astimezone(ROME_TZ).isoformat()

    if age_min <= fresh_max_minutes:
        return ArpaWeatherContractResult(
            status="ok",
            reason="ok",
            station_id=st_id,
            station_name=st_name,
            distance_km=round(dist_km, 2),
            metric=metric,
            value=val,
            observed_at=observed_iso,
            age_minutes=age_min,
        )
    if age_min <= warn_max_minutes:
        return ArpaWeatherContractResult(
            status="warn",
            reason="stale_upstream",
            station_id=st_id,
            station_name=st_name,
            distance_km=round(dist_km, 2),
            metric=metric,
            value=val,
            observed_at=observed_iso,
            age_minutes=age_min,
            detail=(
                f"valid ARPA contract, age {age_min:.1f}m exceeds "
                f"{fresh_max_minutes:.0f}m operational nowcast limit "
                f"(within {warn_max_minutes:.0f}m diagnostic window)"
            ),
        )
    return ArpaWeatherContractResult(
        status="fail",
        reason="stale_excessive",
        station_id=st_id,
        station_name=st_name,
        distance_km=round(dist_km, 2),
        metric=metric,
        value=val,
        observed_at=observed_iso,
        age_minutes=age_min,
        detail=(
            f"latest valid reading age {age_min:.1f}m exceeds "
            f"{warn_max_minutes:.0f}m diagnostic limit"
        ),
    )


async def fetch_arpa_weather(
    lat: float,
    lon: float,
    *,
    max_distance_km: float = MAX_STATION_DISTANCE_KM,
    max_age_minutes: float = MAX_WEATHER_AGE_MINUTES,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> GroundObservation:
    """Fetch nearest valid ARPA Lombardia weather station within 15 km and 4h (CET)."""
    now_dt = _normalize_now(now)

    stations = await _fetch_socrata_list(
        WEATHER_STATIONS_URL,
        cache_key="arpa:weather_stations",
        source="arpa_stations",
        ttl_seconds=TTL_ARPA_STATIONS,
        params={"$where": "datastop IS NULL", "$limit": 5000},
        cache=cache,
        client=client,
        timeout=timeout,
    )
    if not stations:
        return await _fallback_weather(
            lat, lon, now_dt=now_dt, cache=cache, client=client, timeout=timeout
        )

    top_candidates = _build_station_candidates(
        stations, lat, lon, max_distance_km, _classify_weather_metric
    )[:TOP_CANDIDATE_STATIONS]
    if not top_candidates:
        return await _fallback_weather(
            lat, lon, now_dt=now_dt, cache=cache, client=client, timeout=timeout
        )

    weather_cutoff = _arpa_cet_cutoff_iso(now_dt, max_age_minutes + 60.0)
    obs_rows = await _fetch_socrata_list(
        WEATHER_OBS_URL,
        cache_key=normalize_coord_key("arpa_weather_obs", lat, lon),
        source="arpa_obs",
        ttl_seconds=TTL_ARPA_OBS,
        params={
            "$where": _build_sensor_where(
                top_candidates,
                extra_clauses=(
                    "idoperatore in ('1','3','4')",
                    f"data >= '{weather_cutoff}'",
                ),
            ),
            "$order": "data DESC",
            "$limit": 2000,
        },
        cache=cache,
        client=client,
        timeout=timeout,
    )
    if not obs_rows:
        return await _fallback_weather(
            lat, lon, now_dt=now_dt, cache=cache, client=client, timeout=timeout
        )

    latest_by_sensor = _index_latest_obs(
        obs_rows, now_dt, max_age_minutes, split_operators=True
    )
    for dist_km, station_id, station_name, sensors in top_candidates:
        found_fields: dict[str, float] = {}
        obs_by_metric: dict[str, str] = {}
        latest_ts: tuple[datetime, str] | None = None

        for sensor_id, field_name in sensors.items():
            if field_name == "precip_mm":
                obs_precip = latest_by_sensor.get((sensor_id, "4")) or latest_by_sensor.get(
                    (sensor_id, "1")
                )
                if obs_precip is not None:
                    p_dt, p_iso, p_val = obs_precip
                    found_fields["precip_mm"] = p_val
                    obs_by_metric["precip_mm"] = p_iso
                    if latest_ts is None or p_dt > latest_ts[0]:
                        latest_ts = (p_dt, p_iso)
                continue

            obs_mean = latest_by_sensor.get((sensor_id, "1"))
            if obs_mean is not None:
                obs_dt, iso_ts, val = obs_mean
                found_fields[field_name] = val
                obs_by_metric[field_name] = iso_ts
                if latest_ts is None or obs_dt > latest_ts[0]:
                    latest_ts = (obs_dt, iso_ts)

            if field_name == "wind_kmh":
                obs_gust = latest_by_sensor.get((sensor_id, "3"))
                if obs_gust is not None:
                    g_dt, g_iso, g_val = obs_gust
                    found_fields["wind_gust_kmh"] = g_val
                    obs_by_metric["wind_gust_kmh"] = g_iso
                    if latest_ts is None or g_dt > latest_ts[0]:
                        latest_ts = (g_dt, g_iso)

        if found_fields and latest_ts is not None:
            return GroundObservation(
                station_id=station_id,
                station_name=station_name,
                distance_km=round(dist_km, 2),
                observed_at=latest_ts[1],
                temp_c=found_fields.get("temp_c"),
                rh_pct=found_fields.get("rh_pct"),
                wind_kmh=(
                    round(found_fields["wind_kmh"] * 3.6, 1)
                    if "wind_kmh" in found_fields
                    else None
                ),
                wind_dir_deg=found_fields.get("wind_dir_deg"),
                wind_gust_kmh=(
                    round(found_fields["wind_gust_kmh"] * 3.6, 1)
                    if "wind_gust_kmh" in found_fields
                    else None
                ),
                precip_mm=found_fields.get("precip_mm"),
                observed_at_by_metric=obs_by_metric,
                src="arpa",
            )

    return await _fallback_weather(
        lat, lon, now_dt=now_dt, cache=cache, client=client, timeout=timeout
    )


async def fetch_arpa_air_quality(
    lat: float,
    lon: float,
    *,
    max_distance_km: float = MAX_STATION_DISTANCE_KM,
    max_age_minutes: float = MAX_AIR_AGE_MINUTES,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> AirQualityObservation:
    """Aggregate nearest valid ARPA air quality sensors with CAMS PM2.5 augmentation."""
    now_dt = _normalize_now(now)

    stations = await _fetch_socrata_list(
        AIR_STATIONS_URL,
        cache_key="arpa:air_stations",
        source="arpa_stations",
        ttl_seconds=TTL_ARPA_STATIONS,
        params={"$where": "datastop IS NULL", "$limit": 5000},
        cache=cache,
        client=client,
        timeout=timeout,
    )
    if not stations:
        return await _fallback_air_quality(
            lat, lon, now_dt=now_dt, cache=cache, client=client, timeout=timeout
        )

    top_candidates = _build_station_candidates(
        stations, lat, lon, max_distance_km, _classify_air_metric
    )[:TOP_CANDIDATE_STATIONS]
    if not top_candidates:
        return await _fallback_air_quality(
            lat, lon, now_dt=now_dt, cache=cache, client=client, timeout=timeout
        )

    pm_where = _build_sensor_where(
        top_candidates,
        allowed_metrics=frozenset({"pm25", "pm10"}),
        extra_clauses=(f"data >= '{_arpa_cet_cutoff_iso(now_dt, max_age_minutes + 60.0)}'",),
    )
    gas_cutoff = _arpa_cet_cutoff_iso(now_dt, min(max_age_minutes, 36 * 60.0))
    gas_where = _build_sensor_where(
        top_candidates,
        allowed_metrics=frozenset({"no2", "o3"}),
        extra_clauses=(f"data >= '{gas_cutoff}'",),
    )

    air_tasks: list[Any] = []
    if pm_where:
        air_tasks.append(
            _fetch_socrata_list(
                AIR_OBS_URL,
                cache_key=normalize_coord_key("arpa_air_obs_pm", lat, lon),
                source="arpa_obs",
                ttl_seconds=TTL_ARPA_OBS,
                params={"$where": pm_where, "$order": "data DESC", "$limit": 200},
                cache=cache,
                client=client,
                timeout=timeout,
            )
        )
    if gas_where:
        air_tasks.append(
            _fetch_socrata_list(
                AIR_OBS_URL,
                cache_key=normalize_coord_key("arpa_air_obs_gas", lat, lon),
                source="arpa_obs",
                ttl_seconds=TTL_ARPA_OBS,
                params={"$where": gas_where, "$order": "data DESC", "$limit": 1000},
                cache=cache,
                client=client,
                timeout=timeout,
            )
        )

    air_batches = await asyncio.gather(*air_tasks) if air_tasks else []
    obs_rows: list[dict[str, Any]] = []
    for batch in air_batches:
        if batch:
            obs_rows.extend(batch)
    if not obs_rows:
        return await _fallback_air_quality(
            lat, lon, now_dt=now_dt, cache=cache, client=client, timeout=timeout
        )

    latest_by_sensor = _index_latest_obs(obs_rows, now_dt, max_age_minutes)
    found_fields: dict[str, float] = {}
    first_station: tuple[str, str | None, float, str] | None = None
    pm25_station: tuple[str, str | None, float, str] | None = None

    for dist_km, station_id, station_name, sensors in top_candidates:
        station_has_data = False
        station_latest: tuple[datetime, str] | None = None

        for sensor_id, field_name in sensors.items():
            obs = latest_by_sensor.get((sensor_id, "1"))
            if obs is None:
                continue
            obs_dt, raw_ts, val = obs
            if field_name not in found_fields:
                found_fields[field_name] = val
                station_has_data = True
                if station_latest is None or obs_dt > station_latest[0]:
                    station_latest = (obs_dt, raw_ts)
                if field_name == "pm25" and pm25_station is None:
                    pm25_station = (station_id, station_name, round(dist_km, 2), raw_ts)

        if station_has_data and first_station is None and station_latest is not None:
            first_station = (station_id, station_name, round(dist_km, 2), station_latest[1])

    if not found_fields:
        return await _fallback_air_quality(
            lat, lon, now_dt=now_dt, cache=cache, client=client, timeout=timeout
        )

    chosen = pm25_station or first_station
    assert chosen is not None
    chosen_id, chosen_name, chosen_dist, chosen_ts = chosen

    pm25_src: PollutantSourceOrigin | None = "arpa_daily" if "pm25" in found_fields else None
    pm10_src: PollutantSourceOrigin | None = "arpa_daily" if "pm10" in found_fields else None
    aod_val: float | None = None

    if "pm25" not in found_fields:
        cams = await fetch_cams_air_quality(
            lat,
            lon,
            forecast_days=1,
            cache=cache,
            client=client,
            now=now_dt,
            timeout=timeout,
        )
        if cams.current is not None:
            if cams.current.pm25 is not None:
                found_fields["pm25"] = cams.current.pm25
                pm25_src = "cams_hourly"
            aod_val = cams.current.aod

    return AirQualityObservation(
        station_id=chosen_id,
        station_name=chosen_name,
        distance_km=chosen_dist,
        observed_at=chosen_ts,
        pm25=found_fields.get("pm25"),
        pm10=found_fields.get("pm10"),
        no2=found_fields.get("no2"),
        o3=found_fields.get("o3"),
        aod=aod_val,
        pm25_src=pm25_src,
        pm10_src=pm10_src,
        src="arpa",
    )
