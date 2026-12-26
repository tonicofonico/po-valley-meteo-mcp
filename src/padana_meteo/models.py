"""Internal data schemas and ultra-compact MCP tool output models."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

RadarIntensity = Literal["none", "light", "moderate", "heavy", "hail_possible"]
AlertLevel = Literal["green", "yellow", "orange", "red", "unknown"]
OutingProfile = Literal["trekking", "lake", "city", "bike_tour", "astronomy"]
DataSourceOrigin = Literal["arpa", "metar", "open_meteo", "cams", "dpc", "blended", "fallback"]
PollutantSourceOrigin = Literal["arpa_daily", "cams_hourly", "fallback"]


class Coordinates(BaseModel):
    """Geographic coordinates and optional DPC zone."""

    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    name: str | None = None
    dpc_zone: str | None = None


class GroundObservation(BaseModel):
    """Real-time ground weather observation (ARPA Lombardia or fallback)."""

    station_id: str | None = None
    station_name: str | None = None
    distance_km: float | None = None
    observed_at: str | None = None
    temp_c: float | None = None
    rh_pct: float | None = None
    wind_kmh: float | None = None
    wind_dir_deg: float | None = None
    wind_gust_kmh: float | None = None
    precip_mm: float | None = None
    observed_at_by_metric: dict[str, str] = Field(default_factory=dict)
    src: DataSourceOrigin = "arpa"


class AirQualityObservation(BaseModel):
    """Air quality metrics (ARPA Lombardia live or CAMS fallback)."""

    station_id: str | None = None
    station_name: str | None = None
    distance_km: float | None = None
    observed_at: str | None = None
    pm25: float | None = None
    pm10: float | None = None
    no2: float | None = None
    o3: float | None = None
    aod: float | None = None
    pm25_src: PollutantSourceOrigin | None = None
    pm10_src: PollutantSourceOrigin | None = None
    src: DataSourceOrigin = "arpa"


class RadarSummary(BaseModel):
    """Compact DPC precipitation radar echo summary."""

    active: bool = False
    intensity_class: RadarIntensity = "none"
    max_dbz: float | None = None
    distance_km: float | None = None
    observed_at: str | None = None
    status: Literal["ok", "unavailable", "no_coverage"] = "ok"


class MetarObservation(BaseModel):
    """Compact METAR surface visibility and present-weather observation."""

    icao: str
    distance_km: float
    observed_at: str | None = None
    temp_c: float | None = None
    dew_point_c: float | None = None
    wind_kmh: float | None = None
    wind_gust_kmh: float | None = None
    wind_dir_deg: float | None = None
    visibility_m: int | None = None
    wx_string: str | None = None
    has_fog: bool = False
    has_freezing_fog: bool = False
    has_freezing_precip: bool = False


class DpcAlert(BaseModel):
    """Daily Protezione Civile criticality state for a Lombard zone."""

    zone: str
    date: str | None = None
    level: AlertLevel = "green"
    hydrogeo: AlertLevel = "green"
    hydraulic: AlertLevel = "green"
    storms: AlertLevel = "green"
    status: Literal["ok", "unknown"] = "ok"
    stale: bool = False
    github_token_expired: bool = False


class MinutelySlot(BaseModel):
    """15-minute nowcasting slot."""

    time: str
    precip_mm: float | None = None
    temp_c: float | None = None
    wind_gust_kmh: float | None = None
    weather_code: int | None = None


class HourlyPoint(BaseModel):
    """Hourly meteorological point (single model or blended)."""

    time: str
    temp_c: float | None = None
    apparent_temp_c: float | None = None
    dew_point_c: float | None = None
    rh_pct: float | None = None
    precip_mm: float | None = None
    rain_mm: float | None = None
    precip_prob_pct: float | None = None
    weather_code: int | None = None
    aod: float | None = None
    pm25: float | None = None
    wind_kmh: float | None = None
    wind_dir_deg: float | None = None
    wind_gust_kmh: float | None = None
    soil_temp_0cm_c: float | None = None
    cloud_cover_pct: float | None = None
    cloud_low_pct: float | None = None
    cloud_mid_pct: float | None = None
    cloud_high_pct: float | None = None
    cape_j_kg: float | None = None
    sunshine_sec: float | None = None
    freezing_level_m: float | None = None
    wind_300hpa_ms: float | None = None
    wind_500hpa_ms: float | None = None
    wind_850hpa_ms: float | None = None
    wind_dir_500hpa_deg: float | None = None
    wind_dir_850hpa_deg: float | None = None


class BlendedForecast(BaseModel):
    """Multi-model blended hourly series with confidence metadata."""

    points: list[HourlyPoint] = Field(default_factory=list)
    models_used: list[str] = Field(default_factory=list)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    divergence_note: str | None = None


class BlendedLongRangeDay(BaseModel):
    """Multi-model blended medium/long-range daily forecast with confidence."""

    date: str
    t_min_c: float | None = None
    t_max_c: float | None = None
    rain_mm: float | None = None
    rain_prob_pct: int | None = None
    wind_max_kmh: float | None = None
    wind_gust_max_kmh: float | None = None
    weather_code: int | None = None
    models_used: list[str] = Field(default_factory=list)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    divergence_note: str | None = None


class ModeScore(BaseModel):
    """Deterministic transport or profile score."""

    score: int = Field(ge=0, le=100)
    penalties: list[str] = Field(default_factory=list)


class TransportScores(BaseModel):
    """Scores across urban mobility modes."""

    bike: ModeScore
    walk: ModeScore
    car: ModeScore


class AstronomySummary(BaseModel):
    """Astronomical observation summary during astronomical darkness."""

    score: int = Field(ge=0, le=100)
    best_window: str | None = None
    cloud_eff_pct: float | None = None
    aod: float | None = None
    jet300_ms: float | None = None
    dew_risk: bool = False
    moon_pct: float | None = None
    penalties: list[str] = Field(default_factory=list)
    status: Literal["ok", "unavailable"] | None = None


class BriefingSnapshot(BaseModel):
    """Persisted daily commute briefing state for morning/afternoon delta checks."""

    route: str
    route_identity: str | None = None
    tracked_mode: Literal["car", "bike", "walk"] | None = None
    briefing_date: str
    slot: Literal["morning", "afternoon"] = "morning"
    outbound_bike_score: int | None = None
    return_bike_score: int | None = None
    return_rain_mm: float | None = None
    return_pm25: float | None = None
    flags: list[str] = Field(default_factory=list)
    return_flags: list[str] = Field(default_factory=list)
    notified: bool = False
    created_at: float | None = None


class NowcastOutput(BaseModel):
    """Compact output contract for nowcast_urban."""

    location: str
    status: Literal["ok", "unavailable"] | None = None
    observed_at: str | None = None
    temp_c: float | None = None
    rh_pct: float | None = None
    wind_kmh: float | None = None
    pm25: float | None = None
    src: DataSourceOrigin | None = None
    radar: RadarSummary | str | None = None
    rain_windows: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    scores: TransportScores | None = None
    alerts_dpc: AlertLevel | None = None
    github_token_expired: bool | None = None


class CommuteLegSummary(BaseModel):
    """Compact summary of a single commute leg (outbound or return)."""

    window: str
    status: Literal["ok", "unavailable"] | None = None
    temp_c: float | None = None
    apparent_temp_c: float | None = None
    rain_mm: float | None = None
    wind_gust_kmh: float | None = None
    pm25: float | None = None
    flags: list[str] = Field(default_factory=list)
    scores: TransportScores | None = None
    confidence: float | None = None
    models_count: int | None = None


class CommuteOutput(BaseModel):
    """Compact output contract for commute_planner."""

    route: str | None = None
    date: str | None = None
    status: Literal["ok", "unavailable"] | None = None
    origin: str
    destination: str
    outbound: CommuteLegSummary
    return_leg: CommuteLegSummary | None = None
    recommended_mode: Literal["bike", "walk", "car"] | None = None
    notify: bool | None = None
    notify_reasons: list[str] = Field(default_factory=list)
    alerts_dpc: AlertLevel | None = None
    divergence_note: str | None = None
    github_token_expired: bool | None = None


class ForecastSlotSummary(BaseModel):
    """Compact 3-slot daily breakdown (morning/afternoon/evening)."""

    slot: Literal["morning", "afternoon", "evening"]
    temp_c: float | None = None
    rain_mm: float | None = None
    wind_kmh: float | None = None
    flags: list[str] = Field(default_factory=list)


class ForecastDaySummary(BaseModel):
    """Compact daily forecast item."""

    date: str
    t_min_c: float | None = None
    t_max_c: float | None = None
    rain_mm: float | None = None
    rain_prob_pct: int | None = None
    slots: list[ForecastSlotSummary] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    confidence: float | None = None
    models_count: int | None = None


class ForecastOutput(BaseModel):
    """Compact output contract for forecast_padana."""

    location: str
    horizon_days: int
    status: Literal["ok", "unavailable"] | None = None
    days: list[ForecastDaySummary] = Field(default_factory=list)
    alerts_dpc: AlertLevel | None = None
    alerts_dpc_coverage: Literal["partial"] | None = None
    divergence_note: str | None = None
    github_token_expired: bool | None = None


class OutingCandidate(BaseModel):
    """Evaluated candidate location for outing_compare."""

    location: str
    status: Literal["ok", "unavailable"] | None = None
    score: int | None = Field(default=None, ge=0, le=100)
    best_window: str | None = None
    confidence: float | None = None
    models_count: int | None = None
    flags: list[str] = Field(default_factory=list)
    alerts_dpc: AlertLevel | None = None
    metrics: dict[str, float | int | str | bool] = Field(default_factory=dict)


class OutingCompareOutput(BaseModel):
    """Compact output contract for outing_compare."""

    profile: OutingProfile
    date_start: str
    date_end: str
    candidates: list[OutingCandidate] = Field(default_factory=list)
    alerts_dpc_coverage: Literal["partial"] | None = None
    github_token_expired: bool | None = None
