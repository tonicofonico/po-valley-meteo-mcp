"""Async Protezione Civile (pcm-dpc) criticality alerts connector via Git Trees & TopoJSON."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time as time_mod
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

from po_valley_meteo import HTTP_USER_AGENT
from po_valley_meteo.cache import (
    MAX_STALE_FORECAST_S,
    TTL_DPC_ALERTS,
    TTL_DPC_ZONE,
    AsyncCache,
)
from po_valley_meteo.models import AlertLevel, DpcAlert
from po_valley_meteo.sources.http_logging import log_http_failure, sanitize_url

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 6.0
MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MB

DPC_REPO = "pcm-dpc/DPC-Bollettini-Criticita-Idrogeologica-Idraulica"
DPC_ROOT_TREE_URL = f"https://api.github.com/repos/{DPC_REPO}/git/trees/master"
DPC_TREE_BASE_URL = f"https://api.github.com/repos/{DPC_REPO}/git/trees"
DPC_RAW_FILES_BASE = f"https://raw.githubusercontent.com/{DPC_REPO}/master/files"

_ALLOWED_DPC_HOSTS = frozenset({"api.github.com", "raw.githubusercontent.com"})
_BULLETIN_FILE_RE = re.compile(r"^(\d{8})_(\d{4})\.json$")
ROME_TZ = ZoneInfo("Europe/Rome")

# Official Lombardia alert zones mapping (IM-XX / Lomb-XX <-> TopoJSON "Nome zona")
LOMBARDIA_ZONE_NAMES: dict[str, str] = {
    "IM-01": "Valchiavenna",
    "IM-02": "Media-bassa Valtellina",
    "IM-03": "Alta Valtellina",
    "IM-04": "Laghi e Prealpi Varesine",
    "IM-05": "Lario e Prealpi occidentali",
    "IM-06": "Orobie bergamasche",
    "IM-07": "Valcamonica",
    "IM-08": "Laghi e Prealpi orientali",
    "IM-09": "Nodo Idraulico di Milano",
    "IM-10": "Pianura centrale",
    "IM-11": "Alta pianura orientale",
    "IM-12": "Bassa pianura occidentale",
    "IM-13": "Bassa pianura centro-occidentale",
    "IM-14": "Bassa pianura centro-orientale",
    "IM-15": "Bassa pianura orientale",
    "IM-16": "Appennino pavese",
}
_NAME_TO_IM_CODE: dict[str, str] = {v.lower(): k for k, v in LOMBARDIA_ZONE_NAMES.items()}

_SEVERITY_RANK: dict[AlertLevel, int] = {
    "unknown": -1,
    "green": 0,
    "yellow": 1,
    "orange": 2,
    "red": 3,
}


def _validate_dpc_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_DPC_HOSTS:
        raise ValueError(f"Disallowed DPC URL: {url}")


def _github_token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12] if token else ""


async def _github_api_get_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[Any, bool]:
    """Fetch JSON from api.github.com with optional GITHUB_TOKEN and 401 anonymous fallback."""
    parsed = urlparse(url)
    if parsed.hostname != "api.github.com":
        raise ValueError(f"Refusing GitHub API helper for non-API host: {url}")

    base_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": HTTP_USER_AGENT,
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    headers = dict(base_headers)
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        payload = await _bounded_get_json(http, url, headers=headers, timeout=timeout)
        return payload, False
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 401 and token:
            logger.warning("GITHUB_TOKEN rejected (HTTP 401); falling back to anonymous request")
            payload = await _bounded_get_json(http, url, headers=base_headers, timeout=timeout)
            return payload, True
        if status == 403:
            remaining = exc.response.headers.get("X-RateLimit-Remaining")
            safe_url = sanitize_url(url)
            if remaining == "0":
                logger.warning("GitHub API rate limit exhausted (HTTP 403) on %s", safe_url)
            else:
                logger.warning("GitHub API returned HTTP 403 on %s", safe_url)
        raise


async def _bounded_get_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Any:
    _validate_dpc_url(url)
    async with http.stream("GET", url, headers=headers, timeout=timeout) as resp:
        resp.raise_for_status()
        cl = resp.headers.get("content-length")
        if cl is not None:
            try:
                if int(cl) > MAX_RESPONSE_BYTES:
                    raise ValueError("DPC response Content-Length exceeds limit")
            except ValueError as exc:
                if "exceeds limit" in str(exc):
                    raise
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > MAX_RESPONSE_BYTES:
                raise ValueError("DPC response body exceeds size limit")
    return json.loads(bytes(buf).decode("utf-8"))


def _map_criticality(raw: Any) -> AlertLevel:
    text = str(raw or "").strip().lower()
    if not text:
        return "unknown"
    if any(k in text for k in ("ross", "elevat", "red")):
        return "red"
    if any(k in text for k in ("aranc", "moderat", "orange")):
        return "orange"
    if any(k in text for k in ("giall", "ordinar", "yellow")):
        return "yellow"
    if any(k in text for k in ("nessuna", "assenza", "verde", "green")):
        return "green"
    return "unknown"


def _max_level(*levels: AlertLevel) -> AlertLevel:
    known = [lvl for lvl in levels if lvl != "unknown"]
    if not known:
        return "unknown"
    return max(known, key=lambda lvl: _SEVERITY_RANK[lvl])


def _unknown_alert(zone: str, *, date_str: str | None = None, stale: bool = True) -> DpcAlert:
    return DpcAlert(
        zone=zone,
        date=date_str,
        level="unknown",
        hydrogeo="unknown",
        hydraulic="unknown",
        storms="unknown",
        status="unknown",
        stale=stale,
    )


def _zone_aliases(zone: str) -> tuple[set[str], set[str]]:
    """Return (code_aliases_upper, exact_nome_zona_lower)."""
    norm = zone.strip().upper()
    code_aliases = {norm}
    nome_aliases: set[str] = {zone.strip().lower()}

    im_code: str | None = None
    if norm.startswith("IM-"):
        im_code = norm
        code_aliases.add(f"LOMB-{norm[3:]}")
    elif norm.startswith("LOMB-"):
        im_code = f"IM-{norm[5:]}"
        code_aliases.add(im_code)

    if im_code and im_code in LOMBARDIA_ZONE_NAMES:
        nome_aliases.add(LOMBARDIA_ZONE_NAMES[im_code].lower())
    elif zone.strip().lower() in _NAME_TO_IM_CODE:
        mapped_im = _NAME_TO_IM_CODE[zone.strip().lower()]
        code_aliases.add(mapped_im)
        code_aliases.add(f"LOMB-{mapped_im[3:]}")

    return code_aliases, nome_aliases


def _decode_topo_arc(
    arc_idx: int,
    arcs: list[Any],
    transform: dict[str, Any] | None,
) -> list[tuple[float, float]]:
    reverse = arc_idx < 0
    real_idx = ~arc_idx if reverse else arc_idx
    if real_idx < 0 or real_idx >= len(arcs):
        return []
    raw_arc = arcs[real_idx]
    if not isinstance(raw_arc, list):
        return []

    sx, sy = 1.0, 1.0
    tx, ty = 0.0, 0.0
    if isinstance(transform, dict):
        scale = transform.get("scale")
        translate = transform.get("translate")
        if isinstance(scale, list) and len(scale) >= 2:
            sx, sy = float(scale[0]), float(scale[1])
        if isinstance(translate, list) and len(translate) >= 2:
            tx, ty = float(translate[0]), float(translate[1])

    pts: list[tuple[float, float]] = []
    cx, cy = 0.0, 0.0
    for step in raw_arc:
        if not isinstance(step, list) or len(step) < 2:
            continue
        cx += float(step[0])
        cy += float(step[1])
        pts.append((tx + cx * sx, ty + cy * sy))

    if reverse:
        pts.reverse()
    return pts


def _decode_ring(
    arc_refs: list[int],
    arcs: list[Any],
    transform: dict[str, Any] | None,
) -> list[tuple[float, float]]:
    ring: list[tuple[float, float]] = []
    for idx in arc_refs:
        seg = _decode_topo_arc(int(idx), arcs, transform)
        if ring and seg and ring[-1] == seg[0]:
            ring.extend(seg[1:])
        else:
            ring.extend(seg)
    return ring


def _point_in_ring(lon: float, lat: float, ring: list[tuple[float, float]]) -> bool:
    if len(ring) < 3:
        return False
    inside = False
    j = len(ring) - 1
    for i, (xi, yi) in enumerate(ring):
        xj, yj = ring[j]
        if ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / (yj - yi + 1e-18) + xi
        ):
            inside = not inside
        j = i
    return inside


def _point_in_topo_geometry(
    lon: float,
    lat: float,
    geom: dict[str, Any],
    arcs: list[Any],
    transform: dict[str, Any] | None,
) -> bool:
    gtype = geom.get("type")
    garcs = geom.get("arcs")
    if not isinstance(garcs, list):
        return False

    polygons: list[list[list[int]]] = []
    if gtype == "Polygon":
        polygons = [garcs]
    elif gtype == "MultiPolygon":
        polygons = [p for p in garcs if isinstance(p, list)]
    else:
        return False

    for poly in polygons:
        if not poly:
            continue
        outer = _decode_ring(poly[0], arcs, transform)
        if not _point_in_ring(lon, lat, outer):
            continue
        in_hole = any(
            _point_in_ring(lon, lat, _decode_ring(hole, arcs, transform)) for hole in poly[1:]
        )
        if not in_hole:
            return True
    return False


def _iter_geometries(payload: Any) -> list[dict[str, Any]] | None:
    if not isinstance(payload, dict):
        return None
    features = payload.get("features")
    if isinstance(features, list):
        return [
            f
            for f in features
            if isinstance(f, dict) and isinstance(f.get("properties"), dict)
        ]
    objects = payload.get("objects")
    if isinstance(objects, dict):
        geoms: list[dict[str, Any]] = []
        for obj in objects.values():
            if not isinstance(obj, dict):
                continue
            raw_geoms = obj.get("geometries")
            if isinstance(raw_geoms, list):
                geoms.extend(
                    g
                    for g in raw_geoms
                    if isinstance(g, dict) and isinstance(g.get("properties"), dict)
                )
        return geoms
    return None


def _props_to_alert(props: dict[str, Any], zone_label: str, date_str: str | None) -> DpcAlert:
    general = _map_criticality(
        props.get("Rappresentata nella mappa")
        or props.get("Criticita")
        or props.get("criticita")
    )
    hydrogeo_raw = (
        props.get("Per rischio idrogeologico")
        or props.get("Idrogeo")
        or props.get("idrogeologico")
        or props.get("criticita_idrogeologica")
    )
    hydraulic_raw = (
        props.get("Per rischio idraulico")
        or props.get("Idraulico")
        or props.get("idraulico")
        or props.get("criticita_idraulica")
    )
    storms_raw = (
        props.get("Per rischio temporali")
        or props.get("Temporali")
        or props.get("temporali")
        or props.get("criticita_temporali")
    )

    hydrogeo = _map_criticality(hydrogeo_raw) if hydrogeo_raw is not None else general
    hydraulic = _map_criticality(hydraulic_raw) if hydraulic_raw is not None else general
    storms = _map_criticality(storms_raw) if storms_raw is not None else general
    overall = _max_level(hydrogeo, hydraulic, storms, general)

    if overall == "unknown":
        return _unknown_alert(zone_label, date_str=date_str, stale=False)

    raw_date = date_str or props.get("data") or props.get("date") or props.get("giorno")
    return DpcAlert(
        zone=zone_label,
        date=str(raw_date) if raw_date is not None else None,
        level=overall,
        hydrogeo=hydrogeo,
        hydraulic=hydraulic,
        storms=storms,
        status="ok",
        stale=False,
    )


def _extract_zone_alert(
    payload: Any,
    zone: str,
    *,
    date_str: str | None = None,
) -> DpcAlert:
    geoms = _iter_geometries(payload)
    if geoms is None:
        return _unknown_alert(zone.strip().upper(), date_str=date_str, stale=True)

    target_norm = zone.strip().upper()
    code_aliases, nome_aliases = _zone_aliases(zone)

    for geom in geoms:
        props = geom["properties"]
        feat_code = str(
            props.get("Zona_all")
            or props.get("zona_allerta")
            or props.get("Zona")
            or props.get("cod_zona")
            or props.get("zone")
            or ""
        ).strip().upper()
        feat_name = str(props.get("Nome zona") or props.get("nome_zona") or "").strip().lower()

        if (feat_code and feat_code in code_aliases) or (feat_name and feat_name in nome_aliases):
            return _props_to_alert(props, target_norm, date_str)

    return _unknown_alert(target_norm, date_str=date_str, stale=False)


def _resolve_zone_from_topo(
    payload: Any,
    *,
    lat: float | None = None,
    lon: float | None = None,
    place_name: str | None = None,
) -> str | None:
    geoms = _iter_geometries(payload)
    if not geoms:
        return None

    # 1. Municipality name match in "Comuni" (prefer Lombardia zones)
    if place_name:
        target_city = place_name.strip().lower()
        for prefer_lombardia in (True, False):
            for geom in geoms:
                props = geom["properties"]
                nome_zona = str(props.get("Nome zona") or "").strip()
                mapped_im = _NAME_TO_IM_CODE.get(nome_zona.lower())
                if prefer_lombardia and mapped_im is None:
                    continue
                comuni = props.get("Comuni")
                if isinstance(comuni, list) and any(
                    isinstance(c, str) and c.strip().lower() == target_city for c in comuni
                ):
                    return mapped_im or nome_zona or None

    # 2. Pure-Python TopoJSON point-in-polygon fallback
    if lat is not None and lon is not None and isinstance(payload, dict):
        arcs = payload.get("arcs")
        transform = payload.get("transform")
        if isinstance(arcs, list):
            for prefer_lombardia in (True, False):
                for geom in geoms:
                    props = geom["properties"]
                    nome_zona = str(props.get("Nome zona") or "").strip()
                    mapped_im = _NAME_TO_IM_CODE.get(nome_zona.lower())
                    if prefer_lombardia and mapped_im is None:
                        continue
                    if _point_in_topo_geometry(lon, lat, geom, arcs, transform):
                        return mapped_im or nome_zona or None

    return None


def _parse_manifest_date(manifest: dict[str, Any], filename: str) -> date | None:
    raw_date = manifest.get("date")
    if isinstance(raw_date, str) and raw_date.strip():
        text = raw_date.strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(ROME_TZ).date()
        except ValueError:
            pass
    m = _BULLETIN_FILE_RE.match(filename)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y%m%d").date()
        except ValueError:
            return None
    return None


async def _fetch_latest_bulletin_topo(
    *,
    target_date: date,
    cache: AsyncCache | None,
    http: httpx.AsyncClient,
    timeout: float,
) -> tuple[dict[str, Any], str, bool]:
    slot_key = target_date.isoformat()
    cache_key = f"dpc_alerts:topo:{slot_key}"
    manifest_cache_key = "dpc_alerts:latest_manifest"
    current_token = os.environ.get("GITHUB_TOKEN", "").strip()
    current_fp = _github_token_fingerprint(current_token)

    cached_manifest_entry: dict[str, Any] | None = None
    if cache is not None:
        m_cached = await cache.get(manifest_cache_key)
        if m_cached is not None and isinstance(m_cached.value, dict):
            cached_manifest_entry = m_cached.value

    if cache is not None:
        cached_topo = await cache.get(cache_key)
        if cached_topo is not None and isinstance(cached_topo.value, dict):
            cached_expired = bool(
                current_token
                and cached_manifest_entry is not None
                and cached_manifest_entry.get("token_expired")
                and cached_manifest_entry.get("token_fp") == current_fp
            )
            return cached_topo.value, slot_key, cached_expired

    manifest: dict[str, Any] | None = None
    latest_name = ""
    bulletin_date: date | None = None
    token_expired = False

    if cached_manifest_entry is not None:
        cached_fp = str(cached_manifest_entry.get("token_fp") or "")
        cached_expired_flag = bool(cached_manifest_entry.get("token_expired"))
        if not (current_token and cached_expired_flag and cached_fp != current_fp):
            raw_m = cached_manifest_entry.get("manifest")
            raw_bdate = cached_manifest_entry.get("bulletin_date")
            raw_name = cached_manifest_entry.get("filename")
            if isinstance(raw_m, dict) and isinstance(raw_bdate, str) and isinstance(raw_name, str):
                try:
                    bulletin_date = date.fromisoformat(raw_bdate)
                    manifest = raw_m
                    latest_name = raw_name
                    token_expired = bool(current_token and cached_expired_flag)
                except ValueError:
                    manifest = None

    if manifest is None or bulletin_date is None:
        root_tree, exp1 = await _github_api_get_json(http, DPC_ROOT_TREE_URL, timeout=timeout)
        if not isinstance(root_tree, dict) or not isinstance(root_tree.get("tree"), list):
            raise ValueError("Invalid DPC root git tree response")

        files_sha = next(
            (
                item["sha"]
                for item in root_tree["tree"]
                if isinstance(item, dict) and item.get("path") == "files" and item.get("sha")
            ),
            None,
        )
        if not isinstance(files_sha, str):
            raise ValueError("Missing 'files' subtree in DPC repository")

        files_tree, exp2 = await _github_api_get_json(
            http, f"{DPC_TREE_BASE_URL}/{files_sha}", timeout=timeout
        )
        if not isinstance(files_tree, dict) or not isinstance(files_tree.get("tree"), list):
            raise ValueError("Invalid DPC files git tree response")

        candidates = [
            item["path"]
            for item in files_tree["tree"]
            if isinstance(item, dict)
            and isinstance(item.get("path"), str)
            and _BULLETIN_FILE_RE.match(item["path"])
        ]
        if not candidates:
            raise ValueError("No DPC bulletin JSON files found in repository tree")

        candidates.sort(reverse=True)
        latest_name = candidates[0]
        manifest = await _bounded_get_json(
            http, f"{DPC_RAW_FILES_BASE}/{latest_name}", timeout=timeout
        )
        if not isinstance(manifest, dict):
            raise ValueError("Invalid DPC manifest JSON payload")

        bulletin_date = _parse_manifest_date(manifest, latest_name)
        if bulletin_date is None:
            raise ValueError("Cannot determine DPC bulletin validity date")

        token_expired = exp1 or exp2
        if cache is not None:
            await cache.set(
                manifest_cache_key,
                {
                    "filename": latest_name,
                    "manifest": manifest,
                    "bulletin_date": bulletin_date.isoformat(),
                    "token_expired": token_expired,
                    "token_fp": current_fp,
                },
                source="dpc_alerts_manifest",
                ttl_seconds=TTL_DPC_ALERTS,
            )

    if target_date not in (bulletin_date, bulletin_date + timedelta(days=1)):
        raise ValueError(
            f"DPC bulletin ({bulletin_date}) expired or outside validity for {target_date}"
        )

    # Direct GeoJSON/TopoJSON (non-manifest) support after validity gate
    if "features" in manifest or "objects" in manifest:
        if cache is not None:
            await cache.set(
                cache_key, manifest, source="dpc_alerts_topo", ttl_seconds=TTL_DPC_ALERTS
            )
        return manifest, slot_key, token_expired

    bucket = (
        manifest.get("today")
        if target_date == bulletin_date
        else manifest.get("tomorrow")
    )

    if not isinstance(bucket, dict) or not isinstance(bucket.get("topo_json"), str):
        raise ValueError("Missing topo_json URL in DPC bulletin manifest")

    topo_url = bucket["topo_json"].strip()
    topo_payload = await _bounded_get_json(http, topo_url, timeout=timeout)
    if not isinstance(topo_payload, dict):
        raise ValueError("Invalid DPC TopoJSON payload")

    if cache is not None:
        await cache.set(
            cache_key, topo_payload, source="dpc_alerts_topo", ttl_seconds=TTL_DPC_ALERTS
        )
    return topo_payload, slot_key, token_expired


async def resolve_dpc_zone(
    lat: float,
    lon: float,
    place_name: str | None = None,
    *,
    target_date: date | None = None,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> str | None:
    """Resolve DPC alert zone code (e.g. IM-09) from municipality name or coordinates."""
    norm_place = (place_name or "").strip().lower()
    zone_cache_key = f"dpc_zone:{norm_place}:{lat:.3f},{lon:.3f}"
    if cache is not None:
        cached_zone = await cache.get(zone_cache_key)
        if cached_zone is not None and isinstance(cached_zone.value, dict):
            z_val = cached_zone.value.get("zone")
            if isinstance(z_val, str) and z_val:
                return z_val

    ref_date = target_date or datetime.now(ROME_TZ).date()
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout, headers={"User-Agent": HTTP_USER_AGENT})
    req_t0 = time_mod.perf_counter()
    try:
        topo_payload, _, _ = await _fetch_latest_bulletin_topo(
            target_date=ref_date, cache=cache, http=http, timeout=timeout
        )
        zone = _resolve_zone_from_topo(topo_payload, lat=lat, lon=lon, place_name=place_name)
        if zone and cache is not None:
            await cache.set(
                zone_cache_key,
                {"zone": zone},
                source="dpc_zone",
                ttl_seconds=TTL_DPC_ZONE,
            )
        return zone
    except (httpx.HTTPError, ValueError) as exc:
        log_http_failure(
            logger,
            source="dpc_alerts",
            operation="resolve_zone",
            exc=exc,
            duration_ms=(time_mod.perf_counter() - req_t0) * 1000.0,
        )
        return None
    finally:
        if owns_client:
            await http.aclose()


async def fetch_dpc_alerts(
    zone: str | None,
    *,
    lat: float | None = None,
    lon: float | None = None,
    place_name: str | None = None,
    target_date: date | None = None,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> DpcAlert:
    """Fetch DPC alert level for a zone (or resolved via Comuni/TopoJSON); never silent green."""
    ref_date = target_date or datetime.now(ROME_TZ).date()
    date_str = ref_date.isoformat()
    norm_zone = zone.strip().upper() if zone and zone.strip() else ""
    cache_key = (
        f"dpc_alerts:{norm_zone}:{date_str}"
        if norm_zone
        else f"dpc_alerts:loc:{lat or 0:.3f},{lon or 0:.3f}:{date_str}"
    )

    if cache is not None:
        cached = await cache.get(cache_key)
        if cached is not None and isinstance(cached.value, dict):
            try:
                cached_alert = DpcAlert.model_validate(cached.value)
                if cached_alert.date == date_str and cached_alert.status == "ok":
                    has_token = bool(os.environ.get("GITHUB_TOKEN", "").strip())
                    if cached_alert.github_token_expired and not has_token:
                        return cached_alert.model_copy(update={"github_token_expired": False})
                    return cached_alert
            except ValueError:
                pass

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout, headers={"User-Agent": HTTP_USER_AGENT})
    req_t0 = time_mod.perf_counter()
    try:
        topo_payload, validity_str, token_expired = await _fetch_latest_bulletin_topo(
            target_date=ref_date, cache=cache, http=http, timeout=timeout
        )
        resolved_zone = norm_zone or _resolve_zone_from_topo(
            topo_payload, lat=lat, lon=lon, place_name=place_name
        )
        if not resolved_zone:
            return _unknown_alert("UNKNOWN", date_str=validity_str, stale=False).model_copy(
                update={"github_token_expired": token_expired}
            )

        alert = _extract_zone_alert(topo_payload, resolved_zone, date_str=validity_str)
        if token_expired:
            alert = alert.model_copy(update={"github_token_expired": True})
        if cache is not None and alert.status == "ok":
            await cache.set(
                cache_key,
                alert.model_dump(),
                source="dpc_alerts",
                ttl_seconds=TTL_DPC_ALERTS,
            )
        return alert
    except (httpx.HTTPError, ValueError) as exc:
        log_http_failure(
            logger,
            source="dpc_alerts",
            operation="fetch_bulletin",
            exc=exc,
            duration_ms=(time_mod.perf_counter() - req_t0) * 1000.0,
        )
        if cache is not None:
            stale = await cache.get(
                cache_key, allow_stale=True, max_stale_s=MAX_STALE_FORECAST_S
            )
            if stale is not None and isinstance(stale.value, dict):
                try:
                    stale_alert = DpcAlert.model_validate(stale.value)
                    if stale_alert.date == date_str and stale_alert.status == "ok":
                        return stale_alert.model_copy(update={"stale": True})
                except ValueError:
                    pass
        return _unknown_alert(norm_zone or "UNKNOWN", date_str=date_str, stale=True)
    finally:
        if owns_client:
            await http.aclose()
