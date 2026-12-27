"""Offline tests for CLI --self-check and --strict upstream contract enforcement."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from po_valley_meteo.cli import evaluate_self_check_strict, run_self_check
from po_valley_meteo.models import (
    AirQualityObservation,
    DpcAlert,
    GroundObservation,
    HourlyPoint,
    MetarObservation,
    MinutelySlot,
    NowcastOutput,
    RadarSummary,
)
from po_valley_meteo.server import main
from po_valley_meteo.sources.arpa_lombardia import ArpaWeatherContractResult
from po_valley_meteo.sources.open_meteo import (
    FORECAST_URL,
    LAM_MODELS,
    LONG_RANGE_MODELS,
    CamsAirQualityResult,
    LamForecastResult,
    LongRangeDay,
    LongRangeResult,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _healthy_probes() -> list[tuple[str, Any, float]]:
    lam_models = {
        m: [HourlyPoint(time="2026-12-26T12:00Z", temp_c=8.0, precip_mm=0.0)]
        for m in LAM_MODELS
    }
    daily_models = {
        m: [LongRangeDay(date="2026-12-26", temp_min_c=2.0, temp_max_c=9.0, precip_sum_mm=0.0)]
        for m in LONG_RANGE_MODELS
    }
    hourly_models = {
        m: [HourlyPoint(time="2026-12-26T12:00Z", temp_c=8.0, precip_mm=0.0)]
        for m in LONG_RANGE_MODELS
    }
    return [
        ("arpa_weather", GroundObservation(src="arpa", temp_c=7.5, rh_pct=70.0), 10.0),
        ("arpa_air", AirQualityObservation(src="arpa", pm25=18.0, pm10=25.0), 12.0),
        ("dpc_radar", RadarSummary(status="ok", active=False), 15.0),
        ("dpc_alerts", DpcAlert(zone="IM-09", level="green", status="ok", stale=False), 18.0),
        (
            "open_meteo_lam",
            LamForecastResult(
                models=lam_models,
                minutely_15=[MinutelySlot(time="2026-12-26T12:00Z", precip_mm=0.0)],
            ),
            20.0,
        ),
        (
            "open_meteo_global",
            LongRangeResult(
                days=daily_models["ecmwf_ifs025"],
                hourly=hourly_models["ecmwf_ifs025"],
                daily_models=daily_models,
                hourly_models=hourly_models,
            ),
            22.0,
        ),
        (
            "cams_aq",
            CamsAirQualityResult(current=AirQualityObservation(src="cams", pm25=16.0, aod=0.12)),
            14.0,
        ),
        (
            "metar",
            MetarObservation(icao="LIML", distance_km=7.0, visibility_m=9999, temp_c=8.0),
            9.0,
        ),
    ]


def _replace_probe(
    probes: list[tuple[str, Any, float]], target: str, value: Any
) -> list[tuple[str, Any, float]]:
    return [(label, value if label == target else val, ms) for label, val, ms in probes]


def test_evaluate_self_check_strict_all_healthy() -> None:
    assert evaluate_self_check_strict(_healthy_probes(), nowcast_ok=True) == []


def test_evaluate_self_check_strict_detects_arpa_fallback() -> None:
    probes = _replace_probe(
        _healthy_probes(), "arpa_weather", GroundObservation(src="fallback", temp_c=7.0)
    )
    probes = _replace_probe(
        probes, "arpa_air", AirQualityObservation(src="fallback", pm25=15.0)
    )
    failures = evaluate_self_check_strict(probes, nowcast_ok=True)
    assert any("arpa_weather" in f and "fallback" in f for f in failures)
    assert any("arpa_air" in f and "fallback" in f for f in failures)


def test_evaluate_self_check_strict_detects_dpc_unavailable_and_stale() -> None:
    probes = _replace_probe(_healthy_probes(), "dpc_radar", RadarSummary(status="unavailable"))
    probes = _replace_probe(
        probes,
        "dpc_alerts",
        DpcAlert(zone="IM-09", level="green", status="ok", stale=True),
    )
    failures = evaluate_self_check_strict(probes, nowcast_ok=True)
    assert any("dpc_radar" in f for f in failures)
    assert any("dpc_alerts" in f and "stale" in f for f in failures)


def test_evaluate_self_check_strict_detects_all_global_models_empty() -> None:
    probes = _replace_probe(_healthy_probes(), "open_meteo_global", LongRangeResult())
    failures = evaluate_self_check_strict(probes, nowcast_ok=True)
    assert any("empty days summary" in f for f in failures)
    for model in LONG_RANGE_MODELS:
        assert any(model in f for f in failures)


@respx.mock
@pytest.mark.parametrize("strict", [False, True])
async def test_run_self_check_aifs_all_null_regression(
    strict: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PO_VALLEY_CONFIG", str(REPO_ROOT / "config.example.yaml"))
    monkeypatch.setattr(
        "po_valley_meteo.cli.now_utc", lambda: datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    )

    async def _fake_arpa_weather(*args: Any, **kwargs: Any) -> GroundObservation:
        return GroundObservation(src="arpa", temp_c=7.5, rh_pct=65.0)

    async def _fake_arpa_probe(*args: Any, **kwargs: Any) -> ArpaWeatherContractResult:
        return ArpaWeatherContractResult(
            status="ok",
            reason="ok",
            station_id="620",
            station_name="Milano v.Brera",
            metric="temp_c",
            value=7.5,
            observed_at="2026-12-26T12:40:00+01:00",
            age_minutes=20.0,
        )

    async def _fake_arpa_air(*args: Any, **kwargs: Any) -> AirQualityObservation:
        return AirQualityObservation(src="arpa", pm25=14.0, pm10=22.0)

    async def _fake_radar(*args: Any, **kwargs: Any) -> RadarSummary:
        return RadarSummary(status="ok", active=False)

    async def _fake_alerts(*args: Any, **kwargs: Any) -> DpcAlert:
        return DpcAlert(zone="IM-09", level="green", status="ok", stale=False)

    async def _fake_lam(*args: Any, **kwargs: Any) -> LamForecastResult:
        return LamForecastResult(
            models={
                m: [HourlyPoint(time="2026-12-26T12:00Z", temp_c=7.5, precip_mm=0.0)]
                for m in LAM_MODELS
            },
            minutely_15=[MinutelySlot(time="2026-12-26T12:00Z", precip_mm=0.0)],
        )

    async def _fake_cams(*args: Any, **kwargs: Any) -> CamsAirQualityResult:
        return CamsAirQualityResult(current=AirQualityObservation(src="cams", pm25=14.0, aod=0.1))

    async def _fake_metar(*args: Any, **kwargs: Any) -> MetarObservation:
        return MetarObservation(icao="LIML", distance_km=7.0, visibility_m=9999, temp_c=7.5)

    async def _fake_nowcast(*args: Any, **kwargs: Any) -> NowcastOutput:
        return NowcastOutput(status="ok", location="milano_centro")

    monkeypatch.setattr("po_valley_meteo.cli.fetch_arpa_weather", _fake_arpa_weather)
    monkeypatch.setattr("po_valley_meteo.cli.probe_arpa_weather_contract", _fake_arpa_probe)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_arpa_air_quality", _fake_arpa_air)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_dpc_radar", _fake_radar)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_dpc_alerts", _fake_alerts)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_short_range_lam", _fake_lam)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_cams_air_quality", _fake_cams)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_nearest_metar", _fake_metar)
    monkeypatch.setattr("po_valley_meteo.cli.run_nowcast_urban", _fake_nowcast)

    payload: dict[str, Any] = {
        "latitude": 45.46,
        "longitude": 9.19,
        "timezone": "UTC",
        "daily": {
            "time": ["2026-12-26", "2026-12-27"],
            "temperature_2m_min_ecmwf_ifs025": [2.0, 2.5],
            "temperature_2m_max_ecmwf_ifs025": [8.5, 9.0],
            "precipitation_sum_ecmwf_ifs025": [0.0, 0.2],
            "temperature_2m_min_ecmwf_aifs025_single": [None, None],
            "temperature_2m_max_ecmwf_aifs025_single": [None, None],
            "precipitation_sum_ecmwf_aifs025_single": [None, None],
            "temperature_2m_min_icon_global": [1.8, 2.2],
            "temperature_2m_max_icon_global": [8.2, 8.7],
            "precipitation_sum_icon_global": [0.0, 0.1],
            "temperature_2m_min_gfs_global": [2.1, 2.6],
            "temperature_2m_max_gfs_global": [8.8, 9.2],
            "precipitation_sum_gfs_global": [0.0, 0.3],
        },
        "hourly": {
            "time": ["2026-12-26T12:00"],
            "temperature_2m_ecmwf_ifs025": [8.0],
            "temperature_2m_ecmwf_aifs025_single": [None],
            "temperature_2m_icon_global": [7.8],
            "temperature_2m_gfs_global": [8.2],
        },
    }
    respx.get(
        FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}
    ).mock(return_value=httpx.Response(200, json=payload))

    rc = await run_self_check("milano_centro", strict=strict)
    out = capsys.readouterr().out
    assert "ecmwf_aifs025_single" in out
    if strict:
        assert rc == 1
        assert "STRICT CHECK FAILED" in out
    else:
        assert rc == 0


def test_main_forwards_strict_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def _fake_self_check(location: str | None = None, *, strict: bool = False) -> int:
        captured["location"] = location
        captured["strict"] = strict
        return 1 if strict else 0

    monkeypatch.setattr("po_valley_meteo.server.run_self_check", _fake_self_check)
    with pytest.raises(SystemExit) as exc_info:
        main(["--self-check", "--strict", "--location", "milano_centro"])
    assert exc_info.value.code == 1
    assert captured == {"location": "milano_centro", "strict": True}
