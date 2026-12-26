"""Unit tests for multi-model blending and Po Valley microclimate rules."""

from __future__ import annotations

import pytest

from po_valley_meteo.engine.blending import blend_forecasts
from po_valley_meteo.engine.microclimate_rules import detect_microclimate_flags
from po_valley_meteo.models import AirQualityObservation, DpcAlert, HourlyPoint


def test_blend_forecasts_weights_renormalization_and_agreement() -> None:
    models = {
        "italia_meteo_arpae_icon_2i": [
            HourlyPoint(
                time="2026-12-06T08:00",
                temp_c=10.0,
                precip_mm=0.0,
                wind_dir_deg=350.0,
            )
        ],
        "icon_d2": [
            HourlyPoint(
                time="2026-12-06T08:00",
                temp_c=10.4,
                precip_mm=0.0,
                wind_dir_deg=10.0,
            )
        ],
        # AROME intentionally absent -> ICON-2I (0.45) + ICON-D2 (0.35) renormalize to 0.5625/0.4375
    }
    blended = blend_forecasts(models)
    assert len(blended.points) == 1
    assert blended.points[0].temp_c == pytest.approx(10.2)
    assert blended.points[0].wind_dir_deg is not None
    assert blended.points[0].wind_dir_deg < 10.0 or blended.points[0].wind_dir_deg > 350.0
    assert blended.confidence >= 0.90
    assert blended.divergence_note is None


def test_blend_forecasts_high_spread_triggers_divergence_note() -> None:
    models = {
        "italia_meteo_arpae_icon_2i": [
            HourlyPoint(time="2026-12-06T18:00", temp_c=8.0, precip_mm=0.0)
        ],
        "icon_d2": [
            HourlyPoint(time="2026-12-06T18:00", temp_c=11.0, precip_mm=4.0)
        ],
        "meteofrance_arome_france_hd": [
            HourlyPoint(time="2026-12-06T18:00", temp_c=7.5, precip_mm=0.2)
        ],
    }
    blended = blend_forecasts(models)
    assert blended.confidence < 0.65
    assert blended.divergence_note is not None
    assert "rain" in blended.divergence_note


def test_microclimate_rules_winter_fog_and_frost_risk() -> None:
    pt = HourlyPoint(
        time="2026-12-15T07:00",
        temp_c=1.2,
        dew_point_c=0.4,
        rh_pct=94.0,
        wind_kmh=7.5,
        soil_temp_0cm_c=0.2,
    )
    flags = detect_microclimate_flags(pt, is_dark_or_morning=True)
    assert "fog_risk" in flags
    assert "frost_risk" in flags
    assert "black_ice" not in flags


def test_microclimate_rules_black_ice_wet_freeze_and_history_precip() -> None:
    wet_freeze = HourlyPoint(
        time="2026-12-15T07:00",
        temp_c=0.2,
        rh_pct=95.0,
        soil_temp_0cm_c=-0.3,
    )
    flags_wet = detect_microclimate_flags(wet_freeze)
    assert "black_ice" in flags_wet
    assert "frost_risk" not in flags_wet

    hist = [HourlyPoint(time="2026-12-15T03:00", precip_mm=0.8)]
    refreeze = HourlyPoint(
        time="2026-12-15T07:00",
        temp_c=1.0,
        rh_pct=88.0,
        soil_temp_0cm_c=0.0,
    )
    assert "black_ice" in detect_microclimate_flags(refreeze, history=hist)
    assert "black_ice" in detect_microclimate_flags(
        HourlyPoint(time="2026-12-15T07:00", weather_code=56)
    )


def test_microclimate_rules_fog_wmo_code_hail_code_and_snow_risk() -> None:
    assert "fog_risk" in detect_microclimate_flags(
        HourlyPoint(time="2026-12-15T07:00", weather_code=45)
    )
    assert "hail_risk" in detect_microclimate_flags(
        HourlyPoint(time="2026-07-20T16:00", cape_j_kg=300.0, weather_code=96)
    )
    # Cold rain at 1.5C without snow WMO code must NOT trigger snow_risk
    assert "snow_risk" not in detect_microclimate_flags(
        HourlyPoint(time="2026-01-15T08:00", temp_c=1.5, precip_mm=1.2)
    )
    assert "snow_risk" in detect_microclimate_flags(
        HourlyPoint(time="2026-01-15T08:00", temp_c=0.4, precip_mm=1.2)
    )
    assert "snow_risk" in detect_microclimate_flags(
        HourlyPoint(time="2026-01-15T08:00", temp_c=1.5, precip_mm=1.2, weather_code=73)
    )


def test_blend_forecasts_disjoint_models_confidence_capped() -> None:
    blended = blend_forecasts(
        {
            "italia_meteo_arpae_icon_2i": [
                HourlyPoint(time="2026-12-06T08:00", temp_c=5.0, precip_mm=0.0)
            ],
            "icon_d2": [
                HourlyPoint(time="2026-12-06T12:00", temp_c=8.0, precip_mm=0.0)
            ],
        }
    )
    assert len(blended.points) == 2
    assert blended.confidence == pytest.approx(0.70)


