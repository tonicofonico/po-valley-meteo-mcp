"""Core logic for the forecast_multi tool."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, time, timedelta
from typing import Any, Literal

import httpx

from po_valley_meteo.cache import AsyncCache
from po_valley_meteo.config import AppConfig, load_config
from po_valley_meteo.engine.blending import blend_daily_long_range, blend_forecasts
from po_valley_meteo.engine.microclimate_rules import detect_microclimate_flags
from po_valley_meteo.models import (
    BlendedLongRangeDay,
    DpcAlert,
    ForecastDaySummary,
    ForecastOutput,
    ForecastSlotSummary,
    HourlyPoint,
)
from po_valley_meteo.sources.dpc_alerts import fetch_dpc_alerts
from po_valley_meteo.sources.open_meteo import (
    ECMWF_MODEL,
    LamForecastResult,
    LongRangeDay,
    LongRangeResult,
    fetch_long_range_global,
    fetch_short_range_lam,
)
from po_valley_meteo.tools.common import (
    ROME_TZ,
    history_slice,
    now_rome,
    parse_iso_rome,
    resolve_place,
    slice_model_points,
    validate_place_str,
    worst_alert,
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
            if (dt := parse_iso_rome(pt.time)) is not None and h_start <= dt.hour <= h_end
        ]
        if not slot_pts:
            continue
        temps = [p.temp_c for p in slot_pts if p.temp_c is not None]
        winds = [p.wind_kmh for p in slot_pts if p.wind_kmh is not None]
        rain_sum = sum(max(p.precip_mm or 0.0, p.rain_mm or 0.0) for p in slot_pts)

        slot_flags: list[str] = []
        for pt in slot_pts:
            pt_dt = parse_iso_rome(pt.time)
            pt_hist = history_slice(hist_pool, pt_dt, hours=12.0) if pt_dt else None
            for fl in detect_microclimate_flags(pt, history=pt_hist):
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


async def run_forecast_multi(
    location: str,
    horizon_days: int = 3,
    *,
    config: AppConfig | None = None,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> ForecastOutput:
    """Core logic for forecast_multi (1-3 days LAM 3-slot, 4-10 days multi-model global)."""
    if not 1 <= horizon_days <= 10:
        raise ValueError("horizon_days deve essere compreso tra 1 e 10.")
    cfg = config or load_config()
    now_rome_dt = now_rome(now)
    days_clamped = horizon_days
    loc_input = (
        validate_place_str(location, "location")
        if location.strip()
        else validate_place_str(cfg.default_location, "location")
    )
    coords = await resolve_place(loc_input, cfg, cache=cache, client=client)

    dpc_dates = [now_rome_dt.date()]
    if days_clamped >= 2:
        dpc_dates.append(now_rome_dt.date() + timedelta(days=1))

    tasks: list[Any] = [
        fetch_short_range_lam(
            coords.lat,
            coords.lon,
            forecast_days=min(4, min(3, days_clamped) + 1),
            include_minutely=False,
            cache=cache,
            client=client,
        ),
        fetch_long_range_global(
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
    alert = worst_alert(alerts)
    has_ok_alert = any(a.status == "ok" and a.level != "unknown" for a in alerts)
    has_missing_alert = any(a.status != "ok" or a.level == "unknown" for a in alerts)
    alerts_coverage: Literal["partial"] | None = (
        "partial" if (has_ok_alert and has_missing_alert) else None
    )

    global_daily_source: dict[str, list[LongRangeDay]] = (
        ecmwf.daily_models
        if ecmwf.daily_models
        else ({ECMWF_MODEL: ecmwf.days} if ecmwf.days else {})
    )
    global_by_date: dict[str, dict[str, LongRangeDay]] = {}
    for model_name, model_days in global_daily_source.items():
        for day_item in model_days:
            global_by_date.setdefault(day_item.date, {})[model_name] = day_item
    blended_global_by_date: dict[str, BlendedLongRangeDay] = {
        d_key: blend_daily_long_range(models_for_date)
        for d_key, models_for_date in global_by_date.items()
    }

    day_summaries: list[ForecastDaySummary] = []
    divergence_notes: list[str] = []

    for offset in range(days_clamped):
        d = now_rome_dt.date() + timedelta(days=offset)
        d_str = d.isoformat()
        day_start = datetime.combine(d, time(0, 0), tzinfo=ROME_TZ).astimezone(UTC)
        day_end = (
            datetime.combine(d + timedelta(days=1), time(0, 0), tzinfo=ROME_TZ).astimezone(UTC)
            - timedelta(seconds=1)
        )
        blended_global = blended_global_by_date.get(d_str)

        if offset < 3:
            day_models = slice_model_points(lam.models, day_start, day_end)
            if day_models:
                blended = blend_forecasts(day_models)
                if len(blended.points) >= 18 or blended_global is None:
                    hist_models = slice_model_points(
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
                        min(temps)
                        if temps
                        else (blended_global.t_min_c if blended_global else None)
                    )
                    t_max_val = (
                        max(temps)
                        if temps
                        else (blended_global.t_max_c if blended_global else None)
                    )
                    day_summaries.append(
                        ForecastDaySummary(
                            date=d_str,
                            t_min_c=t_min_val,
                            t_max_c=t_max_val,
                            rain_mm=rain_total,
                            rain_prob_pct=(
                                blended_global.rain_prob_pct if blended_global else None
                            ),
                            slots=slots if days_clamped <= 5 else [],
                            flags=day_flags,
                            confidence=blended.confidence if show_conf else None,
                            models_count=len(blended.models_used) if show_conf else None,
                        )
                    )
                    continue

        if blended_global is not None:
            show_conf = blended_global.confidence < 1.0
            if blended_global.divergence_note:
                divergence_notes.append(f"{d_str}: {blended_global.divergence_note}")
            day_summaries.append(
                ForecastDaySummary(
                    date=d_str,
                    t_min_c=blended_global.t_min_c,
                    t_max_c=blended_global.t_max_c,
                    rain_mm=blended_global.rain_mm,
                    rain_prob_pct=blended_global.rain_prob_pct,
                    confidence=blended_global.confidence if show_conf else None,
                    models_count=len(blended_global.models_used) if show_conf else None,
                )
            )

    return ForecastOutput(
        location=coords.name or loc_input,
        horizon_days=days_clamped,
        status="ok" if day_summaries else "unavailable",
        days=day_summaries,
        alerts_dpc=alert.level if alert and alert.level != "green" else None,
        alerts_dpc_coverage=alerts_coverage,
        divergence_note=divergence_notes[0] if divergence_notes else None,
        github_token_expired=True if any(a.github_token_expired for a in alerts) else None,
    )
