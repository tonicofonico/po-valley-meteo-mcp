"""Core logic for the nowcast_urban tool."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import httpx

from po_valley_meteo.cache import AsyncCache
from po_valley_meteo.config import AppConfig, load_config
from po_valley_meteo.engine.blending import blend_forecasts
from po_valley_meteo.engine.microclimate_rules import detect_microclimate_flags
from po_valley_meteo.engine.scoring import has_essential_weather, score_transport
from po_valley_meteo.models import (
    AirQualityObservation,
    DataSourceOrigin,
    DpcAlert,
    GroundObservation,
    MetarObservation,
    NowcastOutput,
    RadarSummary,
)
from po_valley_meteo.sources.arpa_lombardia import fetch_arpa_air_quality, fetch_arpa_weather
from po_valley_meteo.sources.dpc_alerts import fetch_dpc_alerts
from po_valley_meteo.sources.dpc_radar import fetch_dpc_radar
from po_valley_meteo.sources.metar import fetch_nearest_metar
from po_valley_meteo.sources.open_meteo import LamForecastResult, fetch_short_range_lam
from po_valley_meteo.tools.common import (
    ROME_TZ,
    calc_apparent_temp_c,
    calc_dew_point_c,
    calc_rh_pct,
    history_slice,
    now_utc,
    parse_iso_utc,
    resolve_place,
    select_current_point,
    slice_model_points,
    validate_place_str,
)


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
    now_utc_dt = now_utc(now)
    now_rome_dt = now_utc_dt.astimezone(ROME_TZ)
    loc_input = (
        validate_place_str(location, "location")
        if location.strip()
        else validate_place_str(cfg.default_location, "location")
    )
    coords = await resolve_place(loc_input, cfg, cache=cache, client=client)

    tasks: list[Any] = [
        fetch_arpa_weather(
            coords.lat, coords.lon, cache=cache, client=client, now=now_utc_dt
        ),
        fetch_arpa_air_quality(
            coords.lat, coords.lon, cache=cache, client=client, now=now_utc_dt
        ),
        fetch_dpc_radar(coords.lat, coords.lon, cache=cache, client=client, now=now_utc_dt),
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
            target_date=now_rome_dt.date(),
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

    hist_models = slice_model_points(
        lam.models,
        now_utc_dt - timedelta(hours=12),
        now_utc_dt + timedelta(hours=1),
    )
    hist_blended = blend_forecasts(hist_models)
    history = history_slice(hist_blended.points, now_utc_dt, hours=12.0)

    now_models = slice_model_points(
        lam.models,
        now_utc_dt - timedelta(minutes=90),
        now_utc_dt,
    )
    now_blended = blend_forecasts(now_models)
    rep_point = select_current_point(now_blended.points, now_utc_dt)

    output_src: DataSourceOrigin = ground.src
    output_observed_at: str | None = ground.observed_at
    arpa_age_s: float | None = None
    if ground.src == "arpa" and ground.observed_at:
        arpa_utc = parse_iso_utc(ground.observed_at)
        if arpa_utc is not None:
            arpa_age_s = (now_utc_dt - arpa_utc).total_seconds()
    metar_age_s: float | None = None
    if metar is not None and metar.observed_at:
        metar_utc = parse_iso_utc(metar.observed_at)
        if metar_utc is not None:
            metar_age_s = (now_utc_dt - metar_utc).total_seconds()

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
            ground_updates["dew_point_c"] = calc_dew_point_c(ground.temp_c, new_rh)
            ground_updates["apparent_temp_c"] = calc_apparent_temp_c(
                ground.temp_c, new_rh, new_wind
            )

        ground_fresh_for_precip = False
        precip_ts = ground.observed_at_by_metric.get("precip_mm") or ground.observed_at
        if ground.precip_mm is not None and precip_ts:
            obs_utc = parse_iso_utc(precip_ts)
            if (
                obs_utc is not None
                and -5 * 60 <= (now_utc_dt - obs_utc).total_seconds() <= 90 * 60
            ):
                ground_fresh_for_precip = True
        if ground_fresh_for_precip:
            ground_updates["precip_mm"] = ground.precip_mm

    if ground.wind_gust_kmh is not None:
        ground_updates["wind_gust_kmh"] = ground.wind_gust_kmh
    if ground.wind_dir_deg is not None:
        ground_updates["wind_dir_deg"] = ground.wind_dir_deg

    metar_recent_60m = metar_age_s is not None and -5 * 60 <= metar_age_s <= 60 * 60
    metar_fresh_45m = metar_age_s is not None and -5 * 60 <= metar_age_s <= 45 * 60
    arpa_stale_gt_90m = arpa_age_s is not None and arpa_age_s > 90 * 60
    use_metar_ground = (
        metar is not None
        and metar.temp_c is not None
        and (
            (ground.src != "arpa" and metar_recent_60m)
            or (ground.src == "arpa" and arpa_stale_gt_90m and metar_fresh_45m)
        )
    )
    if use_metar_ground and metar is not None and metar.temp_c is not None:
        new_rh = (
            calc_rh_pct(metar.temp_c, metar.dew_point_c)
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
        ground_updates["apparent_temp_c"] = calc_apparent_temp_c(
            metar.temp_c, new_rh, new_wind
        )
        output_src = "metar"
        output_observed_at = metar.observed_at

    if ground_updates:
        rep_point = rep_point.model_copy(update=ground_updates)

    is_dark = now_rome_dt.hour < 9 or now_rome_dt.hour >= 18
    flags = detect_microclimate_flags(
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

    minutely_start = now_utc_dt - timedelta(minutes=15)
    minutely_end = now_utc_dt + timedelta(hours=3)
    rain_windows = [
        f"{slot_utc.astimezone(ROME_TZ):%H:%M}:{slot.precip_mm:.1f}mm"
        for slot in lam.minutely_15
        if slot.precip_mm is not None
        and slot.precip_mm > 0.0
        and (slot_utc := parse_iso_utc(slot.time)) is not None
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
