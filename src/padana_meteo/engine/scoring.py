"""Deterministic 0-100 scoring for urban mobility and weekend outings."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from padana_meteo.engine.padana_rules import detect_padana_flags
from padana_meteo.models import (
    AirQualityObservation,
    DpcAlert,
    HourlyPoint,
    ModeScore,
    TransportScores,
)

WeekendProfile = Literal["trekking", "lake", "city", "bike_tour"]


def _clamp(value: float) -> int:
    return max(0, min(100, int(round(value))))


def _precip_value(point: HourlyPoint) -> float:
    return max(point.precip_mm or 0.0, point.rain_mm or 0.0)


def has_essential_weather(point: HourlyPoint) -> bool:
    """Return True only if temperature and precipitation metrics are present."""
    return point.temp_c is not None and (
        point.precip_mm is not None or point.rain_mm is not None
    )


def score_bike(
    point: HourlyPoint,
    *,
    flags: list[str] | None = None,
    aq: AirQualityObservation | None = None,
    is_dark_or_morning: bool = False,
) -> ModeScore:
    """Compute 0-100 cycling score with documented penalties."""
    active_flags = set(
        flags
        if flags is not None
        else detect_padana_flags(point, aq=aq, is_dark_or_morning=is_dark_or_morning)
    )
    score = 100.0
    penalties: list[str] = []

    precip = _precip_value(point)
    if precip > 2.5:
        score -= 55.0
        penalties.append("pioggia forte")
    elif precip > 0.4:
        score -= 35.0
        penalties.append("pioggia")
    elif precip > 0.1:
        score -= 12.0
        penalties.append("pioviggine")

    gust = point.wind_gust_kmh if point.wind_gust_kmh is not None else (point.wind_kmh or 0.0)
    if gust > 35.0:
        score -= 35.0
        penalties.append("raffiche critiche")
    elif gust > 25.0:
        score -= 18.0
        penalties.append("raffiche forti")

    if "hail_risk" in active_flags or "severe_storm" in active_flags:
        score -= 50.0
        penalties.append("temporale/grandine")

    if "snow_risk" in active_flags:
        score -= 45.0
        penalties.append("neve")

    pm25 = aq.pm25 if (aq is not None and aq.pm25 is not None) else point.pm25
    if pm25 is not None:
        if pm25 > 50.0:
            score -= 30.0
            penalties.append("PM2.5 critico")
        elif pm25 >= 35.0:
            score -= 15.0
            penalties.append("PM2.5 elevato")

    apparent = point.apparent_temp_c if point.apparent_temp_c is not None else point.temp_c
    if apparent is not None:
        if apparent < 0.0:
            score -= 22.0
            penalties.append("freddo intenso")
        elif apparent < 3.0:
            score -= 12.0
            penalties.append("freddo")
        elif apparent > 34.0:
            score -= 20.0
            penalties.append("caldo intenso")

    if "fog_risk" in active_flags:
        if is_dark_or_morning:
            score -= 25.0
            penalties.append("nebbia al buio")
        else:
            score -= 10.0
            penalties.append("nebbia")

    if "frost_risk" in active_flags:
        score -= 10.0
        penalties.append("brina")

    if "black_ice" in active_flags:
        score = min(20.0, score - 60.0)
        penalties.append("ghiaccio nero")

    return ModeScore(score=_clamp(score), penalties=penalties)


def score_walk(
    point: HourlyPoint,
    *,
    flags: list[str] | None = None,
    aq: AirQualityObservation | None = None,
) -> ModeScore:
    """Compute 0-100 walking / transit score."""
    active_flags = set(
        flags if flags is not None else detect_padana_flags(point, aq=aq)
    )
    score = 100.0
    penalties: list[str] = []

    precip = _precip_value(point)
    gust = point.wind_gust_kmh if point.wind_gust_kmh is not None else (point.wind_kmh or 0.0)
    if precip > 1.5 and gust > 25.0:
        score -= 55.0
        penalties.append("pioggia e raffiche (ombrello inutilizzabile)")
    elif precip > 1.5:
        score -= 40.0
        penalties.append("pioggia battente")
    elif precip > 0.3 and gust > 25.0:
        score -= 35.0
        penalties.append("pioggia con raffiche")
    elif precip > 0.3:
        score -= 18.0
        penalties.append("pioggia")

    if "snow_risk" in active_flags:
        score -= 25.0
        penalties.append("neve")

    if "black_ice" in active_flags:
        score -= 35.0
        penalties.append("ghiaccio nero")

    if point.dew_point_c is not None and point.dew_point_c >= 23.0:
        score -= 25.0
        penalties.append("afa severa")
    elif "heat_stress" in active_flags:
        score -= 15.0
        penalties.append("afa")

    apparent = point.apparent_temp_c if point.apparent_temp_c is not None else point.temp_c
    if apparent is not None and apparent < 0.0:
        score -= 15.0
        penalties.append("freddo pungente")

    if "hail_risk" in active_flags or "severe_storm" in active_flags:
        score -= 35.0
        penalties.append("temporale forte")

    pm25 = aq.pm25 if (aq is not None and aq.pm25 is not None) else point.pm25
    if pm25 is not None and pm25 > 50.0:
        score -= 15.0
        penalties.append("PM2.5 critico")

    return ModeScore(score=_clamp(score), penalties=penalties)


def score_car(
    point: HourlyPoint,
    *,
    flags: list[str] | None = None,
    dpc_alert: DpcAlert | None = None,
) -> ModeScore:
    """Compute 0-100 driving safety score."""
    active_flags = set(
        flags if flags is not None else detect_padana_flags(point, dpc_alert=dpc_alert)
    )
    score = 100.0
    penalties: list[str] = []

    precip = _precip_value(point)
    if precip > 15.0:
        score -= 40.0
        penalties.append("nubifragio")
    elif precip > 5.0:
        score -= 12.0
        penalties.append("pioggia intensa")
    elif precip > 0.4:
        score -= 4.0
        penalties.append("asfalto bagnato")

    if "fog_risk" in active_flags:
        score -= 30.0
        penalties.append("nebbia fitta")

    if "frost_risk" in active_flags:
        score -= 5.0
        penalties.append("brina")

    if "black_ice" in active_flags:
        score -= 35.0
        penalties.append("ghiaccio nero")

    if "snow_risk" in active_flags:
        score -= 30.0
        penalties.append("neve")

    if "hail_risk" in active_flags or "severe_storm" in active_flags:
        score -= 45.0
        penalties.append("grandine/temporale")

    if dpc_alert is not None:
        if dpc_alert.level == "red":
            score -= 40.0
            penalties.append("allerta DPC rossa")
        elif dpc_alert.level == "orange":
            score -= 25.0
            penalties.append("allerta DPC arancione")
        elif dpc_alert.level == "yellow":
            score -= 8.0
            penalties.append("allerta DPC gialla")

    return ModeScore(score=_clamp(score), penalties=penalties)


def score_transport(
    point: HourlyPoint,
    *,
    flags: list[str] | None = None,
    aq: AirQualityObservation | None = None,
    is_dark_or_morning: bool = False,
    dpc_alert: DpcAlert | None = None,
) -> TransportScores:
    """Score bike, walk, and car consistently for a given point."""
    computed_flags = (
        flags
        if flags is not None
        else detect_padana_flags(
            point, aq=aq, is_dark_or_morning=is_dark_or_morning, dpc_alert=dpc_alert
        )
    )
    return TransportScores(
        bike=score_bike(
            point, flags=computed_flags, aq=aq, is_dark_or_morning=is_dark_or_morning
        ),
        walk=score_walk(point, flags=computed_flags, aq=aq),
        car=score_car(point, flags=computed_flags, dpc_alert=dpc_alert),
    )


ROME_TZ = ZoneInfo("Europe/Rome")


def _parse_dt(ts: str) -> datetime | None:
    text = ts.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ROME_TZ)
    return dt.astimezone(ROME_TZ)


def best_daytime_window(points: list[HourlyPoint]) -> str | None:
    """Find the longest dry contiguous window in 09:00-17:00."""
    daytime = [
        (dt, pt)
        for pt in points
        if (dt := _parse_dt(pt.time)) is not None and 9 <= dt.hour <= 17
    ]
    if not daytime:
        return None

    dry_runs: list[list[datetime]] = []
    current: list[datetime] = []
    for dt, pt in daytime:
        if _precip_value(pt) <= 0.2:
            if not current or (dt - current[-1]).total_seconds() <= 5400:
                current.append(dt)
            else:
                dry_runs.append(current)
                current = [dt]
        elif current:
            dry_runs.append(current)
            current = []
    if current:
        dry_runs.append(current)

    if dry_runs:
        best_run = max(dry_runs, key=len)
        start_dt = best_run[0]
        end_dt = best_run[-1] + timedelta(hours=1)
        if end_dt.hour > 18 or end_dt.date() > start_dt.date():
            end_dt = start_dt.replace(hour=18, minute=0)
        return f"{start_dt:%H:%M}-{end_dt:%H:%M}"

    best_dt, _ = min(daytime, key=lambda item: _precip_value(item[1]))
    end_dt = best_dt + timedelta(hours=1)
    return f"{best_dt:%H:%M}-{end_dt:%H:%M}"


def score_weekend_outdoor(
    points: list[HourlyPoint],
    *,
    profile: WeekendProfile = "trekking",
    dpc_alert: DpcAlert | None = None,
) -> ModeScore:
    """Score daytime (09:00-17:00) outdoor suitability for weekend profiles."""
    if not points:
        return ModeScore(score=0, penalties=["dati assenti"])

    daytime = [
        pt for pt in points if (dt := _parse_dt(pt.time)) is not None and 9 <= dt.hour <= 17
    ]
    if not daytime or not any(has_essential_weather(pt) for pt in daytime):
        return ModeScore(score=0, penalties=["dati meteo insufficienti"])
    window = daytime

    score = 100.0
    penalties: list[str] = []

    total_precip = sum(_precip_value(pt) for pt in window)
    if total_precip > 5.0:
        score -= 45.0
        penalties.append("pioggia diffusa")
    elif total_precip > 1.0:
        score -= 25.0
        penalties.append("pioggia debole")
    elif total_precip > 0.2:
        score -= 8.0
        penalties.append("pioviggine")

    gusts = [
        pt.wind_gust_kmh if pt.wind_gust_kmh is not None else (pt.wind_kmh or 0.0)
        for pt in window
    ]
    max_gust = max(gusts) if gusts else 0.0
    wind_crit = 30.0 if profile in ("lake", "bike_tour") else 40.0
    if max_gust > wind_crit + 15.0:
        score -= 30.0
        penalties.append("vento molto forte")
    elif max_gust > wind_crit:
        score -= 15.0
        penalties.append("vento sostenuto")

    temps = [pt.temp_c for pt in window if pt.temp_c is not None]
    if temps:
        t_max = max(temps)
        if t_max > 33.0:
            score -= 20.0
            penalties.append("caldo estremo (>33°C)")
        elif t_max < 0.0:
            score -= 20.0
            penalties.append("gelo diurno (<0°C)")

    day_flags = {fl for pt in window for fl in detect_padana_flags(pt)}
    if "fog_risk" in day_flags:
        score -= 15.0
        penalties.append("nebbia")
    if "hail_risk" in day_flags:
        score -= 45.0
        penalties.append("rischio grandine")
    if "snow_risk" in day_flags:
        score -= 30.0
        penalties.append("neve")

    sun_vals = [pt.sunshine_sec for pt in window if pt.sunshine_sec is not None]
    if sun_vals:
        avg_sun_ratio = (sum(sun_vals) / len(sun_vals)) / 3600.0
        if avg_sun_ratio < 0.25:
            score -= 12.0
            penalties.append("poco sole")

    if profile == "trekking":
        fl_vals = [pt.freezing_level_m for pt in window if pt.freezing_level_m is not None]
        if fl_vals:
            min_fl = min(fl_vals)
            if min_fl < 1200.0:
                score -= 22.0
                penalties.append("zero termico basso (<1200m)")
            elif min_fl < 1800.0:
                score -= 10.0
                penalties.append("zero termico <1800m")

    if dpc_alert is not None:
        if dpc_alert.level == "red":
            score -= 55.0
            penalties.append("allerta DPC rossa")
        elif dpc_alert.level == "orange":
            score -= 35.0
            penalties.append("allerta DPC arancione")
        elif dpc_alert.level == "yellow":
            score -= 12.0
            penalties.append("allerta DPC gialla")

    return ModeScore(score=_clamp(score), penalties=penalties)
