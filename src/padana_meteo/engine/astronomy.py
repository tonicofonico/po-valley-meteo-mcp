"""Astronomical observation scoring during true astronomical darkness."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from astral import Observer
from astral.moon import elevation as moon_elevation
from astral.moon import phase as moon_phase
from astral.sun import dawn, dusk

from padana_meteo.models import AirQualityObservation, AstronomySummary, HourlyPoint

ROME_TZ = ZoneInfo("Europe/Rome")


def _parse_dt(raw: str) -> datetime | None:
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ROME_TZ)
    return dt.astimezone(ROME_TZ)


def astronomical_darkness_window(
    lat: float,
    lon: float,
    target_date: date,
) -> tuple[datetime, datetime]:
    """Return (dark_start, dark_end) in Europe/Rome for sun below -18 deg."""
    obs = Observer(latitude=lat, longitude=lon)
    next_day = target_date + timedelta(days=1)

    for depression in (18.0, 12.0):
        try:
            start = dusk(obs, date=target_date, depression=depression, tzinfo=ROME_TZ)
            end = dawn(obs, date=next_day, depression=depression, tzinfo=ROME_TZ)
            if end > start:
                return start, end
        except ValueError:
            continue

    return (
        datetime(target_date.year, target_date.month, target_date.day, 22, 30, tzinfo=ROME_TZ),
        datetime(next_day.year, next_day.month, next_day.day, 3, 30, tzinfo=ROME_TZ),
    )


def moon_illumination_pct(target_date: date) -> float:
    """Compute approximate lunar illumination percentage (0-100) from astral phase."""
    p = moon_phase(target_date)
    illum = 0.5 * (1.0 - math.cos(2.0 * math.pi * p / 28.0)) * 100.0
    return round(max(0.0, min(100.0, illum)), 1)


def _effective_cloud_pct(pt: HourlyPoint) -> float | None:
    if (
        pt.cloud_low_pct is not None
        and pt.cloud_mid_pct is not None
        and pt.cloud_high_pct is not None
    ):
        return min(
            100.0,
            1.0 * pt.cloud_low_pct + 0.8 * pt.cloud_mid_pct + 0.5 * pt.cloud_high_pct,
        )
    if pt.cloud_cover_pct is not None:
        return float(pt.cloud_cover_pct)
    if any(v is not None for v in (pt.cloud_low_pct, pt.cloud_mid_pct, pt.cloud_high_pct)):
        low = pt.cloud_low_pct or 0.0
        mid = pt.cloud_mid_pct or 0.0
        high = pt.cloud_high_pct or 0.0
        return min(100.0, 1.0 * low + 0.8 * mid + 0.5 * high)
    return None


def _wind_shear_ms(pt: HourlyPoint) -> float | None:
    w500 = pt.wind_500hpa_ms
    w850 = pt.wind_850hpa_ms
    if w500 is None or w850 is None:
        return None
    if pt.wind_dir_500hpa_deg is None or pt.wind_dir_850hpa_deg is None:
        return abs(w500 - w850)

    r500 = math.radians(pt.wind_dir_500hpa_deg)
    r850 = math.radians(pt.wind_dir_850hpa_deg)
    du = w500 * math.sin(r500) - w850 * math.sin(r850)
    dv = w500 * math.cos(r500) - w850 * math.cos(r850)
    return math.hypot(du, dv)


def _best_dark_window(
    scored_slots: list[tuple[datetime, HourlyPoint, float]],
    dark_end: datetime,
) -> tuple[str | None, list[tuple[datetime, HourlyPoint]]]:
    if not scored_slots:
        return None, []

    good_runs: list[list[tuple[datetime, HourlyPoint]]] = []
    current: list[tuple[datetime, HourlyPoint]] = []
    for dt, pt, cloud in scored_slots:
        if cloud <= 25.0:
            gap_s = (
                (dt.astimezone(UTC) - current[-1][0].astimezone(UTC)).total_seconds()
                if current
                else 0.0
            )
            if not current or gap_s <= 5400:
                current.append((dt, pt))
            else:
                good_runs.append(current)
                current = [(dt, pt)]
        elif current:
            good_runs.append(current)
            current = []
    if current:
        good_runs.append(current)

    if good_runs:
        best_run = max(good_runs, key=len)
        start_dt = best_run[0][0]
        end_dt = min(best_run[-1][0] + timedelta(hours=1), dark_end)
        return f"{start_dt:%H:%M}-{end_dt:%H:%M}", best_run

    best_dt, best_pt, _ = min(scored_slots, key=lambda item: item[2])
    end_dt = min(best_dt + timedelta(hours=1), dark_end)
    return f"{best_dt:%H:%M}-{end_dt:%H:%M}", [(best_dt, best_pt)]


def _best_3h_cloud_mean(scored_slots: list[tuple[datetime, HourlyPoint, float]]) -> float | None:
    if len(scored_slots) < 3:
        return None
    best: float | None = None
    for i in range(len(scored_slots) - 2):
        dt0, _, c0 = scored_slots[i]
        dt1, _, c1 = scored_slots[i + 1]
        dt2, _, c2 = scored_slots[i + 2]
        if (
            (dt1.astimezone(UTC) - dt0.astimezone(UTC)).total_seconds() <= 5400
            and (dt2.astimezone(UTC) - dt1.astimezone(UTC)).total_seconds() <= 5400
        ):
            mean_3h = (c0 + c1 + c2) / 3.0
            if best is None or mean_3h < best:
                best = mean_3h
    return best


def evaluate_astronomy(
    points: list[HourlyPoint],
    *,
    lat: float,
    lon: float,
    target_date: date,
    aq: AirQualityObservation | None = None,
) -> AstronomySummary:
    """Evaluate sky quality exclusively during astronomical darkness."""
    dark_start, dark_end = astronomical_darkness_window(lat, lon, target_date)
    dark_start_utc = dark_start.astimezone(UTC)
    dark_end_utc = dark_end.astimezone(UTC)
    moon_pct = moon_illumination_pct(target_date)
    obs = Observer(latitude=lat, longitude=lon)

    dark_points: list[tuple[datetime, HourlyPoint]] = []
    for pt in points:
        dt = _parse_dt(pt.time)
        if dt is not None and dark_start_utc <= dt.astimezone(UTC) <= dark_end_utc:
            dark_points.append((dt, pt))

    dark_points.sort(key=lambda item: item[0].astimezone(UTC))

    if not dark_points:
        return AstronomySummary(
            score=0,
            status="unavailable",
            moon_pct=moon_pct,
            penalties=["dati notturni assenti"],
        )

    scored_slots = [
        (dt, pt, cloud)
        for dt, pt in dark_points
        if (cloud := _effective_cloud_pct(pt)) is not None
    ]
    dark_secs = (dark_end_utc - dark_start_utc).total_seconds()
    expected_hours = max(1, int(math.floor(dark_secs / 3600.0)))
    covered_utc_hours = len(
        {dt.astimezone(UTC).replace(minute=0, second=0, microsecond=0) for dt, _, _ in scored_slots}
    )
    if not scored_slots or covered_utc_hours < 0.5 * expected_hours:
        return AstronomySummary(
            score=0,
            status="unavailable",
            moon_pct=moon_pct,
            penalties=["dati nuvolosità insufficienti"],
        )

    best_win, win_points = _best_dark_window(scored_slots, dark_end)
    eval_points = win_points or [(dt, pt) for dt, pt, _ in scored_slots]

    win_clouds = [c for _, pt in eval_points if (c := _effective_cloud_pct(pt)) is not None]
    avg_cloud = round(sum(win_clouds) / len(win_clouds), 1)
    all_clouds = [c for _, _, c in scored_slots]
    night_avg_cloud = sum(all_clouds) / len(all_clouds)
    best_3h = _best_3h_cloud_mean(scored_slots)
    eval_cloud = (0.70 * best_3h + 0.30 * night_avg_cloud) if best_3h is not None else avg_cloud

    aod_vals = [pt.aod for _, pt in eval_points if pt.aod is not None]
    avg_aod = round(sum(aod_vals) / len(aod_vals), 2) if aod_vals else (aq.aod if aq else None)

    pm25_vals = [pt.pm25 for _, pt in eval_points if pt.pm25 is not None]
    avg_pm25 = (
        sum(pm25_vals) / len(pm25_vals) if pm25_vals else (aq.pm25 if aq else None)
    )

    rh_vals = [pt.rh_pct for _, pt in eval_points if pt.rh_pct is not None]
    avg_rh = sum(rh_vals) / len(rh_vals) if rh_vals else None

    jet_vals = [pt.wind_300hpa_ms for _, pt in eval_points if pt.wind_300hpa_ms is not None]
    avg_jet = round(sum(jet_vals) / len(jet_vals), 1) if jet_vals else None

    shear_vals = [s for _, pt in eval_points if (s := _wind_shear_ms(pt)) is not None]
    avg_shear = sum(shear_vals) / len(shear_vals) if shear_vals else None

    gust_vals = [
        pt.wind_gust_kmh if pt.wind_gust_kmh is not None else pt.wind_kmh
        for _, pt in eval_points
        if pt.wind_gust_kmh is not None or pt.wind_kmh is not None
    ]
    max_gust = max(g for g in gust_vals if g is not None) if gust_vals else None

    dew_risk = any(
        pt.temp_c is not None and pt.dew_point_c is not None and (pt.temp_c - pt.dew_point_c) <= 2.0
        for _, pt in eval_points
    )

    moon_pct = moon_illumination_pct(eval_points[len(eval_points) // 2][0].date())
    moon_up_count = sum(1 for dt, _ in eval_points if moon_elevation(obs, dt) > 0.0)
    moon_up_ratio = moon_up_count / len(eval_points)

    score = 100.0
    penalties: list[str] = []

    # Cloud cover weighted 70% best >=3h contiguous window + 30% full night
    if eval_cloud > 25.0:
        score -= min(70.0, 45.0 + (eval_cloud - 25.0) * 0.65)
        penalties.append("nuvolosità elevata")
    elif eval_cloud > 10.0:
        score -= 12.0
        penalties.append("velature parziali")

    # Transparency (AOD + PM2.5 + RH)
    if avg_aod is not None:
        if avg_aod > 0.30:
            score -= 20.0
            penalties.append("AOD elevato")
        elif avg_aod > 0.18:
            score -= 10.0
            penalties.append("trasparenza discreta")

    if avg_pm25 is not None and avg_pm25 > 35.0 and (avg_aod is None or avg_aod > 0.12):
        score -= 15.0
        penalties.append("foschia/PM2.5 alto")

    if avg_rh is not None and avg_rh > 85.0:
        score -= 10.0
        penalties.append("umidità alta")

    # Seeing proxy (300 hPa jet + 850-500 hPa shear)
    if avg_jet is not None:
        if avg_jet > 40.0:
            score -= 25.0
            penalties.append("jet stream forte (seeing scarso)")
        elif avg_jet >= 25.0:
            score -= 12.0
            penalties.append("jet stream moderato")

    if avg_shear is not None and avg_shear > 12.0:
        score -= 10.0
        penalties.append("wind shear in quota")

    # Surface tripod stability (wind gusts)
    if max_gust is not None:
        if max_gust > 35.0:
            score -= 22.0
            penalties.append("vento al suolo (treppiede)")
        elif max_gust > 25.0:
            score -= 10.0
            penalties.append("vento al suolo (treppiede)")

    # Optics condensation risk
    if dew_risk:
        score -= 8.0
        penalties.append("rischio condensa ottiche")

    # Lunar interference only when moon is above horizon for >=30% of dark hours
    if moon_up_ratio >= 0.30:
        if moon_pct > 75.0:
            score -= 15.0
            penalties.append("luna luminosa")
        elif moon_pct > 40.0:
            score -= 7.0
            penalties.append("luna parziale")

    final_score = max(0, min(100, int(round(score))))
    return AstronomySummary(
        score=final_score,
        status="ok",
        best_window=best_win,
        cloud_eff_pct=avg_cloud,
        aod=avg_aod,
        jet300_ms=avg_jet,
        dew_risk=dew_risk,
        moon_pct=moon_pct,
        penalties=penalties,
    )
