"""Offline tests for async data source connectors using respx and JSON fixtures."""

from __future__ import annotations

import json
import struct
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from po_valley_meteo.cache import AsyncCache
from po_valley_meteo.models import DpcAlert
from po_valley_meteo.sources.arpa_lombardia import (
    AIR_OBS_URL,
    AIR_STATIONS_URL,
    WEATHER_OBS_URL,
    WEATHER_STATIONS_URL,
    fetch_arpa_air_quality,
    fetch_arpa_weather,
    haversine_km,
)
from po_valley_meteo.sources.dpc_alerts import (
    DPC_RAW_FILES_BASE,
    DPC_ROOT_TREE_URL,
    DPC_TREE_BASE_URL,
    fetch_dpc_alerts,
    resolve_dpc_zone,
)
from po_valley_meteo.sources.dpc_radar import (
    DPC_RADAR_DOWNLOAD_URL,
    DPC_RADAR_LAST_URL,
    DPC_RADAR_ORIGIN,
    _latlon_to_tmerc,
    dbz_to_intensity,
    decode_vmi_geotiff,
    fetch_dpc_radar,
)
from po_valley_meteo.sources.metar import METAR_API_URL, fetch_nearest_metar
from po_valley_meteo.sources.open_meteo import (
    AIR_QUALITY_URL,
    FORECAST_URL,
    GEOCODING_URL,
    LONG_RANGE_MODELS,
    fetch_cams_air_quality,
    fetch_long_range_ecmwf,
    fetch_long_range_global,
    fetch_pressure_levels,
    fetch_short_range_lam,
    geocode_lombardia,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ROME_TZ = ZoneInfo("Europe/Rome")


def _load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_haversine_km_milano_monza() -> None:
    dist = haversine_km(45.4642, 9.1900, 45.5845, 9.2744)
    assert 14.0 <= dist <= 16.0


def test_dbz_to_intensity_thresholds() -> None:
    assert dbz_to_intensity(None) == "none"
    assert dbz_to_intensity(10.0) == "none"
    assert dbz_to_intensity(20.0) == "light"
    assert dbz_to_intensity(35.0) == "moderate"
    assert dbz_to_intensity(45.0) == "heavy"
    assert dbz_to_intensity(55.0) == "hail_possible"


@respx.mock
async def test_open_meteo_lam_parsing_and_cache() -> None:
    payload = _load_fixture("open_meteo_lam.json")
    route = respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=payload))

    async with AsyncCache(":memory:") as cache:
        res1 = await fetch_short_range_lam(45.4642, 9.1900, cache=cache)
        assert res1.degraded is False
        assert len(res1.models) == 3
        assert res1.models["italia_meteo_arpae_icon_2i"][0].temp_c == pytest.approx(4.2)
        assert res1.models["icon_d2"][1].precip_mm == pytest.approx(0.8)
        assert res1.models["meteofrance_arome_france_hd"][0].wind_kmh == pytest.approx(5.0)
        assert len(res1.minutely_15) == 3
        assert res1.minutely_15[2].precip_mm == pytest.approx(0.8)

        # Second call hits SQLite cache without making another HTTP call
        res2 = await fetch_short_range_lam(45.4642, 9.1900, cache=cache)
        assert res2.models["icon_d2"][0].temp_c == pytest.approx(4.0)
        assert route.call_count == 1


@respx.mock
async def test_open_meteo_lam_discards_all_none_model() -> None:
    payload = _load_fixture("open_meteo_lam.json")
    payload["hourly"]["temperature_2m_meteofrance_arome_france_hd"] = [None, None]
    payload["hourly"]["precipitation_meteofrance_arome_france_hd"] = [None, None]
    payload["hourly"]["wind_speed_10m_meteofrance_arome_france_hd"] = [None, None]

    respx.get(FORECAST_URL).mock(return_value=httpx.Response(200, json=payload))

    res = await fetch_short_range_lam(45.4642, 9.1900)
    assert "meteofrance_arome_france_hd" not in res.models
    assert "italia_meteo_arpae_icon_2i" in res.models
    assert "icon_d2" in res.models


@respx.mock
async def test_open_meteo_lam_timeout_degrades_gracefully() -> None:
    respx.get(FORECAST_URL).mock(side_effect=httpx.ReadTimeout("timeout"))

    res = await fetch_short_range_lam(45.4642, 9.1900)
    assert res.degraded is True
    assert res.models == {}
    assert res.minutely_15 == []


@respx.mock
async def test_open_meteo_ecmwf_pressure_and_cams_closest_now() -> None:
    ecmwf_payload = _load_fixture("open_meteo_ecmwf.json")
    pressure_payload = _load_fixture("open_meteo_pressure.json")
    cams_payload = _load_fixture("cams_air_quality.json")

    respx.get(
        FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}
    ).mock(return_value=httpx.Response(200, json=ecmwf_payload))
    respx.get(FORECAST_URL, params__contains={"wind_speed_unit": "ms"}).mock(
        return_value=httpx.Response(200, json=pressure_payload)
    )
    respx.get(AIR_QUALITY_URL).mock(return_value=httpx.Response(200, json=cams_payload))

    ecmwf = await fetch_long_range_ecmwf(45.4642, 9.1900)
    assert ecmwf.degraded is False
    assert len(ecmwf.days) == 2
    assert ecmwf.days[0].temp_max_c == pytest.approx(8.4)
    assert ecmwf.days[1].precip_sum_mm == pytest.approx(0.0)
    assert len(ecmwf.hourly) == 2

    pressure = await fetch_pressure_levels(45.9800, 9.1300)
    assert len(pressure) == 2
    assert pressure[0].wind_300hpa_ms == pytest.approx(18.2)
    assert pressure[1].wind_dir_850hpa_deg == pytest.approx(280.0)

    # Select 09:00 slot when now is 09:10 Europe/Rome
    cams = await fetch_cams_air_quality(
        45.4642,
        9.1900,
        now=datetime(2026, 12, 6, 9, 10, tzinfo=ROME_TZ),
    )
    assert cams.degraded is False
    assert cams.current is not None
    assert cams.current.observed_at == "2026-12-06T09:00"
    assert cams.current.pm25 == pytest.approx(24.1)
    assert cams.current.aod == pytest.approx(0.14)
    assert cams.current.src == "cams"


@respx.mock
async def test_geocode_lombardia_prefers_lombardia_and_caches() -> None:
    # Reverse order so Toscana appears first in results; Lombardia must still win
    payload = _load_fixture("open_meteo_geocode.json")
    payload["results"] = list(reversed(payload["results"]))
    route = respx.get(GEOCODING_URL).mock(return_value=httpx.Response(200, json=payload))

    async with AsyncCache(":memory:") as cache:
        coords = await geocode_lombardia("Bergamo", cache=cache)
        assert coords is not None
        assert coords.name == "Bergamo"
        assert coords.lat == pytest.approx(45.69601)
        assert coords.lon == pytest.approx(9.66721)

        coords2 = await geocode_lombardia("Bergamo", cache=cache)
        assert coords2 is not None
        assert route.call_count == 1


