"""Configuration loading and location resolution for po-valley-meteo-mcp."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

_COORD_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")


class LocationAlias(BaseModel):
    """Named coordinate alias with optional Protezione Civile zone code."""

    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    dpc_zone: str | None = None


class RouteConfig(BaseModel):
    """Saved commute route definition."""

    model_config = ConfigDict(populate_by_name=True)

    origin: str
    destination: str
    depart: str
    return_time: str = Field(alias="return")
    preferred_mode: Literal["car", "bike", "walk"] | None = None


class BriefingThresholds(BaseModel):
    """Thresholds controlling commute briefing notifications."""

    notify_if_bike_below: int = 65
    notify_if_car_below: int = 75
    notify_if_rain_mm_above: float = 0.3
    notify_if_pm25_above: float = 35.0
    notify_on_flags: list[str] = Field(
        default_factory=lambda: ["fog_risk", "black_ice", "hail_risk", "snow_risk", "dpc_alert"]
    )
    afternoon_delta_score_drop: int = 20


class CacheConfig(BaseModel):
    """SQLite cache settings."""

    db_path: str = ".cache/po_valley_meteo.db"


class AppConfig(BaseModel):
    """Root application configuration."""

    default_location: str = "milano_centro"
    aliases: dict[str, LocationAlias] = Field(default_factory=dict)
    routes: dict[str, RouteConfig] = Field(default_factory=dict)
    briefing_thresholds: BriefingThresholds = Field(default_factory=BriefingThresholds)
    cache: CacheConfig = Field(default_factory=CacheConfig)


def default_app_config() -> AppConfig:
    """Return built-in generic public defaults (used when running via uvx without YAML)."""
    default_db = str(
        (Path.home() / ".cache" / "po-valley-meteo-mcp" / "po_valley_meteo.db").resolve()
    )
    return AppConfig(
        default_location="milano_centro",
        aliases={
            "milano_centro": LocationAlias(lat=45.4642, lon=9.1900, dpc_zone="IM-09"),
            "monza": LocationAlias(lat=45.5845, lon=9.2744, dpc_zone="IM-09"),
            "prealpi_lago": LocationAlias(lat=45.9800, lon=9.1300, dpc_zone="IM-05"),
        },
        routes={
            "commute_esempio": RouteConfig.model_validate(
                {
                    "origin": "monza",
                    "destination": "milano_centro",
                    "depart": "08:15",
                    "return": "18:30",
                }
            )
        },
        cache=CacheConfig(db_path=default_db),
    )


def resolve_config_path(
    explicit_path: str | Path | None = None,
    base_dir: Path | None = None,
) -> Path | None:
    """Resolve configuration file path with precedence:
    explicit_path -> PO_VALLEY_CONFIG env -> ./config.local.yaml -> ./config.example.yaml -> None.
    """
    if explicit_path is not None:
        return Path(explicit_path)

    env_path = os.environ.get("PO_VALLEY_CONFIG")
    if env_path:
        return Path(env_path)

    root = base_dir if base_dir is not None else Path.cwd()
    local_cfg = root / "config.local.yaml"
    if local_cfg.is_file():
        return local_cfg

    example_cfg = root / "config.example.yaml"
    if example_cfg.is_file():
        return example_cfg

    return None


def load_config(
    path: str | Path | None = None,
    base_dir: Path | None = None,
) -> AppConfig:
    """Load and validate YAML configuration into AppConfig (or built-in defaults)."""
    cfg_path = resolve_config_path(explicit_path=path, base_dir=base_dir)
    if cfg_path is None:
        return default_app_config()
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {cfg_path}")

    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    cfg = AppConfig.model_validate(raw)
    db_path = cfg.cache.db_path
    is_memory = db_path == ":memory:" or db_path.startswith("file::memory:")
    if not is_memory and not Path(db_path).is_absolute():
        cfg.cache.db_path = str((cfg_path.resolve().parent / db_path).resolve())

    return cfg


def resolve_location(location: str, config: AppConfig) -> LocationAlias | None:
    """Resolve an alias or 'lat,lon' coordinate string.

    Returns None when the location string is an unresolved municipality name
    (handled by geocoding / station lookup in later phases).
    """
    key = location.strip()
    if not key:
        return None

    if key in config.aliases:
        return config.aliases[key]

    lower_key = key.lower()
    for alias_name, alias_val in config.aliases.items():
        if alias_name.lower() == lower_key:
            return alias_val

    match = _COORD_RE.match(key)
    if match:
        lat = float(match.group(1))
        lon = float(match.group(2))
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return LocationAlias(lat=lat, lon=lon)

    return None
