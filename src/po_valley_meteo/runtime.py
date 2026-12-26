"""Shared FastMCP lifespan runtime and dependency acquisition."""

from __future__ import annotations

import asyncio
import logging
import time as time_mod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastmcp import Context, FastMCP
from fastmcp.server.lifespan import lifespan

from po_valley_meteo import HTTP_USER_AGENT
from po_valley_meteo.cache import MAX_STALE_FORECAST_S, AsyncCache
from po_valley_meteo.config import AppConfig, load_config, resolve_config_path

logger = logging.getLogger(__name__)
_PURGE_INTERVAL_S = 6 * 3600


class ServerRuntime:
    """Shared SQLite cache, HTTP client, and hot-reloadable config for FastMCP lifespan."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.cfg_path: Path | None = None
        self.cfg_mtime: float | None = None
        self.config: AppConfig | None = None
        self.cache: AsyncCache | None = None
        self.client: httpx.AsyncClient | None = None
        self.last_purge_ts: float = 0.0

    async def startup(self) -> None:
        cfg_path = resolve_config_path()
        cfg_mtime = (
            cfg_path.stat().st_mtime if cfg_path is not None and cfg_path.is_file() else None
        )
        cfg = load_config(path=cfg_path)
        cache = AsyncCache(cfg.cache.db_path)
        await cache.initialize()
        await cache.purge_expired(grace_seconds=MAX_STALE_FORECAST_S)
        await cache.purge_old_briefings()
        self.cfg_path = cfg_path
        self.cfg_mtime = cfg_mtime
        self.config = cfg
        self.cache = cache
        self.client = httpx.AsyncClient(timeout=6.0, headers={"User-Agent": HTTP_USER_AGENT})
        self.last_purge_ts = time_mod.monotonic()

    async def get_deps(self) -> tuple[AppConfig, AsyncCache, httpx.AsyncClient]:
        async with self._lock:
            if self.config is None or self.cache is None or self.client is None:
                await self.startup()
            assert self.config is not None
            assert self.cache is not None
            assert self.client is not None

            cur_path = resolve_config_path()
            cur_mtime = (
                cur_path.stat().st_mtime if cur_path is not None and cur_path.is_file() else None
            )
            if cur_path != self.cfg_path or cur_mtime != self.cfg_mtime:
                try:
                    new_cfg = load_config(path=cur_path)
                    if new_cfg.cache.db_path != self.config.cache.db_path:
                        await self.cache.close()
                        new_cache = AsyncCache(new_cfg.cache.db_path)
                        await new_cache.initialize()
                        await new_cache.purge_expired(grace_seconds=MAX_STALE_FORECAST_S)
                        await new_cache.purge_old_briefings()
                        self.cache = new_cache
                        self.last_purge_ts = time_mod.monotonic()
                    self.cfg_path = cur_path
                    self.cfg_mtime = cur_mtime
                    self.config = new_cfg
                except (OSError, ValueError, yaml.YAMLError) as exc:
                    logger.warning(
                        "Failed to hot-reload config from %s (%s); keeping previous valid config",
                        cur_path,
                        exc,
                    )
                    self.cfg_path = cur_path
                    self.cfg_mtime = cur_mtime

            now_mono = time_mod.monotonic()
            if (now_mono - self.last_purge_ts) >= _PURGE_INTERVAL_S:
                await self.cache.purge_expired(grace_seconds=MAX_STALE_FORECAST_S)
                await self.cache.purge_old_briefings()
                self.last_purge_ts = now_mono

            return self.config, self.cache, self.client

    async def shutdown(self) -> None:
        if self.client is not None:
            await self.client.aclose()
            self.client = None
        if self.cache is not None:
            await self.cache.close()
            self.cache = None


_ServerRuntime = ServerRuntime


@lifespan
async def app_lifespan(server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    _ = server
    runtime = ServerRuntime()
    await runtime.startup()
    try:
        yield {"runtime": runtime}
    finally:
        await runtime.shutdown()


@asynccontextmanager
async def acquire_tool_deps(
    ctx: Context | None,
) -> AsyncIterator[tuple[AppConfig, AsyncCache, httpx.AsyncClient]]:
    runtime = (
        ctx.lifespan_context.get("runtime")
        if ctx is not None and isinstance(ctx.lifespan_context, dict)
        else None
    )
    if isinstance(runtime, ServerRuntime):
        yield await runtime.get_deps()
        return

    cfg = load_config()
    async with (
        AsyncCache(cfg.cache.db_path) as cache,
        httpx.AsyncClient(timeout=6.0, headers={"User-Agent": HTTP_USER_AGENT}) as client,
    ):
        yield cfg, cache, client