@respx.mock
async def test_arpa_weather_uses_socrata_where_filter_and_nearest_valid() -> None:
    respx.get(WEATHER_STATIONS_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("arpa_weather_stations.json"))
    )
    obs_route = respx.get(WEATHER_OBS_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("arpa_weather_obs.json"))
    )

    now = datetime(2026, 12, 6, 8, 30, tzinfo=ROME_TZ)
    obs = await fetch_arpa_weather(45.4642, 9.1900, now=now)
    assert obs.src == "arpa"
    assert obs.station_id == "ST_NEAR"
    assert obs.station_name == "Milano Brera"
    assert obs.temp_c == pytest.approx(6.8)
    assert obs.rh_pct == pytest.approx(84.0)

    # Verify $where=idsensore in ('...') AND stato = 'VA' excludes out-of-range sensor 9001
    req = obs_route.calls.last.request
    where_param = req.url.params.get("$where", "")
    assert "idsensore in ('" in where_param
    assert "AND stato in ('VA','VV')" in where_param
    assert "'1001'" in where_param
    assert "9001" not in where_param


@respx.mock
async def test_arpa_weather_falls_back_to_second_station_when_nearest_stale() -> None:
    stations = _load_fixture("arpa_weather_stations.json")
    obs_rows = _load_fixture("arpa_weather_obs.json")
    # Make ST_NEAR observations > 240 minutes (4h) old, plus add an NA row that must be ignored
    for row in obs_rows:
        if row["idsensore"] in ("1001", "1002"):
            row["data"] = "2026-12-06T03:00:00.000"
    obs_rows.append(
        {"idsensore": "1001", "data": "2026-12-06T08:25:00.000", "valore": "99.9", "stato": "NA"}
    )

    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=stations))
    respx.get(WEATHER_OBS_URL).mock(return_value=httpx.Response(200, json=obs_rows))

    now = datetime(2026, 12, 6, 8, 30, tzinfo=ROME_TZ)
    obs = await fetch_arpa_weather(45.4642, 9.1900, now=now)
    assert obs.src == "arpa"
    assert obs.station_id == "ST_SECOND"
    assert obs.temp_c == pytest.approx(6.3)
    assert obs.wind_kmh == pytest.approx(7.2)


@respx.mock
async def test_arpa_weather_fallback_picks_closest_hour_to_now() -> None:
    respx.get(WEATHER_STATIONS_URL).mock(side_effect=httpx.ConnectTimeout("timeout"))
    respx.get(FORECAST_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("open_meteo_lam.json"))
    )

    now = datetime(2026, 12, 6, 9, 10, tzinfo=ROME_TZ)
    obs = await fetch_arpa_weather(45.4642, 9.1900, now=now)
    assert obs.src == "fallback"
    assert obs.observed_at == "2026-12-06T09:00"
    assert obs.temp_c == pytest.approx(5.1)


@respx.mock
async def test_arpa_weather_cet_summer_operator_wind_gust_and_metric_timestamps() -> None:
    stations = [
        {
            "idsensore": "1001",
            "idstazione": "ST_MI",
            "nomestazione": "Milano Brera",
            "tipologia": "Temperatura",
            "lat": "45.4720",
            "lng": "9.1880",
            "datastop": None,
        },
        {
            "idsensore": "1004",
            "idstazione": "ST_MI",
            "nomestazione": "Milano Brera",
            "tipologia": "Velocita Vento",
            "lat": "45.4720",
            "lng": "9.1880",
            "datastop": None,
        },
    ]
    # July (CEST = UTC+2), but ARPA timestamps are fixed CET (UTC+1): 11:00 CET == 12:00 CEST
    obs_rows = [
        {
            "idsensore": "1001",
            "data": "2026-07-06T11:00:00.000",
            "valore": "27.4",
            "stato": "VA",
            "idoperatore": "1",
        },
        {
            "idsensore": "1004",
            "data": "2026-07-06T11:00:00.000",
            "valore": "8.5",
            "stato": "VA",
            "idoperatore": "1",
        },
        {
            "idsensore": "1004",
            "data": "2026-07-06T11:00:00.000",
            "valore": "14.0",
            "stato": "VA",
            "idoperatore": "3",
        },
        {
            "idsensore": "1004",
            "data": "2026-07-06T11:00:00.000",
            "valore": "99.9",
            "stato": "VA",
            "idoperatore": "4",
        },
    ]
    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=stations))
    respx.get(WEATHER_OBS_URL).mock(return_value=httpx.Response(200, json=obs_rows))

    now = datetime(2026, 7, 6, 12, 10, tzinfo=ROME_TZ)
    obs = await fetch_arpa_weather(45.4642, 9.1900, now=now)
    assert obs.src == "arpa"
    assert obs.temp_c == pytest.approx(27.4)
    assert obs.wind_kmh == pytest.approx(30.6)
    assert obs.wind_gust_kmh == pytest.approx(50.4)
    assert obs.observed_at_by_metric["temp_c"] == "2026-07-06T12:00:00+02:00"
    assert obs.observed_at_by_metric["wind_kmh"] == "2026-07-06T12:00:00+02:00"
    assert obs.observed_at_by_metric["wind_gust_kmh"] == "2026-07-06T12:00:00+02:00"


@respx.mock
async def test_arpa_air_quality_ignores_invalid_and_falls_back_to_cams() -> None:
    respx.get(AIR_STATIONS_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("arpa_air_stations.json"))
    )
    obs_rows_air = _load_fixture("arpa_air_obs.json")
    # Simulate 24h-old daily PM2.5/PM10 average (still valid within 36h window)
    for row in obs_rows_air:
        row["data"] = "2026-12-05T09:00:00.000"
    obs_route = respx.get(AIR_OBS_URL).mock(
        return_value=httpx.Response(200, json=obs_rows_air)
    )

    now = datetime(2026, 12, 6, 8, 50, tzinfo=ROME_TZ)
    aq = await fetch_arpa_air_quality(45.4642, 9.1900, now=now)
    assert aq.src == "arpa"
    assert aq.station_id == "AQ_MILANO"
    assert aq.pm25 == pytest.approx(31.5)
    assert aq.pm10 == pytest.approx(44.0)
    assert aq.no2 is None  # -999 filtered out
    where_aq = obs_route.calls.last.request.url.params.get("$where", "")
    assert "idsensore in ('" in where_aq
    assert "AND stato in ('VA','VV')" in where_aq

    # Now simulate ARPA air failure -> fallback to CAMS at closest hour (09:00)
    respx.reset()
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(503))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )
    aq_fb = await fetch_arpa_air_quality(45.4642, 9.1900, now=now)
    assert aq_fb.src == "fallback"
    assert aq_fb.pm25 == pytest.approx(24.1)
    assert aq_fb.pm25_src == "cams_hourly"
    assert aq_fb.aod == pytest.approx(0.14)


