"""Async data source connectors for Open-Meteo, ARPA Lombardia, and DPC."""

from po_valley_meteo.sources.arpa_lombardia import (
    fetch_arpa_air_quality,
    fetch_arpa_weather,
    haversine_km,
)
from po_valley_meteo.sources.dpc_alerts import fetch_dpc_alerts, resolve_dpc_zone
from po_valley_meteo.sources.dpc_radar import (
    bbox_around,
    dbz_to_intensity,
    decode_vmi_geotiff,
    fetch_dpc_radar,
)
from po_valley_meteo.sources.metar import PO_VALLEY_AIRPORTS, fetch_nearest_metar
from po_valley_meteo.sources.open_meteo import (
    ECMWF_MODEL,
    LONG_RANGE_MODELS,
    CamsAirQualityResult,
    LamForecastResult,
    LongRangeDay,
    LongRangeResult,
    fetch_cams_air_quality,
    fetch_long_range_ecmwf,
    fetch_long_range_global,
    fetch_pressure_levels,
    fetch_short_range_lam,
    geocode_lombardia,
)

__all__ = [
    "CamsAirQualityResult",
    "ECMWF_MODEL",
    "LONG_RANGE_MODELS",
    "LamForecastResult",
    "LongRangeDay",
    "LongRangeResult",
    "PO_VALLEY_AIRPORTS",
    "bbox_around",
    "dbz_to_intensity",
    "decode_vmi_geotiff",
    "fetch_arpa_air_quality",
    "fetch_arpa_weather",
    "fetch_cams_air_quality",
    "fetch_dpc_alerts",
    "fetch_dpc_radar",
    "fetch_long_range_ecmwf",
    "fetch_long_range_global",
    "fetch_nearest_metar",
    "fetch_pressure_levels",
    "fetch_short_range_lam",
    "geocode_lombardia",
    "haversine_km",
    "resolve_dpc_zone",
]
