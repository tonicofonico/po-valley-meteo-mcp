"""Shared helpers for time parsing, location resolution, and hourly series handling."""

from __future__ import annotations

import math
import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx

from po_valley_meteo.cache import AsyncCache
from po_valley_meteo.config import AppConfig, resolve_location
from po_valley_meteo.models import AlertLevel, Coordinates, DpcAlert, HourlyPoint
from po_valley_meteo.sources.dpc_alerts import resolve_dpc_zone
from po_valley_meteo.sources.open_meteo import geocode_lombardia

ROME_TZ = ZoneInfo("Europe/Rome")
_VALID_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_AREA_LAT_RANGE = (44.0, 47.3)
_AREA_LON_RANGE = (6.8, 13.0)
_NON_TIME_HOURLY_FIELDS = tuple(f for f in HourlyPoint.model_fields if f != "time")


def validate_place_str(raw: str, field: str = "location") -> str:
    if not isinstance(raw, str):
        raise ValueError(f"Parametro {field} non valido.")
    text = raw.strip()
    if not text or len(text) > 100 or any(ord(c) < 32 for c in text):
        raise ValueError(
            f"Parametro {field} non valido: attesa stringa di 1-100 caratteri."
        )
    return text


def now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=ROME_TZ).astimezone(UTC)
    return now.astimezone(UTC)


def now_rome(now: datetime | None = None) -> datetime:
    return now_utc(now).astimezone(ROME_TZ)


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ROME_TZ).astimezone(UTC)
    return dt.astimezone(UTC)


def parse_iso_utc(
    raw: str,
    *,
    strict_dst: bool = False,
    prev_utc: datetime | None = None,
) -> datetime | None:
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        if strict_dst:
            raise ValueError(f"Timestamp ISO non valido: {raw}") from None
        return None

    if dt.tzinfo is not None:
        return dt.astimezone(UTC)

    cand0 = dt.replace(tzinfo=ROME_TZ, fold=0)
    rt0 = cand0.astimezone(UTC).astimezone(ROME_TZ)
    if rt0.replace(tzinfo=None) != dt:
        if strict_dst:
            raise ValueError(f"Orario inesistente per cambio ora legale (DST): {raw}")
        return None

    u0 = cand0.astimezone(UTC)
    u1 = dt.replace(tzinfo=ROME_TZ, fold=1).astimezone(UTC)
    if u0 != u1:
        if strict_dst:
            raise ValueError(
                f"Orario ambiguo al cambio ora autunnale (usa offset +02:00 o +01:00): {raw}"
            )
        if prev_utc is not None and u0 <= prev_utc:
            return u1
    return u0


def parse_iso_rome(raw: str) -> datetime | None:
    dt_utc = parse_iso_utc(raw)
    return dt_utc.astimezone(ROME_TZ) if dt_utc is not None else None


def parse_time_on_date(raw: str, ref_date: date) -> datetime:
    """Parse HH:MM or full ISO datetime strictly in Europe/Rome, returning UTC datetime."""
    text = raw.strip()
    if "T" in text:
        dt_utc = parse_iso_utc(text, strict_dst=True)
        if dt_utc is None:
            raise ValueError(f"Formato orario ISO non valido: {raw}")
        return dt_utc
    if not _VALID_TIME_RE.match(text):
        raise ValueError(f"Formato orario non valido (atteso HH:MM o ISO 8601): {raw}")
    hour = int(text[:2])
    minute = int(text[3:5])
    naive = datetime.combine(ref_date, time(hour, minute))
    dt_utc = parse_iso_utc(naive.isoformat(), strict_dst=True)
    assert dt_utc is not None
    return dt_utc


async def resolve_place(
    place: str,
    config: AppConfig,
    *,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
) -> Coordinates:
    cleaned = validate_place_str(place, "location")
    alias = resolve_location(cleaned, config)
    if alias is not None:
        dpc_zone = alias.dpc_zone
        if dpc_zone is None:
            dpc_zone = await resolve_dpc_zone(
                alias.lat,
                alias.lon,
                place_name=cleaned,
                cache=cache,
                client=client,
            )
        return Coordinates(
            lat=alias.lat, lon=alias.lon, name=cleaned, dpc_zone=dpc_zone
        )

    geo = await geocode_lombardia(cleaned, cache=cache, client=client)
    if geo is not None:
        if not (
            _AREA_LAT_RANGE[0] <= geo.lat <= _AREA_LAT_RANGE[1]
            and _AREA_LON_RANGE[0] <= geo.lon <= _AREA_LON_RANGE[1]
        ):
            raise ValueError(f"Località fuori area Po Valley/Alpi lombarde: {cleaned}")
        dpc_zone = await resolve_dpc_zone(
            geo.lat,
            geo.lon,
            place_name=geo.name,
            cache=cache,
            client=client,
        )
        return geo.model_copy(update={"dpc_zone": dpc_zone})

    raise ValueError(f"Località non trovata: {cleaned}")