@respx.mock
async def test_arpa_air_quality_merges_across_stations_and_cams_pm25() -> None:
    # Nearest station has only NO2; second station has PM2.5 -> merged, PM2.5 station metadata kept
    stations = [
        {
            "idsensore": "6001",
            "idstazione": "AQ_NO2_ONLY",
            "nomestazione": "Milano Marche",
            "nometiposensore": "Biossido di Azoto (NO2)",
            "lat": "45.4680",
            "lng": "9.1920",
            "datastop": None,
        },
        {
            "idsensore": "6002",
            "idstazione": "AQ_PM25",
            "nomestazione": "Milano Pascal",
            "nometiposensore": "PM2.5",
            "lat": "45.4780",
            "lng": "9.2350",
            "datastop": None,
        },
    ]
    obs = [
        {"idsensore": "6001", "data": "2026-12-06T08:00:00.000", "valore": "55.0"},
        {"idsensore": "6002", "data": "2026-12-05T09:00:00.000", "valore": "29.0"},
    ]
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(200, json=stations))
    obs_route = respx.get(AIR_OBS_URL).mock(return_value=httpx.Response(200, json=obs))

    now = datetime(2026, 12, 6, 8, 50, tzinfo=ROME_TZ)
    aq = await fetch_arpa_air_quality(45.4642, 9.1900, now=now)
    assert aq.src == "arpa"
    assert aq.station_id == "AQ_PM25"
    assert aq.pm25 == pytest.approx(29.0)
    assert aq.pm25_src == "arpa_daily"
    assert aq.no2 == pytest.approx(55.0)
    limits = [c.request.url.params.get("$limit") for c in obs_route.calls]
    wheres = [c.request.url.params.get("$where", "") for c in obs_route.calls]
    assert set(limits) == {"200", "1000"}
    assert all("data >=" in w for w in wheres)

    # If PM2.5 is absent across all ARPA stations, fill only pm25+aod from CAMS preserving ARPA NO2
    respx.reset()
    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(200, json=[stations[0]]))
    respx.get(AIR_OBS_URL).mock(return_value=httpx.Response(200, json=[obs[0]]))
    respx.get(AIR_QUALITY_URL).mock(
        return_value=httpx.Response(200, json=_load_fixture("cams_air_quality.json"))
    )

    aq_partial = await fetch_arpa_air_quality(45.4642, 9.1900, now=now)
    assert aq_partial.src == "arpa"
    assert aq_partial.station_id == "AQ_NO2_ONLY"
    assert aq_partial.no2 == pytest.approx(55.0)
    assert aq_partial.pm25 == pytest.approx(24.1)
    assert aq_partial.pm25_src == "cams_hourly"
    assert aq_partial.aod == pytest.approx(0.14)


def _lzw_compress_tiff(raw: bytes) -> bytes:
    """Minimal TIFF 6.0 MSB-first LZW encoder with early-change for test fixtures."""
    bits_buf = 0
    bits_count = 0
    out = bytearray()

    def write_code(code: int, width: int) -> None:
        nonlocal bits_buf, bits_count
        bits_buf = (bits_buf << width) | code
        bits_count += width
        while bits_count >= 8:
            bits_count -= 8
            out.append((bits_buf >> bits_count) & 0xFF)
            bits_buf &= (1 << bits_count) - 1

    table: dict[bytes, int] = {bytes((i,)): i for i in range(256)}
    next_code = 258
    code_size = 9
    write_code(256, code_size)  # CLEAR

    w = b""
    for b in raw:
        k = bytes((b,))
        wk = w + k
        if wk in table:
            w = wk
        else:
            write_code(table[w], code_size)
            if next_code < 4094:
                table[wk] = next_code
                next_code += 1
                if next_code in (512, 1024, 2048) and code_size < 12:
                    code_size += 1
            else:
                write_code(256, code_size)
                table = {bytes((i,)): i for i in range(256)}
                next_code = 258
                code_size = 9
            w = k
    if w:
        write_code(table[w], code_size)
    write_code(257, code_size)  # EOI
    if bits_count > 0:
        out.append((bits_buf << (8 - bits_count)) & 0xFF)
    return bytes(out)


