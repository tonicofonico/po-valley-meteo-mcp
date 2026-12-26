"""Ultra-compact JSON formatter for MCP tool outputs (<1200 characters target)."""

from __future__ import annotations

import copy
import json
from typing import Any

from pydantic import BaseModel

from po_valley_meteo.models import TransportScores

TWO_DECIMAL_KEYS = frozenset({"aod", "confidence"})
MAX_MCP_JSON_CHARS = 1200


def compact_scores(scores: TransportScores) -> dict[str, Any]:
    """Serialize TransportScores into compact integer map + non-empty penalties."""
    out: dict[str, Any] = {
        "bike": scores.bike.score,
        "walk": scores.walk.score,
        "car": scores.car.score,
    }
    penalties = {
        mode: item.penalties
        for mode, item in (("bike", scores.bike), ("walk", scores.walk), ("car", scores.car))
        if item.penalties
    }
    if penalties:
        out["penalties"] = penalties
    return out


def compact_dict(value: Any, *, key: str | None = None) -> Any:
    """Recursively strip None/empty collections and round floats."""
    if isinstance(value, TransportScores):
        return compact_scores(value)

    if isinstance(value, BaseModel):
        raw = {name: getattr(value, name) for name in type(value).model_fields}
        return compact_dict(raw)

    if isinstance(value, dict):
        compacted: dict[str, Any] = {}
        for k, v in value.items():
            if v is None:
                continue
            item = compact_dict(v, key=str(k))
            if item is None or item == [] or item == {}:
                continue
            compacted[k] = item
        return compacted

    if isinstance(value, (list, tuple)):
        items = []
        for elem in value:
            if elem is None:
                continue
            compacted_elem = compact_dict(elem)
            if compacted_elem is None or compacted_elem == [] or compacted_elem == {}:
                continue
            items.append(compacted_elem)
        return items

    if isinstance(value, bool):
        return value

    if isinstance(value, float):
        decimals = 2 if key in TWO_DECIMAL_KEYS else 1
        rounded = round(value, decimals)
        return 0.0 if rounded == 0.0 else rounded

    return value


def _encode_compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _shorten_penalties(obj: dict[str, Any], max_len: int | None) -> None:
    scores = obj.get("scores")
    if isinstance(scores, dict):
        if max_len is None:
            scores.pop("penalties", None)
        elif isinstance(scores.get("penalties"), dict):
            scores["penalties"] = {
                m: [p if len(p) <= max_len else f"{p[:max_len - 1]}…" for p in ps[:2]]
                for m, ps in scores["penalties"].items()
                if isinstance(ps, list) and ps
            }
            if not scores["penalties"]:
                scores.pop("penalties", None)
    for leg_key in ("outbound", "return_leg"):
        leg = obj.get(leg_key)
        if isinstance(leg, dict):
            _shorten_penalties(leg, max_len)


def compact_payload(value: Any, *, max_chars: int = MAX_MCP_JSON_CHARS) -> dict[str, Any]:
    """Compact payload and enforce <= max_chars JSON budget preserving critical fields."""
    raw = compact_dict(value)
    if not isinstance(raw, dict):
        return {"value": raw}
    if len(_encode_compact(raw)) <= max_chars:
        return raw

    data: dict[str, Any] = copy.deepcopy(raw)
    data["truncated"] = True

    # 1. Trim penalties text first, then remove penalties dicts if still over budget
    _shorten_penalties(data, 16)
    if len(_encode_compact(data)) <= max_chars:
        return data
    _shorten_penalties(data, None)
    if len(_encode_compact(data)) <= max_chars:
        return data

    # 2. Drop non-essential verbose divergence note
    data.pop("divergence_note", None)
    if len(_encode_compact(data)) <= max_chars:
        return data

    # 3. Drop forecast slots starting from furthest day
    days = data.get("days")
    if isinstance(days, list):
        for i in range(len(days) - 1, -1, -1):
            if isinstance(days[i], dict) and "slots" in days[i]:
                days[i].pop("slots", None)
                if len(_encode_compact(data)) <= max_chars:
                    return data

    # 4. Trim rain_windows and candidate secondary metrics
    if isinstance(data.get("rain_windows"), list) and len(data["rain_windows"]) > 3:
        data["rain_windows"] = data["rain_windows"][:3]
        if len(_encode_compact(data)) <= max_chars:
            return data

    candidates = data.get("candidates")
    if isinstance(candidates, list):
        for cand in candidates:
            if isinstance(cand, dict) and isinstance(cand.get("metrics"), dict):
                keep = {
                    k: v
                    for k, v in cand["metrics"].items()
                    if k in ("cloud_eff_pct", "rain_mm", "t_max_c")
                }
                if keep:
                    cand["metrics"] = keep
                else:
                    cand.pop("metrics", None)
                if len(_encode_compact(data)) <= max_chars:
                    return data

    # 5. Strip non-essential detail fields on legs and days before removing furthest days
    for leg_key in ("outbound", "return_leg"):
        leg = data.get(leg_key)
        if isinstance(leg, dict):
            for field in ("wind_gust_kmh", "apparent_temp_c", "models_count"):
                leg.pop(field, None)
                if len(_encode_compact(data)) <= max_chars:
                    return data

    if isinstance(days, list):
        for field in ("models_count", "rain_prob_pct", "confidence"):
            for i in range(len(days) - 1, -1, -1):
                if isinstance(days[i], dict) and field in days[i]:
                    days[i].pop(field, None)
                    if len(_encode_compact(data)) <= max_chars:
                        return data

        while len(days) > 1 and len(_encode_compact(data)) > max_chars:
            days.pop()

    if isinstance(candidates, list):
        for cand in candidates:
            if isinstance(cand, dict):
                for field in ("models_count", "confidence", "metrics"):
                    cand.pop(field, None)
                if len(_encode_compact(data)) <= max_chars:
                    return data

    for key in ("rain_windows", "observed_at"):
        if len(_encode_compact(data)) <= max_chars:
            return data
        data.pop(key, None)

    return data


def to_compact_json(value: Any, *, max_chars: int = MAX_MCP_JSON_CHARS) -> str:
    """Serialize any model or dict to minimal budget-guarded whitespace-free JSON."""
    return _encode_compact(compact_payload(value, max_chars=max_chars))