def test_blend_forecasts_autumn_dst_oct25_utc_preserves_both_hours() -> None:
    blended = blend_forecasts(
        {
            "italia_meteo_arpae_icon_2i": [
                HourlyPoint(time="2026-10-25T00:00Z", temp_c=10.0, precip_mm=0.0),
                HourlyPoint(time="2026-10-25T01:00Z", temp_c=8.0, precip_mm=1.0),
            ],
            "icon_d2": [
                HourlyPoint(time="2026-10-25T00:00Z", temp_c=10.2, precip_mm=0.0),
                HourlyPoint(time="2026-10-25T01:00Z", temp_c=8.2, precip_mm=1.0),
            ],
        }
    )
    assert [p.time for p in blended.points] == ["2026-10-25T00:00Z", "2026-10-25T01:00Z"]
    assert blended.points[0].temp_c == pytest.approx(10.1)
    assert blended.points[1].temp_c == pytest.approx(8.1)


def test_blend_forecasts_preserves_critical_wmo_codes() -> None:
    # ICON-2I=1 (higher weight) must NOT erase ICON-D2=45 (fog) when precip < 1.0
    blended_fog = blend_forecasts(
        {
            "italia_meteo_arpae_icon_2i": [
                HourlyPoint(time="2026-12-06T23:00", precip_mm=0.0, weather_code=1)
            ],
            "icon_d2": [
                HourlyPoint(time="2026-12-06T23:00", precip_mm=0.0, weather_code=45)
            ],
        }
    )
    assert blended_fog.points[0].weather_code == 45

    # Fog code (45) suppressed when blended precip >= 1.0 mm/h
    blended_rain = blend_forecasts(
        {
            "italia_meteo_arpae_icon_2i": [
                HourlyPoint(time="2026-12-06T23:00", precip_mm=2.0, weather_code=63)
            ],
            "icon_d2": [
                HourlyPoint(time="2026-12-06T23:00", precip_mm=1.0, weather_code=45)
            ],
        }
    )
    assert blended_rain.points[0].weather_code == 63

    # Priority: hail (96) > snow (73) > fog (45)
    blended_hail = blend_forecasts(
        {
            "italia_meteo_arpae_icon_2i": [
                HourlyPoint(time="2026-12-06T23:00", precip_mm=2.0, weather_code=73)
            ],
            "icon_d2": [
                HourlyPoint(time="2026-12-06T23:00", precip_mm=2.0, weather_code=96)
            ],
        }
    )
    assert blended_hail.points[0].weather_code == 96


def test_microclimate_rules_smog_assisted_fog_high_pm25() -> None:
    pt = HourlyPoint(
        time="2026-12-06T23:00",
        temp_c=3.2,
        dew_point_c=1.8,  # 1.4 <= 1.5
        rh_pct=92.0,
        wind_kmh=4.0,
        precip_mm=0.0,
    )
    aq_smog = AirQualityObservation(pm25=54.0, src="arpa")
    flags = detect_microclimate_flags(pt, aq=aq_smog)
    assert "fog_risk" in flags
    assert "pm25_high" in flags


def test_microclimate_rules_no_fog_during_rain() -> None:
    pt = HourlyPoint(
        time="2026-12-15T07:00",
        temp_c=8.0,
        dew_point_c=7.5,
        rh_pct=96.0,
        wind_kmh=4.0,
        precip_mm=1.2,
    )
    flags = detect_microclimate_flags(pt)
    assert "fog_risk" not in flags


def test_microclimate_rules_summer_heat_stress_and_hail_storm() -> None:
    pt = HourlyPoint(
        time="2026-07-20T17:00",
        temp_c=33.0,
        apparent_temp_c=37.5,
        dew_point_c=22.5,
        cape_j_kg=1850.0,
        precip_mm=12.0,
        wind_gust_kmh=65.0,
        weather_code=96,
    )
    flags = detect_microclimate_flags(pt)
    assert "heat_stress" in flags
    assert "hail_risk" in flags
    assert "severe_storm" in flags


def test_microclimate_rules_foehn_event() -> None:
    history = [
        HourlyPoint(time="2026-03-10T11:00", temp_c=11.0, rh_pct=72.0),
        HourlyPoint(time="2026-03-10T12:00", temp_c=13.5, rh_pct=55.0),
    ]
    current = HourlyPoint(
        time="2026-03-10T14:00",
        temp_c=16.5,
        rh_pct=38.0,
        wind_dir_deg=325.0,
        wind_gust_kmh=42.0,
    )
    flags = detect_microclimate_flags(current, history=history)
    assert "foehn" in flags


def test_microclimate_rules_pm25_high_prioritizes_arpa_aq_and_dpc_alert() -> None:
    pt = HourlyPoint(time="2026-12-06T08:00", temp_c=5.0, pm25=18.0)
    arpa_aq = AirQualityObservation(pm25=42.0, pm10=58.0, src="arpa")
    alert = DpcAlert(zone="IM-09", level="yellow")

    flags = detect_microclimate_flags(pt, aq=arpa_aq, dpc_alert=alert)
    assert "pm25_high" in flags
    assert "pm10_high" in flags
    assert "dpc_alert" in flags