def _build_lzw_vmi_geotiff(
    lat: float,
    lon: float,
    *,
    echo_dbz: float | None = 44.0,
    width: int = 20,
    height: int = 20,
    rows_per_strip: int = 1,
    all_nan: bool = False,
    varied_strip: bool = False,
) -> bytes:
    """Build a minimal Float32 LZW-compressed GeoTIFF centered near lat/lon."""
    px, py = _latlon_to_tmerc(lat, lon)
    scale = 1000.0
    tie_x = px - (width // 2) * scale
    tie_y = py + (height // 2) * scale

    eff_rps = max(1, rows_per_strip)
    num_strips = (height + eff_rps - 1) // eff_rps
    strips: list[bytes] = []
    for s_idx in range(num_strips):
        strip_vals: list[float] = []
        for local_r in range(eff_rps):
            r = s_idx * eff_rps + local_r
            if r >= height:
                break
            if all_nan:
                row_vals = [float("nan")] * width
            elif varied_strip:
                row_vals = [float((c * 7 + r * 3) % 13) + 0.125 * (c % 5) for c in range(width)]
            else:
                row_vals = [-9999.0] * width
            if not all_nan and r == height // 2 and echo_dbz is not None:
                row_vals[width // 2] = echo_dbz
            strip_vals.extend(row_vals)
        raw_strip = struct.pack(f"<{len(strip_vals)}f", *strip_vals)
        strips.append(_lzw_compress_tiff(raw_strip))

    # Layout: 8-byte header + IFD (11 entries = 2 + 132 + 4 = 138 bytes) + extra tag data + strips
    num_entries = 11
    ifd_offset = 8
    extra_offset = ifd_offset + 2 + num_entries * 12 + 4

    strip_offsets_bytes = bytearray()
    strip_counts_bytes = bytearray()
    pixel_scale_bytes = struct.pack("<3d", scale, scale, 0.0)
    tiepoint_bytes = struct.pack("<6d", 0.0, 0.0, 0.0, tie_x, tie_y, 0.0)

    offsets_table_pos = extra_offset
    counts_table_pos = offsets_table_pos + num_strips * 4
    scale_pos = counts_table_pos + num_strips * 4
    tie_pos = scale_pos + len(pixel_scale_bytes)
    data_pos = tie_pos + len(tiepoint_bytes)

    strip_data = bytearray()
    cur = data_pos
    for st in strips:
        strip_offsets_bytes.extend(struct.pack("<I", cur))
        strip_counts_bytes.extend(struct.pack("<I", len(st)))
        strip_data.extend(st)
        cur += len(st)

    offsets_inline = num_strips == 1
    offsets_val = data_pos if offsets_inline else offsets_table_pos
    counts_val = len(strips[0]) if offsets_inline else counts_table_pos

    entries = [
        (256, 4, 1, width),                 # ImageWidth
        (257, 4, 1, height),                # ImageLength
        (258, 3, 1, 32),                    # BitsPerSample
        (259, 3, 1, 5),                     # Compression = LZW
        (273, 4, num_strips, offsets_val),  # StripOffsets
        (278, 4, 1, rows_per_strip),        # RowsPerStrip
        (279, 4, num_strips, counts_val),   # StripByteCounts
        (339, 3, 1, 3),                     # SampleFormat = IEEE float
        (33550, 12, 3, scale_pos),          # ModelPixelScaleTag
        (33922, 12, 6, tie_pos),            # ModelTiepointTag
        (42113, 2, 1, 0),                   # dummy inline ASCII
    ]

    buf = bytearray()
    buf.extend(b"II")
    buf.extend(struct.pack("<HI", 42, ifd_offset))
    buf.extend(struct.pack("<H", num_entries))
    for tag, ftype, count, val in entries:
        buf.extend(struct.pack("<HHII", tag, ftype, count, val))
    buf.extend(struct.pack("<I", 0))
    buf.extend(strip_offsets_bytes)
    buf.extend(strip_counts_bytes)
    buf.extend(pixel_scale_bytes)
    buf.extend(tiepoint_bytes)
    buf.extend(strip_data)
    return bytes(buf)


@respx.mock
async def test_dpc_radar_three_step_geotiff_lzw_and_unavailable() -> None:
    s3_url = "https://dpc-radar.s3.eu-south-1.amazonaws.com/vmi/latest.tif"
    ts_ms = 1796544000000
    expected_iso = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC).isoformat()

    last_route = respx.get(DPC_RADAR_LAST_URL).mock(
        return_value=httpx.Response(200, json={"lastProducts": [{"time": ts_ms}]})
    )
    dl_route = respx.post(DPC_RADAR_DOWNLOAD_URL).mock(
        return_value=httpx.Response(200, json={"url": s3_url})
    )
    tif_bytes = _build_lzw_vmi_geotiff(45.4642, 9.1900, echo_dbz=44.0)
    s3_route = respx.get(s3_url).mock(
        return_value=httpx.Response(200, content=tif_bytes, headers={"content-type": "image/tiff"})
    )

    radar = await fetch_dpc_radar(
        45.4642,
        9.1900,
        radius_km=25.0,
        now=datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC),
    )
    assert radar.status == "ok"
    assert radar.active is True
    assert radar.intensity_class == "heavy"
    assert radar.max_dbz == pytest.approx(44.0)
    assert radar.observed_at == expected_iso
    assert radar.distance_km is not None and radar.distance_km <= 3.5
    assert last_route.calls.last.request.headers.get("origin") == DPC_RADAR_ORIGIN
    assert dl_route.calls.last.request.headers.get("origin") == DPC_RADAR_ORIGIN
    assert "origin" not in s3_route.calls.last.request.headers

    # LZW 9->10 bit transition on wide varied strip (width=200 -> >512 code entries)
    wide_tif = _build_lzw_vmi_geotiff(
        45.4642, 9.1900, echo_dbz=47.5, width=200, height=2, rows_per_strip=1, varied_strip=True
    )
    wide_summary = decode_vmi_geotiff(wide_tif, 45.4642, 9.1900, radius_km=25.0)
    assert wide_summary is not None
    assert wide_summary.status == "ok"
    assert wide_summary.max_dbz == pytest.approx(47.5)

    # rows_per_strip=0 rejected cleanly
    bad_rps_tif = _build_lzw_vmi_geotiff(45.4642, 9.1900, rows_per_strip=0)
    assert decode_vmi_geotiff(bad_rps_tif, 45.4642, 9.1900) is None

    # All-NaN pixels -> no_coverage; out-of-raster coords -> no_coverage
    nan_summary = decode_vmi_geotiff(
        _build_lzw_vmi_geotiff(45.4642, 9.1900, all_nan=True), 45.4642, 9.1900
    )
    assert nan_summary is not None
    assert nan_summary.status == "no_coverage"

    oor_summary = decode_vmi_geotiff(tif_bytes, 38.0, 16.0, radius_km=10.0)
    assert oor_summary is not None
    assert oor_summary.status == "no_coverage"

    # Disallowed non-AWS presigned URL rejected before fetching
    respx.reset()
    respx.get(DPC_RADAR_LAST_URL).mock(
        return_value=httpx.Response(200, json={"lastProducts": [{"time": ts_ms}]})
    )
    respx.post(DPC_RADAR_DOWNLOAD_URL).mock(
        return_value=httpx.Response(200, json={"url": "https://evil.example.com/vmi.tif"})
    )
    bad_host = await fetch_dpc_radar(
        45.4642,
        9.1900,
        now=datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC),
    )
    assert bad_host.status == "unavailable"
    assert bad_host.observed_at == expected_iso

    # Clean sky GeoTIFF (-9998.0 DPC covered clear-sky sentinel, and -30.0) -> ok, active=False
    clear_9998_tif = _build_lzw_vmi_geotiff(45.4642, 9.1900, echo_dbz=-9998.0)
    clear_9998_summary = decode_vmi_geotiff(clear_9998_tif, 45.4642, 9.1900)
    assert clear_9998_summary is not None
    assert clear_9998_summary.status == "ok"
    assert clear_9998_summary.active is False
    assert clear_9998_summary.max_dbz is None

    # All -9999.0 nodata pixels -> status="no_coverage"
    nodata_tif = _build_lzw_vmi_geotiff(45.4642, 9.1900, echo_dbz=None)
    nodata_summary = decode_vmi_geotiff(nodata_tif, 45.4642, 9.1900)
    assert nodata_summary is not None
    assert nodata_summary.status == "no_coverage"

    # Clean sky GeoTIFF (valid covered pixel below 15 dBZ threshold) -> status="ok", active=False
    clean_tif = _build_lzw_vmi_geotiff(45.4642, 9.1900, echo_dbz=-30.0)
    clean_summary = decode_vmi_geotiff(clean_tif, 45.4642, 9.1900)
    assert clean_summary is not None
    assert clean_summary.status == "ok"
    assert clean_summary.active is False

    # Corrupted TIFF bytes -> clean degradation to status="unavailable"
    respx.reset()
    respx.get(DPC_RADAR_LAST_URL).mock(
        return_value=httpx.Response(200, json={"lastProducts": [{"time": 1796544000000}]})
    )
    respx.post(DPC_RADAR_DOWNLOAD_URL).mock(
        return_value=httpx.Response(200, json={"url": s3_url})
    )
    respx.get(s3_url).mock(
        return_value=httpx.Response(
            200,
            content=b"II*\x00corrupted-geotiff-bytes",
            headers={"content-type": "image/tiff"},
        )
    )
    undecodable = await fetch_dpc_radar(45.4642, 9.1900)
    assert undecodable.status == "unavailable"
    assert undecodable.active is False

    # Radar down / timeout -> status="unavailable"
    respx.reset()
    respx.get(DPC_RADAR_LAST_URL).mock(side_effect=httpx.ConnectTimeout("down"))
    down = await fetch_dpc_radar(45.4642, 9.1900)
    assert down.status == "unavailable"


