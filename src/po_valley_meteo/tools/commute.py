"""Core logic for the commute_planner tool."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Any, Literal

import httpx

from po_valley_meteo.cache import AsyncCache
from po_valley_meteo.config import AppConfig, load_config
from po_valley_meteo.engine.blending import blend_forecasts
from po_valley_meteo.engine.microclimate_rules import detect_microclimate_flags
from po_valley_meteo.engine.scoring import has_essential_weather, score_transport
from po_valley_meteo.models import (
    AirQualityObservation,
    BriefingSnapshot,
    CommuteLegSummary,
    CommuteOutput,
    DpcAlert,
    HourlyPoint,
)
from po_valley_meteo.sources.arpa_lombardia import fetch_arpa_air_quality, haversine_km
from po_valley_meteo.sources.dpc_alerts import fetch_dpc_alerts
from po_valley_meteo.sources.open_meteo import (
    CamsAirQualityResult,
    LamForecastResult,
    fetch_cams_air_quality,
    fetch_short_range_lam,
)
from po_valley_meteo.tools.common import (
    ROME_TZ,
    aggregate_window_point,
    history_slice,
    now_rome,
    now_utc,
    parse_iso_utc,
    parse_time_on_date,
    resolve_place,
    slice_model_points,
    validate_place_str,
    worst_alert,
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
    sliced = slice_model_points(models, win_start, win_end)
    if not sliced:
        return CommuteLegSummary(window=f"{target_rome:%H:%M}", status="unavailable"), None

    blended = blend_forecasts(sliced)
    rep_point = aggregate_window_point(blended.points, target_utc)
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

    hist_sliced = slice_model_points(models, target_utc - timedelta(hours=12), win_end)
    hist_points = blend_forecasts(hist_sliced).points if hist_sliced else blended.points
    history = history_slice(hist_points, target_utc, hours=12.0)

    is_dark = target_rome.hour < 9 or target_rome.hour >= 18
    flags = detect_microclimate_flags(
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
    now_rome_dt = now_rome(now)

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
    origin = validate_place_str(origin, "origin")
    destination = validate_place_str(destination, "destination")

    depart_str = depart_at or "08:15"
    return_str = return_at or "18:30"
    has_return = route is not None or return_at is not None

    now_utc_dt = now_utc(now)
    now_rome_dt = now_utc_dt.astimezone(ROME_TZ)
    ref_date = now_rome_dt.date()
    depart_dt = parse_time_on_date(depart_str, ref_date)
    if "T" in depart_str:
        ref_date = depart_dt.astimezone(ROME_TZ).date()
    return_dt = parse_time_on_date(return_str, ref_date) if has_return else None

    if has_return and return_dt is not None and return_dt <= depart_dt:
        dep_local = depart_dt.astimezone(ROME_TZ)
        ret_local = return_dt.astimezone(ROME_TZ)
        if "T" not in return_str and dep_local.hour >= 18 and ret_local.hour < 12:
            return_dt = parse_time_on_date(return_str, dep_local.date() + timedelta(days=1))
        else:
            raise ValueError("L'orario di ritorno deve essere successivo alla partenza.")

    if (
        not briefing_mode
        and "T" not in depart_str
        and (not has_return or "T" not in return_str)
    ):
        last_leg_dt = return_dt if return_dt is not None else depart_dt
        if now_utc_dt > last_leg_dt:
            ref_date = now_rome_dt.date() + timedelta(days=1)
            depart_dt = parse_time_on_date(depart_str, ref_date)
            return_dt = parse_time_on_date(return_str, ref_date) if has_return else None
            if has_return and return_dt is not None and return_dt <= depart_dt:
                dep_local = depart_dt.astimezone(ROME_TZ)
                ret_local = return_dt.astimezone(ROME_TZ)
                if dep_local.hour >= 18 and ret_local.hour < 12:
                    return_dt = parse_time_on_date(
                        return_str, dep_local.date() + timedelta(days=1)
                    )

    orig_coords, dest_coords = await asyncio.gather(
        resolve_place(origin, cfg, cache=cache, client=client),
        resolve_place(destination, cfg, cache=cache, client=client),
    )

    need_future_out_aq = (depart_dt - now_utc_dt) > timedelta(hours=3)
    need_future_ret_aq = return_dt is not None and (return_dt - now_utc_dt) > timedelta(hours=3)
    lam_days = 2 if (ref_date - now_rome_dt.date()).days <= 1 else 3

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
            now=now_utc_dt,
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
                    now=now_utc_dt,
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
                now=now_utc_dt,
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
                now=now_utc_dt,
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
        raw_dest_lam = fetched[ret_idx]
        dest_lam = (
            raw_dest_lam
            if isinstance(raw_dest_lam, LamForecastResult)
            else LamForecastResult(degraded=True)
        )
        raw_dest_aq = fetched[ret_idx + 1]
        dest_aq = (
            raw_dest_aq
            if isinstance(raw_dest_aq, AirQualityObservation)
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
            if (dt_utc := parse_iso_utc(pt.time)) is not None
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
    alert = worst_alert(alerts)

    outbound_leg, out_div = _evaluate_leg(
        orig_lam.models, orig_aq, depart_dt, alert, lam_degraded=orig_lam.degraded
    )
    return_leg: CommuteLegSummary | None = None
    ret_div: str | None = None
    if return_dt is not None:
        return_leg, ret_div = _evaluate_leg(
            dest_lam.models, dest_aq, return_dt, alert, lam_degraded=dest_lam.degraded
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
        slot: Literal["morning", "afternoon"] = "morning" if now_rome_dt.hour < 12 else "afternoon"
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
                    target_leg_now = (
                        return_leg
                        if (return_leg is not None and return_leg.scores)
                        else outbound_leg
                    )
                    ret_score_now = _leg_mode_score(target_leg_now, tracked_mode)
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
                            _leg_mode_score(return_leg, tracked_mode)
                            if (ret_ok and return_leg is not None)
                            else None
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
        alerts_dpc=alert.level if alert and alert.level != "green" else None,
        github_token_expired=True if any(a.github_token_expired for a in alerts) else None,
    )