def slice_model_points(
    models: dict[str, list[HourlyPoint]],
    start_dt: datetime,
    end_dt: datetime,
) -> dict[str, list[HourlyPoint]]:
    start_utc = to_utc(start_dt)
    end_utc = to_utc(end_dt)
    sliced: dict[str, list[HourlyPoint]] = {}
    for model_name, pts in models.items():
        window: list[HourlyPoint] = []
        prev_utc: datetime | None = None
        for pt in pts:
            dt_utc = parse_iso_utc(pt.time, prev_utc=prev_utc)
            if dt_utc is None:
                continue
            prev_utc = dt_utc
            if start_utc <= dt_utc <= end_utc:
                window.append(pt)
        if window and any(
            getattr(pt, f) is not None for pt in window for f in _NON_TIME_HOURLY_FIELDS
        ):
            sliced[model_name] = window
    return sliced


def history_slice(
    points: list[HourlyPoint],
    target_dt: datetime,
    *,
    hours: float = 12.0,
) -> list[HourlyPoint]:
    target_utc = to_utc(target_dt)
    start_utc = target_utc - timedelta(hours=hours)
    hist: list[HourlyPoint] = []
    prev_utc: datetime | None = None
    for pt in points:
        dt_utc = parse_iso_utc(pt.time, prev_utc=prev_utc)
        if dt_utc is None:
            continue
        prev_utc = dt_utc
        if start_utc <= dt_utc < target_utc:
            hist.append(pt)
    return hist


def calc_dew_point_c(temp_c: float, rh_pct: float) -> float:
    rh = max(1.0, min(100.0, rh_pct))
    a, b = 17.625, 243.04
    gamma = math.log(rh / 100.0) + (a * temp_c) / (b + temp_c)
    return round((b * gamma) / (a - gamma), 1)


def calc_rh_pct(temp_c: float, dew_point_c: float) -> float:
    a, b = 17.625, 243.04
    es = math.exp((a * temp_c) / (b + temp_c))
    e = math.exp((a * dew_point_c) / (b + dew_point_c))
    rh = 100.0 * (e / es)
    return round(max(1.0, min(100.0, rh)), 1)


def calc_apparent_temp_c(
    temp_c: float,
    rh_pct: float | None,
    wind_kmh: float | None,
) -> float:
    wind = max(0.0, wind_kmh or 0.0)
    if temp_c <= 10.0 and wind > 4.8:
        v16 = float(wind**0.16)
        return round(13.12 + 0.6215 * temp_c - 11.37 * v16 + 0.3965 * temp_c * v16, 1)
    if rh_pct is not None and temp_c >= 20.0:
        rh = max(1.0, min(100.0, rh_pct))
        e = (rh / 100.0) * 6.105 * math.exp(17.27 * temp_c / (237.7 + temp_c))
        return round(temp_c + 0.33 * e - 0.70 * (wind / 3.6) - 4.00, 1)
    if wind > 5.0:
        return round(temp_c - 0.15 * (wind - 5.0), 1)
    return round(temp_c, 1)


def aggregate_window_point(
    points: list[HourlyPoint],
    target_dt: datetime,
) -> HourlyPoint:
    target_utc = to_utc(target_dt)
    if not points:
        return HourlyPoint(time=target_utc.astimezone(ROME_TZ).strftime("%Y-%m-%dT%H:%M"))

    closest = min(
        points,
        key=lambda pt: (
            abs((dt - target_utc).total_seconds())
            if (dt := parse_iso_utc(pt.time)) is not None
            else float("inf")
        ),
    )
    precip_vals = [p.precip_mm for p in points if p.precip_mm is not None]
    rain_vals = [p.rain_mm for p in points if p.rain_mm is not None]
    gust_vals = [p.wind_gust_kmh for p in points if p.wind_gust_kmh is not None]

    return closest.model_copy(
        update={
            "precip_mm": max(precip_vals) if precip_vals else closest.precip_mm,
            "rain_mm": max(rain_vals) if rain_vals else closest.rain_mm,
            "wind_gust_kmh": max(gust_vals) if gust_vals else closest.wind_gust_kmh,
        }
    )