@respx.mock
async def test_metar_parsing_fog_freezing_cavok_range_and_timeout() -> None:
    # 1. LIML with BCFG + directional 1500N visibility -> has_fog=True (vis_m=1500, wx=BCFG)
    route = respx.get(METAR_API_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "icaoId": "LIML",
                    "reportTime": "2026-12-06T22:20:00.000Z",
                    "visib": "6+",
                    "wxString": "BCFG",
                    "rawOb": "METAR LIML 062220Z 00000KT 6000 1500N BCFG 03/03 Q1022",
                }
            ],
        )
    )
    obs = await fetch_nearest_metar(45.4642, 9.1900)
    assert obs is not None
    assert obs.icao == "LIML"
    assert obs.visibility_m == 1500
    assert obs.has_fog is True
    assert obs.has_freezing_fog is False
    assert route.calls.last.request.url.params.get("ids") == "LIML"

    # 2. FZFG -> has_fog=True and has_freezing_fog=True
    respx.reset()
    respx.get(METAR_API_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "icaoId": "LIML",
                    "reportTime": "2026-12-06T22:20:00.000Z",
                    "visib": 0.25,
                    "wxString": "FZFG",
                    "rawOb": "METAR LIML 062220Z 00000KT 0400 FZFG M01/M01 Q1022",
                }
            ],
        )
    )
    fz = await fetch_nearest_metar(45.4642, 9.1900)
    assert fz is not None
    assert fz.has_fog is True
    assert fz.has_freezing_fog is True

    # 3. CAVOK -> has_fog=False, visibility_m=10000
    respx.reset()
    respx.get(METAR_API_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "icaoId": "LIML",
                    "reportTime": "2026-12-06T22:20:00.000Z",
                    "visib": "10+",
                    "wxString": "",
                    "rawOb": "METAR LIML 062220Z 04005KT CAVOK 06/02 Q1020",
                }
            ],
        )
    )
    cavok = await fetch_nearest_metar(45.4642, 9.1900)
    assert cavok is not None
    assert cavok.has_fog is False
    assert cavok.visibility_m == 10000

    # 4. Out of 20 km range (e.g. Sondrio 46.17, 9.87) -> returns None without HTTP call
    respx.reset()
    far = await fetch_nearest_metar(46.17, 9.87, max_km=20.0)
    assert far is None

    # 5. Timeout -> degrades silently to None
    respx.reset()
    respx.get(METAR_API_URL).mock(side_effect=httpx.ReadTimeout("timeout"))
    timed_out = await fetch_nearest_metar(45.4642, 9.1900)
    assert timed_out is None

    # 6. Heavy rain with 800m visibility (wx=RA, no FG/BR) -> has_fog must be False
    respx.reset()
    respx.get(METAR_API_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "icaoId": "LIML",
                    "reportTime": "2026-12-06T22:20:00.000Z",
                    "visib": 0.5,
                    "wxString": "+RA",
                    "rawOb": "METAR LIML 062220Z 12018KT 0800 +RA 06/05 Q1008",
                }
            ],
        )
    )
    rain_obs = await fetch_nearest_metar(45.4642, 9.1900)
    assert rain_obs is not None
    assert rain_obs.visibility_m == 805
    assert rain_obs.has_fog is False

    # 7. Missing or unparseable reportTime -> discarded as None
    respx.reset()
    respx.get(METAR_API_URL).mock(
        return_value=httpx.Response(
            200,
            json=[{"icaoId": "LIML", "reportTime": "not-a-timestamp", "rawOb": "METAR LIML"}],
        )
    )
    assert await fetch_nearest_metar(45.4642, 9.1900) is None


@respx.mock
async def test_dpc_alerts_git_trees_topojson_resolve_and_unknown_fallback() -> None:
    manifest = _load_fixture("dpc_alerts_manifest.json")
    today_url = manifest["today"]["topo_json"]
    tomorrow_url = manifest["tomorrow"]["topo_json"]
    topojson = _load_fixture("dpc_alerts_topo.json")

    root_route = respx.get(DPC_ROOT_TREE_URL).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "files", "sha": "files_sha"}]})
    )
    files_route = respx.get(f"{DPC_TREE_BASE_URL}/files_sha").mock(
        return_value=httpx.Response(
            200,
            json={"tree": [{"path": "20261205_1000.json"}, {"path": "20261206_1500.json"}]},
        )
    )
    manifest_route = respx.get(f"{DPC_RAW_FILES_BASE}/20261206_1500.json").mock(
        return_value=httpx.Response(200, json=manifest)
    )
    today_route = respx.get(today_url).mock(return_value=httpx.Response(200, json=topojson))
    tomorrow_route = respx.get(tomorrow_url).mock(return_value=httpx.Response(200, json=topojson))

    target_today = date(2026, 12, 6)
    target_tomorrow = date(2026, 12, 7)

    async with AsyncCache(":memory:") as cache:
        alert_mi = await fetch_dpc_alerts("IM-09", target_date=target_today, cache=cache)
        assert alert_mi.zone == "IM-09"
        assert alert_mi.level == "yellow"
        assert alert_mi.hydraulic == "green"
        assert alert_mi.status == "ok"
        assert alert_mi.stale is False

        # LOMB-04 resolves via LOMBARDIA_ZONE_NAMES and reuses cached today TopoJSON
        alert_va = await fetch_dpc_alerts("LOMB-04", target_date=target_today, cache=cache)
        assert alert_va.level == "orange"
        assert root_route.call_count == 1
        assert files_route.call_count == 1
        assert manifest_route.call_count == 1
        assert today_route.call_count == 1

        # Tomorrow selects tomorrow.topo_json
        alert_tm = await fetch_dpc_alerts("IM-09", target_date=target_tomorrow, cache=cache)
        assert alert_tm.level == "yellow"
        assert tomorrow_route.call_count == 1

        # Resolve by Comuni list ("Milano") and by TopoJSON point-in-polygon (inside Laghi Varesine)
        assert (
            await resolve_dpc_zone(45.4642, 9.1900, "Milano", target_date=target_today, cache=cache)
            == "IM-09"
        )
        assert (
            await resolve_dpc_zone(
                45.95, 9.20, "LocalitaSconosciuta", target_date=target_today, cache=cache
            )
            == "IM-04"
        )

        # Expired target date (> tomorrow) returns unknown (never silent green)
        expired = await fetch_dpc_alerts("IM-09", target_date=date(2026, 12, 10), cache=cache)
        assert expired.status == "unknown"
        assert expired.level == "unknown"

        # Unknown zone code in valid TopoJSON returns unknown
        missing_zone = await fetch_dpc_alerts("IM-99", target_date=target_today, cache=cache)
        assert missing_zone.status == "unknown"
        assert missing_zone.level == "unknown"

    # Disallowed topo_json host rejected cleanly -> unknown
    respx.reset()
    bad_manifest = dict(manifest)
    bad_manifest["today"] = {"topo_json": "https://evil.example.com/topo.json"}
    respx.get(DPC_ROOT_TREE_URL).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "files", "sha": "files_sha"}]})
    )
    respx.get(f"{DPC_TREE_BASE_URL}/files_sha").mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "20261206_1500.json"}]})
    )
    respx.get(f"{DPC_RAW_FILES_BASE}/20261206_1500.json").mock(
        return_value=httpx.Response(200, json=bad_manifest)
    )
    bad_host_alert = await fetch_dpc_alerts("IM-09", target_date=target_today)
    assert bad_host_alert.status == "unknown"
    assert bad_host_alert.level == "unknown"

    # Seed expired cache entry and simulate network failure -> stale cached fallback
    async with AsyncCache(":memory:") as cache:
        cached_alert = DpcAlert(
            zone="IM-04", date="2026-12-06", level="orange", hydrogeo="orange", status="ok"
        )
        await cache.set(
            "dpc_alerts:IM-04:2026-12-06",
            cached_alert.model_dump(),
            source="dpc_alerts",
            ttl_seconds=-1,
        )
        respx.reset()
        respx.get(DPC_ROOT_TREE_URL).mock(side_effect=httpx.ConnectError("offline"))
        stale_alert = await fetch_dpc_alerts("IM-04", target_date=target_today, cache=cache)
        assert stale_alert.level == "orange"
        assert stale_alert.stale is True


