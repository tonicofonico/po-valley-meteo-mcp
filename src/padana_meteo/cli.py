"""Logging setup and live self-check CLI diagnostics."""

from __future__ import annotations

import asyncio
import logging
import sys
import time as time_mod
from typing import Any

import httpx

from padana_meteo import HTTP_USER_AGENT
from padana_meteo.cache import AsyncCache
from padana_meteo.config import load_config
from padana_meteo.formatter import to_compact_json
from padana_meteo.sources.arpa_lombardia import fetch_arpa_air_quality, fetch_arpa_weather
from padana_meteo.sources.dpc_alerts import fetch_dpc_alerts
from padana_meteo.sources.dpc_radar import fetch_dpc_radar
from padana_meteo.sources.metar import fetch_nearest_metar
from padana_meteo.sources.open_meteo import (
    fetch_cams_air_quality,
    fetch_long_range_global,
    fetch_short_range_lam,
)
from padana_meteo.tools.common import ROME_TZ, now_utc, resolve_place
from padana_meteo.tools.nowcast import run_nowcast_urban


def configure_logging() -> None:
    """Configure warning-level logging strictly on stderr (stdout is reserved for MCP stdio)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def run_self_check(location: str | None = None) -> int:
    """Run live connectivity & schema smoke checks against upstream sources."""
    cfg = load_config()
    loc_name = location.strip() if location and location.strip() else cfg.default_location
    now_utc_dt = now_utc()
    now_rome_dt = now_utc_dt.astimezone(ROME_TZ)

    async with (
        AsyncCache(":memory:") as cache,
        httpx.AsyncClient(timeout=6.0, headers={"User-Agent": HTTP_USER_AGENT}) as client,
    ):
        coords = await resolve_place(loc_name, cfg, cache=cache, client=client)
        print(f"Target: {coords.name or loc_name} ({coords.lat:.4f}, {coords.lon:.4f})")

        async def _probe(label: str, coro: Any) -> tuple[str, Any, float]:
            t0 = time_mod.perf_counter()
            try:
                val = await coro
                return label, val, (time_mod.perf_counter() - t0) * 1000.0
            except Exception as exc:  # noqa: BLE001
                return label, exc, (time_mod.perf_counter() - t0) * 1000.0

        probes = await asyncio.gather(
            _probe(
                "arpa_weather",
                fetch_arpa_weather(
                    coords.lat, coords.lon, cache=cache, client=client, now=now_utc_dt
                ),
            ),
            _probe(
                "arpa_air",
                fetch_arpa_air_quality(
                    coords.lat, coords.lon, cache=cache, client=client, now=now_utc_dt
                ),
            ),
            _probe(
                "dpc_radar",
                fetch_dpc_radar(
                    coords.lat, coords.lon, cache=cache, client=client, now=now_utc_dt
                ),
            ),
            _probe(
                "dpc_alerts",
                fetch_dpc_alerts(
                    coords.dpc_zone,
                    lat=coords.lat,
                    lon=coords.lon,
                    place_name=coords.name,
                    target_date=now_rome_dt.date(),
                    cache=cache,
                    client=client,
                ),
            ),
            _probe(
                "open_meteo_lam",
                fetch_short_range_lam(
                    coords.lat, coords.lon, forecast_days=2, cache=cache, client=client
                ),
            ),
            _probe(
                "open_meteo_global",
                fetch_long_range_global(
                    coords.lat, coords.lon, forecast_days=5, cache=cache, client=client
                ),
            ),
            _probe(
                "cams_aq",
                fetch_cams_air_quality(
                    coords.lat,
                    coords.lon,
                    forecast_days=2,
                    cache=cache,
                    client=client,
                    now=now_utc_dt,
                ),
            ),
            _probe(
                "metar",
                fetch_nearest_metar(coords.lat, coords.lon, cache=cache, client=client),
            ),
        )

        lam_ok = False
        for label, val, ms in probes:
            if isinstance(val, Exception):
                print(f"  [ERR ] {label:<18} ({ms:6.0f} ms) -> {val}")
            elif label == "arpa_weather":
                print(
                    f"  [OK  ] {label:<18} ({ms:6.0f} ms) -> "
                    f"src={val.src}, temp={val.temp_c}, station={val.station_name}"
                )
            elif label == "arpa_air":
                print(
                    f"  [OK  ] {label:<18} ({ms:6.0f} ms) -> "
                    f"src={val.src}, pm25={val.pm25}, pm10={val.pm10}"
                )
            elif label == "dpc_radar":
                tag = "OK  " if val.status != "unavailable" else "WARN"
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"status={val.status}, active={val.active}, cls={val.intensity_class}"
                )
            elif label == "dpc_alerts":
                tag = "OK  " if val.status == "ok" else "WARN"
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"zone={val.zone}, level={val.level}, token_expired={val.github_token_expired}"
                )
            elif label == "open_meteo_lam":
                lam_ok = not val.degraded and bool(val.models)
                tag = "OK  " if lam_ok else "ERR "
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"models={list(val.models.keys())}, slots15={len(val.minutely_15)}"
                )
            elif label == "open_meteo_global":
                ec_ok = not val.degraded and bool(val.days)
                tag = "OK  " if ec_ok else "ERR "
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"models={list(val.daily_models.keys())}, days={len(val.days)}"
                )
            elif label == "cams_aq":
                cams_ok = not val.degraded and val.current is not None
                tag = "OK  " if cams_ok else "WARN"
                pm25_v = val.current.pm25 if val.current else None
                aod_v = val.current.aod if val.current else None
                print(f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> pm25={pm25_v}, aod={aod_v}")
            elif label == "metar":
                if val is None:
                    print(f"  [INFO] {label:<18} ({ms:6.0f} ms) -> no airport within 20km or empty")
                else:
                    print(
                        f"  [OK  ] {label:<18} ({ms:6.0f} ms) -> "
                        f"icao={val.icao}, vis_m={val.visibility_m}, fog={val.has_fog}"
                    )

        t0 = time_mod.perf_counter()
        nowcast = await run_nowcast_urban(
            loc_name, config=cfg, cache=cache, client=client, now=now_utc_dt
        )
        payload = to_compact_json(nowcast)
        nc_ms = (time_mod.perf_counter() - t0) * 1000.0
        budget_ok = len(payload) <= 1200
        nowcast_ok = nowcast.status == "ok" and budget_ok
        print(
            f"  [{'OK  ' if nowcast_ok else 'ERR '}] {'nowcast_urban':<18} ({nc_ms:6.0f} ms) -> "
            f"status={nowcast.status}, bytes={len(payload)}/1200"
        )
        return 0 if (lam_ok and nowcast_ok) else 1
