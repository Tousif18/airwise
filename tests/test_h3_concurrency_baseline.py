"""H3 concurrency baseline tests (tests only - no production behavior change).

Covers: request coalescing under load, distinct-key independence,
cancellation safety through the service, 429 storm + negative cache,
stale-fallback timestamp integrity, and TTLCache capacity/eviction.
"""

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings
from app.schemas.air_quality import DataStatus, LocationOption
from app.services.cache import TTLCache
from app.services.open_meteo import OpenMeteoAirQualityService


def _kolkata(tz: str = "Asia/Kolkata") -> LocationOption:
    return LocationOption(
        id="kolkata-in",
        name="Kolkata",
        region="West Bengal",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone=tz,
    )


def _sample_payload(us_aqi: int = 155) -> dict:
    return {
        "current": {
            "time": "2026-11-27T02:00",
            "us_aqi": us_aqi,
            "european_aqi": 68,
            "pm2_5": 65.0,
            "pm10": 110.0,
            "nitrogen_dioxide": 38.0,
            "ozone": 42.0,
            "sulphur_dioxide": 18.0,
            "carbon_monoxide": 900.0,
        },
        "hourly": {
            "time": ["2026-11-27T02:00"],
            "us_aqi": [us_aqi],
            "pm2_5": [65.0],
            "pm10": [110.0],
            "nitrogen_dioxide": [38.0],
            "ozone": [42.0],
            "sulphur_dioxide": [18.0],
            "carbon_monoxide": [900.0],
        },
    }


@pytest.mark.asyncio
async def test_50_concurrent_identical_calls_coalesce_to_one_upstream_call() -> None:
    calls = 0

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=_sample_payload(170))

    service = OpenMeteoAirQualityService(
        Settings(air_quality_cache_ttl_seconds=600)
    )
    loc = _kolkata()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(slow_handler)
    ) as client:
        results = await asyncio.gather(
            *[service.get_air_quality(loc, client=client) for _ in range(50)]
        )

    assert calls == 1
    assert len(results) == 50
    assert all(res.us_aqi == 170.0 for res in results)
    assert all(res.data_status == DataStatus.LIVE for res in results)


@pytest.mark.asyncio
async def test_distinct_timezones_execute_independently_under_concurrency() -> None:
    calls = 0

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=_sample_payload(155))

    service = OpenMeteoAirQualityService(
        Settings(air_quality_cache_ttl_seconds=600)
    )
    loc_ist = _kolkata("Asia/Kolkata")
    loc_utc = _kolkata("UTC")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(slow_handler)
    ) as client:
        ist_res, utc_res = await asyncio.gather(
            service.get_air_quality(loc_ist, client=client),
            service.get_air_quality(loc_utc, client=client),
        )

    assert calls == 2
    assert ist_res.data_status == DataStatus.LIVE
    assert utc_res.data_status == DataStatus.LIVE


@pytest.mark.asyncio
async def test_cancelling_one_caller_does_not_cancel_shared_upstream_work() -> None:
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def gated_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return httpx.Response(200, json=_sample_payload(165))

    service = OpenMeteoAirQualityService(
        Settings(air_quality_cache_ttl_seconds=600)
    )
    loc = _kolkata()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(gated_handler)
    ) as client:
        first = asyncio.create_task(service.get_air_quality(loc, client=client))
        second = asyncio.create_task(service.get_air_quality(loc, client=client))
        third = asyncio.create_task(service.get_air_quality(loc, client=client))

        await asyncio.wait_for(started.wait(), timeout=1)
        for _ in range(5):
            await asyncio.sleep(0)

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        try:
            assert calls == 1
        finally:
            release.set()

        second_res = await second
        third_res = await third

    assert calls == 1
    assert second_res.data_status == DataStatus.LIVE
    assert third_res.data_status == DataStatus.LIVE
    assert second_res.us_aqi == 165.0
    assert third_res.us_aqi == 165.0


