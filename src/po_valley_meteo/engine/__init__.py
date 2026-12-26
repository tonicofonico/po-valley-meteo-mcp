"""Deterministic weather physics, scoring, and astronomy engines."""

from po_valley_meteo.engine.astronomy import (
    astronomical_darkness_window,
    evaluate_astronomy,
    moon_illumination_pct,
)
from po_valley_meteo.engine.blending import (
    DEFAULT_MODEL_WEIGHTS,
    LONG_RANGE_MODEL_WEIGHTS,
    blend_daily_long_range,
    blend_forecasts,
)
from po_valley_meteo.engine.microclimate_rules import detect_microclimate_flags
from po_valley_meteo.engine.scoring import (
    best_daytime_window,
    score_bike,
    score_car,
    score_transport,
    score_walk,
    score_weekend_outdoor,
)

__all__ = [
    "DEFAULT_MODEL_WEIGHTS",
    "LONG_RANGE_MODEL_WEIGHTS",
    "astronomical_darkness_window",
    "best_daytime_window",
    "blend_daily_long_range",
    "blend_forecasts",
    "detect_microclimate_flags",
    "evaluate_astronomy",
    "moon_illumination_pct",
    "score_bike",
    "score_car",
    "score_transport",
    "score_walk",
    "score_weekend_outdoor",
]
