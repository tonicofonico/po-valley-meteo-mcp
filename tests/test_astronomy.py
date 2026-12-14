"""Unit tests for astronomical darkness observation scoring."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from padana_meteo.engine.astronomy import astronomical_darkness_window, evaluate_astronomy
from padana_meteo.models import HourlyPoint

ROME_TZ = ZoneInfo("Europe/Rome")


def _build_night_points(
    start_dt: datetime,
    hours: int,
    *,
    cloud_low: float,
    cloud_mid: float,
    cloud_high: float,
    temp_c: float,
    dew_point_c: float,
    rh_pct: float,
    aod: float,
    jet300: float,
    w500: float,
    w850: float,
) -> list[HourlyPoint]:
    pts: list[HourlyPoint] = []
    for i in range(hours):
        dt = start_dt + timedelta(hours=i)
        pts.append(
            HourlyPoint(
                time=dt.strftime("%Y-%m-%dT%H:%M"),
                temp_c=temp_c,
                dew_point_c=dew_point_c,
                rh_pct=rh_pct,
                cloud_low_pct=cloud_low,
                cloud_mid_pct=cloud_mid,
                cloud_high_pct=cloud_high,
                aod=aod,
                wind_300hpa_ms=jet300,
                wind_500hpa_ms=w500,
                wind_850hpa_ms=w850,
                wind_dir_500hpa_deg=290.0,
                wind_dir_850hpa_deg=280.0,
            )
        )
    return pts


def test_astronomy_clear_new_moon_night_high_score() -> None:
    # 2026-12-09 is very close to New Moon
    target = date(2026, 12, 9)
    dark_start, _ = astronomical_darkness_window(45.9800, 9.1300, target)
    pts = _build_night_points(
        dark_start.replace(minute=0, second=0) + timedelta(hours=1),
        8,
        cloud_low=0.0,
        cloud_mid=0.0,
        cloud_high=5.0,
        temp_c=6.0,
        dew_point_c=1.0,
        rh_pct=65.0,
        aod=0.07,
        jet300=15.0,
        w500=9.0,
        w850=5.0,
    )
    summary = evaluate_astronomy(pts, lat=45.9800, lon=9.1300, target_date=target)
    assert summary.score >= 90
    assert summary.dew_risk is False
    assert summary.cloud_eff_pct is not None and summary.cloud_eff_pct < 5.0
    assert summary.best_window is not None


def test_astronomy_cirrus_full_moon_high_jet_and_dew_risk_low_score() -> None:
    # 2026-12-23 is near Full Moon
    target = date(2026, 12, 23)
    dark_start, _ = astronomical_darkness_window(45.9800, 9.1300, target)
    pts = _build_night_points(
        dark_start.replace(minute=0, second=0) + timedelta(hours=1),
        8,
        cloud_low=10.0,
        cloud_mid=20.0,
        cloud_high=60.0,  # eff_cloud = 10 + 16 + 30 = 56% (>25%)
        temp_c=2.5,
        dew_point_c=1.5,  # spread 1.0 <= 2.0 -> dew_risk
        rh_pct=93.0,
        aod=0.35,
        jet300=45.0,
        w500=24.0,
        w850=6.0,
    )
    summary = evaluate_astronomy(pts, lat=45.9800, lon=9.1300, target_date=target)
    assert summary.score <= 20
    assert summary.dew_risk is True
    assert summary.moon_pct is not None and summary.moon_pct > 80.0
    assert "nuvolosità elevata" in summary.penalties
    assert "rischio condensa ottiche" in summary.penalties


def test_astronomy_skips_lunar_penalty_when_moon_up_under_30_pct() -> None:
    # 2026-12-30 has moon_pct ~53%, above horizon only in the last 2 of 8 dark hours (25% < 30%)
    target = date(2026, 12, 30)
    dark_start, dark_end = astronomical_darkness_window(45.9800, 9.1300, target)
    pts = _build_night_points(
        dark_start.replace(second=0, microsecond=0) + timedelta(minutes=5),
        8,
        cloud_low=0.0,
        cloud_mid=0.0,
        cloud_high=0.0,
        temp_c=5.0,
        dew_point_c=0.0,
        rh_pct=65.0,
        aod=0.08,
        jet300=15.0,
        w500=8.0,
        w850=5.0,
    )
    summary = evaluate_astronomy(pts, lat=45.9800, lon=9.1300, target_date=target)
    assert summary.moon_pct is not None and summary.moon_pct > 40.0
    assert "luna parziale" not in summary.penalties
    assert "luna luminosa" not in summary.penalties
    assert summary.score == 100
    assert summary.best_window is not None
    # Verify clamped end time does not exceed astronomical dawn
    end_str = summary.best_window.split("-")[1]
    assert end_str <= f"{dark_end:%H:%M}" or end_str >= "18:00"


def test_astronomy_ignores_cams_pm25_when_aod_is_clear() -> None:
    target = date(2026, 12, 9)
    dark_start, _ = astronomical_darkness_window(45.9800, 9.1300, target)
    pts = _build_night_points(
        dark_start.replace(minute=0, second=0) + timedelta(hours=1),
        6,
        cloud_low=0.0,
        cloud_mid=0.0,
        cloud_high=0.0,
        temp_c=4.0,
        dew_point_c=-1.0,
        rh_pct=60.0,
        aod=0.08,
        jet300=14.0,
        w500=8.0,
        w850=5.0,
    )
    pts = [pt.model_copy(update={"pm25": 42.0}) for pt in pts]
    summary = evaluate_astronomy(pts, lat=45.9800, lon=9.1300, target_date=target)
    assert "foschia/PM2.5 alto" not in summary.penalties
    assert summary.score == 100


def test_astronomy_70_30_cloud_weighting_and_tripod_wind_gust() -> None:
    target = date(2026, 12, 9)
    dark_start, _ = astronomical_darkness_window(45.9800, 9.1300, target)
    base_dt = dark_start.replace(minute=0, second=0) + timedelta(hours=1)
    # 3 contiguous clear hours (0%) + 3 cloudy hours (70%) -> avg=35%, eval=0.7*0+0.3*35=10.5%
    pts = []
    for i in range(6):
        dt = base_dt + timedelta(hours=i)
        pts.append(
            HourlyPoint(
                time=dt.strftime("%Y-%m-%dT%H:%M"),
                temp_c=5.0,
                dew_point_c=0.0,
                rh_pct=60.0,
                cloud_low_pct=0.0 if i < 3 else 70.0,
                cloud_mid_pct=0.0,
                cloud_high_pct=0.0,
                aod=0.07,
                wind_300hpa_ms=15.0,
                wind_500hpa_ms=8.0,
                wind_850hpa_ms=5.0,
                wind_gust_kmh=30.0 if i == 2 else 12.0,
            )
        )
    summary = evaluate_astronomy(pts, lat=45.9800, lon=9.1300, target_date=target)
    assert "velature parziali" in summary.penalties
    assert "nuvolosità elevata" not in summary.penalties
    assert "vento al suolo (treppiede)" in summary.penalties
    assert summary.score == 78


def test_astronomy_missing_cloud_cover_returns_unavailable() -> None:
    target = date(2026, 12, 9)
    dark_start, _ = astronomical_darkness_window(45.9800, 9.1300, target)
    base_dt = dark_start.replace(minute=0, second=0) + timedelta(hours=1)
    pts = [
        HourlyPoint(time=(base_dt + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M"), temp_c=5.0)
        for i in range(6)
    ]
    summary = evaluate_astronomy(pts, lat=45.9800, lon=9.1300, target_date=target)
    assert summary.status == "unavailable"
    assert summary.score == 0


def test_astronomy_evaluates_wind_and_dew_inside_best_window_only() -> None:
    target = date(2026, 12, 9)
    dark_start, _ = astronomical_darkness_window(45.9800, 9.1300, target)
    base_dt = dark_start.replace(minute=0, second=0) + timedelta(hours=1)
    # Hours 0-3 (best_window): clear, calm (10 km/h), wide dew spread (5C).
    # Hours 4-7 (cloudy 80%): high wind gusts (45 km/h) and condensation (dew spread 0.5C).
    pts = []
    for i in range(8):
        dt = base_dt + timedelta(hours=i)
        in_clear = i < 4
        pts.append(
            HourlyPoint(
                time=dt.strftime("%Y-%m-%dT%H:%M"),
                temp_c=6.0,
                dew_point_c=1.0 if in_clear else 5.5,
                rh_pct=60.0 if in_clear else 95.0,
                cloud_low_pct=0.0 if in_clear else 80.0,
                cloud_mid_pct=0.0,
                cloud_high_pct=0.0,
                aod=0.07,
                wind_300hpa_ms=14.0,
                wind_500hpa_ms=8.0,
                wind_850hpa_ms=5.0,
                wind_gust_kmh=10.0 if in_clear else 45.0,
            )
        )
    summary = evaluate_astronomy(pts, lat=45.9800, lon=9.1300, target_date=target)
    assert summary.status == "ok"
    assert summary.dew_risk is False
    assert "vento al suolo (treppiede)" not in summary.penalties


def test_astronomy_cloud_cover_100pct_and_metrics_strictly_inside_best_window() -> None:
    target = date(2026, 12, 9)
    dark_start, _ = astronomical_darkness_window(45.9800, 9.1300, target)
    base_dt = dark_start.replace(minute=0, second=0) + timedelta(hours=1)

    # Full 100% cloud_cover with partial layers must NOT collapse to 0% cloud_eff_pct
    overcast_pts = [
        HourlyPoint(
            time=(base_dt + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M"),
            cloud_cover_pct=100.0,
            cloud_low_pct=None,
        )
        for i in range(8)
    ]
    overcast = evaluate_astronomy(overcast_pts, lat=45.9800, lon=9.1300, target_date=target)
    assert overcast.status == "ok"
    assert overcast.cloud_eff_pct == pytest.approx(100.0)
    assert overcast.score <= 35

    # Metrics absent inside best_window must stay None even if present outside best_window
    scoped_pts = []
    for i in range(8):
        dt = base_dt + timedelta(hours=i)
        in_clear = i < 4
        scoped_pts.append(
            HourlyPoint(
                time=dt.strftime("%Y-%m-%dT%H:%M"),
                cloud_low_pct=0.0 if in_clear else 80.0,
                cloud_mid_pct=0.0,
                cloud_high_pct=0.0,
                aod=None if in_clear else 0.45,
                wind_300hpa_ms=None if in_clear else 48.0,
            )
        )
    scoped = evaluate_astronomy(scoped_pts, lat=45.9800, lon=9.1300, target_date=target)
    assert scoped.status == "ok"
    assert scoped.aod is None
    assert scoped.jet300_ms is None
