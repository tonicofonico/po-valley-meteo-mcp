"""Offline end-to-end tests for FastMCP server tools, formatter, and budget."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from po_valley_meteo.cache import AsyncCache
from po_valley_meteo.config import load_config
from po_valley_meteo.formatter import compact_dict, to_compact_json
from po_valley_meteo.models import ModeScore, TransportScores
from po_valley_meteo.server import (
    mcp,
    run_commute_planner,
    run_forecast_multi,
    run_nowcast_urban,
    run_outing_compare,
)
from po_valley_meteo.sources.arpa_lombardia import (
    AIR_OBS_URL,
    AIR_STATIONS_URL,
    WEATHER_OBS_URL,
    WEATHER_STATIONS_URL,
)
from po_valley_meteo.sources.dpc_alerts import (
    DPC_RAW_FILES_BASE,
    DPC_ROOT_TREE_URL,
    DPC_TREE_BASE_URL,
)
from po_valley_meteo.sources.dpc_radar import DPC_RADAR_DOWNLOAD_URL, DPC_RADAR_LAST_URL
from po_valley_meteo.sources.metar import METAR_API_URL
from po_valley_meteo.sources.open_meteo import (
    AIR_QUALITY_URL,
    FORECAST_URL,
    GEOCODING_URL,
    LONG_RANGE_MODELS,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ROME_TZ = ZoneInfo("Europe/Rome")


def _load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _build_3day_lam_payload(
    start_date: str = "2026-12-06",
    *,
    morning_rain: float = 0.0,
    evening_rain: float = 0.0,
    cloud_low: float = 10.0,
    divergent_day2: bool = False,
) -> dict[str, Any]:
    base = datetime.fromisoformat(f"{start_date}T00:00").replace(tzinfo=ROME_TZ)
    times = [(base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(72)]
    n = len(times)

    temp_icon2i = [6.0 + (i % 24) * 0.2 for i in range(n)]
    temp_icond2 = [5.8 + (i % 24) * 0.2 for i in range(n)]
    temp_arome = [6.1 + (i % 24) * 0.2 for i in range(n)]

    precip_icon2i = [0.0] * n
    precip_icond2 = [0.0] * n
    precip_arome = [0.0] * n
    for i, dt_str in enumerate(times):
        hr = int(dt_str[-5:-3])
        if 7 <= hr <= 9 and morning_rain > 0.0:
            precip_icon2i[i] = morning_rain
            precip_icond2[i] = morning_rain
            precip_arome[i] = morning_rain
        if 17 <= hr <= 20:
            precip_icon2i[i] = evening_rain
            precip_icond2[i] = evening_rain
            precip_arome[i] = evening_rain

    if divergent_day2:
        for i in range(24, 48):
            precip_icond2[i] = 3.2
            temp_icond2[i] += 3.5

    return {
        "latitude": 45.46,
        "longitude": 9.19,
        "timezone": "Europe/Rome",
        "minutely_15": {
            "time": [
                "2026-12-06T01:00",
                "2026-12-06T08:00",
                "2026-12-06T08:15",
                "2026-12-06T08:30",
                "2026-12-06T15:30",
            ],
            "precipitation": [1.8, 0.0, 0.4, 0.0, 0.6],
            "temperature_2m": [3.0, 6.5, 6.6, 6.8, 9.2],
            "wind_gusts_10m": [8.0, 10.0, 12.0, 11.0, 10.0],
            "weather_code": [61, 3, 61, 3, 61],
        },
        "hourly": {
            "time": times,
            "temperature_2m_italia_meteo_arpae_icon_2i": temp_icon2i,
            "apparent_temperature_italia_meteo_arpae_icon_2i": [t - 1.5 for t in temp_icon2i],
            "dew_point_2m_italia_meteo_arpae_icon_2i": [2.0] * n,
            "relative_humidity_2m_italia_meteo_arpae_icon_2i": [72.0] * n,
            "precipitation_italia_meteo_arpae_icon_2i": precip_icon2i,
            "rain_italia_meteo_arpae_icon_2i": precip_icon2i,
            "wind_speed_10m_italia_meteo_arpae_icon_2i": [8.0] * n,
            "wind_direction_10m_italia_meteo_arpae_icon_2i": [120.0] * n,
            "wind_gusts_10m_italia_meteo_arpae_icon_2i": [14.0] * n,
            "soil_temperature_0cm_italia_meteo_arpae_icon_2i": [4.0] * n,
            "cloud_cover_italia_meteo_arpae_icon_2i": [cloud_low] * n,
            "cloud_cover_low_italia_meteo_arpae_icon_2i": [cloud_low] * n,
            "cloud_cover_mid_italia_meteo_arpae_icon_2i": [0.0] * n,
            "cloud_cover_high_italia_meteo_arpae_icon_2i": [5.0] * n,
            "cape_italia_meteo_arpae_icon_2i": [20.0] * n,
            "sunshine_duration_italia_meteo_arpae_icon_2i": [2400.0] * n,
            "freezing_level_height_italia_meteo_arpae_icon_2i": [2200.0] * n,
            "temperature_2m_icon_d2": temp_icond2,
            "precipitation_icon_d2": precip_icond2,
            "wind_speed_10m_icon_d2": [8.5] * n,
            "temperature_2m_meteofrance_arome_france_hd": temp_arome,
            "precipitation_meteofrance_arome_france_hd": precip_arome,
            "wind_speed_10m_meteofrance_arome_france_hd": [7.5] * n,
        },
    }


def _build_ecmwf_payload(start_date: str = "2026-12-06", num_days: int = 5) -> dict[str, Any]:
    base = datetime.fromisoformat(f"{start_date}T00:00").replace(tzinfo=ROME_TZ)
    days = [(base + timedelta(days=d)).strftime("%Y-%m-%d") for d in range(num_days)]
    hourly_times = [
        (base + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(num_days * 24)
    ]
    return {
        "latitude": 45.46,
        "longitude": 9.19,
        "timezone": "Europe/Rome",
        "daily": {
            "time": days,
            "temperature_2m_min": [2.0 + (i % 3) * 0.4 for i in range(num_days)],
            "temperature_2m_max": [9.0 + (i % 3) * 0.6 for i in range(num_days)],
            "precipitation_sum": [1.4 if i % 4 == 1 else 0.0 for i in range(num_days)],
            "precipitation_probability_max": [
                60.0 if i % 4 == 1 else 10.0 for i in range(num_days)
            ],
            "wind_speed_10m_max": [10.0] * num_days,
            "wind_gusts_10m_max": [18.0] * num_days,
            "weather_code": [61 if i % 4 == 1 else 2 for i in range(num_days)],
        },
        "hourly": {
            "time": hourly_times,
            "temperature_2m": [8.0] * len(hourly_times),
            "precipitation": [0.0] * len(hourly_times),
            "precipitation_probability": [10.0] * len(hourly_times),
            "wind_speed_10m": [8.0] * len(hourly_times),
            "cloud_cover": [20.0] * len(hourly_times),
            "weather_code": [2] * len(hourly_times),
        },
    }


def _mock_dpc_alerts(
    *,
    green_all: bool = False,
    manifest_date: str = "2026-12-06T13:43:59.016Z",
) -> None:
    manifest = _load_fixture("dpc_alerts_manifest.json")
    manifest["date"] = manifest_date
    topo = _load_fixture("dpc_alerts_topo.json")
    if green_all:
        obj = topo["objects"]["20261206_1500_today"]
        for geom in obj["geometries"]:
            props = geom["properties"]
            props["Per rischio idrogeologico"] = "Assenza di fenomeni significativi prevedibili"
            props["Per rischio idraulico"] = "Assenza di fenomeni significativi prevedibili"
            props["Per rischio temporali"] = "Assenza di fenomeni significativi prevedibili"
            props["Rappresentata nella mappa"] = "Assenza di fenomeni significativi prevedibili"
    respx.get(DPC_ROOT_TREE_URL).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "files", "sha": "files_sha"}]})
    )
    respx.get(f"{DPC_TREE_BASE_URL}/files_sha").mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "20261206_1500.json"}]})
    )
    respx.get(f"{DPC_RAW_FILES_BASE}/20261206_1500.json").mock(
        return_value=httpx.Response(200, json=manifest)
    )
    respx.get(manifest["today"]["topo_json"]).mock(return_value=httpx.Response(200, json=topo))
    respx.get(manifest["tomorrow"]["topo_json"]).mock(return_value=httpx.Response(200, json=topo))


async def test_mcp_tool_registry_exposes_exactly_four_tools() -> None:
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert names == {"nowcast_urban", "commute_planner", "forecast_multi", "outing_compare"}


def test_formatter_omits_empty_rounds_and_compacts_scores() -> None:
    scores = TransportScores(
        bike=ModeScore(score=82, penalties=["vento"]),
        walk=ModeScore(score=100, penalties=[]),
        car=ModeScore(score=95, penalties=[]),
    )
    raw = {
        "location": "milano_centro",
        "temp_c": 6.849,
        "aod": 0.146,
        "confidence": 0.784,
        "notify": False,
        "empty_list": [],
        "none_val": None,
        "scores": scores,
    }
    compacted = compact_dict(raw)
    assert compacted == {
        "location": "milano_centro",
        "temp_c": 6.8,
        "aod": 0.15,
        "confidence": 0.78,
        "notify": False,
        "scores": {"bike": 82, "walk": 100, "car": 95, "penalties": {"bike": ["vento"]}},
    }
    serialized = to_compact_json(raw)
    assert "empty_list" not in serialized
    assert "none_val" not in serialized


@respx.mock
async def test_nowcast_urban_healthy_and_partial_failure_under_budget() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 8, 20, tzinfo=ROME_TZ)

    respx.get(WEATHER_STATIONS_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("arpa_weather_stations.json"))
    )
    respx.get(WEATHER_OBS_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("arpa_weather_obs.json"))
    )
    respx.get(AIR_STATIONS_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("arpa_air_stations.json"))
    )
    respx.get(AIR_OBS_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("arpa_air_obs.json"))
    )
    respx.get(DPC_RADAR_LAST_URL).mock(
        return_value=httpx.Response(200, json={"lastProducts": [{"time": 1796541000000}]})
    )
    respx.post(DPC_RADAR_DOWNLOAD_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("dpc_radar.json"))
    )
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload())
    )
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    _mock_dpc_alerts()

    async with AsyncCache(":memory:") as cache:
        res = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        payload = to_compact_json(res)
        assert res.src == "arpa"
        assert res.scores is not None
        assert res.alerts_dpc == "yellow"
        assert len(payload) < 1200

    # Partial failure: ARPA down + DPC radar timeout -> fallback still works cleanly
    respx.reset()
    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(DPC_RADAR_LAST_URL).mock(side_effect=httpx.ConnectTimeout("down"))
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload())
    )
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        degraded = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        degraded_json = to_compact_json(degraded)
        assert degraded.src == "fallback"
        assert degraded.radar == "unavailable"
        assert degraded.scores is not None
        assert "08:15:0.4mm" in degraded.rain_windows
        assert all("01:00" not in w for w in degraded.rain_windows)
        assert len(degraded_json) < 1200

        afternoon = await run_nowcast_urban(
            "milano_centro",
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 15, 10, tzinfo=ROME_TZ),
        )
        assert all("01:00" not in w for w in afternoon.rain_windows)
        assert "15:30:0.6mm" in afternoon.rain_windows

    # hail_possible radar echo -> adds hail_risk flag; clean sky -> radar omitted in compact JSON
    respx.reset()
    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=_build_3day_lam_payload()))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    _mock_dpc_alerts(green_all=True)
    respx.get(DPC_RADAR_LAST_URL).mock(
        return_value=httpx.Response(200, json={"lastProducts": [{"time": 1796541000000}]})
    )
    respx.post(DPC_RADAR_DOWNLOAD_URL).mock(
        return_value=httpx.Response(200, json={"max_dbz": 56.0, "distance_km": 4.2})
    )
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    async with AsyncCache(":memory:") as cache:
        hail_res = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert "hail_risk" in hail_res.flags
        assert '"radar":{' in to_compact_json(hail_res)

    respx.post(DPC_RADAR_DOWNLOAD_URL).mock(
        return_value=httpx.Response(200, json={"max_dbz": None})
    )
    async with AsyncCache(":memory:") as cache:
        clear_res = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert clear_res.radar is None
        assert '"radar"' not in to_compact_json(clear_res)


@respx.mock
async def test_commute_planner_briefing_morning_to_afternoon_delta() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")

    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    _mock_dpc_alerts(green_all=True)
    lam_route = respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload(evening_rain=0.0))
    )

    async with AsyncCache(":memory:") as cache:
        morning = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=True,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 7, 15, tzinfo=ROME_TZ),
        )
        assert morning.notify is False
        assert morning.outbound.scores is not None
        assert morning.outbound.scores.bike.score >= 80
        assert len(to_compact_json(morning)) < 1200

        # Afternoon run: return leg forecast worsens with heavy evening rain -> triggers delta alert
        await cache.purge_expired(now=9e12)  # Clear cached morning LAM without touching briefing
        lam_route.mock(
            return_value=httpx.Response(200, json=_build_3day_lam_payload(evening_rain=3.0))
        )
        afternoon = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=True,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 16, 30, tzinfo=ROME_TZ),
        )
        assert afternoon.notify is True
        assert "return_score_drop" in afternoon.notify_reasons
        assert "new_return_rain" in afternoon.notify_reasons
        assert len(to_compact_json(afternoon)) < 1200


@respx.mock
async def test_commute_planner_afternoon_silent_when_return_dry_and_one_way() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")

    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    _mock_dpc_alerts(green_all=True)
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(
            200, json=_build_3day_lam_payload(morning_rain=2.0, evening_rain=0.0)
        )
    )

    async with AsyncCache(":memory:") as cache:
        morning = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=True,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 7, 15, tzinfo=ROME_TZ),
        )
        assert morning.notify is True

        # Afternoon run: return leg is dry and unchanged -> notify must be False
        afternoon = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=True,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 16, 30, tzinfo=ROME_TZ),
        )
        assert afternoon.notify is False
        assert afternoon.notify_reasons == []

        # One-way commute (route=None, return_at=None) -> return_leg is None
        one_way = await run_commute_planner(
            origin="monza",
            destination="milano_centro",
            depart_at="08:15",
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 7, 30, tzinfo=ROME_TZ),
        )
        assert one_way.return_leg is None


@respx.mock
async def test_commute_planner_evening_shifts_to_tomorrow_when_not_briefing() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")

    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    _mock_dpc_alerts(green_all=True)

    # Dec 6 is completely dry; Dec 7 morning (08:00) has heavy rain (4.0 mm)
    lam_payload = _build_3day_lam_payload("2026-12-06")
    for i, ts in enumerate(lam_payload["hourly"]["time"]):
        if ts.startswith("2026-12-07T08:"):
            lam_payload["hourly"]["precipitation_italia_meteo_arpae_icon_2i"][i] = 4.0
            lam_payload["hourly"]["precipitation_icon_d2"][i] = 4.0
            lam_payload["hourly"]["precipitation_meteofrance_arome_france_hd"][i] = 4.0
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=lam_payload))

    async with AsyncCache(":memory:") as cache:
        # Invoked at 21:00 on Dec 6 with briefing_mode=False -> shifts to Dec 7
        res = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=False,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 21, 0, tzinfo=ROME_TZ),
        )
        assert res.date == "2026-12-07"
        assert res.outbound.rain_mm is not None and res.outbound.rain_mm >= 3.5
        assert res.outbound.scores is not None
        assert res.outbound.scores.bike.score <= 50


@respx.mock
async def test_forecast_multi_3day_and_5day_budget() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 8, 0, tzinfo=ROME_TZ)

    respx.get(FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}).mock(
        return_value=httpx.Response(200, json=_build_ecmwf_payload(num_days=10))
    )
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload(divergent_day2=True))
    )
    _mock_dpc_alerts()

    async with AsyncCache(":memory:") as cache:
        f3 = await run_forecast_multi(
            "milano_centro", horizon_days=3, config=cfg, cache=cache, now=now
        )
        f3_json = to_compact_json(f3)
        assert len(f3.days) == 3
        assert len(f3.days[0].slots) == 3
        # Per-day confidence: Day 1 has no divergence, Day 2 diverges
        assert f3.days[0].confidence is None
        assert f3.days[1].confidence is not None and f3.days[1].confidence < 0.70
        assert len(f3_json) < 1200

        f5 = await run_forecast_multi(
            "milano_centro", horizon_days=5, config=cfg, cache=cache, now=now
        )
        assert len(f5.days) == 5
        assert f5.days[4].slots == []
        assert "dpc_alert" not in f5.days[4].flags
        assert len(to_compact_json(f5)) < 1200

        f10 = await run_forecast_multi(
            "milano_centro", horizon_days=10, config=cfg, cache=cache, now=now
        )
        assert len(f10.days) == 10
        assert f10.days[0].slots == []
        assert len(to_compact_json(f10)) <= 1200


@respx.mock
async def test_outing_compare_trekking_and_astronomy_profiles() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 9, 10, 0, tzinfo=ROME_TZ)

    respx.get(GEOCODING_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("open_meteo_geocode.json"))
    )
    respx.get(FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}).mock(
        return_value=httpx.Response(200, json=_build_ecmwf_payload("2026-12-09", num_days=5))
    )
    respx.get(FORECAST_URL, params__contains={"wind_speed_unit": "ms"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "latitude": 45.98,
                "longitude": 9.13,
                "timezone": "Europe/Rome",
                "hourly": {
                    "time": [
                        "2026-12-09T21:00",
                        "2026-12-09T22:00",
                        "2026-12-09T23:00",
                        "2026-12-10T21:00",
                        "2026-12-10T22:00",
                        "2026-12-10T23:00",
                    ],
                    "wind_speed_300hPa": [16.0, 17.0, 18.0, 15.0, 15.0, 16.0],
                    "wind_speed_500hPa": [9.0, 10.0, 10.0, 8.0, 8.0, 9.0],
                    "wind_speed_850hPa": [5.0, 5.0, 6.0, 4.0, 5.0, 5.0],
                    "wind_direction_500hPa": [280.0, 285.0, 285.0, 280.0, 280.0, 280.0],
                    "wind_direction_850hPa": [275.0, 280.0, 280.0, 275.0, 275.0, 275.0],
                },
            },
        )
    )
    lam_astro = _build_3day_lam_payload("2026-12-09", cloud_low=5.0)
    for i, ts in enumerate(lam_astro["hourly"]["time"]):
        if ts.startswith("2026-12-09T2") or ts.startswith("2026-12-10T0"):
            lam_astro["hourly"]["cloud_cover_low_italia_meteo_arpae_icon_2i"][i] = 85.0
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=lam_astro))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "latitude": 45.98,
                "longitude": 9.13,
                "timezone": "Europe/Rome",
                "hourly": {
                    "time": [
                        "2026-12-09T21:00",
                        "2026-12-09T22:00",
                        "2026-12-09T23:00",
                        "2026-12-10T21:00",
                        "2026-12-10T22:00",
                        "2026-12-10T23:00",
                    ],
                    "pm2_5": [12.0, 11.0, 10.0, 9.0, 9.0, 8.0],
                    "pm10": [18.0, 17.0, 16.0, 14.0, 14.0, 13.0],
                    "nitrogen_dioxide": [15.0, 14.0, 13.0, 11.0, 10.0, 10.0],
                    "ozone": [30.0, 32.0, 33.0, 34.0, 34.0, 35.0],
                    "aerosol_optical_depth": [0.08, 0.08, 0.07, 0.06, 0.06, 0.06],
                },
            },
        )
    )
    _mock_dpc_alerts(green_all=True, manifest_date="2026-12-09T10:00:00Z")

    async with AsyncCache(":memory:") as cache:
        trek = await run_outing_compare(
            ["prealpi_lago", "Bergamo"],
            "2026-12-09",
            "2026-12-10",
            profile="trekking",
            config=cfg,
            cache=cache,
            now=now,
        )
        assert len(trek.candidates) == 2
        assert trek.candidates[0].score is not None and trek.candidates[1].score is not None
        assert trek.candidates[0].score >= trek.candidates[1].score
        assert len(to_compact_json(trek)) < 1200

        astro = await run_outing_compare(
            ["prealpi_lago", "milano_centro"],
            "2026-12-09",
            "2026-12-10",
            profile="astronomy",
            config=cfg,
            cache=cache,
            now=now,
        )
        assert len(astro.candidates) == 2
        assert astro.candidates[0].best_window is not None
        assert astro.candidates[0].best_window.startswith("12-10 ")
        assert "cloud_eff_pct" in astro.candidates[0].metrics
        assert len(to_compact_json(astro)) < 1200


@respx.mock
async def test_nowcast_urban_arpa_recalculates_dew_point_and_skips_stale_precip() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    # Now is 10:30, while ARPA weather obs is 08:15 (>90m old) with precip=0.0 and temp=2.0, RH=95%
    now = datetime(2026, 12, 6, 10, 30, tzinfo=ROME_TZ)

    weather_obs = [
        {"idsensore": "1001", "data": "2026-12-06T08:15:00.000", "valore": "2.0"},
        {"idsensore": "1002", "data": "2026-12-06T08:15:00.000", "valore": "95.0"},
        {"idsensore": "1003", "data": "2026-12-06T08:15:00.000", "valore": "0.0"},
    ]
    weather_stations = _load_fixture("arpa_weather_stations.json") + [
        {
            "idsensore": "1003",
            "idstazione": "ST_NEAR",
            "nomestazione": "Milano Brera",
            "tipologia": "Precipitazione",
            "lat": "45.4720",
            "lng": "9.1880",
            "datastop": None,
        }
    ]
    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=weather_stations))
    respx.get(WEATHER_OBS_URL).mock(return_value=httpx.Response(200, json=weather_obs))
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(DPC_RADAR_LAST_URL).mock(side_effect=httpx.ConnectTimeout("down"))
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    _mock_dpc_alerts(green_all=True)

    # LAM predicts 2.0 mm rain at 10:00 -> stale ARPA 0.0 mm must NOT overwrite it
    lam_payload = _build_3day_lam_payload("2026-12-06")
    for i, ts in enumerate(lam_payload["hourly"]["time"]):
        if ts == "2026-12-06T10:00":
            lam_payload["hourly"]["precipitation_italia_meteo_arpae_icon_2i"][i] = 2.0
            lam_payload["hourly"]["precipitation_icon_d2"][i] = 2.0
            lam_payload["hourly"]["precipitation_meteofrance_arome_france_hd"][i] = 2.0
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=lam_payload))

    async with AsyncCache(":memory:") as cache:
        res = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert res.src == "arpa"
        assert res.temp_c == pytest.approx(2.0)
        assert res.scores is not None
        assert "rain" in res.scores.bike.penalties


@respx.mock
async def test_commute_planner_future_leg_uses_cams_hourly_pm25() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")

    # Current ARPA PM2.5 is clean (10.0), but future CAMS at 18:00 is high (46.0)
    respx.get(AIR_STATIONS_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("arpa_air_stations.json"))
    )
    respx.get(AIR_OBS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[{"idsensore": "5001", "data": "2026-12-06T07:00:00.000", "valore": "10.0"}],
        )
    )
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "latitude": 45.46,
                "longitude": 9.19,
                "timezone": "Europe/Rome",
                "hourly": {
                    "time": ["2026-12-06T08:00", "2026-12-06T18:00"],
                    "pm2_5": [12.0, 46.0],
                    "pm10": [20.0, 58.0],
                    "nitrogen_dioxide": [15.0, 30.0],
                    "ozone": [20.0, 15.0],
                    "aerosol_optical_depth": [0.10, 0.25],
                },
            },
        )
    )
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload("2026-12-06"))
    )
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        res = await run_commute_planner(
            route="commute_esempio",
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 7, 30, tzinfo=ROME_TZ),
        )
        assert res.outbound.pm25 == pytest.approx(10.0)
        assert res.return_leg is not None
        assert res.return_leg.pm25 == pytest.approx(46.0)
        assert "pm25_high" in res.return_leg.flags


@respx.mock
async def test_forecast_multi_day3_single_model_confidence() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 8, 0, tzinfo=ROME_TZ)

    lam_payload = _build_3day_lam_payload("2026-12-06")
    # Day 3 (indices 48..71): only ICON-2I has data; ICON-D2 and AROME are None
    for i in range(48, 72):
        lam_payload["hourly"]["temperature_2m_icon_d2"][i] = None
        lam_payload["hourly"]["precipitation_icon_d2"][i] = None
        lam_payload["hourly"]["wind_speed_10m_icon_d2"][i] = None
        lam_payload["hourly"]["temperature_2m_meteofrance_arome_france_hd"][i] = None
        lam_payload["hourly"]["precipitation_meteofrance_arome_france_hd"][i] = None
        lam_payload["hourly"]["wind_speed_10m_meteofrance_arome_france_hd"][i] = None

    respx.get(FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}).mock(
        return_value=httpx.Response(200, json=_build_ecmwf_payload("2026-12-06", num_days=3))
    )
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=lam_payload))
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        f3 = await run_forecast_multi(
            "milano_centro", horizon_days=3, config=cfg, cache=cache, now=now
        )
        assert len(f3.days) == 3
        assert f3.days[2].confidence is None or f3.days[2].confidence == pytest.approx(0.70)
        # Verify confidence=0.70 directly via _slice_model_points + blend_forecasts
        from po_valley_meteo.engine.blending import blend_forecasts
        from po_valley_meteo.server import _slice_model_points
        from po_valley_meteo.sources.open_meteo import fetch_short_range_lam

        lam = await fetch_short_range_lam(45.4642, 9.1900, forecast_days=3, cache=cache)
        d3_models = _slice_model_points(
            lam.models,
            datetime(2026, 12, 8, 0, 0, tzinfo=ROME_TZ),
            datetime(2026, 12, 8, 23, 59, tzinfo=ROME_TZ),
        )
        assert list(d3_models.keys()) == ["italia_meteo_arpae_icon_2i"]
        assert blend_forecasts(d3_models).confidence == pytest.approx(0.70)


@respx.mock
async def test_outing_compare_post_midnight_astro_and_multiday_outdoor() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 9, 10, 0, tzinfo=ROME_TZ)

    # Dec 9 night: clear only after midnight (01:00-04:00 of Dec 10); Dec 10 night is overcast
    lam_payload = _build_3day_lam_payload("2026-12-09", cloud_low=90.0)
    for i, ts in enumerate(lam_payload["hourly"]["time"]):
        if ts in ("2026-12-10T01:00", "2026-12-10T02:00", "2026-12-10T03:00"):
            lam_payload["hourly"]["cloud_cover_low_italia_meteo_arpae_icon_2i"][i] = 0.0
        # Dec 9 daytime rainy, Dec 10 daytime dry (except 12:00) for outdoor day-by-day check
        if ts.startswith("2026-12-09T1"):
            lam_payload["hourly"]["precipitation_italia_meteo_arpae_icon_2i"][i] = 3.0
            lam_payload["hourly"]["precipitation_icon_d2"][i] = 3.0
            lam_payload["hourly"]["precipitation_meteofrance_arome_france_hd"][i] = 3.0

    respx.get(FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}).mock(
        return_value=httpx.Response(200, json=_build_ecmwf_payload("2026-12-09", num_days=5))
    )
    respx.get(FORECAST_URL, params__contains={"wind_speed_unit": "ms"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "latitude": 45.98,
                "longitude": 9.13,
                "timezone": "Europe/Rome",
                "hourly": {
                    "time": ["2026-12-10T01:00", "2026-12-10T02:00", "2026-12-10T03:00"],
                    "wind_speed_300hPa": [15.0, 15.0, 15.0],
                    "wind_speed_500hPa": [8.0, 8.0, 8.0],
                    "wind_speed_850hPa": [5.0, 5.0, 5.0],
                },
            },
        )
    )
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=lam_payload))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    _mock_dpc_alerts(green_all=True, manifest_date="2026-12-09T10:00:00Z")

    async with AsyncCache(":memory:") as cache:
        astro = await run_outing_compare(
            ["prealpi_lago"],
            "2026-12-09",
            "2026-12-10",
            profile="astronomy",
            config=cfg,
            cache=cache,
            now=now,
        )
        assert astro.candidates[0].best_window == "12-10 01:00-04:00"

        trek = await run_outing_compare(
            ["prealpi_lago"],
            "2026-12-09",
            "2026-12-10",
            profile="trekking",
            config=cfg,
            cache=cache,
            now=now,
        )
        assert trek.candidates[0].best_window == "12-10 09:00-18:00"


@respx.mock
async def test_nowcast_urban_metar_fog_and_freezing_fog() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 22, 30, tzinfo=ROME_TZ)

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(DPC_RADAR_LAST_URL).mock(side_effect=httpx.ConnectTimeout("down"))
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload("2026-12-06"))
    )
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(METAR_API_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "icaoId": "LIML",
                    "reportTime": "2026-12-06T21:20:00.000Z",
                    "visib": "6+",
                    "wxString": "FZFG",
                    "rawOb": "METAR LIML 062120Z 00000KT 0500 FZFG M01/M01 Q1022",
                }
            ],
        )
    )
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        res = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert "fog_risk" in res.flags
        assert "black_ice" in res.flags
        assert res.scores is not None
        assert res.scores.bike.score <= 20


@respx.mock
async def test_nowcast_urban_dpc_unavailable_sets_unknown_without_alert_flag() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 10, 0, tzinfo=ROME_TZ)

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(DPC_RADAR_LAST_URL).mock(side_effect=httpx.ConnectTimeout("down"))
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload("2026-12-06"))
    )
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    respx.get(DPC_ROOT_TREE_URL).mock(return_value=httpx.Response(503))

    async with AsyncCache(":memory:") as cache:
        res = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert res.alerts_dpc == "unknown"
        assert "dpc_alert" not in res.flags


@respx.mock
async def test_fail_closed_all_sources_down_nowcast_and_commute() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 7, 15, tzinfo=ROME_TZ)

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(DPC_RADAR_LAST_URL).mock(return_value=httpx.Response(503))
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(return_value=httpx.Response(503))
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(503))
    respx.get(DPC_ROOT_TREE_URL).mock(return_value=httpx.Response(503))

    async with AsyncCache(":memory:") as cache:
        nc = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert nc.status == "unavailable"
        assert nc.scores is None

        cm = await run_commute_planner(
            route="commute_esempio", briefing_mode=True, config=cfg, cache=cache, now=now
        )
        assert cm.status == "unavailable"
        assert cm.recommended_mode is None
        assert cm.notify is True
        assert cm.notify_reasons == ["data_unavailable"]
        outage_snap = await cache.get_briefing("commute_esempio", "2026-12-06", slot="morning")
        assert outage_snap is not None
        assert outage_snap.outbound_bike_score is None
        assert outage_snap.notified is True

        # Retry during ongoing outage is deduplicated on same slot
        cm_retry = await run_commute_planner(
            route="commute_esempio", briefing_mode=True, config=cfg, cache=cache, now=now
        )
        assert cm_retry.notify is False


@respx.mock
async def test_nowcast_dry_after_rain_6h_earlier() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 10, 15, tzinfo=ROME_TZ)

    lam_payload = _build_3day_lam_payload("2026-12-06")
    for i, ts in enumerate(lam_payload["hourly"]["time"]):
        if ts == "2026-12-06T04:00":
            lam_payload["hourly"]["precipitation_italia_meteo_arpae_icon_2i"][i] = 5.0
            lam_payload["hourly"]["precipitation_icon_d2"][i] = 5.0
            lam_payload["hourly"]["precipitation_meteofrance_arome_france_hd"][i] = 5.0
    # Zero out morning 15-min rain slots so 10:15 is completely dry
    lam_payload["minutely_15"]["precipitation"] = [0.0] * len(lam_payload["minutely_15"]["time"])

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(DPC_RADAR_LAST_URL).mock(return_value=httpx.Response(503))
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=lam_payload))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        res = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert res.status == "ok"
        assert res.scores is not None
        assert "rain" not in res.scores.bike.penalties
        assert "heavy rain" not in res.scores.bike.penalties


@respx.mock
async def test_commute_briefing_outbound_fog_does_not_mask_return_fog_and_deduplicates() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")

    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    _mock_dpc_alerts(green_all=True)

    lam_morning = _build_3day_lam_payload("2026-12-06", evening_rain=0.0)
    # Fog only on outbound 08:00; return 18:00 is clear (dew spread > 3)
    for i, ts in enumerate(lam_morning["hourly"]["time"]):
        if ts.startswith("2026-12-06T08:") or ts.startswith("2026-12-06T09:"):
            lam_morning["hourly"]["dew_point_2m_italia_meteo_arpae_icon_2i"][i] = 1.5
            lam_morning["hourly"]["relative_humidity_2m_italia_meteo_arpae_icon_2i"][i] = 96.0
            for m in (
                "italia_meteo_arpae_icon_2i",
                "icon_d2",
                "meteofrance_arome_france_hd",
            ):
                lam_morning["hourly"][f"temperature_2m_{m}"][i] = 2.0
                lam_morning["hourly"][f"wind_speed_10m_{m}"][i] = 4.0

    lam_route = respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=lam_morning))

    async with AsyncCache(":memory:") as cache:
        morning = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=True,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 7, 15, tzinfo=ROME_TZ),
        )
        assert morning.notify is True
        assert "fog_risk" in morning.outbound.flags
        assert "fog_risk" not in morning.return_leg.flags  # type: ignore[union-attr]

        # Afternoon: return leg develops fog_risk -> MUST notify even though outbound had fog_risk
        await cache.purge_expired(now=9e12)
        lam_afternoon = _build_3day_lam_payload("2026-12-06", evening_rain=0.0)
        for i, ts in enumerate(lam_afternoon["hourly"]["time"]):
            if ts.startswith("2026-12-06T18:") or ts.startswith("2026-12-06T19:"):
                lam_afternoon["hourly"]["dew_point_2m_italia_meteo_arpae_icon_2i"][i] = 1.5
                lam_afternoon["hourly"]["relative_humidity_2m_italia_meteo_arpae_icon_2i"][i] = 96.0
                for m in (
                    "italia_meteo_arpae_icon_2i",
                    "icon_d2",
                    "meteofrance_arome_france_hd",
                ):
                    lam_afternoon["hourly"][f"temperature_2m_{m}"][i] = 2.0
                    lam_afternoon["hourly"][f"wind_speed_10m_{m}"][i] = 4.0
        lam_route.mock(return_value=httpx.Response(200, json=lam_afternoon))

        afternoon = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=True,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 16, 30, tzinfo=ROME_TZ),
        )
        assert afternoon.notify is True
        assert "fog_risk" in afternoon.notify_reasons

        # Re-run afternoon slot with no worsening -> deduplicated (notify=False)
        rerun = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=True,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 16, 45, tzinfo=ROME_TZ),
        )
        assert rerun.notify is False


async def test_dst_spring_rejected_and_autumn_disambiguated() -> None:
    from datetime import UTC as DT_UTC

    from po_valley_meteo.server import _parse_iso_utc, _parse_time_on_date

    # Spring gap: 2026-03-29 02:30 does not exist in Europe/Rome
    with pytest.raises(ValueError, match="DST|inesistente"):
        _parse_time_on_date("2026-03-29T02:30", date(2026, 3, 29))

    # Autumn fold: ambiguous 02:00 without offset rejected under strict_dst;
    # explicit offsets and sequential model disambiguation both resolve CEST -> CET
    with pytest.raises(ValueError, match="ambiguo"):
        _parse_iso_utc("2026-10-25T02:00", strict_dst=True)
    first_explicit = _parse_iso_utc("2026-10-25T02:00+02:00", strict_dst=True)
    second_explicit = _parse_iso_utc("2026-10-25T02:00+01:00", strict_dst=True)
    first = _parse_iso_utc("2026-10-25T02:00")
    second = _parse_iso_utc("2026-10-25T02:00", prev_utc=first)
    assert first_explicit == first == datetime(2026, 10, 25, 0, 0, tzinfo=DT_UTC)
    assert second_explicit == second == datetime(2026, 10, 25, 1, 0, tzinfo=DT_UTC)


@respx.mock
async def test_outing_compare_multinight_gt_3_and_lam_ecmwf_merge() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 10, 0, tzinfo=ROME_TZ)

    # LAM covers Dec 6-8 (cloudy 90%); ECMWF hourly covers Dec 6-10 with night 5 clear
    lam_payload = _build_3day_lam_payload("2026-12-06", cloud_low=90.0)
    ecmwf_payload = _build_ecmwf_payload("2026-12-06", num_days=7)
    ec_times: list[str] = []
    ec_clouds: list[float] = []
    ec_temp: list[float] = []
    ec_dew: list[float] = []
    ec_rh: list[float] = []
    ec_precip: list[float] = []
    ec_wind: list[float] = []
    for day_off in range(6):
        d = date(2026, 12, 6) + timedelta(days=day_off)
        for hr in range(24):
            ts = f"{d.isoformat()}T{hr:02d}:00"
            ec_times.append(ts)
            # Clear sky strictly on night of Dec 10 -> Dec 11
            is_clear_n5 = (d == date(2026, 12, 10) and hr >= 20) or (
                d == date(2026, 12, 11) and hr <= 5
            )
            ec_clouds.append(0.0 if is_clear_n5 else 90.0)
            ec_temp.append(6.0)
            ec_dew.append(1.0)
            ec_rh.append(60.0)
            ec_precip.append(0.0)
            ec_wind.append(6.0)
    ecmwf_payload["hourly"] = {
        "time": ec_times,
        "temperature_2m": ec_temp,
        "dew_point_2m": ec_dew,
        "relative_humidity_2m": ec_rh,
        "precipitation": ec_precip,
        "wind_speed_10m": ec_wind,
        "cloud_cover": ec_clouds,
    }

    respx.get(FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}).mock(
        return_value=httpx.Response(200, json=ecmwf_payload)
    )
    respx.get(FORECAST_URL, params__contains={"wind_speed_unit": "ms"}).mock(
        return_value=httpx.Response(200, json={"hourly": {"time": []}})
    )
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=lam_payload))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        res = await run_outing_compare(
            ["prealpi_lago"],
            "2026-12-06",
            "2026-12-10",
            profile="astronomy",
            config=cfg,
            cache=cache,
            now=now,
        )
        cand = res.candidates[0]
        assert cand.status == "ok"
        assert cand.score is not None and cand.score >= 85
        assert cand.best_window is not None and cand.best_window.startswith("12-10 ")


def test_formatter_budget_guard_under_1200_chars() -> None:
    from po_valley_meteo.models import (
        ForecastDaySummary,
        ForecastOutput,
        ForecastSlotSummary,
    )

    verbose_days = [
        ForecastDaySummary(
            date=f"2026-12-0{d}",
            t_min_c=1.0,
            t_max_c=9.0,
            rain_mm=5.2,
            rain_prob_pct=80,
            flags=["fog_risk", "black_ice", "pm25_high"],
            confidence=0.62,
            models_count=2,
            slots=[
                ForecastSlotSummary(
                    slot=slot_name,
                    temp_c=4.0,
                    rain_mm=2.1,
                    wind_kmh=22.0,
                    flags=["fog_risk", "black_ice", "pm25_high", "dpc_alert"],
                )
                for slot_name in ("morning", "afternoon", "evening")
            ],
        )
        for d in range(1, 6)
    ]
    out = ForecastOutput(
        location="milano_centro",
        horizon_days=5,
        status="ok",
        days=verbose_days,
        alerts_dpc="yellow",
        divergence_note="Models diverge strongly on convective rain and minimum temperatures",
    )
    compact = to_compact_json(out)
    assert len(compact) <= 1200
    assert '"status":"ok"' in compact
    assert '"date":"2026-12-01"' in compact
    assert '"truncated":true' in compact

    short_out = ForecastOutput(
        location="milano_centro",
        horizon_days=1,
        status="ok",
        days=verbose_days[:1],
    )
    assert '"truncated"' not in to_compact_json(short_out)


@respx.mock
async def test_commute_planner_preferred_mode_car_distance_and_briefing_thresholds() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    cfg.routes["commute_esempio"] = cfg.routes["commute_esempio"].model_copy(
        update={"preferred_mode": "car"}
    )

    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    cams = _load_fixture("cams_air_quality.json")
    cams["hourly"]["pm2_5"] = [55.0] * len(cams["hourly"]["time"])
    respx.get(AIR_QUALITY_URL).mock(return_value=httpx.Response(200, json=cams))
    _mock_dpc_alerts(green_all=True)

    # Cold (2.5C), high PM2.5 (55), dry (0.0mm), clear (no fog/ice) on ~15km route
    lam_cold_pm25 = _build_3day_lam_payload("2026-12-06", evening_rain=0.0)
    for i, ts in enumerate(lam_cold_pm25["hourly"]["time"]):
        if ts.startswith("2026-12-06T08:") or ts.startswith("2026-12-06T18:"):
            lam_cold_pm25["hourly"]["dew_point_2m_italia_meteo_arpae_icon_2i"][i] = -3.0
            for m in (
                "italia_meteo_arpae_icon_2i",
                "icon_d2",
                "meteofrance_arome_france_hd",
            ):
                lam_cold_pm25["hourly"][f"temperature_2m_{m}"][i] = 2.5

    lam_route = respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=lam_cold_pm25)
    )

    async with AsyncCache(":memory:") as cache:
        res_clean = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=True,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 7, 15, tzinfo=ROME_TZ),
        )
        assert res_clean.recommended_mode == "car"
        assert res_clean.notify is False
        assert "bike_below_65" not in res_clean.notify_reasons
        assert "pm25_above_threshold" not in res_clean.notify_reasons

    # Add fog_risk -> triggers notify=True on car route while keeping recommended_mode="car"
    lam_fog = _build_3day_lam_payload("2026-12-06", evening_rain=0.0)
    for i, ts in enumerate(lam_fog["hourly"]["time"]):
        if ts.startswith("2026-12-06T08:") or ts.startswith("2026-12-06T09:"):
            lam_fog["hourly"]["dew_point_2m_italia_meteo_arpae_icon_2i"][i] = 2.0
            for m in (
                "italia_meteo_arpae_icon_2i",
                "icon_d2",
                "meteofrance_arome_france_hd",
            ):
                lam_fog["hourly"][f"temperature_2m_{m}"][i] = 2.5
                lam_fog["hourly"][f"wind_speed_10m_{m}"][i] = 4.0
    lam_route.mock(return_value=httpx.Response(200, json=lam_fog))

    async with AsyncCache(":memory:") as cache:
        res_fog = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=True,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 7, 15, tzinfo=ROME_TZ),
        )
        assert res_fog.recommended_mode == "car"
        assert res_fog.notify is True
        assert "fog_risk" in res_fog.notify_reasons


@respx.mock
async def test_commute_concurrent_briefing_and_independent_afternoon_return() -> None:
    import asyncio

    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")

    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    _mock_dpc_alerts(green_all=True)

    lam_rain = _build_3day_lam_payload("2026-12-06", morning_rain=2.5, evening_rain=0.0)
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=lam_rain))

    # 5 concurrent morning briefings -> atomic lock lets ONLY 1 notify
    async with AsyncCache(":memory:") as cache:
        now_am = datetime(2026, 12, 6, 7, 15, tzinfo=ROME_TZ)
        calls = await asyncio.gather(
            *[
                run_commute_planner(
                    route="commute_esempio", briefing_mode=True, config=cfg, cache=cache, now=now_am
                )
                for _ in range(5)
            ]
        )
        notified_count = sum(1 for c in calls if c.notify is True)
        assert notified_count == 1

    # Afternoon: outbound LAM missing (unavailable), return LAM has 10mm rain -> must notify!
    respx.reset()
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    _mock_dpc_alerts(green_all=True)
    # Outbound (monza lat ~45.58) fails 503; return (milano_centro lat ~45.46) has 10mm at 18:00
    respx.get(FORECAST_URL, params__contains={"latitude": "45.5845"}).mock(
        return_value=httpx.Response(503)
    )
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(
            200, json=_build_3day_lam_payload("2026-12-06", evening_rain=10.0)
        )
    )
    async with AsyncCache(":memory:") as cache:
        ret_only = await run_commute_planner(
            route="commute_esempio",
            briefing_mode=True,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 16, 30, tzinfo=ROME_TZ),
        )
        assert ret_only.notify is True
        assert "rain_above_threshold" in ret_only.notify_reasons


@respx.mock
async def test_commute_overnight_rollover_before_now_and_7day_hard_cap() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    _mock_dpc_alerts(green_all=True)
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=_build_3day_lam_payload()))

    # Depart 22:00, return 02:30 (next day), evaluated at 23:00 -> stays on Dec 6 (not Dec 7!)
    async with AsyncCache(":memory:") as cache:
        overnight = await run_commute_planner(
            origin="monza",
            destination="milano_centro",
            depart_at="22:00",
            return_at="02:30",
            briefing_mode=False,
            config=cfg,
            cache=cache,
            now=datetime(2026, 12, 6, 23, 0, tzinfo=ROME_TZ),
        )
        assert overnight.date == "2026-12-06"
        assert overnight.return_leg is not None
        assert overnight.return_leg.window == "02:30"

    # Worst-case 7-day multi-flag forecast strictly <= 1200 chars preserving critical keys
    from po_valley_meteo.models import ForecastDaySummary, ForecastOutput, ForecastSlotSummary

    f7 = ForecastOutput(
        location="milano_centro",
        horizon_days=7,
        status="ok",
        alerts_dpc="orange",
        divergence_note="Modelli fortemente divergenti su precipitazioni e venti forti in pianura",
        days=[
            ForecastDaySummary(
                date=f"2026-12-0{d}",
                t_min_c=0.5,
                t_max_c=8.5,
                rain_mm=12.3,
                rain_prob_pct=90,
                confidence=0.55,
                models_count=2,
                flags=["fog_risk", "black_ice", "pm25_high", "dpc_alert"],
                slots=[
                    ForecastSlotSummary(
                        slot=s,
                        temp_c=3.2,
                        rain_mm=4.1,
                        wind_kmh=25.0,
                        flags=["fog_risk", "black_ice", "snow_risk", "pm25_high"],
                    )
                    for s in ("morning", "afternoon", "evening")
                ],
            )
            for d in range(1, 8)
        ],
    )
    js = to_compact_json(f7)
    assert len(js) <= 1200
    assert '"status":"ok"' in js
    assert '"alerts_dpc":"orange"' in js


async def test_mcp_tool_schemas_hide_context_parameter() -> None:
    tools = await mcp.list_tools()
    assert len(tools) == 4
    for t in tools:
        props = t.parameters.get("properties", {})
        assert "ctx" not in props


@respx.mock
async def test_nowcast_uses_arpa_gusts_and_multiday_dpc_alerts_and_token_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")

    stations = [
        {
            "idsensore": "1001",
            "idstazione": "ST_MI",
            "nomestazione": "Milano",
            "tipologia": "Temperatura",
            "lat": "45.4642",
            "lng": "9.1900",
            "datastop": None,
        },
        {
            "idsensore": "1004",
            "idstazione": "ST_MI",
            "nomestazione": "Milano",
            "tipologia": "Velocita Vento",
            "lat": "45.4642",
            "lng": "9.1900",
            "datastop": None,
        },
    ]
    obs_rows = [
        {
            "idsensore": "1001",
            "data": "2026-12-06T08:00:00.000",
            "valore": "12.0",
            "stato": "VA",
            "idoperatore": "1",
        },
        {
            "idsensore": "1004",
            "data": "2026-12-06T08:00:00.000",
            "valore": "3.0",
            "stato": "VA",
            "idoperatore": "1",
        },
        {
            "idsensore": "1004",
            "data": "2026-12-06T08:00:00.000",
            "valore": "11.0",  # 39.6 km/h gust (>35 critical for bike!)
            "stato": "VA",
            "idoperatore": "3",
        },
    ]

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=stations))
    respx.get(WEATHER_OBS_URL).mock(return_value=httpx.Response(200, json=obs_rows))
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(DPC_RADAR_LAST_URL).mock(return_value=httpx.Response(503))
    respx.get(METAR_API_URL).mock(return_value=httpx.Response(200, json=[]))
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload("2026-12-06"))
    )

    # Green today, orange tomorrow + expired GITHUB_TOKEN
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_expired")
    manifest = _load_fixture("dpc_alerts_manifest.json")
    manifest["date"] = "2026-12-06T13:43:59.016Z"
    topo_today = _load_fixture("dpc_alerts_topo.json")
    for geom in topo_today["objects"]["20261206_1500_today"]["geometries"]:
        p = geom["properties"]
        p["Per rischio idrogeologico"] = "Assenza di fenomeni significativi prevedibili"
        p["Per rischio idraulico"] = "Assenza di fenomeni significativi prevedibili"
        p["Per rischio temporali"] = "Assenza di fenomeni significativi prevedibili"
        p["Rappresentata nella mappa"] = "Assenza di fenomeni significativi prevedibili"

    topo_tomorrow = _load_fixture("dpc_alerts_topo.json")
    for geom in topo_tomorrow["objects"]["20261206_1500_today"]["geometries"]:
        if geom["properties"].get("Nome zona") == "Nodo Idraulico di Milano":
            geom["properties"]["Per rischio temporali"] = "Criticità moderata (Arancione)"

    respx.get(DPC_ROOT_TREE_URL).mock(
        side_effect=[
            httpx.Response(401),
            httpx.Response(200, json={"tree": [{"path": "files", "sha": "files_sha"}]}),
        ]
    )
    respx.get(f"{DPC_TREE_BASE_URL}/files_sha").mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "20261206_1500.json"}]})
    )
    respx.get(f"{DPC_RAW_FILES_BASE}/20261206_1500.json").mock(
        return_value=httpx.Response(200, json=manifest)
    )
    respx.get(manifest["today"]["topo_json"]).mock(
        return_value=httpx.Response(200, json=topo_today)
    )
    respx.get(manifest["tomorrow"]["topo_json"]).mock(
        return_value=httpx.Response(200, json=topo_tomorrow)
    )

    now = datetime(2026, 12, 6, 8, 20, tzinfo=ROME_TZ)
    async with AsyncCache(":memory:") as cache:
        nc = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert nc.scores is not None
        assert "critical wind gusts" in nc.scores.bike.penalties
        assert nc.github_token_expired is True

        # forecast_multi checks tomorrow too -> orange alert
        respx.get(FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}).mock(
            return_value=httpx.Response(200, json=_build_ecmwf_payload("2026-12-06", 3))
        )
        fc = await run_forecast_multi(
            "milano_centro", horizon_days=3, config=cfg, cache=cache, now=now
        )
        assert fc.alerts_dpc == "orange"
        assert fc.github_token_expired is True

        # outing_compare spanning today+tomorrow sees tomorrow's orange alert
        oc = await run_outing_compare(
            ["milano_centro"],
            "2026-12-06",
            "2026-12-07",
            profile="city",
            config=cfg,
            cache=cache,
            now=now,
        )
        assert oc.candidates[0].alerts_dpc == "orange"
        assert oc.github_token_expired is True


async def test_server_runtime_lifespan_reuse_and_config_hot_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import os
    import time

    from po_valley_meteo.server import _ServerRuntime

    db1 = tmp_path / "c1.db"
    db2 = tmp_path / "c2.db"
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        f'default_location: "milano_centro"\ncache:\n  db_path: "{db1.as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("PO_VALLEY_CONFIG", str(cfg_file))

    rt = _ServerRuntime()
    await rt.startup()
    try:
        cfg_a, cache_a, client_a = await rt.get_deps()
        cfg_b, cache_b, client_b = await rt.get_deps()
        assert cache_a is cache_b
        assert client_a is client_b
        assert cfg_a.default_location == "milano_centro"

        # Malformed YAML -> logs warning and keeps last valid config
        cfg_file.write_text("default_location: [unclosed\n", encoding="utf-8")
        future_bad = time.time() + 2.0
        os.utime(cfg_file, (future_bad, future_bad))
        with caplog.at_level("WARNING"):
            cfg_kept, cache_kept, _ = await rt.get_deps()
        assert cfg_kept.default_location == "milano_centro"
        assert cache_kept is cache_a
        assert any("reload" in rec.message.lower() for rec in caplog.records)

        # Update config mtime and db_path -> hot-reloads config and swaps cache cleanly
        cfg_file.write_text(
            f'default_location: "monza"\ncache:\n  db_path: "{db2.as_posix()}"\n',
            encoding="utf-8",
        )
        future_t = time.time() + 5.0
        os.utime(cfg_file, (future_t, future_t))
        cfg_c, cache_c, client_c = await rt.get_deps()
        assert cfg_c.default_location == "monza"
        assert cache_c is not cache_a
        assert client_c is client_a
    finally:
        await rt.shutdown()


@respx.mock
async def test_nowcast_uses_metar_ground_fallback_when_arpa_unavailable() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 8, 20, tzinfo=ROME_TZ)

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(DPC_RADAR_LAST_URL).mock(return_value=httpx.Response(503))
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload("2026-12-06"))
    )
    respx.get(METAR_API_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "icaoId": "LIML",
                    "obsTime": int(now.timestamp()) - 12 * 60,
                    "temp": 1.0,
                    "dewp": 1.0,
                    "wspd": 2,
                    "wdir": 350,
                    "visib": "6+",
                    "rawOb": "METAR LIML 060720Z 35002KT 9999 01/01 Q1025",
                }
            ],
        )
    )
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        nc = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert nc.status == "ok"
        assert nc.src == "metar"
        assert nc.temp_c == pytest.approx(1.0)
        assert nc.rh_pct == pytest.approx(100.0)
        assert nc.wind_kmh == pytest.approx(3.7)
        assert "fog_risk" in nc.flags


@respx.mock
async def test_forecast_skips_1h_lam_stub_and_worst_alert_prefers_green_over_unknown() -> None:
    from po_valley_meteo.models import DpcAlert
    from po_valley_meteo.server import _worst_alert

    best = _worst_alert(
        [
            DpcAlert(zone="IM-09", date="2026-12-06", level="green", status="ok"),
            DpcAlert(zone="IM-09", date="2026-12-07", level="unknown", status="unknown"),
        ]
    )
    assert best is not None
    assert best.level == "green"

    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 0, 30, tzinfo=ROME_TZ)

    # LAM payload has 48h + only 1 hour (00:00) on day 3 (2026-12-08) -> must fall back to ECMWF!
    lam_stub = _build_3day_lam_payload("2026-12-06")
    for k, arr in list(lam_stub["hourly"].items()):
        lam_stub["hourly"][k] = arr[:49]

    respx.get(FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}).mock(
        return_value=httpx.Response(200, json=_build_ecmwf_payload("2026-12-06", num_days=5))
    )
    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=lam_stub))
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        fc = await run_forecast_multi(
            "milano_centro", horizon_days=3, config=cfg, cache=cache, now=now
        )
        assert len(fc.days) == 3
        assert fc.days[2].date == "2026-12-08"
        assert fc.days[2].t_min_c == pytest.approx(2.8)
        assert fc.days[2].t_max_c == pytest.approx(10.2)

        # Outing > today+1 skips DPC alerts -> alerts_dpc is None (never "unknown")
        oc = await run_outing_compare(
            ["milano_centro"],
            "2026-12-10",
            "2026-12-10",
            profile="city",
            config=cfg,
            cache=cache,
            now=now,
        )
        assert oc.candidates[0].alerts_dpc is None


@respx.mock
async def test_nowcast_prefers_fresh_metar_over_stale_arpa_gt_90m() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    # 12:00 CET (11:00 UTC) -> ARPA at 09:30 CET is 150m old; METAR 15m old should win
    now = datetime(2026, 12, 6, 12, 0, tzinfo=ROME_TZ)

    arpa_obs = respx.get(WEATHER_OBS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "idsensore": "1",
                    "data": "2026-12-06T09:30:00.000",
                    "valore": "3.0",
                    "stato": "VA",
                    "idoperatore": "1",
                }
            ],
        )
    )
    respx.get(WEATHER_STATIONS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "idsensore": "1",
                    "idstazione": "100",
                    "nomestazione": "Milano Stazione",
                    "tipologia": "Temperatura",
                    "lat": "45.4642",
                    "lng": "9.1900",
                }
            ],
        )
    )
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    respx.get(DPC_RADAR_LAST_URL).mock(return_value=httpx.Response(503))
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload("2026-12-06"))
    )
    respx.get(METAR_API_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "icaoId": "LIML",
                    "obsTime": int(now.timestamp()) - 15 * 60,
                    "temp": 6.5,
                    "dewp": 2.0,
                    "wspd": 4,
                    "wdir": 180,
                    "visib": "6+",
                    "rawOb": "METAR LIML 061045Z 18004KT 9999 06/02 Q1022",
                }
            ],
        )
    )
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        nc_metar = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert nc_metar.src == "metar"
        assert nc_metar.temp_c == pytest.approx(6.5)

        # Fresh ARPA (30m old) still wins over METAR (15m old)
        await cache.purge_expired(now=9e12)
        arpa_obs.mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "idsensore": "1",
                        "data": "2026-12-06T11:30:00.000",
                        "valore": "5.2",
                        "stato": "VA",
                        "idoperatore": "1",
                    }
                ],
            )
        )
        nc_arpa = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert nc_arpa.src == "arpa"
        assert nc_arpa.temp_c == pytest.approx(5.2)


@respx.mock
async def test_forecast_dpc_partial_coverage_when_tomorrow_missing() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 8, 0, tzinfo=ROME_TZ)

    manifest = _load_fixture("dpc_alerts_manifest.json")
    manifest["date"] = "2026-12-06T06:30:00.000Z"
    topo = _load_fixture("dpc_alerts_topo.json")
    obj = topo["objects"]["20261206_1500_today"]
    for geom in obj["geometries"]:
        props = geom["properties"]
        props["Per rischio idrogeologico"] = "Assenza di fenomeni significativi prevedibili"
        props["Per rischio idraulico"] = "Assenza di fenomeni significativi prevedibili"
        props["Per rischio temporali"] = "Assenza di fenomeni significativi prevedibili"
        props["Rappresentata nella mappa"] = "Assenza di fenomeni significativi prevedibili"

    respx.get(DPC_ROOT_TREE_URL).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "files", "sha": "files_sha"}]})
    )
    respx.get(f"{DPC_TREE_BASE_URL}/files_sha").mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "20261206_1500.json"}]})
    )
    respx.get(f"{DPC_RAW_FILES_BASE}/20261206_1500.json").mock(
        return_value=httpx.Response(200, json=manifest)
    )
    respx.get(manifest["today"]["topo_json"]).mock(return_value=httpx.Response(200, json=topo))
    respx.get(manifest["tomorrow"]["topo_json"]).mock(return_value=httpx.Response(404))
    respx.get(FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}).mock(
        return_value=httpx.Response(200, json=_build_ecmwf_payload("2026-12-06", num_days=5))
    )
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload("2026-12-06"))
    )

    async with AsyncCache(":memory:") as cache:
        fc = await run_forecast_multi(
            "milano_centro", horizon_days=3, config=cfg, cache=cache, now=now
        )
        assert fc.alerts_dpc is None
        assert fc.alerts_dpc_coverage == "partial"


def _build_global_multimodel_payload(
    start_date: str = "2026-12-06",
    num_days: int = 10,
    *,
    diverge_day_idx: int | None = None,
    diverge_late_day_idx: int | None = None,
    icon_cutoff_days: int = 8,
    diverge_hourly: bool = False,
) -> dict[str, Any]:
    base = datetime.fromisoformat(f"{start_date}T00:00").replace(tzinfo=ROME_TZ)
    days = [(base + timedelta(days=d)).strftime("%Y-%m-%d") for d in range(num_days)]
    hourly_times = [
        (base + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(num_days * 24)
    ]

    daily: dict[str, Any] = {"time": days}
    hourly: dict[str, Any] = {"time": hourly_times}
    for m_idx, model in enumerate(LONG_RANGE_MODELS):
        t_min: list[float | None] = []
        t_max: list[float | None] = []
        p_sum: list[float | None] = []
        p_prob: list[float | None] = []
        w_max: list[float | None] = []
        g_max: list[float | None] = []
        w_code: list[int | None] = []
        for i in range(num_days):
            if model == "icon_global" and i >= icon_cutoff_days:
                t_min.append(None)
                t_max.append(None)
                p_sum.append(None)
                p_prob.append(None)
                w_max.append(None)
                g_max.append(None)
                w_code.append(None)
                continue
            if (diverge_day_idx is not None and i == diverge_day_idx) or (
                diverge_late_day_idx is not None and i == diverge_late_day_idx
            ):
                if model == "ecmwf_ifs025":
                    t_min.append(0.5)
                    t_max.append(3.0)
                    p_sum.append(18.0)
                    p_prob.append(85.0)
                    w_code.append(75)
                elif model == "ecmwf_aifs025_single":
                    t_min.append(2.2)
                    t_max.append(6.0)
                    p_sum.append(0.8)
                    p_prob.append(30.0)
                    w_code.append(51)
                elif model == "icon_global":
                    t_min.append(2.0)
                    t_max.append(5.5)
                    p_sum.append(2.0)
                    p_prob.append(35.0)
                    w_code.append(61)
                else:
                    t_min.append(3.5)
                    t_max.append(7.5)
                    p_sum.append(0.0)
                    p_prob.append(10.0)
                    w_code.append(2)
            else:
                t_min.append(2.0 + m_idx * 0.1)
                t_max.append(8.0 + m_idx * 0.1)
                p_sum.append(0.2)
                p_prob.append(20.0)
                w_code.append(2)
            w_max.append(10.0)
            g_max.append(None if model == "ecmwf_aifs025_single" else 18.0)
        daily[f"temperature_2m_min_{model}"] = t_min
        daily[f"temperature_2m_max_{model}"] = t_max
        daily[f"precipitation_sum_{model}"] = p_sum
        daily[f"precipitation_probability_max_{model}"] = p_prob
        daily[f"wind_speed_10m_max_{model}"] = w_max
        daily[f"wind_gusts_10m_max_{model}"] = g_max
        daily[f"weather_code_{model}"] = w_code

        h_temp = [8.0 + m_idx * 0.1] * len(hourly_times)
        h_precip = [0.0] * len(hourly_times)
        h_cloud = [20.0] * len(hourly_times)
        if diverge_hourly and model == "gfs_global":
            h_temp = [12.5] * len(hourly_times)
            h_precip = [4.0] * len(hourly_times)
            h_cloud = [95.0] * len(hourly_times)
        hourly[f"temperature_2m_{model}"] = h_temp
        hourly[f"precipitation_{model}"] = h_precip
        hourly[f"precipitation_probability_{model}"] = [15.0] * len(hourly_times)
        hourly[f"wind_speed_10m_{model}"] = [8.0] * len(hourly_times)
        hourly[f"cloud_cover_{model}"] = h_cloud
        hourly[f"weather_code_{model}"] = [2] * len(hourly_times)

    return {
        "latitude": 45.46,
        "longitude": 9.19,
        "timezone": "Europe/Rome",
        "daily": daily,
        "hourly": hourly,
    }


@respx.mock
async def test_forecast_multi_long_range_multimodel_confidence_and_divergence() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 8, 0, tzinfo=ROME_TZ)

    respx.get(FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}).mock(
        return_value=httpx.Response(
            200,
            json=_build_global_multimodel_payload(
                "2026-12-06",
                num_days=10,
                diverge_day_idx=5,
                diverge_late_day_idx=8,
                icon_cutoff_days=8,
            ),
        )
    )
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload("2026-12-06"))
    )
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        f10 = await run_forecast_multi(
            "milano_centro", horizon_days=10, config=cfg, cache=cache, now=now
        )
        assert len(f10.days) == 10
        # Days 4-5 agree across 4 models -> confidence omitted (1.0)
        assert f10.days[3].confidence is None
        assert f10.days[4].confidence is None
        # Day 6 strongly diverges across 4 models (IFS, AIFS, ICON, GFS)
        assert f10.days[5].models_count == 4
        assert f10.days[5].confidence is not None and f10.days[5].confidence < 0.65
        assert f10.divergence_note is not None
        assert "2026-12-11" in f10.divergence_note
        # Day 9 retains 3 models (IFS + AIFS + GFS) after icon_global cutoff at day 8
        assert f10.days[8].models_count == 3
        assert f10.days[8].confidence is not None and f10.days[8].confidence < 0.65
        assert len(to_compact_json(f10)) <= 1200


@respx.mock
async def test_outing_compare_medium_range_multimodel_confidence() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime(2026, 12, 6, 8, 0, tzinfo=ROME_TZ)

    # LAM only covers days 1-3 -> outing on Dec 11-12 relies on global models
    global_mock = respx.get(
        FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}
    ).mock(
        return_value=httpx.Response(
            200,
            json=_build_global_multimodel_payload(
                "2026-12-06", num_days=10, diverge_hourly=True
            ),
        )
    )
    lam_mock = respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_build_3day_lam_payload("2026-12-06"))
    )
    _mock_dpc_alerts(green_all=True)

    async with AsyncCache(":memory:") as cache:
        oc_div = await run_outing_compare(
            ["milano_centro"],
            "2026-12-11",
            "2026-12-12",
            profile="city",
            config=cfg,
            cache=cache,
            now=now,
        )
        assert oc_div.candidates[0].status == "ok"
        assert oc_div.candidates[0].models_count == 4
        assert (
            oc_div.candidates[0].confidence is not None
            and oc_div.candidates[0].confidence < 0.70
        )

        # Now test agreeing global models -> confidence omitted (1.0)
        await cache.purge_expired(now=9e12)
        global_mock.mock(
            return_value=httpx.Response(
                200,
                json=_build_global_multimodel_payload(
                    "2026-12-06", num_days=10, diverge_hourly=False
                ),
            )
        )
        oc_ok = await run_outing_compare(
            ["milano_centro"],
            "2026-12-11",
            "2026-12-12",
            profile="city",
            config=cfg,
            cache=cache,
            now=now,
        )
        assert oc_ok.candidates[0].status == "ok"
        assert oc_ok.candidates[0].confidence is None
    _ = lam_mock