@pytest.mark.asyncio
async def test_concurrent_429_storm_coalesces_and_activates_negative_cache() -> None:
    calls = 0

    def always_429(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429, headers={"Retry-After": "45"}, json={"error": "rate limit"}
        )

    service = OpenMeteoAirQualityService(
        Settings(
            air_quality_max_retries=2,
            air_quality_retry_base_delay_seconds=0.01,
            air_quality_retry_max_delay_seconds=2.0,
            air_quality_rate_limit_cooldown_seconds=60,
        )
    )
    loc = _kolkata()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(always_429)
    ) as client:
        results = await asyncio.gather(
            *[service.get_air_quality(loc, client=client) for _ in range(20)]
        )
        assert calls == 1
        assert all(res.data_status == DataStatus.UNAVAILABLE for res in results)
        assert all(res.rate_limited is True for res in results)

        follow_up = await service.get_air_quality(
            loc, force_refresh=True, client=client
        )

    assert calls == 1
    assert follow_up.data_status == DataStatus.UNAVAILABLE
    assert follow_up.rate_limited is True
    assert "cooldown active" in (follow_up.error_detail or "").lower()


@pytest.mark.asyncio
async def test_stale_fallback_preserves_cached_timestamps_after_failed_refresh() -> None:
    should_rate_limit = False
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if should_rate_limit:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(200, json=_sample_payload(188))

    service = OpenMeteoAirQualityService(
        Settings(
            air_quality_cache_ttl_seconds=600,
            air_quality_stale_warning_seconds=300,
            air_quality_max_retries=1,
            air_quality_retry_base_delay_seconds=0.01,
            air_quality_retry_max_delay_seconds=2.0,
            air_quality_rate_limit_cooldown_seconds=30,
        )
    )
    loc = _kolkata()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        live = await service.get_air_quality(loc, client=client)
        assert live.data_status == DataStatus.LIVE
        assert live.us_aqi == 188.0

        key = service._cache_key(loc)
        entry = service._cache._store[key]
        backdated_cached_at = datetime.now(timezone.utc) - timedelta(minutes=20)
        backdated_expires_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        entry.cached_at = backdated_cached_at
        entry.expires_at = backdated_expires_at

        should_rate_limit = True
        fallback = await service.get_air_quality(loc, client=client)

    assert fallback.data_status == DataStatus.CACHED
    assert fallback.is_stale is True
    assert fallback.us_aqi == 188.0
    assert fallback.observation_time == "2026-11-27T02:00"
    assert fallback.cached_at == backdated_cached_at
    assert fallback.cache_expires_at == backdated_expires_at


def test_ttlcache_capacity_and_eviction_behavior() -> None:
    default_cache: TTLCache[str] = TTLCache()
    for i in range(257):
        default_cache.set(f"key-{i}", f"value-{i}")
    assert len(default_cache._store) == 256
    assert default_cache.get("key-256") is not None

    small: TTLCache[str] = TTLCache(ttl_seconds=600, max_entries=3)
    small.set("a", "1")
    small.set("b", "2")
    small.set("c", "3")
    small._store["b"].expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    small.set("d", "4")
    assert "b" not in small._store
    assert "a" in small._store
    assert "c" in small._store
    assert "d" in small._store
    assert len(small._store) == 3

    oldest_first: TTLCache[str] = TTLCache(ttl_seconds=600, max_entries=3)
    oldest_first.set("x", "1")
    oldest_first.set("y", "2")
    oldest_first.set("z", "3")
    base = datetime.now(timezone.utc)
    oldest_first._store["x"].cached_at = base - timedelta(seconds=30)
    oldest_first._store["y"].cached_at = base - timedelta(seconds=20)
    oldest_first._store["z"].cached_at = base - timedelta(seconds=10)
    oldest_first.set("w", "4")
    assert "x" not in oldest_first._store
    assert "y" in oldest_first._store
    assert "z" in oldest_first._store
    assert "w" in oldest_first._store
    assert len(oldest_first._store) == 3