@respx.mock
async def test_arpa_rain_gauge_operator4_vv_and_temp_ignores_op4() -> None:
    stations = [
        {
            "idsensore": "1001",
            "idstazione": "ST_VV",
            "nomestazione": "Milano VV",
            "tipologia": "Temperatura",
            "lat": "45.4650",
            "lng": "9.1900",
            "datastop": None,
        },
        {
            "idsensore": "1005",
            "idstazione": "ST_VV",
            "nomestazione": "Milano VV",
            "tipologia": "Precipitazione",
            "lat": "45.4650",
            "lng": "9.1900",
            "datastop": None,
        },
    ]
    obs_rows = [
        {
            "idsensore": "1001",
            "data": "2026-12-06T08:00:00.000",
            "valore": "5.5",
            "stato": "VV",
            "idoperatore": "1",
        },
        {
            "idsensore": "1001",
            "data": "2026-12-06T08:10:00.000",
            "valore": "99.0",
            "stato": "VV",
            "idoperatore": "4",
        },
        {
            "idsensore": "1005",
            "data": "2026-12-06T08:00:00.000",
            "valore": "3.2",
            "stato": "VV",
            "idoperatore": "4",
        },
    ]
    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=stations))
    respx.get(WEATHER_OBS_URL).mock(return_value=httpx.Response(200, json=obs_rows))

    now = datetime(2026, 12, 6, 8, 30, tzinfo=ROME_TZ)
    obs = await fetch_arpa_weather(45.4642, 9.1900, now=now)
    assert obs.src == "arpa"
    assert obs.temp_c == pytest.approx(5.5)
    assert obs.precip_mm == pytest.approx(3.2)


def test_open_meteo_minutely_preserves_none() -> None:
    from po_valley_meteo.sources.open_meteo import _extract_minutely

    slots = _extract_minutely(
        {"time": ["2026-12-06T08:00"], "precipitation": [None]},
        payload={"timezone": "GMT"},
    )
    assert len(slots) == 1
    assert slots[0].time == "2026-12-06T08:00Z"
    assert slots[0].precip_mm is None


@respx.mock
async def test_metar_prioritizes_obs_time_over_report_time() -> None:
    respx.get(METAR_API_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "icaoId": "LIML",
                    "obsTime": 1796594400,
                    "reportTime": "2026-12-06T18:00:00.000Z",
                    "visib": "10+",
                    "rawOb": "METAR LIML 062200Z CAVOK",
                }
            ],
        )
    )
    obs = await fetch_nearest_metar(45.4642, 9.1900)
    assert obs is not None
    assert obs.observed_at == datetime.fromtimestamp(1796594400, tz=UTC).isoformat()


@respx.mock
async def test_dpc_alerts_direct_geojson_expired_and_radar_stale_deflate() -> None:
    # Direct GeoJSON dated 2026-12-06 queried for 2026-12-08 must return unknown (never green)
    respx.get(DPC_ROOT_TREE_URL).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "files", "sha": "sha1"}]})
    )
    respx.get(f"{DPC_TREE_BASE_URL}/sha1").mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "20261206_1500.json"}]})
    )
    respx.get(f"{DPC_RAW_FILES_BASE}/20261206_1500.json").mock(
        return_value=httpx.Response(
            200,
            json={
                "type": "FeatureCollection",
                "features": [
                    {
                        "properties": {
                            "Nome zona": "Nodo Idraulico di Milano",
                            "Per rischio idrogeologico": "Assenza",
                        }
                    }
                ],
            },
        )
    )
    expired_direct = await fetch_dpc_alerts("IM-09", target_date=date(2026, 12, 8))
    assert expired_direct.status == "unknown"
    assert expired_direct.level == "unknown"

    # Radar older than 30 minutes -> unavailable
    respx.reset()
    stale_ms = 1796544000000
    respx.get(DPC_RADAR_LAST_URL).mock(
        return_value=httpx.Response(200, json={"lastProducts": [{"time": stale_ms}]})
    )
    stale_radar = await fetch_dpc_radar(
        45.4642,
        9.1900,
        now=datetime.fromtimestamp(stale_ms / 1000.0 + 40 * 60, tz=UTC),
    )
    assert stale_radar.status == "unavailable"

    # Truncated Deflate stream -> rejected cleanly
    import zlib

    from po_valley_meteo.sources.dpc_radar import _zlib_decompress_bounded

    full_z = zlib.compress(b"\x00" * 100)
    with pytest.raises(ValueError, match="Truncated deflate"):
        _zlib_decompress_bounded(full_z[:-4])


@respx.mock
async def test_dpc_alerts_github_token_401_fallback_and_manifest_zone_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = _load_fixture("dpc_alerts_manifest.json")
    today_url = manifest["today"]["topo_json"]
    tomorrow_url = manifest["tomorrow"]["topo_json"]
    topojson = _load_fixture("dpc_alerts_topo.json")

    monkeypatch.setenv("GITHUB_TOKEN", "ghp_expired_dummy_token")
    seen_auth_headers: list[str | None] = []

    def root_handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        seen_auth_headers.append(auth)
        if auth:
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(200, json={"tree": [{"path": "files", "sha": "files_sha"}]})

    def raw_handler(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        return httpx.Response(200, json=manifest)

    root_route = respx.get(DPC_ROOT_TREE_URL).mock(side_effect=root_handler)
    files_route = respx.get(f"{DPC_TREE_BASE_URL}/files_sha").mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "20261206_1500.json"}]})
    )
    manifest_route = respx.get(f"{DPC_RAW_FILES_BASE}/20261206_1500.json").mock(
        side_effect=raw_handler
    )
    respx.get(today_url).mock(return_value=httpx.Response(200, json=topojson))
    respx.get(tomorrow_url).mock(return_value=httpx.Response(200, json=topojson))

    async with AsyncCache(":memory:") as cache:
        alert_today = await fetch_dpc_alerts(
            "IM-09", target_date=date(2026, 12, 6), cache=cache
        )
        assert alert_today.status == "ok"
        assert alert_today.level == "yellow"
        assert alert_today.github_token_expired is True
        assert seen_auth_headers == ["Bearer ghp_expired_dummy_token", None]

        # Fetching tomorrow reuses cached manifest (no extra api.github.com calls!)
        alert_tomorrow = await fetch_dpc_alerts(
            "IM-09", target_date=date(2026, 12, 7), cache=cache
        )
        assert alert_tomorrow.status == "ok"
        assert alert_tomorrow.github_token_expired is True
        assert root_route.call_count == 2  # initial 401 + anonymous retry only
        assert files_route.call_count == 1
        assert manifest_route.call_count == 1

        # Zone resolution is cached for 30d
        z1 = await resolve_dpc_zone(
            45.4642, 9.1900, "Milano", target_date=date(2026, 12, 6), cache=cache
        )
        assert z1 == "IM-09"
        respx.reset()
        z2 = await resolve_dpc_zone(
            45.4642, 9.1900, "Milano", target_date=date(2026, 12, 6), cache=cache
        )
        assert z2 == "IM-09"