def select_current_point(
    points: list[HourlyPoint],
    now_utc_dt: datetime,
) -> HourlyPoint:
    """Select latest hourly point <= now_utc_dt within 60m (or 90m fallback); never future."""
    target_iso = now_utc_dt.astimezone(ROME_TZ).strftime("%Y-%m-%dT%H:%M")
    if not points:
        return HourlyPoint(time=target_iso)

    past_60m: list[tuple[float, HourlyPoint]] = []
    past_90m: list[tuple[float, HourlyPoint]] = []
    prev_utc: datetime | None = None
    for pt in points:
        dt_utc = parse_iso_utc(pt.time, prev_utc=prev_utc)
        if dt_utc is None:
            continue
        prev_utc = dt_utc
        age_s = (now_utc_dt - dt_utc).total_seconds()
        if 0.0 <= age_s <= 3600.0:
            past_60m.append((age_s, pt))
        elif 0.0 <= age_s <= 5400.0:
            past_90m.append((age_s, pt))

    if past_60m:
        return min(past_60m, key=lambda item: item[0])[1]
    if past_90m:
        return min(past_90m, key=lambda item: item[0])[1]
    return HourlyPoint(time=target_iso)


def merge_hourly_points(
    base_points: list[HourlyPoint],
    extra_points: list[HourlyPoint],
) -> list[HourlyPoint]:
    by_time: dict[datetime, HourlyPoint] = {}
    prev_utc: datetime | None = None
    for p in extra_points:
        dt_utc = parse_iso_utc(p.time, prev_utc=prev_utc)
        if dt_utc is not None:
            prev_utc = dt_utc
            by_time[dt_utc] = p

    merged: list[HourlyPoint] = []
    prev_utc = None
    for pt in base_points:
        dt_utc = parse_iso_utc(pt.time, prev_utc=prev_utc)
        extra = by_time.get(dt_utc) if dt_utc is not None else None
        if dt_utc is not None:
            prev_utc = dt_utc
        if extra is None:
            merged.append(pt)
            continue
        updates = {
            field: getattr(extra, field)
            for field in HourlyPoint.model_fields
            if field != "time"
            and getattr(pt, field) is None
            and getattr(extra, field) is not None
        }
        merged.append(pt.model_copy(update=updates) if updates else pt)
    return merged


def merge_lam_and_ecmwf_hourly(
    lam_points: list[HourlyPoint],
    ecmwf_points: list[HourlyPoint],
) -> list[HourlyPoint]:
    """Merge LAM and ECMWF hourly series across all timestamps (LAM preferred, ECMWF fills gaps)."""
    lam_by_utc: dict[datetime, HourlyPoint] = {}
    prev_utc: datetime | None = None
    for p in lam_points:
        dt_utc = parse_iso_utc(p.time, prev_utc=prev_utc)
        if dt_utc is not None:
            prev_utc = dt_utc
            lam_by_utc[dt_utc] = p

    ec_by_utc: dict[datetime, HourlyPoint] = {}
    prev_utc = None
    for p in ecmwf_points:
        dt_utc = parse_iso_utc(p.time, prev_utc=prev_utc)
        if dt_utc is not None:
            prev_utc = dt_utc
            ec_by_utc[dt_utc] = p

    merged: list[HourlyPoint] = []
    for dt_utc in sorted(set(lam_by_utc) | set(ec_by_utc)):
        lp = lam_by_utc.get(dt_utc)
        ep = ec_by_utc.get(dt_utc)
        if lp is None and ep is not None:
            merged.append(ep)
        elif lp is not None and ep is None:
            merged.append(lp)
        elif lp is not None and ep is not None:
            updates = {
                field: getattr(ep, field)
                for field in HourlyPoint.model_fields
                if field != "time"
                and getattr(lp, field) is None
                and getattr(ep, field) is not None
            }
            merged.append(lp.model_copy(update=updates) if updates else lp)
    return merged


def worst_alert(alerts: list[DpcAlert]) -> DpcAlert | None:
    if not alerts:
        return None
    rank: dict[AlertLevel, int] = {
        "green": 0,
        "unknown": 1,
        "yellow": 2,
        "orange": 3,
        "red": 4,
    }
    known = [a for a in alerts if a.status == "ok" and a.level != "unknown"]
    if known:
        return max(known, key=lambda a: rank[a.level])
    return alerts[0]
