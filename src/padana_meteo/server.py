"""FastMCP stdio server exposing the 4 deterministic Padana Meteo tools."""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import re
import sys
import time as time_mod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from fastmcp import Context, FastMCP
from fastmcp.server.lifespan import lifespan

from padana_meteo.cache import MAX_STALE_FORECAST_S, AsyncCache
from padana_meteo.config import AppConfig, load_config, resolve_config_path, resolve_location
from padana_meteo.engine.astronomy import evaluate_astronomy
from padana_meteo.engine.blending import blend_forecasts
from padana_meteo.engine.padana_rules import detect_padana_flags
from padana_meteo.engine.scoring import (
    best_daytime_window,
    has_essential_weather,
    score_transport,
    score_weekend_outdoor,
)
from padana_meteo.formatter import compact_payload, to_compact_json
from padana_meteo.models import (
    AirQualityObservation,
    AlertLevel,
    BriefingSnapshot,
    CommuteLegSummary,
    CommuteOutput,
    Coordinates,
    DataSourceOrigin,
    DpcAlert,
    ForecastDaySummary,
    ForecastOutput,
    ForecastSlotSummary,
    GroundObservation,
    HourlyPoint,
    MetarObservation,
    NowcastOutput,
    OutingCandidate,
    OutingCompareOutput,
    OutingProfile,
    RadarSummary,
)
from padana_meteo.sources.arpa_lombardia import (
    fetch_arpa_air_quality,
    fetch_arpa_weather,
    haversine_km,
)
from padana_meteo.sources.dpc_alerts import fetch_dpc_alerts, resolve_dpc_zone
from padana_meteo.sources.dpc_radar import fetch_dpc_radar
from padana_meteo.sources.metar import fetch_nearest_metar
from padana_meteo.sources.open_meteo import (
    CamsAirQualityResult,
    LamForecastResult,
    LongRangeResult,
    fetch_cams_air_quality,
    fetch_long_range_ecmwf,
    fetch_pressure_levels,
    fetch_short_range_lam,
    geocode_lombardia,
)

ROME_TZ = ZoneInfo("Europe/Rome")
_VALID_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_AREA_LAT_RANGE = (44.0, 47.3)
_AREA_LON_RANGE = (6.8, 13.0)
_PURGE_INTERVAL_S = 6 * 3600
logger = logging.getLogger(__name__)


