"""Asynchronous SQLite cache and commute briefing history store."""

from __future__ import annotations

import asyncio
import json
import random
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

from po_valley_meteo.models import BriefingSnapshot

# Source TTL constants (seconds) aligned with PLAN.md Section 5
TTL_ARPA_STATIONS = 7 * 24 * 3600      # 7 days
TTL_ARPA_OBS = 10 * 60                 # 10 minutes
TTL_OPEN_METEO_SHORT = 30 * 60         # 30 minutes
TTL_OPEN_METEO_LONG = 3 * 3600         # 3 hours
TTL_OPEN_METEO_PRESSURE = 3 * 3600     # 3 hours
TTL_CAMS_AQ = 60 * 60                  # 60 minutes
TTL_DPC_RADAR = 5 * 60                 # 5 minutes
TTL_DPC_ALERTS = 60 * 60               # 60 minutes
TTL_DPC_ZONE = 30 * 24 * 3600          # 30 days
TTL_METAR = 15 * 60                    # 15 minutes

MAX_STALE_REALTIME_S = 6 * 3600        # 6 hours max stale for realtime sources
MAX_STALE_FORECAST_S = 24 * 3600       # 24 hours max stale for forecast/alerts
BRIEFING_RETENTION_DAYS = 90


def normalize_coord_key(
    source: str,
    lat: float,
    lon: float,
    precision: int = 3,
    extra: str = "",
) -> str:
    """Build a deterministic cache key with rounded coordinates."""
    lat_str = f"{lat:.{precision}f}"
    lon_str = f"{lon:.{precision}f}"
    base = f"{source}:{lat_str},{lon_str}"
    return f"{base}:{extra}" if extra else base


@dataclass(slots=True)
class CacheEntry:
    """Cached JSON payload paired with freshness metadata."""

    value: Any
    fetched_at: float
    expires_at: float
    is_stale: bool = False


