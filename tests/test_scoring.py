"""Unit tests for deterministic mobility and weekend outdoor scoring."""

from __future__ import annotations

from padana_meteo.engine.scoring import (
    best_daytime_window,
    score_bike,
    score_car,
    score_transport,
    score_walk,
    score_weekend_outdoor,
)
from padana_meteo.models import AirQualityObservation, DpcAlert, HourlyPoint


def test_score_transport_ideal_spring_commute() -> None:
    pt = HourlyPoint(
        time="2026-04-20T08:15",
        temp_c=16.0,
        apparent_temp_c=16.0,
        dew_point_c=8.0,
        rh_pct=58.0,
        precip_mm=0.0,
        wind_kmh=7.0,
        wind_gust_kmh=12.0,
    )
    scores = score_transport(pt, aq=AirQualityObservation(pm25=12.0, src="arpa"))
    assert scores.bike.score == 100
    assert scores.walk.score == 100
    assert scores.car.score == 100


def test_score_bike_black_ice_caps_at_20() -> None:
    pt = HourlyPoint(
        time="2026-12-20T07:30",
        temp_c=0.2,
        apparent_temp_c=-2.0,
        dew_point_c=0.0,
        rh_pct=95.0,
        soil_temp_0cm_c=-0.5,
        wind_kmh=3.0,
        precip_mm=0.0,
    )
    bike = score_bike(pt, is_dark_or_morning=True)
    assert bike.score <= 20
    assert "ghiaccio nero" in bike.penalties


def test_score_frost_risk_and_snow_risk() -> None:
    frost_pt = HourlyPoint(
        time="2026-12-20T07:30",
        temp_c=2.0,
        apparent_temp_c=3.0,
        dew_point_c=0.0,
        rh_pct=88.0,
        soil_temp_0cm_c=0.4,
        wind_kmh=10.0,
    )
    frost_scores = score_transport(frost_pt)
    assert frost_scores.bike.score == 90
    assert "brina" in frost_scores.bike.penalties
    assert frost_scores.car.score == 95
    assert "brina" in frost_scores.car.penalties

    snow_pt = HourlyPoint(
        time="2026-01-15T08:00",
        temp_c=0.8,
        apparent_temp_c=-1.0,
        precip_mm=1.0,
        weather_code=73,
    )
    snow_scores = score_transport(snow_pt)
    assert "neve" in snow_scores.bike.penalties
    assert "neve" in snow_scores.walk.penalties
    assert "neve" in snow_scores.car.penalties
    assert snow_scores.bike.score <= 25


def test_score_bike_return_rain_and_pm25_critical() -> None:
    pt = HourlyPoint(
        time="2026-12-06T18:30",
        temp_c=7.0,
        apparent_temp_c=5.0,
        precip_mm=1.2,
        wind_gust_kmh=28.0,
    )
    aq = AirQualityObservation(pm25=58.0, src="arpa")
    bike = score_bike(pt, aq=aq)
    assert bike.score < 30
    assert "pioggia" in bike.penalties
    assert "PM2.5 critico" in bike.penalties


def test_score_walk_heavy_rain_with_gusts_unusable_umbrella() -> None:
    pt = HourlyPoint(
        time="2026-11-10T18:00",
        temp_c=11.0,
        apparent_temp_c=9.0,
        precip_mm=2.5,
        wind_gust_kmh=34.0,
    )
    walk = score_walk(pt)
    assert walk.score <= 45
    assert any("ombrello" in p for p in walk.penalties)


def test_score_car_fog_hail_and_dpc_alert() -> None:
    pt = HourlyPoint(
        time="2026-08-15T19:00",
        temp_c=24.0,
        dew_point_c=23.0,
        wind_kmh=4.0,
        cape_j_kg=1600.0,
        precip_mm=18.0,
        weather_code=96,
    )
    car = score_car(pt, dpc_alert=DpcAlert(zone="IM-09", level="orange"))
    assert car.score <= 15
    assert "nubifragio" in car.penalties
    assert "allerta DPC arancione" in car.penalties