class _ServerRuntime:
    """Shared SQLite cache, HTTP client, and hot-reloadable config for FastMCP lifespan."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.cfg_path: Path | None = None
        self.cfg_mtime: float | None = None
        self.config: AppConfig | None = None
        self.cache: AsyncCache | None = None
        self.client: httpx.AsyncClient | None = None
        self.last_purge_ts: float = 0.0

    async def startup(self) -> None:
        cfg_path = resolve_config_path()
        cfg_mtime = cfg_path.stat().st_mtime if cfg_path.is_file() else None
        cfg = load_config(path=cfg_path)
        cache = AsyncCache(cfg.cache.db_path)
        await cache.initialize()
        await cache.purge_expired(grace_seconds=MAX_STALE_FORECAST_S)
        await cache.purge_old_briefings()
        self.cfg_path = cfg_path
        self.cfg_mtime = cfg_mtime
        self.config = cfg
        self.cache = cache
        self.client = httpx.AsyncClient(timeout=6.0)
        self.last_purge_ts = time_mod.monotonic()

    async def get_deps(self) -> tuple[AppConfig, AsyncCache, httpx.AsyncClient]:
        async with self._lock:
            if self.config is None or self.cache is None or self.client is None:
                await self.startup()
            assert self.config is not None
            assert self.cache is not None
            assert self.client is not None

            cur_path = resolve_config_path()
            cur_mtime = cur_path.stat().st_mtime if cur_path.is_file() else None
            if cur_path != self.cfg_path or cur_mtime != self.cfg_mtime:
                new_cfg = load_config(path=cur_path)
                if new_cfg.cache.db_path != self.config.cache.db_path:
                    await self.cache.close()
                    new_cache = AsyncCache(new_cfg.cache.db_path)
                    await new_cache.initialize()
                    await new_cache.purge_expired(grace_seconds=MAX_STALE_FORECAST_S)
                    await new_cache.purge_old_briefings()
                    self.cache = new_cache
                    self.last_purge_ts = time_mod.monotonic()
                self.cfg_path = cur_path
                self.cfg_mtime = cur_mtime
                self.config = new_cfg

            now_mono = time_mod.monotonic()
            if (now_mono - self.last_purge_ts) >= _PURGE_INTERVAL_S:
                await self.cache.purge_expired(grace_seconds=MAX_STALE_FORECAST_S)
                await self.cache.purge_old_briefings()
                self.last_purge_ts = now_mono

            return self.config, self.cache, self.client

    async def shutdown(self) -> None:
        if self.client is not None:
            await self.client.aclose()
            self.client = None
        if self.cache is not None:
            await self.cache.close()
            self.cache = None


@lifespan
async def _app_lifespan(server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    _ = server
    runtime = _ServerRuntime()
    await runtime.startup()
    try:
        yield {"runtime": runtime}
    finally:
        await runtime.shutdown()


mcp = FastMCP("padana-meteo-mcp", lifespan=_app_lifespan)


def _validate_place_str(raw: str, field: str = "location") -> str:
    if not isinstance(raw, str):
        raise ValueError(f"Parametro {field} non valido.")
    text = raw.strip()
    if not text or len(text) > 100 or any(ord(c) < 32 for c in text):
        raise ValueError(
            f"Parametro {field} non valido: attesa stringa di 1-100 caratteri."
        )
    return text


def _now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=ROME_TZ).astimezone(UTC)
    return now.astimezone(UTC)


def _now_rome(now: datetime | None = None) -> datetime:
    return _now_utc(now).astimezone(ROME_TZ)


def _parse_iso_utc(
    raw: str,
    *,
    strict_dst: bool = False,
    prev_utc: datetime | None = None,
) -> datetime | None:
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        if strict_dst:
            raise ValueError(f"Timestamp ISO non valido: {raw}") from None
        return None

    if dt.tzinfo is not None:
        return dt.astimezone(UTC)

    cand0 = dt.replace(tzinfo=ROME_TZ, fold=0)
    rt0 = cand0.astimezone(UTC).astimezone(ROME_TZ)
    if rt0.replace(tzinfo=None) != dt:
        if strict_dst:
            raise ValueError(f"Orario inesistente per cambio ora legale (DST): {raw}")
        return None

    u0 = cand0.astimezone(UTC)
    u1 = dt.replace(tzinfo=ROME_TZ, fold=1).astimezone(UTC)
    if u0 != u1:
        if strict_dst:
            raise ValueError(
                f"Orario ambiguo al cambio ora autunnale (usa offset +02:00 o +01:00): {raw}"
            )
        if prev_utc is not None and u0 <= prev_utc:
            return u1
    return u0


def _parse_iso_rome(raw: str) -> datetime | None:
    dt_utc = _parse_iso_utc(raw)
    return dt_utc.astimezone(ROME_TZ) if dt_utc is not None else None


def _parse_time_on_date(raw: str, ref_date: date) -> datetime:
    """Parse HH:MM or full ISO datetime strictly in Europe/Rome, returning UTC datetime."""
    text = raw.strip()
    if "T" in text:
        dt_utc = _parse_iso_utc(text, strict_dst=True)
        if dt_utc is None:
            raise ValueError(f"Formato orario ISO non valido: {raw}")
        return dt_utc
    if not _VALID_TIME_RE.match(text):
        raise ValueError(f"Formato orario non valido (atteso HH:MM o ISO 8601): {raw}")
    hour = int(text[:2])
    minute = int(text[3:5])
    naive = datetime.combine(ref_date, time(hour, minute))
    dt_utc = _parse_iso_utc(naive.isoformat(), strict_dst=True)
    assert dt_utc is not None
    return dt_utc


async def _resolve_place(
    place: str,
    config: AppConfig,
    *,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
) -> Coordinates:
    cleaned = _validate_place_str(place, "location")
    alias = resolve_location(cleaned, config)
    if alias is not None:
        dpc_zone = alias.dpc_zone
        if dpc_zone is None:
            dpc_zone = await resolve_dpc_zone(
                alias.lat,
                alias.lon,
                place_name=cleaned,
                cache=cache,
                client=client,
            )
        return Coordinates(
            lat=alias.lat, lon=alias.lon, name=cleaned, dpc_zone=dpc_zone
        )

    geo = await geocode_lombardia(cleaned, cache=cache, client=client)
    if geo is not None:
        if not (
            _AREA_LAT_RANGE[0] <= geo.lat <= _AREA_LAT_RANGE[1]
            and _AREA_LON_RANGE[0] <= geo.lon <= _AREA_LON_RANGE[1]
        ):
            raise ValueError(f"Località fuori area Pianura Padana/Alpi lombarde: {cleaned}")
        dpc_zone = await resolve_dpc_zone(
            geo.lat,
            geo.lon,
            place_name=geo.name,
            cache=cache,
            client=client,
        )
        return geo.model_copy(update={"dpc_zone": dpc_zone})

    raise ValueError(f"Località non trovata: {cleaned}")


_NON_TIME_HOURLY_FIELDS = tuple(f for f in HourlyPoint.model_fields if f != "time")


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ROME_TZ).astimezone(UTC)
    return dt.astimezone(UTC)


def _slice_model_points(
    models: dict[str, list[HourlyPoint]],
    start_dt: datetime,
    end_dt: datetime,
) -> dict[str, list[HourlyPoint]]:
    start_utc = _to_utc(start_dt)
    end_utc = _to_utc(end_dt)
    sliced: dict[str, list[HourlyPoint]] = {}
    for model_name, pts in models.items():
        window: list[HourlyPoint] = []
        prev_utc: datetime | None = None
        for pt in pts:
            dt_utc = _parse_iso_utc(pt.time, prev_utc=prev_utc)
            if dt_utc is None:
                continue
            prev_utc = dt_utc
            if start_utc <= dt_utc <= end_utc:
                window.append(pt)
        if window and any(
            getattr(pt, f) is not None for pt in window for f in _NON_TIME_HOURLY_FIELDS
        ):
            sliced[model_name] = window
    return sliced


def _history_slice(
    points: list[HourlyPoint],
    target_dt: datetime,
    *,
    hours: float = 12.0,
) -> list[HourlyPoint]:
    target_utc = _to_utc(target_dt)
    start_utc = target_utc - timedelta(hours=hours)
    hist: list[HourlyPoint] = []
    prev_utc: datetime | None = None
    for pt in points:
        dt_utc = _parse_iso_utc(pt.time, prev_utc=prev_utc)
        if dt_utc is None:
            continue
        prev_utc = dt_utc
        if start_utc <= dt_utc < target_utc:
            hist.append(pt)
    return hist


def _calc_dew_point_c(temp_c: float, rh_pct: float) -> float:
    rh = max(1.0, min(100.0, rh_pct))
    a, b = 17.625, 243.04
    gamma = math.log(rh / 100.0) + (a * temp_c) / (b + temp_c)
    return round((b * gamma) / (a - gamma), 1)


def _calc_rh_pct(temp_c: float, dew_point_c: float) -> float:
    a, b = 17.625, 243.04
    es = math.exp((a * temp_c) / (b + temp_c))
    e = math.exp((a * dew_point_c) / (b + dew_point_c))
    rh = 100.0 * (e / es)
    return round(max(1.0, min(100.0, rh)), 1)


def _calc_apparent_temp_c(
    temp_c: float,
    rh_pct: float | None,
    wind_kmh: float | None,
) -> float:
    wind = max(0.0, wind_kmh or 0.0)
    if temp_c <= 10.0 and wind > 4.8:
        v16 = wind**0.16
        return round(13.12 + 0.6215 * temp_c - 11.37 * v16 + 0.3965 * temp_c * v16, 1)
    if rh_pct is not None and temp_c >= 20.0:
        rh = max(1.0, min(100.0, rh_pct))
        e = (rh / 100.0) * 6.105 * math.exp(17.27 * temp_c / (237.7 + temp_c))
        return round(temp_c + 0.33 * e - 0.70 * (wind / 3.6) - 4.00, 1)
    if wind > 5.0:
        return round(temp_c - 0.15 * (wind - 5.0), 1)
    return round(temp_c, 1)


def _aggregate_window_point(
    points: list[HourlyPoint],
    target_dt: datetime,
) -> HourlyPoint:
    target_utc = _to_utc(target_dt)
    if not points:
        return HourlyPoint(time=target_utc.astimezone(ROME_TZ).strftime("%Y-%m-%dT%H:%M"))

    closest = min(
        points,
        key=lambda pt: (
            abs((dt - target_utc).total_seconds())
            if (dt := _parse_iso_utc(pt.time)) is not None
            else float("inf")
        ),
    )
    precip_vals = [p.precip_mm for p in points if p.precip_mm is not None]
    rain_vals = [p.rain_mm for p in points if p.rain_mm is not None]
    gust_vals = [p.wind_gust_kmh for p in points if p.wind_gust_kmh is not None]

    return closest.model_copy(
        update={
            "precip_mm": max(precip_vals) if precip_vals else closest.precip_mm,
            "rain_mm": max(rain_vals) if rain_vals else closest.rain_mm,
            "wind_gust_kmh": max(gust_vals) if gust_vals else closest.wind_gust_kmh,
        }
    )


def _select_current_point(
    points: list[HourlyPoint],
    now_utc: datetime,
) -> HourlyPoint:
    """Select latest hourly point <= now_utc within 60m (or 90m fallback); never future slots."""
    target_iso = now_utc.astimezone(ROME_TZ).strftime("%Y-%m-%dT%H:%M")
    if not points:
        return HourlyPoint(time=target_iso)

    past_60m: list[tuple[float, HourlyPoint]] = []
    past_90m: list[tuple[float, HourlyPoint]] = []
    prev_utc: datetime | None = None
    for pt in points:
        dt_utc = _parse_iso_utc(pt.time, prev_utc=prev_utc)
        if dt_utc is None:
            continue
        prev_utc = dt_utc
        age_s = (now_utc - dt_utc).total_seconds()
        if 0.0 <= age_s <= 3600.0:
            past_60m.append((age_s, pt))
        elif 0.0 <= age_s <= 5400.0:
            past_90m.append((age_s, pt))

    if past_60m:
        return min(past_60m, key=lambda item: item[0])[1]
    if past_90m:
        return min(past_90m, key=lambda item: item[0])[1]
    return HourlyPoint(time=target_iso)


def _merge_hourly_points(
    base_points: list[HourlyPoint],
    extra_points: list[HourlyPoint],
) -> list[HourlyPoint]:
    by_time: dict[datetime, HourlyPoint] = {}
    prev_utc: datetime | None = None
    for p in extra_points:
        dt_utc = _parse_iso_utc(p.time, prev_utc=prev_utc)
        if dt_utc is not None:
            prev_utc = dt_utc
            by_time[dt_utc] = p

    merged: list[HourlyPoint] = []
    prev_utc = None
    for pt in base_points:
        dt_utc = _parse_iso_utc(pt.time, prev_utc=prev_utc)
        extra = by_time.get(dt_utc) if dt_utc is not None else None
        if dt_utc is not None:
            prev_utc = dt_utc
        if extra is None:
            merged.append(pt)
            continue
        updates = {
            field: getattr(extra, field)
            for field in HourlyPoint.model_fields
            if field != "time"
            and getattr(pt, field) is None
            and getattr(extra, field) is not None
        }
        merged.append(pt.model_copy(update=updates) if updates else pt)
    return merged


def _merge_lam_and_ecmwf_hourly(
    lam_points: list[HourlyPoint],
    ecmwf_points: list[HourlyPoint],
) -> list[HourlyPoint]:
    """Merge LAM and ECMWF hourly series across all timestamps (LAM preferred, ECMWF fills gaps)."""
    lam_by_utc: dict[datetime, HourlyPoint] = {}
    prev_utc: datetime | None = None
    for p in lam_points:
        dt_utc = _parse_iso_utc(p.time, prev_utc=prev_utc)
        if dt_utc is not None:
            prev_utc = dt_utc
            lam_by_utc[dt_utc] = p

    ec_by_utc: dict[datetime, HourlyPoint] = {}
    prev_utc = None
    for p in ecmwf_points:
        dt_utc = _parse_iso_utc(p.time, prev_utc=prev_utc)
        if dt_utc is not None:
            prev_utc = dt_utc
            ec_by_utc[dt_utc] = p

    merged: list[HourlyPoint] = []
    for dt_utc in sorted(set(lam_by_utc) | set(ec_by_utc)):
        lp = lam_by_utc.get(dt_utc)
        ep = ec_by_utc.get(dt_utc)
        if lp is None and ep is not None:
            merged.append(ep)
        elif lp is not None and ep is None:
            merged.append(lp)
        elif lp is not None and ep is not None:
            updates = {
                field: getattr(ep, field)
                for field in HourlyPoint.model_fields
                if field != "time"
                and getattr(lp, field) is None
                and getattr(ep, field) is not None
            }
            merged.append(lp.model_copy(update=updates) if updates else lp)
    return merged


async def run_nowcast_urban(
    location: str,
    *,
    config: AppConfig | None = None,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> NowcastOutput:
    """Core logic for nowcast_urban with injectable dependencies."""
    cfg = config or load_config()
    now_utc = _now_utc(now)
    now_rome = now_utc.astimezone(ROME_TZ)
    loc_input = (
        _validate_place_str(location, "location")
        if location.strip()
        else _validate_place_str(cfg.default_location, "location")
    )
    coords = await _resolve_place(loc_input, cfg, cache=cache, client=client)

    tasks: list[Any] = [
        fetch_arpa_weather(
            coords.lat, coords.lon, cache=cache, client=client, now=now_utc
        ),
        fetch_arpa_air_quality(
            coords.lat, coords.lon, cache=cache, client=client, now=now_utc
        ),
        fetch_dpc_radar(coords.lat, coords.lon, cache=cache, client=client, now=now_utc),
        fetch_short_range_lam(
            coords.lat,
            coords.lon,
            forecast_days=2,
            past_days=1,
            include_minutely=True,
            cache=cache,
            client=client,
        ),
        fetch_nearest_metar(coords.lat, coords.lon, cache=cache, client=client),
        fetch_dpc_alerts(
            coords.dpc_zone,
            lat=coords.lat,
            lon=coords.lon,
            place_name=coords.name,
            target_date=now_rome.date(),
            cache=cache,
            client=client,
        ),
    ]

    results = await asyncio.gather(*tasks, return_exceptions=True)

    ground = (
        results[0]
        if isinstance(results[0], GroundObservation)
        else GroundObservation(src="fallback")
    )
    aq = (
        results[1]
        if isinstance(results[1], AirQualityObservation)
        else AirQualityObservation(src="fallback")
    )
    radar = (
        results[2]
        if isinstance(results[2], RadarSummary)
        else RadarSummary(active=False, intensity_class="none", status="unavailable")
    )
    lam = (
        results[3]
        if isinstance(results[3], LamForecastResult)
        else LamForecastResult(degraded=True)
    )
    metar = results[4] if isinstance(results[4], MetarObservation) else None
    alert = results[5] if isinstance(results[5], DpcAlert) else None

    hist_models = _slice_model_points(
        lam.models,
        now_utc - timedelta(hours=12),
        now_utc + timedelta(hours=1),
    )
    hist_blended = blend_forecasts(hist_models)
    history = _history_slice(hist_blended.points, now_utc, hours=12.0)

    now_models = _slice_model_points(
        lam.models,
        now_utc - timedelta(minutes=90),
        now_utc,
    )
    now_blended = blend_forecasts(now_models)
    rep_point = _select_current_point(now_blended.points, now_utc)

    output_src: DataSourceOrigin = ground.src
    output_observed_at: str | None = ground.observed_at
    metar_age_s: float | None = None
    if metar is not None and metar.observed_at:
        metar_utc = _parse_iso_utc(metar.observed_at)
        if metar_utc is not None:
            metar_age_s = (now_utc - metar_utc).total_seconds()

    ground_updates: dict[str, Any] = {}
    if ground.temp_c is not None:
        new_rh = ground.rh_pct if ground.rh_pct is not None else rep_point.rh_pct
        new_wind = ground.wind_kmh if ground.wind_kmh is not None else rep_point.wind_kmh
        ground_updates.update(
            {
                "temp_c": ground.temp_c,
                "rh_pct": new_rh,
                "wind_kmh": new_wind,
            }
        )
        if ground.src == "arpa" and new_rh is not None:
            ground_updates["dew_point_c"] = _calc_dew_point_c(ground.temp_c, new_rh)
            ground_updates["apparent_temp_c"] = _calc_apparent_temp_c(
                ground.temp_c, new_rh, new_wind
            )

        ground_fresh_for_precip = False
        precip_ts = ground.observed_at_by_metric.get("precip_mm") or ground.observed_at
        if ground.precip_mm is not None and precip_ts:
            obs_utc = _parse_iso_utc(precip_ts)
            if obs_utc is not None and -5 * 60 <= (now_utc - obs_utc).total_seconds() <= 90 * 60:
                ground_fresh_for_precip = True
        if ground_fresh_for_precip:
            ground_updates["precip_mm"] = ground.precip_mm

    if ground.wind_gust_kmh is not None:
        ground_updates["wind_gust_kmh"] = ground.wind_gust_kmh
    if ground.wind_dir_deg is not None:
        ground_updates["wind_dir_deg"] = ground.wind_dir_deg

    metar_recent_60m = metar_age_s is not None and -5 * 60 <= metar_age_s <= 60 * 60
    if (
        ground.src != "arpa"
        and metar is not None
        and metar_recent_60m
        and metar.temp_c is not None
    ):
        new_rh = (
            _calc_rh_pct(metar.temp_c, metar.dew_point_c)
            if metar.dew_point_c is not None
            else rep_point.rh_pct
        )
        new_wind = metar.wind_kmh if metar.wind_kmh is not None else rep_point.wind_kmh
        ground_updates["temp_c"] = metar.temp_c
        if metar.dew_point_c is not None:
            ground_updates["dew_point_c"] = metar.dew_point_c
        if new_rh is not None:
            ground_updates["rh_pct"] = new_rh
        if new_wind is not None:
            ground_updates["wind_kmh"] = new_wind
        if metar.wind_gust_kmh is not None:
            ground_updates["wind_gust_kmh"] = metar.wind_gust_kmh
        if metar.wind_dir_deg is not None:
            ground_updates["wind_dir_deg"] = metar.wind_dir_deg
        ground_updates["apparent_temp_c"] = _calc_apparent_temp_c(
            metar.temp_c, new_rh, new_wind
        )
        output_src = "metar"
        output_observed_at = metar.observed_at

    if ground_updates:
        rep_point = rep_point.model_copy(update=ground_updates)

    is_dark = now_rome.hour < 9 or now_rome.hour >= 18
    flags = detect_padana_flags(
        rep_point,
        aq=aq,
        history=history,
        is_dark_or_morning=is_dark,
        dpc_alert=alert,
    )
    if (
        radar.status == "ok"
        and radar.intensity_class == "hail_possible"
        and "hail_risk" not in flags
    ):
        flags.append("hail_risk")
    metar_recent_90m = metar_age_s is not None and -5 * 60 <= metar_age_s <= 90 * 60
    if metar is not None and metar_recent_90m:
        if metar.has_fog and "fog_risk" not in flags:
            flags.append("fog_risk")
        if (metar.has_freezing_fog or metar.has_freezing_precip) and "black_ice" not in flags:
            flags.append("black_ice")
    if lam.degraded and "degraded" not in flags:
        flags.append("degraded")

    minutely_start = now_utc - timedelta(minutes=15)
    minutely_end = now_utc + timedelta(hours=3)
    rain_windows = [
        f"{slot_utc.astimezone(ROME_TZ):%H:%M}:{slot.precip_mm:.1f}mm"
        for slot in lam.minutely_15
        if slot.precip_mm is not None
        and slot.precip_mm > 0.0
        and (slot_utc := _parse_iso_utc(slot.time)) is not None
        and minutely_start <= slot_utc <= minutely_end
    ]

    radar_field: RadarSummary | str | None
    if radar.status == "unavailable":
        radar_field = "unavailable"
    elif radar.status == "no_coverage":
        radar_field = "no_coverage"
    elif radar.active:
        radar_field = radar
    else:
        radar_field = None

    token_expired = bool(alert and alert.github_token_expired) or None
    if not has_essential_weather(rep_point):
        return NowcastOutput(
            location=coords.name or loc_input,
            status="unavailable",
            observed_at=output_observed_at or rep_point.time,
            temp_c=rep_point.temp_c,
            rh_pct=rep_point.rh_pct,
            wind_kmh=rep_point.wind_kmh,
            pm25=aq.pm25,
            src=output_src,
            radar=radar_field,
            rain_windows=rain_windows[:6],
            flags=flags,
            scores=None,
            alerts_dpc=alert.level if alert and alert.level != "green" else None,
            github_token_expired=token_expired,
        )

    scores = score_transport(
        rep_point,
        flags=flags,
        aq=aq,
        is_dark_or_morning=is_dark,
        dpc_alert=alert,
    )

    return NowcastOutput(
        location=coords.name or loc_input,
        status="ok",
        observed_at=output_observed_at or rep_point.time,
        temp_c=rep_point.temp_c,
        rh_pct=rep_point.rh_pct,
        wind_kmh=rep_point.wind_kmh,
        pm25=aq.pm25,
        src=output_src,
        radar=radar_field,
        rain_windows=rain_windows[:6],
        flags=flags,
        scores=scores,
        alerts_dpc=alert.level if alert and alert.level != "green" else None,
        github_token_expired=token_expired,
    )


def _evaluate_leg(
    models: dict[str, list[HourlyPoint]],
    aq: AirQualityObservation,
    target_utc: datetime,
    dpc_alert: DpcAlert | None,
    *,
    lam_degraded: bool = False,
) -> tuple[CommuteLegSummary, str | None]:
    target_rome = target_utc.astimezone(ROME_TZ)
    win_start = target_utc - timedelta(minutes=30)
    win_end = target_utc + timedelta(minutes=90)
    sliced = _slice_model_points(models, win_start, win_end)
    if not sliced:
        return CommuteLegSummary(window=f"{target_rome:%H:%M}", status="unavailable"), None

    blended = blend_forecasts(sliced)
    rep_point = _aggregate_window_point(blended.points, target_utc)
    show_conf = blended.confidence < 1.0
    conf_val = blended.confidence if show_conf else None
    models_cnt = len(blended.models_used) if show_conf else None

    if not has_essential_weather(rep_point):
        return (
            CommuteLegSummary(
                window=f"{target_rome:%H:%M}",
                status="unavailable",
                confidence=conf_val,
                models_count=models_cnt,
            ),
            blended.divergence_note,
        )

    hist_sliced = _slice_model_points(models, target_utc - timedelta(hours=12), win_end)
    hist_points = blend_forecasts(hist_sliced).points if hist_sliced else blended.points
    history = _history_slice(hist_points, target_utc, hours=12.0)

    is_dark = target_rome.hour < 9 or target_rome.hour >= 18
    flags = detect_padana_flags(
        rep_point,
        aq=aq,
        history=history,
        is_dark_or_morning=is_dark,
        dpc_alert=dpc_alert,
    )
    if lam_degraded and "degraded" not in flags:
        flags.append("degraded")
    scores = score_transport(
        rep_point,
        flags=flags,
        aq=aq,
        is_dark_or_morning=is_dark,
        dpc_alert=dpc_alert,
    )
    rain_mm = max(rep_point.precip_mm or 0.0, rep_point.rain_mm or 0.0)
    summary = CommuteLegSummary(
        window=f"{target_rome:%H:%M}",
        status="ok",
        temp_c=rep_point.temp_c,
        apparent_temp_c=rep_point.apparent_temp_c,
        rain_mm=rain_mm,
        wind_gust_kmh=rep_point.wind_gust_kmh,
        pm25=aq.pm25,
        flags=flags,
        scores=scores,
        confidence=conf_val,
        models_count=models_cnt,
    )
    return summary, blended.divergence_note


def _worst_alert(alerts: list[DpcAlert]) -> DpcAlert | None:
    if not alerts:
        return None
    rank: dict[AlertLevel, int] = {
        "green": 0,
        "unknown": 1,
        "yellow": 2,
        "orange": 3,
        "red": 4,
    }
    known = [a for a in alerts if a.status == "ok" and a.level != "unknown"]
    if known:
        return max(known, key=lambda a: rank[a.level])
    return alerts[0]


async def run_commute_planner(
    *,
    route: str | None = None,
    origin: str | None = None,
    destination: str | None = None,
    depart_at: str | None = None,
    return_at: str | None = None,
    briefing_mode: bool = False,
    config: AppConfig | None = None,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> CommuteOutput:
    """Core logic for commute_planner with optional morning/afternoon briefing delta."""
    cfg = config or load_config()
    now_rome = _now_rome(now)

    preferred_mode: Literal["car", "bike", "walk"] | None = None
    if route is not None:
        if route not in cfg.routes:
            raise ValueError(f"Tratta non trovata in config: {route}")
        rc = cfg.routes[route]
        origin = origin or rc.origin
        destination = destination or rc.destination
        depart_at = depart_at or rc.depart
        return_at = return_at or rc.return_time
        preferred_mode = rc.preferred_mode

    if not origin or not destination:
        raise ValueError("Specificare 'route' oppure 'origin' e 'destination'.")
    origin = _validate_place_str(origin, "origin")
    destination = _validate_place_str(destination, "destination")

    depart_str = depart_at or "08:15"
    return_str = return_at or "18:30"
    has_return = route is not None or return_at is not None

    now_utc = _now_utc(now)
    now_rome = now_utc.astimezone(ROME_TZ)
    ref_date = now_rome.date()
    depart_dt = _parse_time_on_date(depart_str, ref_date)
    if "T" in depart_str:
        ref_date = depart_dt.astimezone(ROME_TZ).date()
    return_dt = _parse_time_on_date(return_str, ref_date) if has_return else None

    if has_return and return_dt is not None and return_dt <= depart_dt:
        dep_local = depart_dt.astimezone(ROME_TZ)
        ret_local = return_dt.astimezone(ROME_TZ)
        if "T" not in return_str and dep_local.hour >= 18 and ret_local.hour < 12:
            return_dt = _parse_time_on_date(return_str, dep_local.date() + timedelta(days=1))
        else:
            raise ValueError("L'orario di ritorno deve essere successivo alla partenza.")

    if (
        not briefing_mode
        and "T" not in depart_str
        and (not has_return or "T" not in return_str)
    ):
        last_leg_dt = return_dt if return_dt is not None else depart_dt
        if now_utc > last_leg_dt:
            ref_date = now_rome.date() + timedelta(days=1)
            depart_dt = _parse_time_on_date(depart_str, ref_date)
            return_dt = _parse_time_on_date(return_str, ref_date) if has_return else None
            if has_return and return_dt is not None and return_dt <= depart_dt:
                dep_local = depart_dt.astimezone(ROME_TZ)
                ret_local = return_dt.astimezone(ROME_TZ)
                if dep_local.hour >= 18 and ret_local.hour < 12:
                    return_dt = _parse_time_on_date(
                        return_str, dep_local.date() + timedelta(days=1)
                    )

    orig_coords, dest_coords = await asyncio.gather(
        _resolve_place(origin, cfg, cache=cache, client=client),
        _resolve_place(destination, cfg, cache=cache, client=client),
    )

    need_future_out_aq = (depart_dt - now_utc) > timedelta(hours=3)
    need_future_ret_aq = return_dt is not None and (return_dt - now_utc) > timedelta(hours=3)
    lam_days = 2 if (ref_date - now_rome.date()).days <= 1 else 3

    fetch_tasks: list[Any] = [
        fetch_short_range_lam(
            orig_coords.lat, orig_coords.lon, forecast_days=lam_days, include_minutely=False,
            cache=cache, client=client,
        ),
        fetch_arpa_air_quality(
            orig_coords.lat,
            orig_coords.lon,
            cache=cache,
            client=client,
            now=now_utc,
        ),
    ]
    ret_idx: int | None = None
    if has_return:
        ret_idx = len(fetch_tasks)
        fetch_tasks.extend(
            [
                fetch_short_range_lam(
                    dest_coords.lat, dest_coords.lon, forecast_days=lam_days,
                    include_minutely=False, cache=cache, client=client,
                ),
                fetch_arpa_air_quality(
                    dest_coords.lat,
                    dest_coords.lon,
                    cache=cache,
                    client=client,
                    now=now_utc,
                ),
            ]
        )
    out_cams_idx: int | None = None
    if need_future_out_aq:
        out_cams_idx = len(fetch_tasks)
        fetch_tasks.append(
            fetch_cams_air_quality(
                orig_coords.lat,
                orig_coords.lon,
                forecast_days=lam_days,
                cache=cache,
                client=client,
                now=now_utc,
            )
        )
    ret_cams_idx: int | None = None
    if need_future_ret_aq:
        ret_cams_idx = len(fetch_tasks)
        fetch_tasks.append(
            fetch_cams_air_quality(
                dest_coords.lat,
                dest_coords.lon,
                forecast_days=lam_days,
                cache=cache,
                client=client,
                now=now_utc,
            )
        )
    alerts_start_idx = len(fetch_tasks)
    alert_targets: list[tuple[str | None, float, float, str | None]] = [
        (orig_coords.dpc_zone, orig_coords.lat, orig_coords.lon, orig_coords.name)
    ]
    if (
        dest_coords.dpc_zone != orig_coords.dpc_zone
        or abs(dest_coords.lat - orig_coords.lat) > 0.01
        or abs(dest_coords.lon - orig_coords.lon) > 0.01
    ):
        alert_targets.append(
            (dest_coords.dpc_zone, dest_coords.lat, dest_coords.lon, dest_coords.name)
        )
    for z, a_lat, a_lon, a_name in alert_targets:
        leg_dates = {depart_dt.astimezone(ROME_TZ).date()}
        if return_dt is not None:
            leg_dates.add(return_dt.astimezone(ROME_TZ).date())
        for leg_d in sorted(leg_dates):
            fetch_tasks.append(
                fetch_dpc_alerts(
                    z,
                    lat=a_lat,
                    lon=a_lon,
                    place_name=a_name,
                    target_date=leg_d,
                    cache=cache,
                    client=client,
                )
            )

    fetched = await asyncio.gather(*fetch_tasks, return_exceptions=True)
    orig_lam = (
        fetched[0]
        if isinstance(fetched[0], LamForecastResult)
        else LamForecastResult(degraded=True)
    )
    orig_aq = (
        fetched[1]
        if isinstance(fetched[1], AirQualityObservation)
        else AirQualityObservation(src="fallback")
    )
    dest_lam = LamForecastResult(degraded=True)
    dest_aq = AirQualityObservation(src="fallback")
    if ret_idx is not None:
        dest_lam = (
            fetched[ret_idx]
            if isinstance(fetched[ret_idx], LamForecastResult)
            else LamForecastResult(degraded=True)
        )
        dest_aq = (
            fetched[ret_idx + 1]
            if isinstance(fetched[ret_idx + 1], AirQualityObservation)
            else AirQualityObservation(src="fallback")
        )

    def _cams_aq_for_target(
        cams_idx: int | None,
        target: datetime,
        fallback_aq: AirQualityObservation,
    ) -> AirQualityObservation:
        if cams_idx is None:
            return fallback_aq
        cams_res = fetched[cams_idx]
        if not isinstance(cams_res, CamsAirQualityResult) or not cams_res.hourly:
            return AirQualityObservation(src="fallback")
        close_pts = [
            (abs((dt_utc - target).total_seconds()), pt)
            for pt in cams_res.hourly
            if (dt_utc := _parse_iso_utc(pt.time)) is not None
            and abs((dt_utc - target).total_seconds()) <= 7200.0
            and pt.pm25 is not None
        ]
        if not close_pts:
            return AirQualityObservation(src="fallback")
        _, pt = min(close_pts, key=lambda item: item[0])
        return AirQualityObservation(
            observed_at=pt.time,
            pm25=pt.pm25,
            aod=pt.aod,
            pm25_src="cams_hourly",
            src="cams",
        )

    orig_aq = _cams_aq_for_target(out_cams_idx, depart_dt, orig_aq)
    if return_dt is not None:
        dest_aq = _cams_aq_for_target(ret_cams_idx, return_dt, dest_aq)

    alerts = [item for item in fetched[alerts_start_idx:] if isinstance(item, DpcAlert)]
    worst_alert = _worst_alert(alerts)

    outbound_leg, out_div = _evaluate_leg(
        orig_lam.models, orig_aq, depart_dt, worst_alert, lam_degraded=orig_lam.degraded
    )
    return_leg: CommuteLegSummary | None = None
    ret_div: str | None = None
    if return_dt is not None:
        return_leg, ret_div = _evaluate_leg(
            dest_lam.models, dest_aq, return_dt, worst_alert, lam_degraded=dest_lam.degraded
        )

    out_ok = outbound_leg.status != "unavailable" and outbound_leg.scores is not None
    ret_ok = (
        return_leg is not None
        and return_leg.status != "unavailable"
        and return_leg.scores is not None
    )
    any_unavailable = not out_ok or (return_leg is not None and not ret_ok)

    route_dist_km = haversine_km(
        orig_coords.lat, orig_coords.lon, dest_coords.lat, dest_coords.lon
    )
    plausible_modes: tuple[Literal["bike", "walk", "car"], ...] = (
        ("bike", "car") if route_dist_km > 5.0 else ("bike", "walk", "car")
    )
    if preferred_mode is not None and preferred_mode in plausible_modes:
        tracked_mode: Literal["car", "bike", "walk"] = preferred_mode
    else:
        tracked_mode = "bike"

    def _leg_mode_score(
        leg: CommuteLegSummary,
        mode: Literal["car", "bike", "walk"],
    ) -> int:
        assert leg.scores is not None
        return int(getattr(leg.scores, mode).score)

    if any_unavailable:
        commute_status: Literal["ok", "unavailable"] = "unavailable"
        recommended_mode: Literal["bike", "walk", "car"] | None = None
    else:
        commute_status = "ok"
        assert outbound_leg.scores is not None
        if return_leg is not None and return_leg.scores is not None:
            mode_min_scores: dict[Literal["bike", "walk", "car"], int] = {
                "bike": min(outbound_leg.scores.bike.score, return_leg.scores.bike.score),
                "walk": min(outbound_leg.scores.walk.score, return_leg.scores.walk.score),
                "car": min(outbound_leg.scores.car.score, return_leg.scores.car.score),
            }
        else:
            mode_min_scores = {
                "bike": outbound_leg.scores.bike.score,
                "walk": outbound_leg.scores.walk.score,
                "car": outbound_leg.scores.car.score,
            }

        plausible_scores = {m: mode_min_scores[m] for m in plausible_modes}
        if preferred_mode is not None and preferred_mode in plausible_scores:
            pref_score = plausible_scores[preferred_mode]
            alts = [(m, s) for m, s in plausible_scores.items() if m != preferred_mode]
            best_alt_mode, best_alt_score = max(alts, key=lambda item: item[1])
            if pref_score < 45 and best_alt_score >= pref_score + 20:
                recommended_mode = best_alt_mode
            else:
                recommended_mode = preferred_mode
        else:
            recommended_mode = max(plausible_scores, key=lambda m: plausible_scores[m])

    notify: bool | None = None
    notify_reasons: list[str] = []
    if briefing_mode:
        th = cfg.briefing_thresholds
        slot: Literal["morning", "afternoon"] = "morning" if now_rome.hour < 12 else "afternoon"
        route_key = route or f"{origin}->{destination}"
        route_identity = f"{orig_coords.name or origin}->{dest_coords.name or destination}"
        date_str = ref_date.isoformat()
        out_flags = list(outbound_leg.flags)
        ret_flags = list(return_leg.flags) if return_leg is not None else []
        all_flags = list(dict.fromkeys(out_flags + ret_flags))

        def _collect_threshold_reasons(legs: list[CommuteLegSummary]) -> None:
            valid_legs = [leg for leg in legs if leg.scores is not None]
            if not valid_legs:
                return
            min_tracked = min(_leg_mode_score(leg, tracked_mode) for leg in valid_legs)
            rain_vals = [leg.rain_mm for leg in valid_legs if leg.rain_mm is not None]
            pm25_vals = [leg.pm25 for leg in valid_legs if leg.pm25 is not None]
            leg_flags = list(dict.fromkeys(fl for leg in valid_legs for fl in leg.flags))
            if preferred_mode == "car":
                if min_tracked < th.notify_if_car_below:
                    notify_reasons.append(f"car_below_{th.notify_if_car_below}")
            else:
                if min_tracked < th.notify_if_bike_below:
                    notify_reasons.append(f"{tracked_mode}_below_{th.notify_if_bike_below}")
                if pm25_vals and max(pm25_vals) > th.notify_if_pm25_above:
                    notify_reasons.append("pm25_above_threshold")
            if rain_vals and max(rain_vals) > th.notify_if_rain_mm_above:
                notify_reasons.append("rain_above_threshold")
            for flag in leg_flags:
                if flag in th.notify_on_flags and flag not in notify_reasons:
                    notify_reasons.append(flag)

        async with (cache.briefing_lock() if cache is not None else nullcontext()):
            existing_slot = (
                await cache.get_briefing(route_key, date_str, slot=slot)
                if cache is not None
                else None
            )

            # In afternoon, evaluate valid return leg independently even if outbound fails
            can_eval_return_independently = (
                slot == "afternoon" and return_leg is not None and ret_ok
            )

            if any_unavailable and not can_eval_return_independently:
                had_outage_notified = existing_slot is not None and existing_slot.notified
                if had_outage_notified:
                    notify_reasons = []
                    notify = False
                else:
                    notify_reasons = ["data_unavailable"]
                    notify = True
                    # Preserve any valid baseline; record outage dedup only if no valid row exists
                    if cache is not None and (
                        existing_slot is None
                        or (
                            existing_slot.outbound_bike_score is None
                            and existing_slot.return_bike_score is None
                        )
                    ):
                        await cache.save_briefing(
                            BriefingSnapshot(
                                route=route_key,
                                route_identity=route_identity,
                                tracked_mode=tracked_mode,
                                briefing_date=date_str,
                                slot=slot,
                                flags=all_flags,
                                return_flags=ret_flags,
                                notified=True,
                            ),
                            commit=False,
                        )
            else:
                if slot == "morning":
                    legs = [outbound_leg, return_leg] if return_leg is not None else [outbound_leg]
                    _collect_threshold_reasons(legs)
                else:
                    morning_snap = (
                        await cache.get_briefing(route_key, date_str, slot="morning")
                        if cache is not None
                        else None
                    )
                    if (
                        morning_snap is not None
                        and morning_snap.return_bike_score is not None
                        and return_leg is not None
                        and return_leg.scores is not None
                    ):
                        ret_tracked_score = _leg_mode_score(return_leg, tracked_mode)
                        if (
                            morning_snap.return_bike_score - ret_tracked_score
                        ) >= th.afternoon_delta_score_drop:
                            notify_reasons.append("return_score_drop")
                        if (
                            morning_snap.return_rain_mm is not None
                            and return_leg.rain_mm is not None
                            and morning_snap.return_rain_mm <= th.notify_if_rain_mm_above
                            and return_leg.rain_mm > th.notify_if_rain_mm_above
                        ):
                            notify_reasons.append("new_return_rain")
                        if (
                            preferred_mode != "car"
                            and morning_snap.return_pm25 is not None
                            and return_leg.pm25 is not None
                            and morning_snap.return_pm25 <= th.notify_if_pm25_above
                            and return_leg.pm25 > th.notify_if_pm25_above
                        ):
                            notify_reasons.append("pm25_above_threshold")
                        for flag in ret_flags:
                            if (
                                flag in th.notify_on_flags
                                and flag not in morning_snap.return_flags
                                and flag not in notify_reasons
                            ):
                                notify_reasons.append(flag)
                    else:
                        target_legs = (
                            [return_leg]
                            if (return_leg is not None and ret_ok)
                            else [outbound_leg]
                        )
                        _collect_threshold_reasons(target_legs)

                had_notified = existing_slot is not None and existing_slot.notified
                if had_notified and notify_reasons and existing_slot is not None:
                    ret_score_now = _leg_mode_score(
                        return_leg if (return_leg and return_leg.scores) else outbound_leg,
                        tracked_mode,
                    )
                    prev_score = (
                        existing_slot.return_bike_score
                        if (slot == "afternoon" and existing_slot.return_bike_score is not None)
                        else existing_slot.outbound_bike_score
                    )
                    score_worsened = (
                        prev_score is not None
                        and (prev_score - ret_score_now) >= th.afternoon_delta_score_drop
                    )
                    prev_flags = (
                        existing_slot.return_flags
                        if (slot == "afternoon" and return_leg is not None)
                        else existing_slot.flags
                    )
                    curr_flags = (
                        ret_flags if (slot == "afternoon" and return_leg is not None) else all_flags
                    )
                    new_flags_emerged = any(
                        f in th.notify_on_flags and f not in prev_flags for f in curr_flags
                    )
                    rain_worsened = (
                        slot == "afternoon"
                        and return_leg is not None
                        and existing_slot.return_rain_mm is not None
                        and return_leg.rain_mm is not None
                        and existing_slot.return_rain_mm <= th.notify_if_rain_mm_above
                        and return_leg.rain_mm > th.notify_if_rain_mm_above
                    )
                    if not (score_worsened or new_flags_emerged or rain_worsened):
                        notify_reasons = []

                notify = len(notify_reasons) > 0
                if cache is not None:
                    snap = BriefingSnapshot(
                        route=route_key,
                        route_identity=route_identity,
                        tracked_mode=tracked_mode,
                        briefing_date=date_str,
                        slot=slot,
                        outbound_bike_score=(
                            _leg_mode_score(outbound_leg, tracked_mode) if out_ok else None
                        ),
                        return_bike_score=(
                            _leg_mode_score(return_leg, tracked_mode) if ret_ok else None
                        ),
                        return_rain_mm=return_leg.rain_mm if return_leg is not None else None,
                        return_pm25=return_leg.pm25 if return_leg is not None else None,
                        flags=all_flags,
                        return_flags=ret_flags,
                        notified=bool(notify or had_notified),
                    )
                    await cache.save_briefing(snap, commit=False)

    return CommuteOutput(
        route=route,
        date=ref_date.isoformat(),
        status=commute_status,
        origin=orig_coords.name or origin,
        destination=dest_coords.name or destination,
        outbound=outbound_leg,
        return_leg=return_leg,
        recommended_mode=recommended_mode,
        notify=notify,
        notify_reasons=notify_reasons,
        divergence_note=ret_div or out_div,
        alerts_dpc=worst_alert.level if worst_alert and worst_alert.level != "green" else None,
        github_token_expired=True if any(a.github_token_expired for a in alerts) else None,
    )


def _summarize_slots_for_day(
    points: list[HourlyPoint],
    history_points: list[HourlyPoint] | None = None,
) -> tuple[list[ForecastSlotSummary], list[str]]:
    slot_ranges = (
        ("morning", 6, 11),
        ("afternoon", 12, 17),
        ("evening", 18, 23),
    )
    summaries: list[ForecastSlotSummary] = []
    day_flags: list[str] = []
    hist_pool = history_points if history_points is not None else points

    for slot_name, h_start, h_end in slot_ranges:
        slot_pts = [
            pt
            for pt in points
            if (dt := _parse_iso_rome(pt.time)) is not None and h_start <= dt.hour <= h_end
        ]
        if not slot_pts:
            continue
        temps = [p.temp_c for p in slot_pts if p.temp_c is not None]
        winds = [p.wind_kmh for p in slot_pts if p.wind_kmh is not None]
        rain_sum = sum(max(p.precip_mm or 0.0, p.rain_mm or 0.0) for p in slot_pts)

        slot_flags: list[str] = []
        for pt in slot_pts:
            pt_dt = _parse_iso_rome(pt.time)
            pt_hist = _history_slice(hist_pool, pt_dt, hours=12.0) if pt_dt else None
            for fl in detect_padana_flags(pt, history=pt_hist):
                if fl not in slot_flags:
                    slot_flags.append(fl)
                if fl not in day_flags:
                    day_flags.append(fl)

        summaries.append(
            ForecastSlotSummary(
                slot=slot_name,  # type: ignore[arg-type]
                temp_c=sum(temps) / len(temps) if temps else None,
                rain_mm=rain_sum if rain_sum > 0.0 else None,
                wind_kmh=max(winds) if winds else None,
                flags=slot_flags,
            )
        )

    return summaries, day_flags


async def run_forecast_padana(
    location: str,
    horizon_days: int = 3,
    *,
    config: AppConfig | None = None,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> ForecastOutput:
    """Core logic for forecast_padana (1-3 days LAM 3-slot, 4-10 days ECMWF)."""
    if not 1 <= horizon_days <= 10:
        raise ValueError("horizon_days deve essere compreso tra 1 e 10.")
    cfg = config or load_config()
    now_rome = _now_rome(now)
    days_clamped = horizon_days
    loc_input = (
        _validate_place_str(location, "location")
        if location.strip()
        else _validate_place_str(cfg.default_location, "location")
    )
    coords = await _resolve_place(loc_input, cfg, cache=cache, client=client)

    dpc_dates = [now_rome.date()]
    if days_clamped >= 2:
        dpc_dates.append(now_rome.date() + timedelta(days=1))

    tasks: list[Any] = [
        fetch_short_range_lam(
            coords.lat,
            coords.lon,
            forecast_days=min(4, min(3, days_clamped) + 1),
            include_minutely=False,
            cache=cache,
            client=client,
        ),
        fetch_long_range_ecmwf(
            coords.lat,
            coords.lon,
            forecast_days=min(15, days_clamped + 1),
            cache=cache,
            client=client,
        ),
    ]
    for alert_date in dpc_dates:
        tasks.append(
            fetch_dpc_alerts(
                coords.dpc_zone,
                lat=coords.lat,
                lon=coords.lon,
                place_name=coords.name,
                target_date=alert_date,
                cache=cache,
                client=client,
            )
        )

    results = await asyncio.gather(*tasks, return_exceptions=True)
    lam = (
        results[0]
        if isinstance(results[0], LamForecastResult)
        else LamForecastResult(degraded=True)
    )
    ecmwf = (
        results[1]
        if isinstance(results[1], LongRangeResult)
        else LongRangeResult(degraded=True)
    )
    alerts = [item for item in results[2:] if isinstance(item, DpcAlert)]
    alert = _worst_alert(alerts)

    ecmwf_by_date = {d.date: d for d in ecmwf.days}
    day_summaries: list[ForecastDaySummary] = []
    divergence_notes: list[str] = []

    for offset in range(days_clamped):
        d = now_rome.date() + timedelta(days=offset)
        d_str = d.isoformat()
        day_start = datetime.combine(d, time(0, 0), tzinfo=ROME_TZ).astimezone(UTC)
        day_end = (
            datetime.combine(d + timedelta(days=1), time(0, 0), tzinfo=ROME_TZ).astimezone(UTC)
            - timedelta(seconds=1)
        )

        if offset < 3:
            day_models = _slice_model_points(lam.models, day_start, day_end)
            ec_day = ecmwf_by_date.get(d_str)
            if day_models:
                blended = blend_forecasts(day_models)
                if len(blended.points) >= 18 or ec_day is None:
                    hist_models = _slice_model_points(
                        lam.models, day_start - timedelta(hours=12), day_end
                    )
                    hist_pts = (
                        blend_forecasts(hist_models).points if hist_models else blended.points
                    )
                    temps = [p.temp_c for p in blended.points if p.temp_c is not None]
                    rain_total = sum(
                        max(p.precip_mm or 0.0, p.rain_mm or 0.0) for p in blended.points
                    )
                    slots, day_flags = _summarize_slots_for_day(
                        blended.points, history_points=hist_pts
                    )
                    if blended.divergence_note:
                        divergence_notes.append(f"{d_str}: {blended.divergence_note}")
                    show_conf = blended.confidence < 1.0
                    t_min_val = (
                        min(temps) if temps else (ec_day.temp_min_c if ec_day else None)
                    )
                    t_max_val = (
                        max(temps) if temps else (ec_day.temp_max_c if ec_day else None)
                    )
                    day_summaries.append(
                        ForecastDaySummary(
                            date=d_str,
                            t_min_c=t_min_val,
                            t_max_c=t_max_val,
                            rain_mm=rain_total,
                            rain_prob_pct=(
                                int(round(ec_day.precip_prob_max_pct))
                                if ec_day and ec_day.precip_prob_max_pct is not None
                                else None
                            ),
                            slots=slots if days_clamped <= 5 else [],
                            flags=day_flags,
                            confidence=blended.confidence if show_conf else None,
                            models_count=len(blended.models_used) if show_conf else None,
                        )
                    )
                    continue

        ec_day = ecmwf_by_date.get(d_str)
        if ec_day is not None:
            day_summaries.append(
                ForecastDaySummary(
                    date=d_str,
                    t_min_c=ec_day.temp_min_c,
                    t_max_c=ec_day.temp_max_c,
                    rain_mm=ec_day.precip_sum_mm,
                    rain_prob_pct=(
                        int(round(ec_day.precip_prob_max_pct))
                        if ec_day.precip_prob_max_pct is not None
                        else None
                    ),
                )
            )

    return ForecastOutput(
        location=coords.name or loc_input,
        horizon_days=days_clamped,
        status="ok" if day_summaries else "unavailable",
        days=day_summaries,
        alerts_dpc=alert.level if alert and alert.level != "green" else None,
        divergence_note=divergence_notes[0] if divergence_notes else None,
        github_token_expired=True if any(a.github_token_expired for a in alerts) else None,
    )


async def _evaluate_outing_candidate(
    loc_input: str,
    start_date: date,
    end_date: date,
    profile: OutingProfile,
    *,
    config: AppConfig,
    cache: AsyncCache | None,
    client: httpx.AsyncClient | None,
    now_rome: datetime,
) -> tuple[OutingCandidate, bool]:
    coords = await _resolve_place(loc_input, config, cache=cache, client=client)
    days_ahead = max(1, min(10, (end_date - now_rome.date()).days + 2))
    today_d = now_rome.date()
    alert_dates = [
        d for d in (today_d, today_d + timedelta(days=1)) if start_date <= d <= end_date
    ]

    tasks: list[Any] = [
        fetch_short_range_lam(
            coords.lat, coords.lon, forecast_days=min(4, days_ahead + 1), include_minutely=False,
            cache=cache, client=client,
        ),
        fetch_long_range_ecmwf(
            coords.lat,
            coords.lon,
            forecast_days=min(15, days_ahead + 1),
            cache=cache,
            client=client,
        ),
    ]
    if profile == "astronomy":
        tasks.append(
            fetch_pressure_levels(
                coords.lat, coords.lon, forecast_days=min(7, days_ahead), cache=cache, client=client
            )
        )
        tasks.append(
            fetch_cams_air_quality(
                coords.lat,
                coords.lon,
                forecast_days=min(5, days_ahead),
                cache=cache,
                client=client,
                now=now_rome.astimezone(UTC),
            )
        )
    for alert_d in alert_dates:
        tasks.append(
            fetch_dpc_alerts(
                coords.dpc_zone,
                lat=coords.lat,
                lon=coords.lon,
                place_name=coords.name,
                target_date=alert_d,
                cache=cache,
                client=client,
            )
        )

    results = await asyncio.gather(*tasks, return_exceptions=True)
    lam = (
        results[0]
        if isinstance(results[0], LamForecastResult)
        else LamForecastResult(degraded=True)
    )
    ecmwf = (
        results[1]
        if isinstance(results[1], LongRangeResult)
        else LongRangeResult(degraded=True)
    )

    idx = 2
    pressure_pts: list[HourlyPoint] = []
    cams_res: CamsAirQualityResult | None = None
    if profile == "astronomy":
        if isinstance(results[idx], list):
            pressure_pts = results[idx]
        idx += 1
        if isinstance(results[idx], CamsAirQualityResult):
            cams_res = results[idx]
        idx += 1

    alerts = [item for item in results[idx:] if isinstance(item, DpcAlert)]
    alert = _worst_alert(alerts)
    token_expired = any(a.github_token_expired for a in alerts)

    win_start = datetime.combine(start_date, time(0, 0), tzinfo=ROME_TZ).astimezone(UTC)
    win_end = datetime.combine(end_date + timedelta(days=1), time(6, 0), tzinfo=ROME_TZ).astimezone(
        UTC
    )
    lam_sliced = _slice_model_points(lam.models, win_start, win_end)
    ec_sliced = _slice_model_points({"ecmwf": ecmwf.hourly}, win_start, win_end)

    lam_blended = blend_forecasts(lam_sliced) if lam_sliced else None
    ec_pts = ec_sliced.get("ecmwf", [])
    merged_points = _merge_lam_and_ecmwf_hourly(
        lam_blended.points if lam_blended else [], ec_pts
    )
    if lam_blended is not None:
        eff_conf = lam_blended.confidence
        eff_models_count = len(lam_blended.models_used)
    elif ec_pts:
        eff_conf = 0.70
        eff_models_count = 1
    else:
        eff_conf = 0.0
        eff_models_count = 0

    show_conf = eff_conf < 1.0 and eff_models_count > 0
    alert_lvl = alert.level if alert and alert.level != "green" else None

    if profile == "astronomy":
        pts = _merge_hourly_points(merged_points, pressure_pts)
        if cams_res is not None:
            pts = _merge_hourly_points(pts, cams_res.hourly)

        night_span = min(10, max(1, (end_date - start_date).days + 1))
        night_evals = [
            (
                night_date,
                evaluate_astronomy(
                    pts,
                    lat=coords.lat,
                    lon=coords.lon,
                    target_date=night_date,
                ),
            )
            for offset in range(night_span)
            for night_date in [start_date + timedelta(days=offset)]
        ]
        valid_nights = [
            (d_item, summary)
            for d_item, summary in night_evals
            if summary.status != "unavailable"
        ]
        if not valid_nights:
            return (
                OutingCandidate(
                    location=coords.name or loc_input,
                    status="unavailable",
                    score=None,
                    confidence=eff_conf if show_conf else None,
                    models_count=eff_models_count if show_conf else None,
                    flags=["dati nuvolosità insufficienti"],
                    alerts_dpc=alert_lvl,
                ),
                token_expired,
            )

        best_date, astro = max(valid_nights, key=lambda item: item[1].score)
        best_win = astro.best_window
        if start_date != end_date and best_win is not None:
            start_hr = int(best_win[:2])
            win_date = best_date + timedelta(days=1) if start_hr < 12 else best_date
            best_win = f"{win_date:%m-%d} {best_win}"

        metrics: dict[str, float | int | str | bool] = {}
        if astro.cloud_eff_pct is not None:
            metrics["cloud_eff_pct"] = astro.cloud_eff_pct
        if astro.aod is not None:
            metrics["aod"] = astro.aod
        if astro.jet300_ms is not None:
            metrics["jet300_ms"] = astro.jet300_ms
        if astro.moon_pct is not None:
            metrics["moon_pct"] = astro.moon_pct
        if astro.dew_risk:
            metrics["dew_risk"] = True

        return (
            OutingCandidate(
                location=coords.name or loc_input,
                status="ok",
                score=astro.score,
                best_window=best_win,
                confidence=eff_conf if show_conf else None,
                models_count=eff_models_count if show_conf else None,
                flags=astro.penalties[:3],
                alerts_dpc=alert_lvl,
                metrics=metrics,
            ),
            token_expired,
        )

    span_days = min(10, max(1, (end_date - start_date).days + 1))
    day_candidates: list[tuple[date, Any, list[HourlyPoint], str | None]] = []
    for offset in range(span_days):
        d = start_date + timedelta(days=offset)
        d_start = datetime.combine(d, time(0, 0), tzinfo=ROME_TZ).astimezone(UTC)
        d_end = (
            datetime.combine(d + timedelta(days=1), time(0, 0), tzinfo=ROME_TZ).astimezone(UTC)
            - timedelta(seconds=1)
        )
        d_pts: list[HourlyPoint] = []
        prev_utc: datetime | None = None
        for pt in merged_points:
            dt_utc = _parse_iso_utc(pt.time, prev_utc=prev_utc)
            if dt_utc is None:
                continue
            prev_utc = dt_utc
            if d_start <= dt_utc <= d_end:
                d_pts.append(pt)
        daytime_valid = any(
            (dt_r := _parse_iso_rome(pt.time)) is not None
            and 9 <= dt_r.hour <= 17
            and has_essential_weather(pt)
            for pt in d_pts
        )
        if not d_pts or not daytime_valid:
            continue
        outdoor = score_weekend_outdoor(d_pts, profile=profile, dpc_alert=alert)
        win = best_daytime_window(d_pts) or "09:00-17:00"
        day_candidates.append((d, outdoor, d_pts, win))

    if not day_candidates:
        return (
            OutingCandidate(
                location=coords.name or loc_input,
                status="unavailable",
                score=None,
                confidence=eff_conf if show_conf else None,
                models_count=eff_models_count if show_conf else None,
                flags=["dati meteo insufficienti"],
                alerts_dpc=alert_lvl,
            ),
            token_expired,
        )

    best_d, outdoor, best_pts, raw_win = max(day_candidates, key=lambda item: item[1].score)
    best_win = f"{best_d:%m-%d} {raw_win}" if start_date != end_date and raw_win else raw_win

    daytime_pts = [
        pt
        for pt in best_pts
        if (dt := _parse_iso_rome(pt.time)) is not None and 9 <= dt.hour <= 17
    ]
    metric_pts = daytime_pts if daytime_pts else best_pts
    rain_sum = sum(max(p.precip_mm or 0.0, p.rain_mm or 0.0) for p in metric_pts)
    temps = [p.temp_c for p in metric_pts if p.temp_c is not None]
    fl_vals = [p.freezing_level_m for p in metric_pts if p.freezing_level_m is not None]

    out_metrics: dict[str, float | int | str | bool] = {"rain_mm": rain_sum}
    if temps:
        out_metrics["t_max_c"] = max(temps)
    if profile == "trekking" and fl_vals:
        out_metrics["zero_term_m"] = round(min(fl_vals), 0)

    return (
        OutingCandidate(
            location=coords.name or loc_input,
            status="ok",
            score=outdoor.score,
            best_window=best_win,
            confidence=eff_conf if show_conf else None,
            models_count=eff_models_count if show_conf else None,
            flags=outdoor.penalties[:3],
            alerts_dpc=alert_lvl,
            metrics=out_metrics,
        ),
        token_expired,
    )


async def _evaluate_outing_location(
    loc_input: str,
    start_date: date,
    end_date: date,
    profile: OutingProfile,
    *,
    config: AppConfig,
    cache: AsyncCache | None,
    client: httpx.AsyncClient | None,
    now_rome: datetime,
) -> OutingCandidate:
    cand, _ = await _evaluate_outing_candidate(
        loc_input,
        start_date,
        end_date,
        profile,
        config=config,
        cache=cache,
        client=client,
        now_rome=now_rome,
    )
    return cand


async def run_outing_compare(
    locations: list[str],
    date_start: str,
    date_end: str,
    profile: OutingProfile = "trekking",
    *,
    config: AppConfig | None = None,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> OutingCompareOutput:
    """Core logic for outing_compare across 1-3 candidate locations."""
    if not 1 <= len(locations) <= 3:
        raise ValueError("Specificare da 1 a 3 località.")
    cleaned_locs = [_validate_place_str(loc, "locations") for loc in locations]
    cfg = config or load_config()
    now_rome = _now_rome(now)
    start_d = date.fromisoformat(date_start)
    end_d = date.fromisoformat(date_end)
    if end_d < start_d:
        raise ValueError("date_end non può precedere date_start.")
    if (end_d - start_d).days > 10:
        raise ValueError("Intervallo date massimo consentito: 10 giorni.")

    candidate_pairs = await asyncio.gather(
        *[
            _evaluate_outing_candidate(
                loc,
                start_d,
                end_d,
                profile,
                config=cfg,
                cache=cache,
                client=client,
                now_rome=now_rome,
            )
            for loc in cleaned_locs
        ]
    )
    candidates = [cand for cand, _ in candidate_pairs]
    any_token_expired = any(exp for _, exp in candidate_pairs)
    sorted_candidates = sorted(
        candidates,
        key=lambda c: (
            0 if c.status != "unavailable" else 1,
            -(c.score if c.score is not None else -1),
        ),
    )
    return OutingCompareOutput(
        profile=profile,
        date_start=date_start,
        date_end=date_end,
        candidates=sorted_candidates,
        github_token_expired=True if any_token_expired else None,
    )


@asynccontextmanager
async def _acquire_tool_deps(
    ctx: Context | None,
) -> AsyncIterator[tuple[AppConfig, AsyncCache, httpx.AsyncClient]]:
    runtime = (
        ctx.lifespan_context.get("runtime")
        if ctx is not None and isinstance(ctx.lifespan_context, dict)
        else None
    )
    if isinstance(runtime, _ServerRuntime):
        yield await runtime.get_deps()
        return

    cfg = load_config()
    async with AsyncCache(cfg.cache.db_path) as cache, httpx.AsyncClient(timeout=6.0) as client:
        yield cfg, cache, client


@mcp.tool()
async def nowcast_urban(location: str, ctx: Context | None = None) -> dict[str, Any]:
    """Nowcasting 0-3h (ARPA, radar DPC, LAM 15-min) e score bici/piedi/auto."""
    async with _acquire_tool_deps(ctx) as (cfg, cache, client):
        res = await run_nowcast_urban(location, config=cfg, cache=cache, client=client)
    return compact_payload(res)


@mcp.tool()
async def commute_planner(
    route: str | None = None,
    origin: str | None = None,
    destination: str | None = None,
    depart_at: str | None = None,
    return_at: str | None = None,
    briefing_mode: bool = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Pianificazione tragitto andata/ritorno con blending LAM, ARPA e delta briefing SQLite."""
    async with _acquire_tool_deps(ctx) as (cfg, cache, client):
        res = await run_commute_planner(
            route=route,
            origin=origin,
            destination=destination,
            depart_at=depart_at,
            return_at=return_at,
            briefing_mode=briefing_mode,
            config=cfg,
            cache=cache,
            client=client,
        )
    return compact_payload(res)