@respx.mock
async def test_arpa_socrata_logs_truncation_warning(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    stations = [
        {
            "idsensore": "1001",
            "idstazione": "ST_MI",
            "nomestazione": "Milano",
            "tipologia": "Temperatura",
            "lat": "45.4642",
            "lng": "9.1900",
            "datastop": None,
        }
    ]
    # Simulate hitting $limit=2000 on WEATHER_OBS_URL
    obs_rows = [
        {
            "idsensore": "1001",
            "data": "2026-12-06T08:00:00.000",
            "valore": "7.0",
            "stato": "VA",
            "idoperatore": "1",
        }
        for _ in range(2000)
    ]
    respx.get(WEATHER_STATIONS_URL).mock(return_value=httpx.Response(200, json=stations))
    respx.get(WEATHER_OBS_URL).mock(return_value=httpx.Response(200, json=obs_rows))

    with caplog.at_level(logging.WARNING, logger="po_valley_meteo.sources.arpa_lombardia"):
        obs = await fetch_arpa_weather(
            45.4642, 9.1900, now=datetime(2026, 12, 6, 8, 30, tzinfo=ROME_TZ)
        )
    assert obs.src == "arpa"
    assert any("hitting $limit=2000" in rec.message for rec in caplog.records)


@respx.mock
async def test_metar_parses_telemetry_fields_and_ignores_vrb_wind_dir() -> None:
    respx.get(METAR_API_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "icaoId": "LIML",
                    "obsTime": 1796594400,
                    "temp": 1.0,
                    "dewp": 1.0,
                    "wspd": 10,
                    "wgst": 18,
                    "wdir": "VRB",
                    "visib": "6+",
                    "rawOb": "METAR LIML 062200Z VRB10G18KT 9999 01/01 Q1025",
                }
            ],
        )
    )
    obs = await fetch_nearest_metar(45.4642, 9.1900)
    assert obs is not None
    assert obs.temp_c == pytest.approx(1.0)
    assert obs.dew_point_c == pytest.approx(1.0)
    assert obs.wind_kmh == pytest.approx(18.5)
    assert obs.wind_gust_kmh == pytest.approx(33.3)
    assert obs.wind_dir_deg is None


@respx.mock
async def test_arpa_air_split_query_retains_48h_daily_pm25_with_hourly_no2() -> None:
    stations = [
        {
            "idsensore": "6001",
            "idstazione": "AQ_MI",
            "nomestazione": "Milano Marche",
            "nometiposensore": "Biossido di Azoto (NO2)",
            "lat": "45.4680",
            "lng": "9.1920",
            "datastop": None,
        },
        {
            "idsensore": "6002",
            "idstazione": "AQ_MI",
            "nomestazione": "Milano Marche",
            "nometiposensore": "PM2.5",
            "lat": "45.4680",
            "lng": "9.1920",
            "datastop": None,
        },
    ]

    def obs_handler(request: httpx.Request) -> httpx.Response:
        where = request.url.params.get("$where", "")
        if "'6002'" in where:
            return httpx.Response(
                200,
                json=[
                    {
                        "idsensore": "6002",
                        "data": "2026-12-13T00:00:00.000",
                        "valore": "39.0",
                        "stato": "VA",
                    }
                ],
            )
        return httpx.Response(
            200,
            json=[
                {
                    "idsensore": "6001",
                    "data": "2026-12-14T22:00:00.000",
                    "valore": "61.0",
                    "stato": "VA",
                }
            ],
        )

    respx.get(AIR_STATIONS_URL).mock(return_value=httpx.Response(200, json=stations))
    respx.get(AIR_OBS_URL).mock(side_effect=obs_handler)

    # 2026-12-15 00:30 CET -> 2026-12-13T00:00 CET is 48.5h old (within 54h window!)
    now = datetime(2026, 12, 15, 0, 30, tzinfo=ROME_TZ)
    aq = await fetch_arpa_air_quality(45.4642, 9.1900, now=now)
    assert aq.src == "arpa"
    assert aq.pm25 == pytest.approx(39.0)
    assert aq.no2 == pytest.approx(61.0)


@respx.mock
async def test_cams_all_zero_pm25_falls_back_to_cams_global_and_ecmwf_extra_vars() -> None:
    zero_cams = _load_fixture("cams_air_quality.json")
    zero_cams["hourly"]["pm2_5"] = [0.0] * len(zero_cams["hourly"]["time"])
    global_cams = _load_fixture("cams_air_quality.json")
    global_cams["hourly"]["pm2_5"] = [62.2] * len(global_cams["hourly"]["time"])

    def cams_handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("domains") == "cams_global":
            return httpx.Response(200, json=global_cams)
        return httpx.Response(200, json=zero_cams)

    respx.get(AIR_QUALITY_URL).mock(side_effect=cams_handler)
    cams = await fetch_cams_air_quality(
        45.4642, 9.1900, now=datetime(2026, 12, 6, 9, 10, tzinfo=ROME_TZ)
    )
    assert cams.current is not None
    assert cams.current.pm25 == pytest.approx(62.2)

    ecmwf_payload = _load_fixture("open_meteo_ecmwf.json")
    ecmwf_payload["hourly"].update(
        {
            "apparent_temperature": [1.5, 5.2],
            "wind_gusts_10m": [14.0, 22.0],
            "cloud_cover_low": [15.0, 25.0],
            "cloud_cover_mid": [10.0, 20.0],
            "cloud_cover_high": [5.0, 30.0],
            "sunshine_duration": [0.0, 3100.0],
        }
    )
    respx.get(
        FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}
    ).mock(return_value=httpx.Response(200, json=ecmwf_payload))
    ecmwf = await fetch_long_range_ecmwf(45.4642, 9.1900, forecast_days=5)
    assert ecmwf.hourly[1].apparent_temp_c == pytest.approx(5.2)
    assert ecmwf.hourly[1].wind_gust_kmh == pytest.approx(22.0)
    assert ecmwf.hourly[1].cloud_low_pct == pytest.approx(25.0)
    assert ecmwf.hourly[1].cloud_mid_pct == pytest.approx(20.0)
    assert ecmwf.hourly[1].cloud_high_pct == pytest.approx(30.0)
    assert ecmwf.hourly[1].sunshine_sec == pytest.approx(3100.0)


