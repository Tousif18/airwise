"""Focused regression tests for Open-Meteo provider resilience (H4 Batch 1)."""

import asyncio
from pathlib import Path
import sys

import httpx
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings
from app.services.open_meteo import (
    OpenMeteoAirQualityService,
    OpenMeteoUpstreamError,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timeout_error",
    [
        httpx.ConnectTimeout("sensitive connection diagnostic"),
        httpx.ReadTimeout("sensitive response diagnostic"),
    ],
    ids=["connect-timeout", "read-timeout"],
)
async def test_timeout_failures_return_safe_upstream_error(timeout_error: Exception) -> None:
    """Timeout exception details must not be copied into the public-facing error."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise timeout_error

    service = OpenMeteoAirQualityService(Settings(air_quality_max_retries=0))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(OpenMeteoUpstreamError) as exc_info:
            await service._fetch_payload_with_backoff({"latitude": 22.57}, client=client)

    error = exc_info.value
    assert error.error_code == "upstream_unreachable"
    assert str(error) == "Air-quality data is temporarily unavailable. Please try again."
    assert "sensitive" not in str(error)
    assert isinstance(error.__cause__, type(timeout_error))


@pytest.mark.asyncio
async def test_http_503_retries_then_recovers_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two transient 503 responses are retried and a subsequent 200 is accepted."""
    import app.services.open_meteo as open_meteo_module

    sleep_calls: list[float] = []

    async def no_wait(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(open_meteo_module.asyncio, "sleep", no_wait)

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            return httpx.Response(503, json={"diagnostic": "provider internal detail"})
        return httpx.Response(200, json={"status": "recovered"})

    service = OpenMeteoAirQualityService(
        Settings(
            air_quality_max_retries=2,
            air_quality_retry_base_delay_seconds=0.01,
            air_quality_retry_max_delay_seconds=0.1,
        )
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        payload = await service._fetch_payload_with_backoff(
            {"latitude": 22.57}, client=client
        )

    assert attempts == 3
    assert len(sleep_calls) == 2
    assert all(0 <= delay <= 0.1 for delay in sleep_calls)
    assert payload == {"status": "recovered"}


@pytest.mark.asyncio
async def test_http_503_retry_exhaustion_is_bounded_and_does_not_leak_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The configured retry budget means at most three attempts with two retries."""
    import app.services.open_meteo as open_meteo_module

    sleep_calls: list[float] = []

    async def no_wait(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(open_meteo_module.asyncio, "sleep", no_wait)

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            503,
            json={"diagnostic": "secret provider stack trace"},
        )

    service = OpenMeteoAirQualityService(
        Settings(
            air_quality_max_retries=2,
            air_quality_retry_base_delay_seconds=0.01,
            air_quality_retry_max_delay_seconds=0.1,
        )
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(OpenMeteoUpstreamError) as exc_info:
            await service._fetch_payload_with_backoff(
                {"latitude": 22.57}, client=client
            )

    error = exc_info.value
    assert attempts == 3
    assert len(sleep_calls) == 2
    assert error.error_code == "upstream_server_error"
    assert str(error) == "Open-Meteo Air Quality API returned HTTP 503."
    assert "secret provider stack trace" not in str(error)


@pytest.mark.asyncio
async def test_slow_upstream_request_respects_total_timeout() -> None:
    """A single slow provider request cannot exceed the total deadline."""

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.5)
        return httpx.Response(200, json={"status": "too late"})

    service = OpenMeteoAirQualityService(
        Settings(
            air_quality_max_retries=0,
            http_timeout_seconds=2.0,
            air_quality_total_timeout_seconds=0.05,
        )
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(OpenMeteoUpstreamError) as exc_info:
            await service._fetch_payload_with_backoff(
                {"latitude": 22.57}, client=client
            )

    assert exc_info.value.error_code == "upstream_timeout"
    assert str(exc_info.value) == (
        "Air-quality data is temporarily unavailable. Please try again."
    )


@pytest.mark.asyncio
async def test_retry_backoff_respects_total_timeout() -> None:
    """Retry backoff cannot continue beyond the total request deadline."""

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, json={"diagnostic": "provider unavailable"})

    service = OpenMeteoAirQualityService(
        Settings(
            air_quality_max_retries=2,
            air_quality_retry_base_delay_seconds=0.5,
            air_quality_retry_max_delay_seconds=0.5,
            air_quality_total_timeout_seconds=0.05,
        )
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(OpenMeteoUpstreamError) as exc_info:
            await service._fetch_payload_with_backoff(
                {"latitude": 22.57}, client=client
            )

    assert attempts == 1
    assert exc_info.value.error_code == "upstream_timeout"