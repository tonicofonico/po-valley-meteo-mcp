"""Unit tests for medium/long-range multi-model daily blending."""

from __future__ import annotations

import pytest

from po_valley_meteo.engine.blending import (
    LONG_RANGE_MODEL_WEIGHTS,
    blend_daily_long_range,
)
from po_valley_meteo.sources.open_meteo import LongRangeDay


def test_blend_daily_four_agreeing_models() -> None:
    assert LONG_RANGE_MODEL_WEIGHTS == {
        "ecmwf_ifs025": 0.35,
        "ecmwf_aifs025_single": 0.25,
        "icon_global": 0.25,
        "gfs_global": 0.15,
    }
    models = {
        "ecmwf_ifs025": LongRangeDay(
            date="2026-12-30",
            temp_min_c=2.0,
            temp_max_c=8.0,
            precip_sum_mm=1.0,
            precip_prob_max_pct=40.0,
            wind_max_kmh=10.0,
            wind_gust_max_kmh=20.0,
            weather_code=3,
        ),
        "ecmwf_aifs025_single": LongRangeDay(
            date="2026-12-30",
            temp_min_c=2.2,
            temp_max_c=8.2,
            precip_sum_mm=1.0,
            precip_prob_max_pct=42.0,
            wind_max_kmh=10.0,
            wind_gust_max_kmh=None,
            weather_code=2,
        ),
        "icon_global": LongRangeDay(
            date="2026-12-30",
            temp_min_c=2.4,
            temp_max_c=8.4,
            precip_sum_mm=1.2,
            precip_prob_max_pct=45.0,
            wind_max_kmh=12.0,
            wind_gust_max_kmh=22.0,
            weather_code=2,
        ),
        "gfs_global": LongRangeDay(
            date="2026-12-30",
            temp_min_c=2.6,
            temp_max_c=9.0,
            precip_sum_mm=0.8,
            precip_prob_max_pct=35.0,
            wind_max_kmh=8.0,
            wind_gust_max_kmh=18.0,
            weather_code=1,
        ),
    }

    blended = blend_daily_long_range(models)
    assert blended.date == "2026-12-30"
    assert blended.t_min_c == pytest.approx(2.2)
    assert blended.t_max_c == pytest.approx(8.3)
    assert blended.rain_mm == pytest.approx(1.0)
    assert blended.rain_prob_pct == 41
    assert blended.wind_max_kmh == pytest.approx(10.2)
    assert blended.wind_gust_max_kmh == pytest.approx(20.3)
    assert blended.weather_code == 3
    assert blended.models_used == [
        "ecmwf_ifs025",
        "ecmwf_aifs025_single",
        "icon_global",
        "gfs_global",
    ]
    assert blended.confidence == pytest.approx(1.0)
    assert blended.divergence_note is None


def test_blend_daily_two_models_renormalizes_weights() -> None:
    models = {
        "ecmwf_ifs025": LongRangeDay(
            date="2027-01-04",
            temp_min_c=1.0,
            temp_max_c=6.0,
            precip_sum_mm=0.0,
            precip_prob_max_pct=10.0,
            weather_code=2,
        ),
        "gfs_global": LongRangeDay(
            date="2027-01-04",
            temp_min_c=2.0,
            temp_max_c=7.0,
            precip_sum_mm=1.0,
            precip_prob_max_pct=20.0,
            weather_code=3,
        ),
    }
    blended = blend_daily_long_range(models)
    # 0.35/0.50 (0.7) and 0.15/0.50 (0.3) -> t_min=1.3, t_max=6.3, rain=0.3, prob=13
    assert blended.t_min_c == pytest.approx(1.3)
    assert blended.t_max_c == pytest.approx(6.3)
    assert blended.rain_mm == pytest.approx(0.3)
    assert blended.rain_prob_pct == 13
    assert len(blended.models_used) == 2
    assert blended.confidence == pytest.approx(0.85)
    assert blended.divergence_note is None


def test_blend_daily_strong_divergence_and_critical_wmo_code() -> None:
    models = {
        "ecmwf_ifs025": LongRangeDay(
            date="2027-01-03",
            temp_min_c=0.4,
            temp_max_c=2.1,
            precip_sum_mm=24.8,
            precip_prob_max_pct=85.0,
            weather_code=75,
        ),
        "gfs_global": LongRangeDay(
            date="2027-01-03",
            temp_min_c=2.5,
            temp_max_c=5.7,
            precip_sum_mm=0.0,
            precip_prob_max_pct=10.0,
            weather_code=3,
        ),
    }
    blended = blend_daily_long_range(models)
    assert blended.weather_code == 75
    assert blended.confidence < 0.30
    assert blended.divergence_note is not None
    assert "rain" in blended.divergence_note
    assert "temperature" in blended.divergence_note


def test_blend_daily_single_model_and_empty() -> None:
    single = blend_daily_long_range(
        {
            "ecmwf_ifs025": LongRangeDay(
                date="2026-12-31",
                temp_min_c=1.0,
                temp_max_c=5.0,
                precip_sum_mm=0.0,
            )
        }
    )
    assert single.confidence == pytest.approx(0.70)
    assert single.divergence_note is None
    assert single.models_used == ["ecmwf_ifs025"]

    empty = blend_daily_long_range(
        {"icon_global": LongRangeDay(date="2027-01-05")}
    )
    assert empty.date == ""
    assert empty.confidence == pytest.approx(0.0)
    assert empty.models_used == []
