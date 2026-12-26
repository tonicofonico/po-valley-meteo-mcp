"""Tests for AsyncCache and briefing_history persistence."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from po_valley_meteo.cache import (
    TTL_ARPA_OBS,
    TTL_DPC_RADAR,
    AsyncCache,
    normalize_coord_key,
)
from po_valley_meteo.models import BriefingSnapshot


def test_normalize_coord_key_rounding() -> None:
    key_default = normalize_coord_key("open_meteo", 45.46421, 9.19004)
    assert key_default == "open_meteo:45.464,9.190"

    key = normalize_coord_key("open_meteo", 45.46421, 9.19004, precision=2)
    assert key == "open_meteo:45.46,9.19"

    key_extra = normalize_coord_key("arpa", 45.5846, 9.2744, precision=3, extra="obs")
    assert key_extra == "arpa:45.585,9.274:obs"


async def test_cache_set_get_and_ttl_expiry() -> None:
    async with AsyncCache(":memory:") as cache:
        await cache.set(
            "radar:45.46,9.19",
            {"active": True, "max_dbz": 42.5},
            source="dpc_radar",
            ttl_seconds=TTL_DPC_RADAR,
            now=1000.0,
        )

        hit = await cache.get("radar:45.46,9.19", now=1100.0)
        assert hit is not None
        assert hit.is_stale is False
        assert hit.value == {"active": True, "max_dbz": 42.5}

        expired = await cache.get("radar:45.46,9.19", now=1301.0)
        assert expired is None

        stale = await cache.get("radar:45.46,9.19", allow_stale=True, now=1301.0)
        assert stale is not None
        assert stale.is_stale is True
        assert stale.value["max_dbz"] == 42.5


async def test_cache_delete_and_purge_expired() -> None:
    async with AsyncCache(":memory:") as cache:
        await cache.set("k1", {"v": 1}, source="arpa", ttl_seconds=60, now=100.0)
        await cache.set("k2", {"v": 2}, source="arpa", ttl_seconds=600, now=100.0)

        purged = await cache.purge_expired(now=200.0)
        assert purged == 1
        assert await cache.get("k1", allow_stale=True, now=200.0) is None
        assert await cache.get("k2", now=200.0) is not None

        assert await cache.delete("k2") is True
        assert await cache.delete("k2") is False


async def test_briefing_history_save_upsert_and_latest() -> None:
    async with AsyncCache(":memory:") as cache:
        morning = BriefingSnapshot(
            route="commute_esempio",
            briefing_date="2026-12-06",
            slot="morning",
            outbound_bike_score=85,
            return_bike_score=80,
            return_rain_mm=0.0,
            flags=[],
            created_at=1000.0,
        )
        await cache.save_briefing(morning, payload={"ok": True})

        fetched = await cache.get_briefing("commute_esempio", "2026-12-06", slot="morning")
        assert fetched is not None
        assert fetched.outbound_bike_score == 85
        assert fetched.return_bike_score == 80

        # Upsert same slot
        morning_updated = BriefingSnapshot(
            route="commute_esempio",
            briefing_date="2026-12-06",
            slot="morning",
            outbound_bike_score=78,
            return_bike_score=75,
            return_rain_mm=0.1,
            flags=["fog_risk"],
            created_at=1050.0,
        )
        await cache.save_briefing(morning_updated)

        fetched_updated = await cache.get_briefing("commute_esempio", "2026-12-06", slot="morning")
        assert fetched_updated is not None
        assert fetched_updated.outbound_bike_score == 78
        assert fetched_updated.flags == ["fog_risk"]

        afternoon = BriefingSnapshot(
            route="commute_esempio",
            briefing_date="2026-12-06",
            slot="afternoon",
            outbound_bike_score=78,
            return_bike_score=45,
            return_rain_mm=1.8,
            flags=["rain"],
            created_at=2000.0,
        )
        await cache.save_briefing(afternoon)

        latest = await cache.get_latest_briefing("commute_esempio", "2026-12-06")
        assert latest is not None
        assert latest.slot == "afternoon"
        assert latest.return_bike_score == 45


async def test_file_backed_persistence_across_reopen(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "cache.db"

    async with AsyncCache(db_file) as cache:
        await cache.set(
            "arpa:45.46,9.19",
            {"temp_c": 12.4},
            source="arpa_obs",
            ttl_seconds=TTL_ARPA_OBS,
            now=5000.0,
        )
        await cache.save_briefing(
            BriefingSnapshot(
                route="r1",
                briefing_date="2026-12-06",
                slot="morning",
                outbound_bike_score=90,
                return_bike_score=88,
                return_rain_mm=0.0,
                created_at=5000.0,
            )
        )

    assert db_file.is_file()

    async with AsyncCache(db_file) as reopened:
        entry = await reopened.get("arpa:45.46,9.19", now=5100.0)
        assert entry is not None
        assert entry.value == {"temp_c": 12.4}

        snap = await reopened.get_briefing("r1", "2026-12-06", slot="morning")
        assert snap is not None
        assert snap.outbound_bike_score == 90


async def test_cache_rejects_nan_and_enforces_max_stale_s() -> None:
    async with AsyncCache(":memory:") as cache:
        with pytest.raises(ValueError):
            await cache.set("bad", {"v": float("nan")}, source="test", ttl_seconds=60, now=100.0)

        await cache.set("k", {"v": 42}, source="test", ttl_seconds=60, now=100.0)
        # At t=500 (340s past expiry 160), within max_stale_s=600 -> returned
        within = await cache.get("k", allow_stale=True, max_stale_s=600.0, now=500.0)
        assert within is not None and within.is_stale is True
        # At t=1000 (840s past expiry 160), exceeds max_stale_s=600 -> None
        too_old = await cache.get("k", allow_stale=True, max_stale_s=600.0, now=1000.0)
        assert too_old is None


async def test_cache_concurrent_30_opens_on_file_db(tmp_path: Path) -> None:
    db_file = tmp_path / "concurrent.db"

    async def worker(idx: int) -> str:
        async with AsyncCache(db_file) as c:
            await c.set(f"key:{idx}", {"idx": idx}, source="conc", ttl_seconds=60)
            entry = await c.get(f"key:{idx}")
            assert entry is not None
            return str(entry.value["idx"])

    results = await asyncio.gather(*[worker(i) for i in range(30)])
    assert results == [str(i) for i in range(30)]


async def test_legacy_db_concurrent_migration_no_duplicate_column(tmp_path: Path) -> None:
    import sqlite3

    db_file = tmp_path / "legacy.db"
    with sqlite3.connect(db_file) as raw_conn:
        raw_conn.executescript(
            """
            CREATE TABLE kv_cache (
                key TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                payload TEXT NOT NULL,
                fetched_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE TABLE briefing_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                route TEXT NOT NULL,
                briefing_date TEXT NOT NULL,
                slot TEXT NOT NULL,
                outbound_bike_score INTEGER,
                return_bike_score INTEGER,
                return_rain_mm REAL,
                flags_json TEXT NOT NULL,
                payload_json TEXT,
                created_at REAL NOT NULL,
                UNIQUE(route, briefing_date, slot)
            );
            """
        )

    async def open_cache() -> None:
        async with AsyncCache(db_file) as cache:
            await cache.save_briefing(
                BriefingSnapshot(
                    route="r1",
                    route_identity="a->b",
                    tracked_mode="car",
                    briefing_date="2026-12-08",
                    slot="morning",
                    outbound_bike_score=85,
                    notified=False,
                )
            )

    await asyncio.gather(*[open_cache() for _ in range(15)])

    async with AsyncCache(db_file) as check:
        snap = await check.get_briefing("r1", "2026-12-08", slot="morning")
        assert snap is not None
        assert snap.tracked_mode == "car"
        assert snap.route_identity == "a->b"


async def test_cache_purge_grace_and_briefing_retention() -> None:
    async with AsyncCache(":memory:") as cache:
        # Expires at t=110
        await cache.set("within_grace", {"v": 1}, source="s", ttl_seconds=10, now=100.0)
        # Expires at t=105
        await cache.set("beyond_grace", {"v": 2}, source="s", ttl_seconds=5, now=100.0)

        # At t=200 with grace=92, cutoff = 108 -> beyond_grace (105) purged, within_grace (110) kept
        purged = await cache.purge_expired(now=200.0, grace_seconds=92.0)
        assert purged == 1
        assert await cache.get("beyond_grace", allow_stale=True, now=200.0) is None
        assert await cache.get("within_grace", allow_stale=True, now=200.0) is not None

        now_ts = 200 * 86400.0
        await cache.save_briefing(
            BriefingSnapshot(
                route="r1",
                briefing_date="2026-06-01",
                slot="morning",
                outbound_bike_score=70,
                created_at=now_ts - 95 * 86400.0,
            )
        )
        await cache.save_briefing(
            BriefingSnapshot(
                route="r1",
                briefing_date="2026-12-01",
                slot="morning",
                outbound_bike_score=80,
                created_at=now_ts - 10 * 86400.0,
            )
        )
        removed = await cache.purge_old_briefings(retention_days=90, now=now_ts)
        assert removed == 1
        assert await cache.get_briefing("r1", "2026-06-01", slot="morning") is None
        assert await cache.get_briefing("r1", "2026-12-01", slot="morning") is not None
