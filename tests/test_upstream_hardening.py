"""Deterministic offline regression tests for upstream check hardening."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from po_valley_meteo.cache import AsyncCache
from po_valley_meteo.cli import (
    DIAGNOSTIC_OPEN_METEO_TIMEOUT,
    _escape_actions_value,
    evaluate_self_check_report,
    format_step_summary,
    run_self_check,
)
from po_valley_meteo.models import (
    AirQualityObservation,
    DpcAlert,
    HourlyPoint,
    MetarObservation,
    MinutelySlot,
    NowcastOutput,
    RadarSummary,
)
from po_valley_meteo.sources.arpa_lombardia import (
    WEATHER_OBS_URL,
    WEATHER_STATIONS_URL,
    ArpaWeatherContractResult,
    fetch_arpa_weather,
    probe_arpa_weather_contract,
)
from po_valley_meteo.sources.dpc_alerts import fetch_dpc_alerts
from po_valley_meteo.sources.dpc_radar import DPC_RADAR_LAST_URL, fetch_dpc_radar
from po_valley_meteo.sources.http_logging import (
    DiagnosticRetryAsyncClient,
    format_safe_error,
    parse_retry_after,
    sanitize_url,
)
from po_valley_meteo.sources.metar import METAR_API_URL, fetch_nearest_metar
from po_valley_meteo.sources.open_meteo import (
    AIR_QUALITY_URL,
    FORECAST_URL,
    LAM_MODELS,
    LONG_RANGE_MODELS,
    CamsAirQualityResult,
    LamForecastResult,
    LongRangeDay,
    LongRangeResult,
    fetch_cams_air_quality,
    fetch_long_range_global,
    fetch_short_range_lam,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CET = timezone(timedelta(hours=1))
MILANO_LAT = 45.4642
MILANO_LON = 9.1900


def _brera_stations() -> list[dict[str, Any]]:
    return [
        {
            "idstazione": "620",
            "nomestazione": "Milano v.Brera",
            "idsensore": "5897",
            "tipologia": "Temperatura",
            "lat": "45.4716",
            "lng": "9.1891",
            "datastop": None,
        },
        {
            "idstazione": "620",
            "nomestazione": "Milano v.Brera",
            "idsensore": "6174",
            "tipologia": "Umidita' Relativa",
            "lat": "45.4716",
            "lng": "9.1891",
            "datastop": None,
        },
        {
            "idstazione": "620",
            "nomestazione": "Milano v.Brera",
            "idsensore": "19373",
            "tipologia": "Precipitazione",
            "lat": "45.4716",
            "lng": "9.1891",
            "datastop": None,
        },
        {
            "idstazione": "620",
            "nomestazione": "Milano v.Brera",
            "idsensore": "19007",
            "tipologia": "Velocita' Vento",
            "lat": "45.4716",
            "lng": "9.1891",
            "datastop": None,
        },
    ]


def _wind_only_plus_brera_stations() -> list[dict[str, Any]]:
    return [
        {
            "idstazione": "999",
            "nomestazione": "Closest Wind Only",
            "idsensore": "99901",
            "tipologia": "Velocita' Vento",
            "lat": "45.4643",
            "lng": "9.1901",
            "datastop": None,
        },
        *_brera_stations(),
    ]


def _healthy_strict_probes() -> list[tuple[str, Any, float]]:
    lam_models = {
        m: [HourlyPoint(time="2026-12-27T10:00Z", temp_c=3.0, precip_mm=0.0)]
        for m in LAM_MODELS
    }
    daily_models = {
        m: [LongRangeDay(date="2026-12-27", temp_min_c=0.0, temp_max_c=6.0, precip_sum_mm=0.0)]
        for m in LONG_RANGE_MODELS
    }
    hourly_models = {
        m: [HourlyPoint(time="2026-12-27T10:00Z", temp_c=3.0, precip_mm=0.0)]
        for m in LONG_RANGE_MODELS
    }
    return [
        (
            "arpa_weather",
            ArpaWeatherContractResult(
                status="ok",
                reason="ok",
                station_id="620",
                station_name="Milano v.Brera",
                metric="temp_c",
                value=3.0,
                observed_at="2026-12-27T11:30:00+01:00",
                age_minutes=15.0,
            ),
            10.0,
        ),
        ("arpa_air", AirQualityObservation(src="arpa", pm25=20.0, pm10=28.0), 12.0),
        ("dpc_radar", RadarSummary(status="ok", active=False), 15.0),
        ("dpc_alerts", DpcAlert(zone="IM-09", level="green", status="ok", stale=False), 18.0),
        (
            "open_meteo_lam",
            LamForecastResult(
                models=lam_models,
                minutely_15=[MinutelySlot(time="2026-12-27T10:45Z", precip_mm=0.0)],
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
            CamsAirQualityResult(current=AirQualityObservation(src="cams", pm25=22.0, aod=0.14)),
            14.0,
        ),
        (
            "metar",
            MetarObservation(icao="LIML", distance_km=7.0, visibility_m=4000, temp_c=3.0),
            9.0,
        ),
    ]


# ---------------------------------------------------------------------------
# 1. Sanitized logging & secret leak regression
# ---------------------------------------------------------------------------


def test_sanitize_url_and_format_safe_error_strip_secrets() -> None:
    url = "https://user:pass@api.example.com:8443/v1/forecast?apikey=TOPSECRET&lat=45.4#frag"
    assert sanitize_url(url) == "https://api.example.com:8443/v1/forecast"

    req = httpx.Request("GET", url)
    resp = httpx.Response(429, request=req)
    status_err = httpx.HTTPStatusError("429?apikey=TOPSECRET", request=req, response=resp)
    formatted = format_safe_error(status_err)
    assert "HTTP 429" in formatted
    assert "TOPSECRET" not in formatted
    assert "pass" not in formatted
    assert "lat=45.4" not in formatted

    timeout_err = httpx.ReadTimeout("", request=req)
    timeout_fmt = format_safe_error(timeout_err)
    assert "ReadTimeout" in timeout_fmt
    assert "TOPSECRET" not in timeout_fmt


@respx.mock
async def test_open_meteo_429_and_empty_timeout_logs_sanitized(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_key = "SUPER_SECRET_OM_KEY_12345"
    monkeypatch.setenv("OPEN_METEO_API_KEY", fake_key)

    respx.get(FORECAST_URL).mock(
        side_effect=[
            httpx.Response(429, text="Too Many Requests"),
            httpx.ReadTimeout(""),
        ]
    )

    with caplog.at_level(logging.WARNING, logger="po_valley_meteo.sources.open_meteo"):
        res1 = await fetch_short_range_lam(MILANO_LAT, MILANO_LON, forecast_days=1)
        res2 = await fetch_short_range_lam(MILANO_LAT, MILANO_LON, forecast_days=2)

    assert res1.degraded is True
    assert res2.degraded is True
    joined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert fake_key not in joined
    assert "45.464" not in joined
    assert "error=HTTPStatusError" in joined
    assert "status=429" in joined
    assert "error=ReadTimeout" in joined
    assert "duration_ms=" in joined


@respx.mock
async def test_other_connectors_log_sanitized_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_gh_token = "ghp_FAKE_SECRET_TOKEN_999"
    monkeypatch.setenv("GITHUB_TOKEN", fake_gh_token)

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(500))
    respx.get(url__startswith="https://api.github.com/").mock(return_value=httpx.Response(403))
    respx.get(DPC_RADAR_LAST_URL).mock(side_effect=httpx.ReadTimeout(""))
    respx.get(METAR_API_URL).mock(side_effect=httpx.ReadTimeout(""))

    with caplog.at_level(logging.WARNING):
        arpa_res = await probe_arpa_weather_contract(MILANO_LAT, MILANO_LON)
        await fetch_dpc_alerts("IM-09", lat=MILANO_LAT, lon=MILANO_LON)
        await fetch_dpc_radar(MILANO_LAT, MILANO_LON)
        await fetch_nearest_metar(MILANO_LAT, MILANO_LON)

    assert arpa_res.status == "fail"
    assert arpa_res.reason == "transport"
    joined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert fake_gh_token not in joined
    assert "45.464" not in joined
    assert "error=HTTPStatusError" in joined
    assert "error=ReadTimeout" in joined


def test_cli_report_sanitizes_exception_secrets(tmp_path: Path) -> None:
    secret = "SECRET_QUERY_VALUE_XYZ"
    req = httpx.Request("GET", f"https://api.open-meteo.com/v1/forecast?apikey={secret}")
    exc = httpx.HTTPStatusError(
        f"boom {req.url}", request=req, response=httpx.Response(429, request=req)
    )
    probes = [
        (label, exc if label == "open_meteo_lam" else val, ms)
        for label, val, ms in _healthy_strict_probes()
    ]
    report = evaluate_self_check_report(probes, nowcast_ok=True)
    summary_md = format_step_summary(report)
    assert report.exit_code == 1
    assert secret not in "\n".join(report.failures)
    assert secret not in summary_md
    assert "HTTP 429" in summary_md


# ---------------------------------------------------------------------------
# 2. minutely_15 false-green regression
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slots", "should_pass"),
    [
        ([], False),
        ([MinutelySlot(time="2026-12-27T10:45Z", precip_mm=None)], False),
        ([MinutelySlot(time="not-a-timestamp", precip_mm=0.2)], False),
        ([MinutelySlot(time="2026-12-27T10:45Z", precip_mm=float("nan"))], False),
        ([MinutelySlot(time="2026-12-27T10:45Z", precip_mm=float("inf"))], False),
        ([MinutelySlot(time="2026-12-27T10:45Z", precip_mm=0.0)], True),
    ],
)
def test_strict_minutely_15_requires_valid_timestamp_and_finite_precip(
    slots: list[MinutelySlot],
    should_pass: bool,
) -> None:
    probes = _healthy_strict_probes()
    lam = LamForecastResult(
        models={
            m: [HourlyPoint(time="2026-12-27T10:00Z", temp_c=3.0, precip_mm=0.0)]
            for m in LAM_MODELS
        },
        minutely_15=slots,
    )
    probes = [
        (label, lam if label == "open_meteo_lam" else val, ms)
        for label, val, ms in probes
    ]
    report = evaluate_self_check_report(probes, nowcast_ok=True)
    if should_pass:
        assert report.exit_code == 0
        assert report.failures == []
    else:
        assert report.exit_code == 1
        assert any("minutely_15" in f for f in report.failures)


# ---------------------------------------------------------------------------
# 3. Direct ARPA diagnostic probe boundaries & rules
# ---------------------------------------------------------------------------


@respx.mock
@pytest.mark.parametrize(
    ("age_minutes", "expected_status", "expected_reason"),
    [
        (-5.0, "ok", "ok"),
        (-5.01, "fail", "timestamp"),
        (240.0, "ok", "ok"),
        (240.01, "warn", "stale_upstream"),
        (480.0, "warn", "stale_upstream"),
        (480.01, "fail", "stale_excessive"),
    ],
)
async def test_probe_arpa_exact_unrounded_boundaries(
    age_minutes: float,
    expected_status: str,
    expected_reason: str,
) -> None:
    now_utc_dt = datetime(2026, 12, 27, 10, 45, 0, tzinfo=UTC)
    obs_cet = (now_utc_dt - timedelta(minutes=age_minutes)).astimezone(CET)
    ts_str = obs_cet.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=_brera_stations()))
    respx.get(WEATHER_OBS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "idsensore": "5897",
                    "data": ts_str,
                    "valore": "1.50",
                    "idoperatore": "1",
                    "stato": "VA",
                }
            ],
        )
    )

    res = await probe_arpa_weather_contract(MILANO_LAT, MILANO_LON, now=now_utc_dt)
    assert res.status == expected_status
    assert res.reason == expected_reason


@respx.mock
async def test_probe_arpa_wind_only_station_does_not_mask_valid_station() -> None:
    now_utc_dt = datetime(2026, 12, 27, 10, 45, 0, tzinfo=UTC)
    fresh_wind_ts = (now_utc_dt - timedelta(minutes=10)).astimezone(CET).strftime(
        "%Y-%m-%dT%H:%M:%S.000"
    )
    stale_temp_ts = (now_utc_dt - timedelta(minutes=300)).astimezone(CET).strftime(
        "%Y-%m-%dT%H:%M:%S.000"
    )

    respx.get(WEATHER_STATIONS_URL).mock(
        return_value=httpx.Response(200, json=_wind_only_plus_brera_stations())
    )
    respx.get(WEATHER_OBS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "idsensore": "99901",
                    "data": fresh_wind_ts,
                    "valore": "2.0",
                    "idoperatore": "1",
                    "stato": "VA",
                },
                {
                    "idsensore": "5897",
                    "data": stale_temp_ts,
                    "valore": "0.81",
                    "idoperatore": "1",
                    "stato": "VA",
                },
            ],
        )
    )

    res = await probe_arpa_weather_contract(MILANO_LAT, MILANO_LON, now=now_utc_dt)
    assert res.status == "warn"
    assert res.reason == "stale_upstream"
    assert res.station_id == "620"
    assert res.metric == "temp_c"


@respx.mock
async def test_probe_arpa_recent_null_not_hidden_by_older_valid_value() -> None:
    now_utc_dt = datetime(2026, 12, 27, 10, 45, 0, tzinfo=UTC)
    newer = (now_utc_dt - timedelta(minutes=20)).astimezone(CET).strftime("%Y-%m-%dT%H:%M:%S.000")
    older = (now_utc_dt - timedelta(minutes=30)).astimezone(CET).strftime("%Y-%m-%dT%H:%M:%S.000")

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=_brera_stations()))
    respx.get(WEATHER_OBS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "idsensore": "5897",
                    "data": newer,
                    "valore": "-999.0",
                    "idoperatore": "1",
                    "stato": "VA",
                },
                {
                    "idsensore": "5897",
                    "data": older,
                    "valore": "4.2",
                    "idoperatore": "1",
                    "stato": "VA",
                },
            ],
        )
    )

    res = await probe_arpa_weather_contract(MILANO_LAT, MILANO_LON, now=now_utc_dt)
    assert res.status == "fail"
    assert res.reason == "contract"


@respx.mock
async def test_probe_arpa_partial_null_allows_other_valid_required_metric() -> None:
    now_utc_dt = datetime(2026, 12, 27, 10, 45, 0, tzinfo=UTC)
    newer = (now_utc_dt - timedelta(minutes=20)).astimezone(CET).strftime("%Y-%m-%dT%H:%M:%S.000")

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=_brera_stations()))
    respx.get(WEATHER_OBS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "idsensore": "5897",
                    "data": newer,
                    "valore": None,
                    "idoperatore": "1",
                    "stato": "VA",
                },
                {
                    "idsensore": "19373",
                    "data": newer,
                    "valore": "0.0",
                    "idoperatore": "4",
                    "stato": "VA",
                },
            ],
        )
    )

    res = await probe_arpa_weather_contract(MILANO_LAT, MILANO_LON, now=now_utc_dt)
    assert res.status == "ok"
    assert res.metric == "precip_mm"
    assert res.value == 0.0


@respx.mock
async def test_probe_arpa_truncated_triggers_targeted_followup() -> None:
    now_utc_dt = datetime(2026, 12, 27, 10, 45, 0, tzinfo=UTC)
    fresh = (now_utc_dt - timedelta(minutes=30)).astimezone(CET).strftime("%Y-%m-%dT%H:%M:%S.000")
    stale = (now_utc_dt - timedelta(minutes=300)).astimezone(CET).strftime("%Y-%m-%dT%H:%M:%S.000")

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=_brera_stations()))
    obs_route = respx.get(WEATHER_OBS_URL).mock(
        side_effect=[
            httpx.Response(
                200,
                json=[
                    {
                        "idsensore": "5897",
                        "data": stale,
                        "valore": "1.0",
                        "idoperatore": "1",
                        "stato": "VA",
                    }
                ],
            ),
            httpx.Response(
                200,
                json=[
                    {
                        "idsensore": "19373",
                        "data": fresh,
                        "valore": "0.0",
                        "idoperatore": "4",
                        "stato": "VA",
                    }
                ],
            ),
        ]
    )

    res = await probe_arpa_weather_contract(
        MILANO_LAT,
        MILANO_LON,
        obs_limit=1,
        now=now_utc_dt,
    )
    assert obs_route.call_count == 2
    assert res.status == "ok"
    assert res.metric == "precip_mm"


@respx.mock
async def test_probe_arpa_empty_coverage_and_contract_failures() -> None:
    now_utc_dt = datetime(2026, 12, 27, 10, 45, 0, tzinfo=UTC)

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=_brera_stations()))
    respx.get(WEATHER_OBS_URL).mock(return_value=httpx.Response(200, json=[]))
    res_empty = await probe_arpa_weather_contract(MILANO_LAT, MILANO_LON, now=now_utc_dt)
    assert res_empty.status == "fail"
    assert res_empty.reason == "no_data"

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=[]))
    res_cov = await probe_arpa_weather_contract(MILANO_LAT, MILANO_LON, now=now_utc_dt)
    assert res_cov.status == "fail"
    assert res_cov.reason == "coverage"

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json={"bad": "schema"}))
    res_bad = await probe_arpa_weather_contract(MILANO_LAT, MILANO_LON, now=now_utc_dt)
    assert res_bad.status == "fail"
    assert res_bad.reason == "contract"


@respx.mock
async def test_arpa_cache_isolation_both_orders() -> None:
    now_utc_dt = datetime(2026, 12, 27, 10, 45, 29, tzinfo=UTC)
    brera_rows = [
        {
            "idsensore": "5897",
            "data": "2026-12-27T06:20:00.000",
            "valore": "0.81",
            "idoperatore": "1",
            "stato": "VA",
        },
        {
            "idsensore": "19373",
            "data": "2026-12-27T06:50:00.000",
            "valore": "0.00",
            "idoperatore": "4",
            "stato": "VA",
        },
    ]

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=_brera_stations()))
    respx.get(WEATHER_OBS_URL).mock(
        side_effect=[
            httpx.Response(200, json=[]),  # Order 1: 240m fetch caches empty list
            httpx.Response(200, json=brera_rows),  # Order 1: diagnostic probe bypasses cache
            httpx.Response(200, json=brera_rows),  # Order 2: diagnostic probe first
            httpx.Response(200, json=[]),  # Order 2: 240m fetch still independent
        ]
    )
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json={"hourly": {"time": []}}))

    async with AsyncCache(":memory:") as cache:
        prod1 = await fetch_arpa_weather(MILANO_LAT, MILANO_LON, cache=cache, now=now_utc_dt)
        diag1 = await probe_arpa_weather_contract(MILANO_LAT, MILANO_LON, now=now_utc_dt)
        assert prod1.src == "fallback"
        assert diag1.status == "warn"
        assert diag1.reason == "stale_upstream"

    async with AsyncCache(":memory:") as cache2:
        diag2 = await probe_arpa_weather_contract(MILANO_LAT, MILANO_LON, now=now_utc_dt)
        prod2 = await fetch_arpa_weather(MILANO_LAT, MILANO_LON, cache=cache2, now=now_utc_dt)
        assert diag2.status == "warn"
        assert prod2.src == "fallback"


# ---------------------------------------------------------------------------
# 4. Timeout & DiagnosticRetryTransport
# ---------------------------------------------------------------------------


async def test_strict_open_meteo_probes_pass_10s_timeout_to_request() -> None:
    seen_timeouts: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts[request.url.path] = request.extensions.get("timeout")
        return httpx.Response(200, json={"hourly": {"time": []}})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(timeout=6.0, transport=transport) as client:
        await fetch_short_range_lam(
            MILANO_LAT, MILANO_LON, forecast_days=2, client=client,
            timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
        )
        await fetch_long_range_global(
            MILANO_LAT, MILANO_LON, forecast_days=5, client=client,
            timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
        )
        await fetch_cams_air_quality(
            MILANO_LAT, MILANO_LON, forecast_days=2, client=client,
            timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
        )

    assert seen_timeouts["/v1/forecast"]["read"] == 10.0
    assert seen_timeouts["/v1/air-quality"]["read"] == 10.0


async def test_retry_client_retries_transient_once_and_records_recovery() -> None:
    calls = 0
    sleeps: list[float] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("", request=request)
        return httpx.Response(200, json={"ok": True})

    async def _sleep(secs: float) -> None:
        sleeps.append(secs)

    async with DiagnosticRetryAsyncClient(
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        budget_s=60.0,
        jitter_fn=lambda lo, hi: 7.5,
        sleep_fn=_sleep,
    ) as client:
        resp = await client.get("https://api.open-meteo.com/v1/forecast?apikey=SECRET")
        events = list(client.events)

    assert resp.status_code == 200
    assert calls == 2
    assert sleeps == [7.5]
    assert len(events) == 1
    assert events[0].recovered is True
    assert "SECRET" not in events[0].target


async def test_retry_client_skips_retry_on_permanent_4xx_and_healthy() -> None:
    for status in (200, 400, 404):
        calls = 0

        def _handler(request: httpx.Request, st: int = status) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(st)

        async with DiagnosticRetryAsyncClient(
            transport=httpx.MockTransport(_handler),
            sleep_fn=lambda _: asyncio.sleep(0),
        ) as client:
            await client.get("https://example.com/data")
        assert calls == 1


async def test_retry_client_retry_after_seconds_date_and_budget() -> None:
    now_utc_dt = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
    http_date = format_datetime(now_utc_dt + timedelta(seconds=12), usegmt=True)
    assert parse_retry_after("9", now_utc=now_utc_dt) == 9.0
    assert parse_retry_after(http_date, now_utc=now_utc_dt) == 12.0

    # Within budget -> sleeps exact Retry-After and retries
    calls = 0
    sleeps: list[float] = []

    def _within(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "9"})
        return httpx.Response(200)

    async def _sleep(secs: float) -> None:
        sleeps.append(secs)

    async with DiagnosticRetryAsyncClient(
        transport=httpx.MockTransport(_within),
        budget_s=20.0,
        sleep_fn=_sleep,
        utc_now_fn=lambda: now_utc_dt,
    ) as client:
        r = await client.get("https://example.com/rate")
    assert r.status_code == 200
    assert calls == 2
    assert sleeps == [9.0]

    # Exceeds budget -> does NOT sleep and does NOT retry
    calls_over = 0
    sleeps_over: list[float] = []

    def _over(request: httpx.Request) -> httpx.Response:
        nonlocal calls_over
        calls_over += 1
        return httpx.Response(503, headers={"Retry-After": "120"})

    async def _sleep_over(secs: float) -> None:
        sleeps_over.append(secs)

    async with DiagnosticRetryAsyncClient(
        transport=httpx.MockTransport(_over),
        budget_s=30.0,
        sleep_fn=_sleep_over,
        utc_now_fn=lambda: now_utc_dt,
    ) as client:
        r2 = await client.get("https://example.com/rate")
        over_events = list(client.events)
    assert r2.status_code == 503
    assert calls_over == 1
    assert sleeps_over == []
    assert over_events[0].budget_exhausted is True


async def test_retry_client_propagates_cancellation() -> None:
    def _cancel(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError

    async with DiagnosticRetryAsyncClient(transport=httpx.MockTransport(_cancel)) as client:
        with pytest.raises(asyncio.CancelledError):
            await client.get("https://example.com/cancel")


# ---------------------------------------------------------------------------
# 5. Exact Brera 2026-12-27 regression & Actions output
# ---------------------------------------------------------------------------


def _patch_non_arpa_probes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    timeout_open_meteo: bool = False,
) -> None:
    async def _fake_air(*args: Any, **kwargs: Any) -> AirQualityObservation:
        return AirQualityObservation(src="arpa", pm25=29.0, pm10=33.0)

    async def _fake_radar(*args: Any, **kwargs: Any) -> RadarSummary:
        return RadarSummary(status="ok", active=False)

    async def _fake_alerts(*args: Any, **kwargs: Any) -> DpcAlert:
        return DpcAlert(zone="IM-09", level="green", status="ok", stale=False)

    async def _fake_metar(*args: Any, **kwargs: Any) -> MetarObservation:
        return MetarObservation(icao="LIML", distance_km=7.0, visibility_m=2494, temp_c=3.2)

    async def _fake_nowcast(*args: Any, **kwargs: Any) -> NowcastOutput:
        return NowcastOutput(status="ok", location="milano_centro")

    if timeout_open_meteo:

        async def _fake_lam(*args: Any, **kwargs: Any) -> LamForecastResult:
            return LamForecastResult(degraded=True)

        async def _fake_global(*args: Any, **kwargs: Any) -> LongRangeResult:
            return LongRangeResult(degraded=True)

        async def _fake_cams(*args: Any, **kwargs: Any) -> CamsAirQualityResult:
            return CamsAirQualityResult(degraded=True)
    else:

        async def _fake_lam(*args: Any, **kwargs: Any) -> LamForecastResult:
            return LamForecastResult(
                models={
                    m: [HourlyPoint(time="2026-12-27T11:00Z", temp_c=3.2, precip_mm=0.0)]
                    for m in LAM_MODELS
                },
                minutely_15=[MinutelySlot(time="2026-12-27T11:00Z", precip_mm=0.0)],
            )

        async def _fake_global(*args: Any, **kwargs: Any) -> LongRangeResult:
            dm = {
                m: [
                    LongRangeDay(
                        date="2026-12-27", temp_min_c=0.5, temp_max_c=6.0, precip_sum_mm=0.0
                    )
                ]
                for m in LONG_RANGE_MODELS
            }
            hm = {
                m: [HourlyPoint(time="2026-12-27T11:00Z", temp_c=3.2, precip_mm=0.0)]
                for m in LONG_RANGE_MODELS
            }
            return LongRangeResult(
                days=dm["ecmwf_ifs025"],
                hourly=hm["ecmwf_ifs025"],
                daily_models=dm,
                hourly_models=hm,
            )

        async def _fake_cams(*args: Any, **kwargs: Any) -> CamsAirQualityResult:
            return CamsAirQualityResult(
                current=AirQualityObservation(src="cams", pm25=64.1, aod=0.16)
            )

    monkeypatch.setattr("po_valley_meteo.cli.fetch_arpa_air_quality", _fake_air)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_dpc_radar", _fake_radar)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_dpc_alerts", _fake_alerts)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_short_range_lam", _fake_lam)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_long_range_global", _fake_global)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_cams_air_quality", _fake_cams)
    monkeypatch.setattr("po_valley_meteo.cli.fetch_nearest_metar", _fake_metar)
    monkeypatch.setattr("po_valley_meteo.cli.run_nowcast_urban", _fake_nowcast)


@respx.mock
async def test_brera_2026_12_27_warn_exit_0_and_actions_summary(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    now_dt = datetime(2026, 12, 27, 10, 45, 29, tzinfo=UTC)
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("PO_VALLEY_CONFIG", str(REPO_ROOT / "config.example.yaml"))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    monkeypatch.setattr("po_valley_meteo.cli.now_utc", lambda: now_dt)
    _patch_non_arpa_probes(monkeypatch, timeout_open_meteo=False)

    brera_obs = [
        {
            "idsensore": "5897",
            "data": "2026-12-27T06:20:00.000",
            "valore": "0.81",
            "idoperatore": "1",
            "stato": "VA",
        },
        {
            "idsensore": "6174",
            "data": "2026-12-27T06:20:00.000",
            "valore": "100",
            "idoperatore": "1",
            "stato": "VA",
        },
        {
            "idsensore": "19373",
            "data": "2026-12-27T06:50:00.000",
            "valore": "0.00",
            "idoperatore": "4",
            "stato": "VA",
        },
    ]
    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=_brera_stations()))
    respx.get(WEATHER_OBS_URL).mock(return_value=httpx.Response(200, json=brera_obs))
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json={"hourly": {"time": []}}))

    # Runtime fetch_arpa_weather keeps 240m fallback behavior
    prod = await fetch_arpa_weather(MILANO_LAT, MILANO_LON, now=now_dt)
    assert prod.src == "fallback"

    # Strict CLI returns WARN stale_upstream with exit 0
    rc = await run_self_check("milano_centro", strict=True)
    out = capsys.readouterr().out
    assert rc == 0
    assert "[WARN] arpa_weather" in out
    assert "stale_upstream" in out
    assert "::warning title=Upstream stale_upstream::" in out
    summary_md = summary_file.read_text(encoding="utf-8")
    assert "| `arpa_weather` | **WARN** | `stale_upstream` |" in summary_md
    assert "Milano v.Brera" in summary_md


@respx.mock
async def test_brera_plus_3_open_meteo_timeouts_emits_3_transport_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    now_dt = datetime(2026, 12, 27, 10, 45, 29, tzinfo=UTC)
    summary_file = tmp_path / "step_summary_fail.md"
    monkeypatch.setenv("PO_VALLEY_CONFIG", str(REPO_ROOT / "config.example.yaml"))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    monkeypatch.setattr("po_valley_meteo.cli.now_utc", lambda: now_dt)
    _patch_non_arpa_probes(monkeypatch, timeout_open_meteo=True)

    brera_obs = [
        {
            "idsensore": "19373",
            "data": "2026-12-27T06:50:00.000",
            "valore": "0.00",
            "idoperatore": "4",
            "stato": "VA",
        },
    ]
    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=_brera_stations()))
    respx.get(WEATHER_OBS_URL).mock(return_value=httpx.Response(200, json=brera_obs))

    rc = await run_self_check("milano_centro", strict=True)
    out = capsys.readouterr().out
    assert rc == 1
    assert "STRICT CHECK WARNINGS (1):" in out
    assert "STRICT CHECK FAILED (3 issue(s)):" in out
    assert "open_meteo_lam: transport failure" in out
    assert "open_meteo_global: transport failure" in out
    assert "cams_aq: transport failure" in out
    # Summary still written on FAIL
    summary_md = summary_file.read_text(encoding="utf-8")
    assert "**WARN**" in summary_md
    assert "**FAIL**" in summary_md


async def test_non_strict_cli_preserves_legacy_semantics(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PO_VALLEY_CONFIG", str(REPO_ROOT / "config.example.yaml"))
    monkeypatch.setattr(
        "po_valley_meteo.cli.now_utc",
        lambda: datetime(2026, 12, 27, 10, 45, 29, tzinfo=UTC),
    )

    async def _fake_arpa_fallback(*args: Any, **kwargs: Any) -> Any:
        from po_valley_meteo.models import GroundObservation

        return GroundObservation(src="fallback", temp_c=3.2)

    monkeypatch.setattr("po_valley_meteo.cli.fetch_arpa_weather", _fake_arpa_fallback)
    _patch_non_arpa_probes(monkeypatch, timeout_open_meteo=False)

    rc = await run_self_check("milano_centro", strict=False)
    out = capsys.readouterr().out
    assert rc == 0
    assert "[WARN] arpa_weather" in out
    assert "STRICT CHECK" not in out


def test_escape_actions_value_escapes_percent_and_newlines() -> None:
    escaped = _escape_actions_value("100% done\r\nnext?apikey=SECRET")
    assert escaped == "100%25 done%0D%0Anext?<redacted>"
    assert "SECRET" not in escaped
    report = evaluate_self_check_report(
        [
            (
                label,
                ArpaWeatherContractResult(
                    status="warn",
                    reason="stale_upstream",
                    station_name="A|B\nC",
                    metric="temp_c",
                    value=1.0,
                    observed_at="2026-12-27T06:20:00+01:00",
                    age_minutes=265.0,
                )
                if label == "arpa_weather"
                else val,
                ms,
            )
            for label, val, ms in _healthy_strict_probes()
        ],
        nowcast_ok=True,
    )
    summary = format_step_summary(report)
    assert "A\\|B C" in summary


# ---------------------------------------------------------------------------
# 6. Case 1: Response body streaming ReadTimeout during retry & streaming DPC
# ---------------------------------------------------------------------------


class _PartialThenTimeoutStream(httpx.AsyncByteStream):
    def __init__(self, first_chunk: bytes = b'{"hourly": ') -> None:
        self._first_chunk = first_chunk
        self.closed = False

    async def __aiter__(self) -> Any:
        yield self._first_chunk
        raise httpx.ReadTimeout("")

    async def aclose(self) -> None:
        self.closed = True


def _valid_lam_json() -> dict[str, Any]:
    hourly: dict[str, Any] = {"time": ["2026-12-27T10:00"]}
    for m in LAM_MODELS:
        hourly[f"temperature_2m_{m}"] = [3.5]
        hourly[f"precipitation_{m}"] = [0.0]
    return {
        "latitude": MILANO_LAT,
        "longitude": MILANO_LON,
        "timezone": "UTC",
        "hourly": hourly,
        "minutely_15": {
            "time": ["2026-12-27T10:00"],
            "precipitation": [0.0],
        },
    }


def _valid_global_json() -> dict[str, Any]:
    daily: dict[str, Any] = {"time": ["2026-12-27"]}
    hourly: dict[str, Any] = {"time": ["2026-12-27T10:00"]}
    for m in LONG_RANGE_MODELS:
        daily[f"temperature_2m_min_{m}"] = [0.5]
        daily[f"temperature_2m_max_{m}"] = [6.0]
        daily[f"precipitation_sum_{m}"] = [0.0]
        hourly[f"temperature_2m_{m}"] = [3.5]
        hourly[f"precipitation_{m}"] = [0.0]
    return {
        "latitude": MILANO_LAT,
        "longitude": MILANO_LON,
        "timezone": "UTC",
        "daily": daily,
        "hourly": hourly,
    }


def _valid_cams_json() -> dict[str, Any]:
    return {
        "latitude": MILANO_LAT,
        "longitude": MILANO_LON,
        "timezone": "UTC",
        "hourly": {
            "time": ["2026-12-27T10:00"],
            "pm2_5": [22.0],
            "pm10": [30.0],
            "aerosol_optical_depth": [0.14],
        },
    }


async def test_body_read_timeout_retries_once_and_recovers() -> None:
    calls = 0
    sleeps: list[float] = []
    stream1 = _PartialThenTimeoutStream()

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, stream=stream1, headers={"content-type": "application/json"})
        return httpx.Response(200, json=_valid_lam_json())

    async def _sleep(secs: float) -> None:
        sleeps.append(secs)

    async with DiagnosticRetryAsyncClient(
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        budget_s=60.0,
        jitter_fn=lambda lo, hi: 6.0,
        sleep_fn=_sleep,
        timeout=6.0,
    ) as client:
        res = await fetch_short_range_lam(
            MILANO_LAT,
            MILANO_LON,
            forecast_days=2,
            client=client,
            timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
        )
        events = list(client.events)

    assert calls == 2
    assert stream1.closed is True
    assert res.degraded is False
    assert set(res.models.keys()) == set(LAM_MODELS)
    assert len(res.minutely_15) == 1
    assert res.minutely_15[0].precip_mm == 0.0
    assert len(events) == 1
    assert events[0].recovered is True
    assert events[0].first_error == "ReadTimeout"
    assert sleeps == [6.0]


async def test_two_consecutive_body_read_timeouts_single_transport_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    streams: list[_PartialThenTimeoutStream] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        st = _PartialThenTimeoutStream()
        streams.append(st)
        return httpx.Response(200, stream=st, headers={"content-type": "application/json"})

    async def _sleep(secs: float) -> None:
        return None

    async with DiagnosticRetryAsyncClient(
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        budget_s=60.0,
        jitter_fn=lambda lo, hi: 5.0,
        sleep_fn=_sleep,
        timeout=6.0,
    ) as client:
        lam_res = await fetch_short_range_lam(
            MILANO_LAT,
            MILANO_LON,
            forecast_days=2,
            client=client,
            timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
        )
        events = list(client.events)

    assert calls == 2
    assert all(st.closed for st in streams)
    assert lam_res.degraded is True
    assert lam_res.failure_kind == "transport"
    probes = [
        (label, lam_res if label == "open_meteo_lam" else val, ms)
        for label, val, ms in _healthy_strict_probes()
    ]
    report = evaluate_self_check_report(probes, nowcast_ok=True, retry_events=events)
    assert report.exit_code == 1
    assert report.failures == ["open_meteo_lam: transport failure (degraded=True)"]
    assert len(events) == 1
    assert events[0].recovered is False
    assert events[0].final_status == "ReadTimeout"


async def test_mixed_503_then_body_read_timeout_max_two_gets() -> None:
    calls = 0
    stream2 = _PartialThenTimeoutStream()
    sleeps: list[float] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, headers={"Retry-After": "4"})
        return httpx.Response(200, stream=stream2, headers={"content-type": "application/json"})

    async def _sleep(secs: float) -> None:
        sleeps.append(secs)

    async with DiagnosticRetryAsyncClient(
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        budget_s=60.0,
        sleep_fn=_sleep,
        timeout=6.0,
    ) as client:
        res = await fetch_short_range_lam(
            MILANO_LAT,
            MILANO_LON,
            forecast_days=2,
            client=client,
            timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
        )
        events = list(client.events)

    assert calls == 2
    assert stream2.closed is True
    assert sleeps == [4.0]
    assert res.degraded is True
    assert res.failure_kind == "transport"
    assert len(events) == 1
    ev = events[0]
    assert ev.attempts == 2
    assert ev.recovered is False
    assert ev.first_error == "HTTP 503"
    assert ev.final_status == "ReadTimeout"


async def test_streaming_dpc_requests_remain_unbuffered_with_size_guard() -> None:
    class _ChunkedOversizeStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.chunks_yielded = 0
            self.closed = False

        async def __aiter__(self) -> Any:
            # First chunk small, second chunk pushes past DPC limit; must remain lazy
            self.chunks_yielded += 1
            yield b"a" * 64
            self.chunks_yielded += 1
            yield b"b" * 64

        async def aclose(self) -> None:
            self.closed = True

    stream = _ChunkedOversizeStream()

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    async with DiagnosticRetryAsyncClient(
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_fn=lambda _: asyncio.sleep(0),
    ) as client:
        async with client.stream("GET", DPC_RADAR_LAST_URL) as resp:
            assert resp.is_stream_consumed is False
            assert stream.chunks_yielded == 0
            first = await resp.aiter_bytes().__anext__()
            assert len(first) == 64
            assert stream.chunks_yielded == 1
    assert stream.closed is True


# ---------------------------------------------------------------------------
# 7. Case 2: Transport vs Contract errors on Open-Meteo LAM, Global, CAMS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["open_meteo_lam", "open_meteo_global", "cams_aq"])
@pytest.mark.parametrize("bad_body", [b"{invalid json", b"[1, 2, 3]"])
async def test_open_meteo_http_200_invalid_json_or_list_is_contract_no_retry(
    target: str,
    bad_body: bytes,
) -> None:
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            content=bad_body,
            headers={"content-type": "application/json"},
        )

    async with DiagnosticRetryAsyncClient(
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_fn=lambda _: asyncio.sleep(0),
        timeout=6.0,
    ) as client:
        if target == "open_meteo_lam":
            val: Any = await fetch_short_range_lam(
                MILANO_LAT, MILANO_LON, forecast_days=2, client=client,
                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
            )
        elif target == "open_meteo_global":
            val = await fetch_long_range_global(
                MILANO_LAT, MILANO_LON, forecast_days=5, client=client,
                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
            )
        else:
            val = await fetch_cams_air_quality(
                MILANO_LAT, MILANO_LON, forecast_days=2, client=client,
                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
            )
        events = list(client.events)

    assert calls == 1
    assert val.failure_kind == "contract"
    probes = [
        (label, val if label == target else v, ms)
        for label, v, ms in _healthy_strict_probes()
    ]
    report = evaluate_self_check_report(probes, nowcast_ok=True, retry_events=events)
    assert report.exit_code == 1
    outcome = next(o for o in report.outcomes if o.label == target)
    assert outcome.status == "fail"
    assert outcome.reason == "contract"
    summary_md = format_step_summary(report)
    assert f"| `{target}` | **FAIL** | `contract` |" in summary_md
    assert "transport failure" not in "\n".join(report.failures)


@pytest.mark.parametrize("target", ["open_meteo_lam", "open_meteo_global", "cams_aq"])
async def test_open_meteo_http_200_incomplete_structure_is_contract_with_details(
    target: str,
) -> None:
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if target == "open_meteo_lam":
            payload: dict[str, Any] = {
                "timezone": "UTC",
                "hourly": {
                    "time": ["2026-12-27T10:00"],
                    "temperature_2m_italia_meteo_arpae_icon_2i": [None],
                    "precipitation_italia_meteo_arpae_icon_2i": [None],
                },
                "minutely_15": {"time": ["2026-12-27T10:00"], "precipitation": [None]},
            }
        elif target == "open_meteo_global":
            payload = {
                "timezone": "UTC",
                "daily": {"time": ["2026-12-27"], "temperature_2m_max_ecmwf_ifs025": [None]},
                "hourly": {"time": ["2026-12-27T10:00"], "temperature_2m_ecmwf_ifs025": [None]},
            }
        else:
            payload = {
                "timezone": "UTC",
                "hourly": {
                    "time": ["2026-12-27T10:00"],
                    "pm2_5": [None],
                    "pm10": [None],
                    "aerosol_optical_depth": [None],
                },
            }
        return httpx.Response(200, json=payload)

    async with DiagnosticRetryAsyncClient(
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_fn=lambda _: asyncio.sleep(0),
        timeout=6.0,
    ) as client:
        if target == "open_meteo_lam":
            val: Any = await fetch_short_range_lam(
                MILANO_LAT, MILANO_LON, forecast_days=2, client=client,
                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
            )
        elif target == "open_meteo_global":
            val = await fetch_long_range_global(
                MILANO_LAT, MILANO_LON, forecast_days=5, client=client,
                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
            )
        else:
            val = await fetch_cams_air_quality(
                MILANO_LAT, MILANO_LON, forecast_days=2, client=client,
                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
            )
        events = list(client.events)

    assert calls == 1
    probes = [
        (label, val if label == target else v, ms)
        for label, v, ms in _healthy_strict_probes()
    ]
    report = evaluate_self_check_report(probes, nowcast_ok=True, retry_events=events)
    assert report.exit_code == 1
    outcome = next(o for o in report.outcomes if o.label == target)
    assert outcome.status == "fail"
    assert outcome.reason == "contract"
    joined = "\n".join(report.failures)
    if target == "open_meteo_lam":
        assert "minutely_15" in joined
        assert "icon_d2" in joined
    elif target == "open_meteo_global":
        assert "ecmwf_aifs025_single" in joined
    else:
        assert "current" in joined
    summary_md = format_step_summary(report)
    assert f"| `{target}` | **FAIL** | `contract` |" in summary_md


@pytest.mark.parametrize("target", ["open_meteo_lam", "open_meteo_global", "cams_aq"])
@pytest.mark.parametrize("mode", ["read_timeout", "http_503"])
async def test_open_meteo_persistent_transport_errors_two_gets_single_fail(
    target: str,
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = 0
    fake_key = "SECRET_TRANSPORT_TEST_KEY"
    monkeypatch.setenv("OPEN_METEO_API_KEY", fake_key)

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if mode == "read_timeout":
            raise httpx.ReadTimeout("", request=request)
        return httpx.Response(503, text="Service Unavailable")

    async def _sleep(secs: float) -> None:
        return None

    with caplog.at_level(logging.WARNING):
        async with DiagnosticRetryAsyncClient(
            transport=httpx.MockTransport(_handler),
            max_retries=1,
            budget_s=60.0,
            jitter_fn=lambda lo, hi: 5.0,
            sleep_fn=_sleep,
            timeout=6.0,
        ) as client:
            if target == "open_meteo_lam":
                val: Any = await fetch_short_range_lam(
                    MILANO_LAT, MILANO_LON, forecast_days=2, client=client,
                    timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
                )
            elif target == "open_meteo_global":
                val = await fetch_long_range_global(
                    MILANO_LAT, MILANO_LON, forecast_days=5, client=client,
                    timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
                )
            else:
                val = await fetch_cams_air_quality(
                    MILANO_LAT, MILANO_LON, forecast_days=2, client=client,
                    timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
                )
            events = list(client.events)

    assert calls == 2
    assert val.failure_kind == "transport"
    probes = [
        (label, val if label == target else v, ms)
        for label, v, ms in _healthy_strict_probes()
    ]
    report = evaluate_self_check_report(probes, nowcast_ok=True, retry_events=events)
    assert report.exit_code == 1
    assert len(report.failures) == 1
    assert f"{target}: transport failure" in report.failures[0]
    outcome = next(o for o in report.outcomes if o.label == target)
    assert outcome.reason == "transport"
    summary_md = format_step_summary(report)
    assert f"| `{target}` | **FAIL** | `transport` |" in summary_md
    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert fake_key not in logs
    assert fake_key not in summary_md
    assert "missing or all-null" not in summary_md


@pytest.mark.parametrize(
    ("url", "payload_fn", "target"),
    [
        (FORECAST_URL, _valid_lam_json, "open_meteo_lam"),
        (FORECAST_URL, _valid_global_json, "open_meteo_global"),
        (AIR_QUALITY_URL, _valid_cams_json, "cams_aq"),
    ],
)
async def test_open_meteo_valid_payload_single_get_ok(
    url: str,
    payload_fn: Any,
    target: str,
) -> None:
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert str(request.url).startswith(url)
        return httpx.Response(200, json=payload_fn())

    async with DiagnosticRetryAsyncClient(
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        timeout=6.0,
    ) as client:
        if target == "open_meteo_lam":
            val: Any = await fetch_short_range_lam(
                MILANO_LAT, MILANO_LON, forecast_days=2, client=client,
                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
            )
        elif target == "open_meteo_global":
            val = await fetch_long_range_global(
                MILANO_LAT, MILANO_LON, forecast_days=5, client=client,
                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
            )
        else:
            val = await fetch_cams_air_quality(
                MILANO_LAT, MILANO_LON, forecast_days=2, client=client,
                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
            )
        events = list(client.events)

    assert calls == 1
    assert val.failure_kind is None
    probes = [
        (label, val if label == target else v, ms)
        for label, v, ms in _healthy_strict_probes()
    ]
    report = evaluate_self_check_report(probes, nowcast_ok=True, retry_events=events)
    assert report.exit_code == 0
    assert report.failures == []
