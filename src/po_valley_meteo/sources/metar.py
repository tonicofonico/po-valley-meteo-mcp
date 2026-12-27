"""Async AviationWeather METAR connector for Lombard/Po Valley airports."""

from __future__ import annotations

import logging
import re
import time as time_mod
from datetime import UTC, datetime
from fractions import Fraction
from typing import Any

import httpx

from po_valley_meteo import HTTP_USER_AGENT
from po_valley_meteo.cache import TTL_METAR, AsyncCache
from po_valley_meteo.models import MetarObservation
from po_valley_meteo.sources.arpa_lombardia import haversine_km
from po_valley_meteo.sources.http_logging import log_http_failure

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 4.0
METAR_API_URL = "https://aviationweather.gov/api/data/metar"

PO_VALLEY_AIRPORTS: dict[str, tuple[float, float]] = {
    "LIML": (45.4451, 9.2767),
    "LIMC": (45.6306, 8.7281),
    "LIME": (45.6739, 9.7042),
    "LIPO": (45.4289, 10.3306),
    "LIPX": (45.3957, 10.8885),
    "LIMS": (44.9131, 9.7233),
    "LIMN": (45.5294, 8.6692),
}

_DIR_VIS_RE = re.compile(r"\b(\d{4})(?:NE|NW|SE|SW|N|S|E|W)\b")


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if num == num else None


def _parse_statute_miles_to_m(visib: Any) -> int | None:
    if visib is None:
        return None
    if isinstance(visib, (int, float)):
        return min(10000, max(0, int(round(float(visib) * 1609.34))))

    text = str(visib).strip()
    if not text:
        return None
    if text.endswith("+"):
        return 10000

    try:
        if " " in text:
            whole_s, frac_s = text.split(None, 1)
            miles = float(whole_s) + float(Fraction(frac_s))
        elif "/" in text:
            miles = float(Fraction(text))
        else:
            miles = float(text)
    except (ValueError, ZeroDivisionError):
        return None

    return min(10000, max(0, int(round(miles * 1609.34))))


def _parse_iso_ts(raw: Any) -> str | None:
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw), tz=UTC).isoformat()
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        iso = f"{text[:-1]}+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).isoformat()
        except ValueError:
            return None
    return None


def _parse_observed_at(item: dict[str, Any]) -> str | None:
    for key in ("obsTime", "reportTime", "receiptTime"):
        parsed = _parse_iso_ts(item.get(key))
        if parsed is not None:
            return parsed
    return None


def _parse_metar_item(
    item: dict[str, Any],
    icao: str,
    distance_km: float,
) -> MetarObservation | None:
    observed_at = _parse_observed_at(item)
    if observed_at is None:
        return None

    raw_ob = str(item.get("rawOb") or "")
    wx_string = str(item.get("wxString") or "").strip() or None
    vis_m = _parse_statute_miles_to_m(item.get("visib"))

    if vis_m is None and "CAVOK" in raw_ob.upper():
        vis_m = 10000

    dir_matches = [int(m) for m in _DIR_VIS_RE.findall(raw_ob.upper())]
    if dir_matches:
        min_dir = min(dir_matches)
        if vis_m is None or min_dir < vis_m:
            vis_m = min_dir

    wx_upper = (wx_string or "").upper()
    wx_tokens = set(wx_upper.split())
    has_freezing_fog = "FZFG" in wx_upper
    has_freezing_precip = "FZRA" in wx_upper or "FZDZ" in wx_upper
    has_fog = ("FG" in wx_upper) or (
        "BR" in wx_tokens and vis_m is not None and vis_m <= 1500
    )

    raw_temp = _to_float(item.get("temp"))
    raw_dewp = _to_float(item.get("dewp"))
    raw_wspd_kt = _to_float(item.get("wspd"))
    raw_wgst_kt = _to_float(item.get("wgst"))
    raw_wdir = _to_float(item.get("wdir"))

    return MetarObservation(
        icao=icao,
        distance_km=round(distance_km, 2),
        observed_at=observed_at,
        temp_c=round(raw_temp, 1) if raw_temp is not None else None,
        dew_point_c=round(raw_dewp, 1) if raw_dewp is not None else None,
        wind_kmh=round(raw_wspd_kt * 1.852, 1) if raw_wspd_kt is not None else None,
        wind_gust_kmh=round(raw_wgst_kt * 1.852, 1) if raw_wgst_kt is not None else None,
        wind_dir_deg=(
            round(raw_wdir % 360.0, 1)
            if raw_wdir is not None and 0.0 <= raw_wdir <= 360.0
            else None
        ),
        visibility_m=vis_m,
        wx_string=wx_string,
        has_fog=has_fog,
        has_freezing_fog=has_freezing_fog,
        has_freezing_precip=has_freezing_precip,
    )


async def fetch_nearest_metar(
    lat: float,
    lon: float,
    *,
    max_km: float = 20.0,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> MetarObservation | None:
    """Fetch latest METAR from nearest Po Valley airport within max_km; returns None on failure."""
    nearest_icao: str | None = None
    nearest_dist = float("inf")
    for icao, (ap_lat, ap_lon) in PO_VALLEY_AIRPORTS.items():
        dist = haversine_km(lat, lon, ap_lat, ap_lon)
        if dist <= max_km and dist < nearest_dist:
            nearest_dist = dist
            nearest_icao = icao

    if nearest_icao is None:
        return None

    cache_key = f"metar:{nearest_icao}"
    if cache is not None:
        cached = await cache.get(cache_key)
        if cached is not None and isinstance(cached.value, dict):
            try:
                obs = MetarObservation.model_validate(cached.value)
                if obs.observed_at is not None:
                    return obs.model_copy(update={"distance_km": round(nearest_dist, 2)})
            except ValueError:
                pass

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout, headers={"User-Agent": HTTP_USER_AGENT})
    req_t0 = time_mod.perf_counter()
    try:
        resp = await http.get(
            METAR_API_URL,
            params={"ids": nearest_icao, "format": "json"},
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
            return None
        parsed_obs = _parse_metar_item(payload[0], nearest_icao, nearest_dist)
        if parsed_obs is None:
            return None
        if cache is not None:
            await cache.set(
                cache_key,
                parsed_obs.model_dump(),
                source="metar",
                ttl_seconds=TTL_METAR,
            )
        return parsed_obs
    except (httpx.HTTPError, ValueError) as exc:
        log_http_failure(
            logger,
            source="metar",
            operation="awc_metar",
            exc=exc,
            duration_ms=(time_mod.perf_counter() - req_t0) * 1000.0,
        )
        return None
    finally:
        if owns_client:
            await http.aclose()
