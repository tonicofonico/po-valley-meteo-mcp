"""Opt-in live integration tests hitting real upstream APIs (uv run pytest -m live)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from po_valley_meteo.cache import AsyncCache
from po_valley_meteo.config import load_config
from po_valley_meteo.formatter import to_compact_json
from po_valley_meteo.server import run_forecast_multi, run_nowcast_urban, run_outing_compare

ROME_TZ = ZoneInfo("Europe/Rome")


@pytest.mark.live
async def test_live_nowcast_forecast_and_astronomy_budget() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")
    now = datetime.now(ROME_TZ)
    today = now.date()
    tomorrow = today + timedelta(days=1)

    async with AsyncCache(":memory:") as cache:
        nc = await run_nowcast_urban("milano_centro", config=cfg, cache=cache, now=now)
        assert nc.status == "ok"
        assert len(to_compact_json(nc)) <= 1200

        fc = await run_forecast_multi(
            "milano_centro", horizon_days=3, config=cfg, cache=cache, now=now
        )
        assert fc.status == "ok"
        assert len(fc.days) == 3
        assert len(to_compact_json(fc)) <= 1200

        fc7 = await run_forecast_multi(
            "milano_centro", horizon_days=7, config=cfg, cache=cache, now=now
        )
        assert fc7.status == "ok"
        assert len(fc7.days) == 7
        assert len(to_compact_json(fc7)) <= 1200

        astro = await run_outing_compare(
            ["prealpi_lago"],
            today.isoformat(),
            tomorrow.isoformat(),
            profile="astronomy",
            config=cfg,
            cache=cache,
            now=now,
        )
        assert len(astro.candidates) == 1
        assert astro.candidates[0].status == "ok"
        assert len(to_compact_json(astro)) <= 1200
