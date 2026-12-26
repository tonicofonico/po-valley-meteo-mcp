"""Core logic for the outing_compare tool."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx

from po_valley_meteo.cache import AsyncCache
from po_valley_meteo.config import AppConfig, load_config
from po_valley_meteo.engine.astronomy import evaluate_astronomy
from po_valley_meteo.engine.blending import LONG_RANGE_MODEL_WEIGHTS, blend_forecasts
from po_valley_meteo.engine.scoring import (
    best_daytime_window,
    has_essential_weather,
    score_weekend_outdoor,
)
from po_valley_meteo.models import (
    BlendedForecast,
    DpcAlert,
    HourlyPoint,
    OutingCandidate,
    OutingCompareOutput,
    OutingProfile,
)
from po_valley_meteo.sources.dpc_alerts import fetch_dpc_alerts
from po_valley_meteo.sources.open_meteo import (
    ECMWF_MODEL,
    CamsAirQualityResult,
    LamForecastResult,
    LongRangeResult,
    fetch_cams_air_quality,
    fetch_long_range_global,
    fetch_pressure_levels,
    fetch_short_range_lam,
)
from po_valley_meteo.tools.common import (
    ROME_TZ,
    merge_hourly_points,
    merge_lam_and_ecmwf_hourly,
    now_rome,
    parse_iso_rome,
    parse_iso_utc,
    resolve_place,
    slice_model_points,
    validate_place_str,
    worst_alert,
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
    now_rome_dt: datetime,
) -> tuple[OutingCandidate, bool, bool]:
    coords = await resolve_place(loc_input, config, cache=cache, client=client)
    days_ahead = max(1, min(10, (end_date - now_rome_dt.date()).days + 2))
    today_d = now_rome_dt.date()
    alert_dates = [
        d for d in (today_d, today_d + timedelta(days=1)) if start_date <= d <= end_date
    ]

    tasks: list[Any] = [
        fetch_short_range_lam(
            coords.lat, coords.lon, forecast_days=min(4, days_ahead + 1), include_minutely=False,
            cache=cache, client=client,
        ),
        fetch_long_range_global(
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
                now=now_rome_dt.astimezone(UTC),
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
        raw_pressure = results[idx]
        if isinstance(raw_pressure, list):
            pressure_pts = raw_pressure
        idx += 1
        raw_cams = results[idx]
        if isinstance(raw_cams, CamsAirQualityResult):
            cams_res = raw_cams
        idx += 1

    alerts = [item for item in results[idx:] if isinstance(item, DpcAlert)]
    alert = worst_alert(alerts)
    has_ok_alert = any(a.status == "ok" and a.level != "unknown" for a in alerts)
    has_missing_alert = any(a.status != "ok" or a.level == "unknown" for a in alerts)
    dpc_partial = has_ok_alert and has_missing_alert
    token_expired = any(a.github_token_expired for a in alerts)

    win_start = datetime.combine(start_date, time(0, 0), tzinfo=ROME_TZ).astimezone(UTC)
    win_end = datetime.combine(end_date + timedelta(days=1), time(6, 0), tzinfo=ROME_TZ).astimezone(
        UTC
    )
    lam_sliced = slice_model_points(lam.models, win_start, win_end)
    global_source = ecmwf.hourly_models or (
        {ECMWF_MODEL: ecmwf.hourly} if ecmwf.hourly else {}
    )
    global_sliced = slice_model_points(global_source, win_start, win_end)

    lam_blended = blend_forecasts(lam_sliced) if lam_sliced else None
    global_blended = (
        blend_forecasts(global_sliced, weights=LONG_RANGE_MODEL_WEIGHTS)
        if global_sliced
        else None
    )
    merged_points = merge_lam_and_ecmwf_hourly(
        lam_blended.points if lam_blended else [],
        global_blended.points if global_blended else [],
    )

    def _conf_pair(bf: BlendedForecast | None) -> tuple[float | None, int | None]:
        if bf is None or not bf.models_used or bf.confidence >= 1.0:
            return None, None
        return bf.confidence, len(bf.models_used)

    def _lam_hours_in_range(start_u: datetime, end_u: datetime) -> int:
        if lam_blended is None:
            return 0
        count = 0
        prev_u: datetime | None = None
        for pt in lam_blended.points:
            dt_u = parse_iso_utc(pt.time, prev_utc=prev_u)
            if dt_u is None:
                continue
            prev_u = dt_u
            if start_u <= dt_u <= end_u:
                count += 1
        return count

    fallback_blended = lam_blended or global_blended
    fb_conf, fb_models = _conf_pair(fallback_blended)
    alert_lvl = alert.level if alert and alert.level != "green" else None

    if profile == "astronomy":
        pts = merge_hourly_points(merged_points, pressure_pts)
        if cams_res is not None:
            pts = merge_hourly_points(pts, cams_res.hourly)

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
                    confidence=fb_conf,
                    models_count=fb_models,
                    flags=["insufficient cloud cover data"],
                    alerts_dpc=alert_lvl,
                ),
                token_expired,
                dpc_partial,
            )

        best_date, astro = max(valid_nights, key=lambda item: item[1].score)
        best_win = astro.best_window
        if start_date != end_date and best_win is not None:
            start_hr = int(best_win[:2])
            win_date = best_date + timedelta(days=1) if start_hr < 12 else best_date
            best_win = f"{win_date:%m-%d} {best_win}"

        night_start = datetime.combine(best_date, time(17, 0), tzinfo=ROME_TZ).astimezone(UTC)
        night_end = datetime.combine(
            best_date + timedelta(days=1), time(6, 0), tzinfo=ROME_TZ
        ).astimezone(UTC)
        if lam_blended is not None and global_blended is None:
            chosen_blended: BlendedForecast | None = lam_blended
        elif lam_blended is None and global_blended is not None:
            chosen_blended = global_blended
        else:
            chosen_blended = (
                lam_blended if _lam_hours_in_range(night_start, night_end) >= 3 else global_blended
            )
        cand_conf, cand_models = _conf_pair(chosen_blended)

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
                confidence=cand_conf,
                models_count=cand_models,
                flags=astro.penalties[:3],
                alerts_dpc=alert_lvl,
                metrics=metrics,
            ),
            token_expired,
            dpc_partial,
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
            dt_utc = parse_iso_utc(pt.time, prev_utc=prev_utc)
            if dt_utc is None:
                continue
            prev_utc = dt_utc
            if d_start <= dt_utc <= d_end:
                d_pts.append(pt)
        daytime_valid = any(
            (dt_r := parse_iso_rome(pt.time)) is not None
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
                confidence=fb_conf,
                models_count=fb_models,
                flags=["insufficient weather data"],
                alerts_dpc=alert_lvl,
            ),
            token_expired,
            dpc_partial,
        )

    best_d, outdoor, best_pts, raw_win = max(day_candidates, key=lambda item: item[1].score)
    best_win = f"{best_d:%m-%d} {raw_win}" if start_date != end_date and raw_win else raw_win
    best_start = datetime.combine(best_d, time(0, 0), tzinfo=ROME_TZ).astimezone(UTC)
    best_end = (
        datetime.combine(best_d + timedelta(days=1), time(0, 0), tzinfo=ROME_TZ).astimezone(UTC)
        - timedelta(seconds=1)
    )
    if lam_blended is not None and global_blended is None:
        chosen_day_blended: BlendedForecast | None = lam_blended
    elif lam_blended is None and global_blended is not None:
        chosen_day_blended = global_blended
    else:
        chosen_day_blended = (
            lam_blended if _lam_hours_in_range(best_start, best_end) >= 12 else global_blended
        )
    day_conf, day_models = _conf_pair(chosen_day_blended)

    daytime_pts = [
        pt
        for pt in best_pts
        if (dt := parse_iso_rome(pt.time)) is not None and 9 <= dt.hour <= 17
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
            confidence=day_conf,
            models_count=day_models,
            flags=outdoor.penalties[:3],
            alerts_dpc=alert_lvl,
            metrics=out_metrics,
        ),
        token_expired,
        dpc_partial,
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
    now_rome_dt: datetime,
) -> OutingCandidate:
    cand, _, _ = await _evaluate_outing_candidate(
        loc_input,
        start_date,
        end_date,
        profile,
        config=config,
        cache=cache,
        client=client,
        now_rome_dt=now_rome_dt,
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
    cleaned_locs = [validate_place_str(loc, "locations") for loc in locations]
    cfg = config or load_config()
    now_rome_dt = now_rome(now)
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
                now_rome_dt=now_rome_dt,
            )
            for loc in cleaned_locs
        ]
    )
    candidates = [cand for cand, _, _ in candidate_pairs]
    any_token_expired = any(exp for _, exp, _ in candidate_pairs)
    any_dpc_partial = any(part for _, _, part in candidate_pairs)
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
        alerts_dpc_coverage="partial" if any_dpc_partial else None,
        github_token_expired=True if any_token_expired else None,
    )