@mcp.tool()
async def forecast_padana(
    location: str, horizon_days: int = 3, ctx: Context | None = None
) -> dict[str, Any]:
    """Previsione multi-modello 1-3g a 3 fasce (LAM) e 4-10g (ECMWF + allerte DPC)."""
    async with _acquire_tool_deps(ctx) as (cfg, cache, client):
        res = await run_forecast_padana(
            location, horizon_days=horizon_days, config=cfg, cache=cache, client=client
        )
    return compact_payload(res)


@mcp.tool()
async def outing_compare(
    locations: list[str],
    date_start: str,
    date_end: str,
    profile: OutingProfile = "trekking",
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Confronta 1-3 mete su profili trekking, lake, city, bike_tour o astronomy."""
    async with _acquire_tool_deps(ctx) as (cfg, cache, client):
        res = await run_outing_compare(
            locations,
            date_start,
            date_end,
            profile=profile,
            config=cfg,
            cache=cache,
            client=client,
        )
    return compact_payload(res)


def _configure_logging() -> None:
    """Configure warning-level logging strictly on stderr (stdout is reserved for MCP stdio)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def run_self_check(location: str | None = None) -> int:
    """Run live connectivity & schema smoke checks against upstream sources."""
    cfg = load_config()
    loc_name = location.strip() if location and location.strip() else cfg.default_location
    now_utc = _now_utc()
    now_rome = now_utc.astimezone(ROME_TZ)

    async with AsyncCache(":memory:") as cache, httpx.AsyncClient(timeout=6.0) as client:
        coords = await _resolve_place(loc_name, cfg, cache=cache, client=client)
        print(f"Target: {coords.name or loc_name} ({coords.lat:.4f}, {coords.lon:.4f})")

        async def _probe(label: str, coro: Any) -> tuple[str, Any, float]:
            t0 = time_mod.perf_counter()
            try:
                val = await coro
                return label, val, (time_mod.perf_counter() - t0) * 1000.0
            except Exception as exc:  # noqa: BLE001
                return label, exc, (time_mod.perf_counter() - t0) * 1000.0

        probes = await asyncio.gather(
            _probe(
                "arpa_weather",
                fetch_arpa_weather(
                    coords.lat, coords.lon, cache=cache, client=client, now=now_utc
                ),
            ),
            _probe(
                "arpa_air",
                fetch_arpa_air_quality(
                    coords.lat, coords.lon, cache=cache, client=client, now=now_utc
                ),
            ),
            _probe(
                "dpc_radar",
                fetch_dpc_radar(
                    coords.lat, coords.lon, cache=cache, client=client, now=now_utc
                ),
            ),
            _probe(
                "dpc_alerts",
                fetch_dpc_alerts(
                    coords.dpc_zone,
                    lat=coords.lat,
                    lon=coords.lon,
                    place_name=coords.name,
                    target_date=now_rome.date(),
                    cache=cache,
                    client=client,
                ),
            ),
            _probe(
                "open_meteo_lam",
                fetch_short_range_lam(
                    coords.lat, coords.lon, forecast_days=2, cache=cache, client=client
                ),
            ),
            _probe(
                "open_meteo_ecmwf",
                fetch_long_range_ecmwf(
                    coords.lat, coords.lon, forecast_days=5, cache=cache, client=client
                ),
            ),
            _probe(
                "cams_aq",
                fetch_cams_air_quality(
                    coords.lat, coords.lon, forecast_days=2, cache=cache, client=client, now=now_utc
                ),
            ),
            _probe(
                "metar",
                fetch_nearest_metar(coords.lat, coords.lon, cache=cache, client=client),
            ),
        )

        lam_ok = False
        for label, val, ms in probes:
            if isinstance(val, Exception):
                print(f"  [ERR ] {label:<18} ({ms:6.0f} ms) -> {val}")
            elif label == "arpa_weather":
                print(
                    f"  [OK  ] {label:<18} ({ms:6.0f} ms) -> "
                    f"src={val.src}, temp={val.temp_c}, station={val.station_name}"
                )
            elif label == "arpa_air":
                print(
                    f"  [OK  ] {label:<18} ({ms:6.0f} ms) -> "
                    f"src={val.src}, pm25={val.pm25}, pm10={val.pm10}"
                )
            elif label == "dpc_radar":
                tag = "OK  " if val.status != "unavailable" else "WARN"
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"status={val.status}, active={val.active}, cls={val.intensity_class}"
                )
            elif label == "dpc_alerts":
                tag = "OK  " if val.status == "ok" else "WARN"
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"zone={val.zone}, level={val.level}, token_expired={val.github_token_expired}"
                )
            elif label == "open_meteo_lam":
                lam_ok = not val.degraded and bool(val.models)
                tag = "OK  " if lam_ok else "ERR "
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"models={list(val.models.keys())}, slots15={len(val.minutely_15)}"
                )
            elif label == "open_meteo_ecmwf":
                ec_ok = not val.degraded and bool(val.days)
                tag = "OK  " if ec_ok else "ERR "
                print(f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> days={len(val.days)}")
            elif label == "cams_aq":
                cams_ok = not val.degraded and val.current is not None
                tag = "OK  " if cams_ok else "WARN"
                pm25_v = val.current.pm25 if val.current else None
                aod_v = val.current.aod if val.current else None
                print(f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> pm25={pm25_v}, aod={aod_v}")
            elif label == "metar":
                if val is None:
                    print(f"  [INFO] {label:<18} ({ms:6.0f} ms) -> no airport within 20km or empty")
                else:
                    print(
                        f"  [OK  ] {label:<18} ({ms:6.0f} ms) -> "
                        f"icao={val.icao}, vis_m={val.visibility_m}, fog={val.has_fog}"
                    )

        t0 = time_mod.perf_counter()
        nowcast = await run_nowcast_urban(
            loc_name, config=cfg, cache=cache, client=client, now=now_utc
        )
        payload = to_compact_json(nowcast)
        nc_ms = (time_mod.perf_counter() - t0) * 1000.0
        budget_ok = len(payload) <= 1200
        nowcast_ok = nowcast.status == "ok" and budget_ok
        print(
            f"  [{'OK  ' if nowcast_ok else 'ERR '}] {'nowcast_urban':<18} ({nc_ms:6.0f} ms) -> "
            f"status={nowcast.status}, bytes={len(payload)}/1200"
        )
        return 0 if (lam_ok and nowcast_ok) else 1


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for the FastMCP stdio server."""
    parser = argparse.ArgumentParser(
        prog="padana-meteo",
        description="Deterministic FastMCP stdio server for Pianura Padana (Lombardia) weather.",
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="Run live upstream connectivity & payload budget diagnostics and exit.",
    )
    parser.add_argument(
        "--location",
        default=None,
        help="Optional location/alias for --self-check (defaults to config default_location).",
    )
    args = parser.parse_args(argv)
    _configure_logging()
    if args.self_check:
        raise SystemExit(asyncio.run(run_self_check(args.location)))
    mcp.run(transport="stdio")