def test_score_precip_mm_used_even_when_rain_mm_is_zero() -> None:
    pt = HourlyPoint(
        time="2026-12-06T08:30",
        temp_c=4.0,
        apparent_temp_c=4.0,
        rain_mm=0.0,
        precip_mm=4.0,
    )
    bike = score_bike(pt)
    walk = score_walk(pt)
    assert bike.score <= 45
    assert "pioggia forte" in bike.penalties
    assert walk.score <= 60
    assert "pioggia battente" in walk.penalties


def test_score_weekend_outdoor_trekking_freezing_level_and_alert() -> None:
    pts = [
        HourlyPoint(
            time=f"2026-12-06T{hr:02d}:00",
            temp_c=3.0,
            precip_mm=0.0,
            wind_gust_kmh=20.0,
            sunshine_sec=3000.0,
            freezing_level_m=1050.0,
        )
        for hr in range(9, 18)
    ]
    trek = score_weekend_outdoor(
        pts,
        profile="trekking",
        dpc_alert=DpcAlert(zone="IM-04", level="orange"),
    )
    assert trek.score <= 45
    assert "zero termico basso (<1200m)" in trek.penalties
    assert "allerta DPC arancione" in trek.penalties


def test_score_weekend_outdoor_extreme_temp_fog_and_best_window() -> None:
    pts = [
        HourlyPoint(time="2026-07-20T09:00", temp_c=30.0, precip_mm=0.0),
        HourlyPoint(time="2026-07-20T10:00", temp_c=31.0, precip_mm=0.0),
        HourlyPoint(time="2026-07-20T11:00", temp_c=32.0, precip_mm=1.5),
        HourlyPoint(time="2026-07-20T12:00", temp_c=34.5, precip_mm=0.0),
        HourlyPoint(time="2026-07-20T13:00", temp_c=35.0, precip_mm=0.0),
        HourlyPoint(time="2026-07-20T14:00", temp_c=34.0, precip_mm=0.0),
    ]
    city = score_weekend_outdoor(pts, profile="city")
    assert "caldo estremo (>33°C)" in city.penalties
    assert best_daytime_window(pts) == "12:00-15:00"


def test_score_walk_black_ice_penalty_and_missing_essential_weather() -> None:
    icy = HourlyPoint(
        time="2026-12-20T07:30",
        temp_c=0.2,
        rh_pct=96.0,
        soil_temp_0cm_c=-0.5,
        precip_mm=0.0,
    )
    walk = score_walk(icy)
    assert walk.score == 65
    assert "ghiaccio nero" in walk.penalties

    empty_pts = [HourlyPoint(time="2026-12-20T12:00", wind_kmh=5.0)]
    missing = score_weekend_outdoor(empty_pts, profile="trekking")
    assert missing.score == 0
    assert "dati meteo insufficienti" in missing.penalties


def test_score_car_single_black_ice_snow_under_75_and_night_only_outdoor() -> None:
    icy = HourlyPoint(
        time="2026-12-20T07:30",
        temp_c=0.2,
        rh_pct=96.0,
        soil_temp_0cm_c=-0.5,
        precip_mm=0.0,
    )
    car_ice = score_car(icy)
    assert car_ice.score == 65
    assert car_ice.penalties.count("ghiaccio nero") == 1

    snowy = HourlyPoint(time="2026-01-15T08:00", temp_c=0.2, precip_mm=0.6, weather_code=71)
    car_snow = score_car(snowy)
    assert car_snow.score < 75

    night_only = [HourlyPoint(time="2026-12-20T23:00", temp_c=12.0, precip_mm=0.0)]
    outdoor_night = score_weekend_outdoor(night_only, profile="trekking")
    assert outdoor_night.score == 0
