"""H4 Batch 2 cache identity and mixed-refresh concurrency tests.

Tests only: characterize the current cache-key collision and ensure mixed
normal/forced requests share in-flight work rather than duplicate upstream calls.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path

import httpx
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings
from app.schemas.air_quality import DataStatus, LocationOption
from app.services.open_meteo import OpenMeteoAirQualityService


def _location(name: str, latitude: float, longitude: float) -> LocationOption:
    return LocationOption(
        id=name.lower(),
        name=name,
        region="West Bengal",
        country="India",
        latitude=latitude,
        longitude=longitude,
        timezone="Asia/Kolkata",
    )


def _payload(aqi: int) -> dict:
    return {
        "current": {
            "time": "2026-11-27T02:00",
            "us_aqi": aqi,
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
            "us_aqi": [aqi],
            "pm2_5": [65.0],
            "pm10": [110.0],
            "nitrogen_dioxide": [38.0],
            "ozone": [42.0],
            "sulphur_dioxide": [18.0],
            "carbon_monoxide": [900.0],
        },
    }


@pytest.mark.asyncio
async def test_nearby_distinct_coordinates_do_not_share_cached_air_quality() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_payload(100 + calls))

    service = OpenMeteoAirQualityService(
        Settings(air_quality_cache_ttl_seconds=600)
    )
    # Nearby points must retain independent cache identities.
    first_location = _location("Point A", 22.57261, 88.36391)
    second_location = _location("Point B", 22.57264, 88.36394)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        first = await service.get_air_quality(first_location, client=client)
        second = await service.get_air_quality(second_location, client=client)

    assert calls == 2
    assert first.data_status == DataStatus.LIVE
    assert second.data_status == DataStatus.LIVE
    assert first.us_aqi == 101.0
    assert second.us_aqi == 102.0
    assert second.location.name == "Point B"


@pytest.mark.asyncio
async def test_normal_and_force_refresh_join_same_in_flight_request() -> None:
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def gated_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return httpx.Response(200, json=_payload(175))

    service = OpenMeteoAirQualityService(
        Settings(air_quality_cache_ttl_seconds=600)
    )
    location = _location("Kolkata", 22.5726, 88.3639)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(gated_handler)
    ) as client:
        normal_task = asyncio.create_task(
            service.get_air_quality(location, client=client)
        )
        await asyncio.wait_for(started.wait(), timeout=1)

        forced_task = asyncio.create_task(
            service.get_air_quality(
                location, force_refresh=True, client=client
            )
        )
        # Give the forced caller a chance to join the active coalesced task.
        for _ in range(5):
            await asyncio.sleep(0)

        release.set()
        normal_result, forced_result = await asyncio.gather(
            normal_task, forced_task
        )

    assert calls == 1
    assert normal_result.us_aqi == 175.0
    assert forced_result.us_aqi == 175.0
    assert normal_result.data_status == DataStatus.LIVE
    assert forced_result.data_status == DataStatus.LIVE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cache_age_seconds", "expected_status"),
    [
        (7200, DataStatus.CACHED),
        (7201, DataStatus.UNAVAILABLE),
    ],
)
async def test_stale_fallback_obeys_two_hour_maximum_age(
    cache_age_seconds: int,
    expected_status: DataStatus,
) -> None:
    now = datetime.now(timezone.utc)
    provider_available = True

    def handler(request: httpx.Request) -> httpx.Response:
        if provider_available:
            return httpx.Response(200, json=_payload(165))
        return httpx.Response(503, text="private provider failure")

    service = OpenMeteoAirQualityService(
        Settings(
            air_quality_cache_ttl_seconds=600,
            air_quality_stale_warning_seconds=300,
            air_quality_max_stale_age_seconds=7200,
            air_quality_max_retries=0,
            air_quality_retry_base_delay_seconds=0.0,
        ),
        now_fn=lambda: now,
    )
    location = _location("Kolkata", 22.5726, 88.3639)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        live = await service.get_air_quality(location, client=client)
        assert live.data_status == DataStatus.LIVE

        key = service._cache_key(location)
        entry = service._cache._store[key]
        entry.cached_at = now - timedelta(seconds=cache_age_seconds)
        entry.expires_at = entry.cached_at + timedelta(seconds=600)

        provider_available = False
        result = await service.get_air_quality(
            location, force_refresh=True, client=client
        )

    assert result.data_status == expected_status
    if expected_status == DataStatus.CACHED:
        assert result.us_aqi == 165.0
        assert result.is_stale is True
        assert result.cached_at == now - timedelta(seconds=cache_age_seconds)
    else:
        assert result.us_aqi is None
        assert result.error_code == "stale_cache_expired"
        assert "maximum allowed stale age is 120 minutes" in (
            result.error_detail or ""
        )