class AsyncCache:
    """SQLite-backed async cache with per-source TTL and briefing_history table."""

    def __init__(self, db_path: str | Path = ".cache/po_valley_meteo.db") -> None:
        self.db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._tx_lock = asyncio.Lock()

    async def __aenter__(self) -> AsyncCache:
        await self.initialize()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def initialize(self) -> None:
        """Open SQLite connection and ensure schema exists with lock-retry safety."""
        if self._conn is not None:
            return

        is_memory = self.db_path == ":memory:" or self.db_path.startswith("file::memory:")
        if not is_memory:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        max_attempts = 5
        for attempt in range(max_attempts):
            conn: aiosqlite.Connection | None = None
            try:
                conn = await aiosqlite.connect(self.db_path, timeout=5.0)
                conn.row_factory = aiosqlite.Row
                await conn.execute("PRAGMA busy_timeout = 5000;")
                if not is_memory:
                    await conn.execute("PRAGMA journal_mode=WAL;")

                await conn.execute("BEGIN IMMEDIATE;")
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS kv_cache (
                        key TEXT PRIMARY KEY,
                        source TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        fetched_at REAL NOT NULL,
                        expires_at REAL NOT NULL
                    )
                    """
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_kv_cache_expires ON kv_cache (expires_at)"
                )
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS briefing_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        route TEXT NOT NULL,
                        route_identity TEXT,
                        tracked_mode TEXT,
                        briefing_date TEXT NOT NULL,
                        slot TEXT NOT NULL,
                        outbound_bike_score INTEGER,
                        return_bike_score INTEGER,
                        return_rain_mm REAL,
                        return_pm25 REAL,
                        flags_json TEXT NOT NULL,
                        return_flags_json TEXT,
                        notified INTEGER NOT NULL DEFAULT 0,
                        payload_json TEXT,
                        created_at REAL NOT NULL,
                        UNIQUE(route, briefing_date, slot)
                    )
                    """
                )
                async with conn.execute("PRAGMA table_info(briefing_history)") as cur:
                    existing_cols = {row["name"] for row in await cur.fetchall()}
                for col_name, col_def in (
                    ("route_identity", "TEXT"),
                    ("tracked_mode", "TEXT"),
                    ("return_pm25", "REAL"),
                    ("return_flags_json", "TEXT"),
                    ("notified", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if col_name not in existing_cols:
                        try:
                            await conn.execute(
                                f"ALTER TABLE briefing_history ADD COLUMN {col_name} {col_def}"
                            )
                        except sqlite3.OperationalError as exc:
                            if "duplicate column name" not in str(exc).lower():
                                raise
                await conn.commit()
                self._conn = conn
                return
            except sqlite3.OperationalError as exc:
                if conn is not None:
                    if conn.in_transaction:
                        await conn.rollback()
                    await conn.close()
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt + 1 < max_attempts:
                    await asyncio.sleep(random.uniform(0.02, 0.10))
                    continue
                raise
            except Exception:
                if conn is not None:
                    if conn.in_transaction:
                        await conn.rollback()
                    await conn.close()
                raise

    async def close(self) -> None:
        """Close the SQLite connection if open."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("AsyncCache is not initialized. Call initialize() first.")
        return self._conn

    async def get(
        self,
        key: str,
        *,
        allow_stale: bool = False,
        max_stale_s: float | None = None,
        now: float | None = None,
    ) -> CacheEntry | None:
        """Retrieve cached payload if fresh, or bounded stale when allow_stale=True."""
        conn = self._require_conn()
        current_ts = time.time() if now is None else now

        async with conn.execute(
            "SELECT payload, fetched_at, expires_at FROM kv_cache WHERE key = ?",
            (key,),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            return None

        fetched_at = float(row["fetched_at"])
        expires_at = float(row["expires_at"])
        is_stale = current_ts > expires_at
        if is_stale:
            if not allow_stale:
                return None
            if max_stale_s is not None and (current_ts - expires_at) > max_stale_s:
                return None

        return CacheEntry(
            value=json.loads(row["payload"]),
            fetched_at=fetched_at,
            expires_at=expires_at,
            is_stale=is_stale,
        )

    async def set(
        self,
        key: str,
        value: Any,
        *,
        source: str,
        ttl_seconds: int,
        now: float | None = None,
    ) -> None:
        """Store finite JSON-serializable payload with explicit TTL."""
        conn = self._require_conn()
        fetched_at = time.time() if now is None else now
        expires_at = fetched_at + ttl_seconds
        payload = json.dumps(
            value, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )

        await conn.execute(
            """
            INSERT INTO kv_cache (key, source, payload, fetched_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                source = excluded.source,
                payload = excluded.payload,
                fetched_at = excluded.fetched_at,
                expires_at = excluded.expires_at
            """,
            (key, source, payload, fetched_at, expires_at),
        )
        await conn.commit()

    async def delete(self, key: str) -> bool:
        """Delete a cache key. Returns True if a row was removed."""
        conn = self._require_conn()
        async with conn.execute("DELETE FROM kv_cache WHERE key = ?", (key,)) as cursor:
            deleted = cursor.rowcount > 0
        await conn.commit()
        return deleted

    async def purge_expired(
        self,
        now: float | None = None,
        *,
        grace_seconds: float = 0.0,
    ) -> int:
        """Remove expired rows from kv_cache beyond an optional stale grace window."""
        conn = self._require_conn()
        current_ts = time.time() if now is None else now
        cutoff = current_ts - max(0.0, grace_seconds)
        async with conn.execute(
            "DELETE FROM kv_cache WHERE expires_at < ?",
            (cutoff,),
        ) as cursor:
            count = cursor.rowcount
        await conn.commit()
        return count

    async def purge_old_briefings(
        self,
        *,
        retention_days: int = BRIEFING_RETENTION_DAYS,
        now: float | None = None,
    ) -> int:
        """Remove briefing_history rows older than retention_days."""
        conn = self._require_conn()
        current_ts = time.time() if now is None else now
        cutoff = current_ts - max(1, retention_days) * 86400
        async with conn.execute(
            "DELETE FROM briefing_history WHERE created_at < ?",
            (cutoff,),
        ) as cursor:
            count = cursor.rowcount
        await conn.commit()
        return count

    @asynccontextmanager
    async def briefing_lock(self) -> AsyncIterator[None]:
        """Acquire intra-process + SQLite BEGIN IMMEDIATE lock for atomic briefing read/write."""
        conn = self._require_conn()
        async with self._tx_lock:
            for attempt in range(5):
                try:
                    await conn.execute("BEGIN IMMEDIATE;")
                    break
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and attempt < 4:
                        await asyncio.sleep(random.uniform(0.02, 0.10))
                        continue
                    raise
            try:
                yield
                if conn.in_transaction:
                    await conn.commit()
            except Exception:
                if conn.in_transaction:
                    await conn.rollback()
                raise

    async def save_briefing(
        self,
        snapshot: BriefingSnapshot,
        payload: dict[str, Any] | None = None,
        *,
        commit: bool = True,
    ) -> None:
        """Insert or update a daily commute briefing snapshot."""
        conn = self._require_conn()
        created_at = time.time() if snapshot.created_at is None else snapshot.created_at
        flags_json = json.dumps(snapshot.flags, separators=(",", ":"))
        return_flags_json = json.dumps(snapshot.return_flags, separators=(",", ":"))
        payload_json = (
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            if payload is not None
            else None
        )

        await conn.execute(
            """
            INSERT INTO briefing_history (
                route,
                route_identity,
                tracked_mode,
                briefing_date,
                slot,
                outbound_bike_score,
                return_bike_score,
                return_rain_mm,
                return_pm25,
                flags_json,
                return_flags_json,
                notified,
                payload_json,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(route, briefing_date, slot) DO UPDATE SET
                route_identity = excluded.route_identity,
                tracked_mode = excluded.tracked_mode,
                outbound_bike_score = excluded.outbound_bike_score,
                return_bike_score = excluded.return_bike_score,
                return_rain_mm = excluded.return_rain_mm,
                return_pm25 = excluded.return_pm25,
                flags_json = excluded.flags_json,
                return_flags_json = excluded.return_flags_json,
                notified = excluded.notified,
                payload_json = excluded.payload_json,
                created_at = excluded.created_at
            """,
            (
                snapshot.route,
                snapshot.route_identity,
                snapshot.tracked_mode,
                snapshot.briefing_date,
                snapshot.slot,
                snapshot.outbound_bike_score,
                snapshot.return_bike_score,
                snapshot.return_rain_mm,
                snapshot.return_pm25,
                flags_json,
                return_flags_json,
                int(snapshot.notified),
                payload_json,
                created_at,
            ),
        )
        if commit:
            await conn.commit()

    @staticmethod
    def _row_to_snapshot(row: aiosqlite.Row) -> BriefingSnapshot:
        cols = set(row.keys())
        raw_ret_flags = row["return_flags_json"] if "return_flags_json" in cols else None
        raw_ret_pm25 = row["return_pm25"] if "return_pm25" in cols else None
        raw_notified = row["notified"] if "notified" in cols else 0
        raw_identity = row["route_identity"] if "route_identity" in cols else None
        raw_tracked = row["tracked_mode"] if "tracked_mode" in cols else None
        return BriefingSnapshot(
            route=row["route"],
            route_identity=raw_identity,
            tracked_mode=raw_tracked,
            briefing_date=row["briefing_date"],
            slot=row["slot"],
            outbound_bike_score=row["outbound_bike_score"],
            return_bike_score=row["return_bike_score"],
            return_rain_mm=row["return_rain_mm"],
            return_pm25=raw_ret_pm25,
            flags=json.loads(row["flags_json"]),
            return_flags=json.loads(raw_ret_flags) if raw_ret_flags else [],
            notified=bool(raw_notified),
            created_at=float(row["created_at"]),
        )

    async def get_briefing(
        self,
        route: str,
        briefing_date: str,
        slot: str = "morning",
    ) -> BriefingSnapshot | None:
        """Fetch a specific briefing snapshot for route, date, and slot."""
        conn = self._require_conn()
        async with conn.execute(
            """
            SELECT route, route_identity, tracked_mode, briefing_date, slot,
                   outbound_bike_score, return_bike_score, return_rain_mm, return_pm25,
                   flags_json, return_flags_json, notified, created_at
            FROM briefing_history
            WHERE route = ? AND briefing_date = ? AND slot = ?
            """,
            (route, briefing_date, slot),
        ) as cursor:
            row = await cursor.fetchone()

        return self._row_to_snapshot(row) if row is not None else None

    async def get_latest_briefing(
        self,
        route: str,
        briefing_date: str,
    ) -> BriefingSnapshot | None:
        """Fetch the most recent briefing snapshot for route and date."""
        conn = self._require_conn()
        async with conn.execute(
            """
            SELECT route, route_identity, tracked_mode, briefing_date, slot,
                   outbound_bike_score, return_bike_score, return_rain_mm, return_pm25,
                   flags_json, return_flags_json, notified, created_at
            FROM briefing_history
            WHERE route = ? AND briefing_date = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (route, briefing_date),
        ) as cursor:
            row = await cursor.fetchone()

        return self._row_to_snapshot(row) if row is not None else None
