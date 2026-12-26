"""FastMCP stdio server exposing the 4 deterministic Po Valley Meteo tools."""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

from fastmcp import Context, FastMCP

from po_valley_meteo.cli import configure_logging
from po_valley_meteo.cli import run_self_check as run_self_check
from po_valley_meteo.formatter import compact_payload
from po_valley_meteo.models import OutingProfile
from po_valley_meteo.runtime import _ServerRuntime as _ServerRuntime
from po_valley_meteo.runtime import acquire_tool_deps, app_lifespan
from po_valley_meteo.tools.common import parse_iso_utc as _parse_iso_utc
from po_valley_meteo.tools.common import parse_time_on_date as _parse_time_on_date
from po_valley_meteo.tools.common import slice_model_points as _slice_model_points
from po_valley_meteo.tools.common import worst_alert as _worst_alert
from po_valley_meteo.tools.commute import run_commute_planner as run_commute_planner
from po_valley_meteo.tools.forecast import run_forecast_multi as run_forecast_multi
from po_valley_meteo.tools.nowcast import run_nowcast_urban as run_nowcast_urban
from po_valley_meteo.tools.outing import run_outing_compare as run_outing_compare

__all__ = [
    "_ServerRuntime",
    "_parse_iso_utc",
    "_parse_time_on_date",
    "_slice_model_points",
    "_worst_alert",
    "commute_planner",
    "forecast_multi",
    "main",
    "mcp",
    "nowcast_urban",
    "outing_compare",
    "run_commute_planner",
    "run_forecast_multi",
    "run_nowcast_urban",
    "run_outing_compare",
    "run_self_check",
]

mcp = FastMCP("po-valley-meteo-mcp", lifespan=app_lifespan)


@mcp.tool()
async def nowcast_urban(location: str, ctx: Context | None = None) -> dict[str, Any]:
    """Nowcasting 0-3h (ARPA, radar DPC, LAM 15-min) e score bici/piedi/auto."""
    async with acquire_tool_deps(ctx) as (cfg, cache, client):
        res = await run_nowcast_urban(location, config=cfg, cache=cache, client=client)
    return compact_payload(res)


@mcp.tool()
async def commute_planner(
    route: str | None = None,
    origin: str | None = None,
    destination: str | None = None,
    depart_at: str | None = None,
    return_at: str | None = None,
    briefing_mode: bool = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Pianificazione tragitto andata/ritorno con blending LAM, ARPA e delta briefing SQLite."""
    async with acquire_tool_deps(ctx) as (cfg, cache, client):
        res = await run_commute_planner(
            route=route,
            origin=origin,
            destination=destination,
            depart_at=depart_at,
            return_at=return_at,
            briefing_mode=briefing_mode,
            config=cfg,
            cache=cache,
            client=client,
        )
    return compact_payload(res)


@mcp.tool()
async def forecast_multi(
    location: str, horizon_days: int = 3, ctx: Context | None = None
) -> dict[str, Any]:
    """Previsione multi-modello 1-3g a 3 fasce (LAM) e 4-10g (multi-modello globale + DPC)."""
    async with acquire_tool_deps(ctx) as (cfg, cache, client):
        res = await run_forecast_multi(
            location, horizon_days=horizon_days, config=cfg, cache=cache, client=client
        )
    return compact_payload(res)


@mcp.tool()
async def outing_compare(
    locations: list[str],
    date_start: str,
    date_end: str,
    profile: OutingProfile = "trekking",
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Confronta 1-3 mete su profili trekking, lake, city, bike_tour o astronomy."""
    async with acquire_tool_deps(ctx) as (cfg, cache, client):
        res = await run_outing_compare(
            locations,
            date_start,
            date_end,
            profile=profile,
            config=cfg,
            cache=cache,
            client=client,
        )
    return compact_payload(res)


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for the FastMCP stdio server."""
    parser = argparse.ArgumentParser(
        prog="po-valley-meteo",
        description="Deterministic FastMCP stdio server for Po Valley (Lombardy) weather.",
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="Run live upstream connectivity & payload budget diagnostics and exit.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="With --self-check, exit 1 if any upstream probe or global model is degraded/empty.",
    )
    parser.add_argument(
        "--location",
        default=None,
        help="Optional location/alias for --self-check (defaults to config default_location).",
    )
    args = parser.parse_args(argv)
    configure_logging()
    if args.self_check:
        raise SystemExit(asyncio.run(run_self_check(args.location, strict=args.strict)))
    mcp.run(transport="stdio")