@respx.mock
async def test_open_meteo_long_range_multimodel_and_icon_cutoff() -> None:
    days = [f"2026-12-{10 + i:02d}" for i in range(10)]
    payload = {
        "latitude": 45.46,
        "longitude": 9.19,
        "timezone": "UTC",
        "daily": {
            "time": days,
            "temperature_2m_min_ecmwf_ifs025": [1.0 + i * 0.1 for i in range(10)],
            "temperature_2m_max_ecmwf_ifs025": [8.0 + i * 0.1 for i in range(10)],
            "precipitation_sum_ecmwf_ifs025": [0.5] * 10,
            "precipitation_probability_max_ecmwf_ifs025": [30.0] * 10,
            "wind_speed_10m_max_ecmwf_ifs025": [10.0] * 10,
            "wind_gusts_10m_max_ecmwf_ifs025": [18.0] * 10,
            "weather_code_ecmwf_ifs025": [3] * 10,
            "temperature_2m_min_ecmwf_aifs025_single": [1.4] * 10,
            "temperature_2m_max_ecmwf_aifs025_single": [8.4] * 10,
            "precipitation_sum_ecmwf_aifs025_single": [0.3] * 10,
            "precipitation_probability_max_ecmwf_aifs025_single": [25.0] * 10,
            "wind_speed_10m_max_ecmwf_aifs025_single": [9.5] * 10,
            "wind_gusts_10m_max_ecmwf_aifs025_single": [None] * 10,
            "weather_code_ecmwf_aifs025_single": [2] * 10,
            "temperature_2m_min_icon_global": [1.2] * 8 + [None, None],
            "temperature_2m_max_icon_global": [7.8] * 8 + [None, None],
            "precipitation_sum_icon_global": [0.2] * 8 + [None, None],
            "precipitation_probability_max_icon_global": [20.0] * 8 + [None, None],
            "wind_speed_10m_max_icon_global": [9.0] * 8 + [None, None],
            "wind_gusts_10m_max_icon_global": [16.0] * 8 + [None, None],
            "weather_code_icon_global": [2] * 8 + [None, None],
            "temperature_2m_min_gfs_global": [2.0] * 10,
            "temperature_2m_max_gfs_global": [9.0] * 10,
            "precipitation_sum_gfs_global": [0.0] * 10,
            "precipitation_probability_max_gfs_global": [10.0] * 10,
            "wind_speed_10m_max_gfs_global": [11.0] * 10,
            "wind_gusts_10m_max_gfs_global": [19.0] * 10,
            "weather_code_gfs_global": [1] * 10,
        },
        "hourly": {
            "time": ["2026-12-10T12:00", "2026-12-11T12:00"],
            "temperature_2m_ecmwf_ifs025": [7.5, 8.2],
            "precipitation_ecmwf_ifs025": [0.0, 0.4],
            "precipitation_probability_ecmwf_ifs025": [15.0, 65.0],
            "temperature_2m_ecmwf_aifs025_single": [7.8, 8.4],
            "precipitation_ecmwf_aifs025_single": [0.0, 0.2],
            "precipitation_probability_ecmwf_aifs025_single": [12.0, 50.0],
            "temperature_2m_icon_global": [7.1, 7.9],
            "precipitation_icon_global": [0.0, 0.1],
            "precipitation_probability_icon_global": [10.0, 45.0],
            "temperature_2m_gfs_global": [8.1, 8.8],
            "precipitation_gfs_global": [0.0, 0.0],
            "precipitation_probability_gfs_global": [5.0, 20.0],
        },
    }
    respx.get(
        FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}
    ).mock(return_value=httpx.Response(200, json=payload))

    res = await fetch_long_range_global(45.4642, 9.1900, forecast_days=10)
    assert res.degraded is False
    assert list(res.daily_models.keys()) == [
        "ecmwf_ifs025",
        "ecmwf_aifs025_single",
        "icon_global",
        "gfs_global",
    ]
    assert len(res.daily_models["ecmwf_ifs025"]) == 10
    assert len(res.daily_models["ecmwf_aifs025_single"]) == 10
    assert res.daily_models["ecmwf_aifs025_single"][0].wind_gust_max_kmh is None
    assert len(res.daily_models["icon_global"]) == 8
    assert len(res.daily_models["gfs_global"]) == 10
    assert len(res.days) == 10
    assert res.days[0].temp_max_c == pytest.approx(8.0)

    assert list(res.hourly_models.keys()) == [
        "ecmwf_ifs025",
        "ecmwf_aifs025_single",
        "icon_global",
        "gfs_global",
    ]
    assert res.hourly_models["ecmwf_ifs025"][1].precip_prob_pct == pytest.approx(65.0)
    assert res.hourly_models["ecmwf_aifs025_single"][1].precip_prob_pct == pytest.approx(50.0)
    assert res.hourly_models["icon_global"][1].precip_prob_pct == pytest.approx(45.0)
    assert res.hourly_models["gfs_global"][1].precip_prob_pct == pytest.approx(20.0)
    assert res.hourly[0].time == "2026-12-10T12:00Z"


@respx.mock
async def test_open_meteo_env_url_and_api_key_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_url = "https://custom.open-meteo.local/v1/forecast"
    monkeypatch.setenv("OPEN_METEO_API_URL", custom_url)
    monkeypatch.setenv("OPEN_METEO_API_KEY", "test-key-xyz")
    ecmwf_payload = _load_fixture("open_meteo_ecmwf.json")
    route = respx.get(custom_url).mock(
        return_value=httpx.Response(200, json=ecmwf_payload)
    )

    res = await fetch_long_range_global(45.4642, 9.1900, forecast_days=2)
    assert res.degraded is False
    assert route.called
    assert route.calls.last.request.url.params.get("apikey") == "test-key-xyz"


@respx.mock
async def test_open_meteo_long_range_ecmwf_outage_fallback() -> None:
    payload = {
        "latitude": 45.46,
        "longitude": 9.19,
        "timezone": "UTC",
        "daily": {
            "time": ["2026-12-10", "2026-12-11"],
            "temperature_2m_min_ecmwf_ifs025": [None, None],
            "temperature_2m_max_ecmwf_ifs025": [None, None],
            "precipitation_sum_ecmwf_ifs025": [None, None],
            "temperature_2m_min_icon_global": [1.5, 2.0],
            "temperature_2m_max_icon_global": [7.5, 8.0],
            "precipitation_sum_icon_global": [0.0, 1.0],
            "temperature_2m_min_gfs_global": [2.0, 2.5],
            "temperature_2m_max_gfs_global": [8.5, 9.0],
            "precipitation_sum_gfs_global": [0.2, 0.4],
        },
        "hourly": {
            "time": ["2026-12-10T12:00"],
            "temperature_2m_ecmwf_ifs025": [None],
            "temperature_2m_icon_global": [7.0],
            "temperature_2m_gfs_global": [8.0],
        },
    }
    respx.get(
        FORECAST_URL, params__contains={"models": ",".join(LONG_RANGE_MODELS)}
    ).mock(return_value=httpx.Response(200, json=payload))

    res = await fetch_long_range_global(45.4642, 9.1900, forecast_days=2)
    assert list(res.daily_models.keys()) == ["icon_global", "gfs_global"]
    assert len(res.days) == 2
    assert res.days[0].temp_max_c == pytest.approx(7.5)
    assert list(res.hourly_models.keys()) == ["icon_global", "gfs_global"]
    assert res.hourly[0].temp_c == pytest.approx(7.0)


@respx.mock
async def test_dpc_radar_sanitizes_presigned_url_in_warning_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    ts_ms = int(now.timestamp() * 1000)
    s3_url = (
        "https://radar-bucket.s3.eu-south-1.amazonaws.com/vmi.tif"
        "?X-Amz-Signature=SECRET_TOKEN_XYZ&X-Amz-Credential=FAKECRED"
    )
    respx.get(DPC_RADAR_LAST_URL).mock(
        return_value=httpx.Response(200, json={"productDate": ts_ms})
    )
    respx.post(DPC_RADAR_DOWNLOAD_URL).mock(
        return_value=httpx.Response(200, json={"url": s3_url})
    )
    respx.get(s3_url).mock(return_value=httpx.Response(403, text="Forbidden"))

    with caplog.at_level("WARNING", logger="po_valley_meteo.sources.dpc_radar"):
        summary = await fetch_dpc_radar(45.4642, 9.1900, now=now)

    assert summary.status == "unavailable"
    joined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "HTTP 403" in joined
    assert "radar-bucket.s3.eu-south-1.amazonaws.com/vmi.tif" in joined
    assert "SECRET_TOKEN_XYZ" not in joined
    assert "X-Amz-Signature" not in joined
    assert "FAKECRED" not in joined
