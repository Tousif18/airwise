"""Tests for application-level inbound API rate limiting."""

from pathlib import Path
import sys
from time import monotonic

from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings
from app.middleware.rate_limit import RateLimitMiddleware


def _client(settings: Settings) -> TestClient:
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, settings=settings)

    @app.post("/api/v1/assistant/chat")
    async def assistant_chat():
        return {"ok": True}

    @app.get("/api/v1/locations/search")
    async def location_search():
        return {"ok": True}

    @app.get("/api/v1/air-quality")
    async def air_quality():
        return {"ok": True}

    @app.get("/api/v1/health")
    async def health():
        return {"ok": True}

    return TestClient(app)


def test_ai_endpoint_returns_429_and_retry_after() -> None:
    client = _client(Settings(rate_limit_ai_per_minute=2))
    assert client.post("/api/v1/assistant/chat").status_code == 200
    assert client.post("/api/v1/assistant/chat").status_code == 200

    limited = client.post("/api/v1/assistant/chat")
    assert limited.status_code == 429
    assert limited.json()["error_code"] == "rate_limit_exceeded"
    assert limited.json()["detail"] == "Too many requests. Please wait before trying again."
    assert int(limited.headers["Retry-After"]) >= 1
    assert limited.json()["retry_after_seconds"] >= 1


def test_forwarded_for_header_is_not_trusted_by_default() -> None:
    client = _client(Settings(rate_limit_search_per_minute=1))
    first = client.get("/api/v1/locations/search", headers={"X-Forwarded-For": "198.51.100.1"})
    second = client.get("/api/v1/locations/search", headers={"X-Forwarded-For": "198.51.100.2"})
    assert first.status_code == 200
    assert second.status_code == 429


def test_force_refresh_has_a_stricter_additional_limit() -> None:
    client = _client(
        Settings(
            rate_limit_air_quality_per_minute=5,
            rate_limit_force_refresh_per_minute=1,
        )
    )
    assert client.get("/api/v1/air-quality").status_code == 200
    assert client.get("/api/v1/air-quality?force_refresh=true").status_code == 200
    limited = client.get("/api/v1/air-quality?force_refresh=true")
    assert limited.status_code == 429
    assert client.get("/api/v1/air-quality").status_code == 200


def test_health_endpoint_is_not_rate_limited() -> None:
    client = _client(Settings(rate_limit_ai_per_minute=1))
    for _ in range(3):
        assert client.get("/api/v1/health").status_code == 200


def test_rejected_force_refresh_does_not_consume_normal_quota() -> None:
    client = _client(
        Settings(
            rate_limit_air_quality_per_minute=2,
            rate_limit_force_refresh_per_minute=1,
        )
    )

    assert client.get("/api/v1/air-quality?force_refresh=true").status_code == 200

    # This request should be rejected by the force-refresh limit.
    assert client.get("/api/v1/air-quality?force_refresh=true").status_code == 429

    # The rejected request must not have consumed the normal quota.
    assert client.get("/api/v1/air-quality").status_code == 200



def test_bucket_capacity_rejects_new_clients_without_evicting_active_quotas() -> None:
    middleware = RateLimitMiddleware(FastAPI(), Settings())
    middleware.MAX_BUCKETS = 2

    assert middleware._consume_limits("client-a", [("search", 5)]) is None
    assert middleware._consume_limits("client-b", [("search", 5)]) is None

    blocked = middleware._consume_limits("client-c", [("search", 5)])
    assert blocked is not None
    status_code, retry_after = blocked
    assert status_code == 503
    assert retry_after >= 1
    assert len(middleware._buckets) == 2
    assert middleware._consume_limits("client-a", [("search", 5)]) is None
    assert len(middleware._buckets) == 2


def test_expired_buckets_are_pruned_to_admit_new_clients() -> None:
    middleware = RateLimitMiddleware(FastAPI(), Settings())
    middleware.MAX_BUCKETS = 2

    assert middleware._consume_limits("client-a", [("search", 5)]) is None
    assert middleware._consume_limits("client-b", [("search", 5)]) is None
    middleware._buckets[("client-a", "search")] = (1, monotonic() - 1)

    assert middleware._consume_limits("client-c", [("search", 5)]) is None
    assert len(middleware._buckets) == 2
    assert ("client-a", "search") not in middleware._buckets


def test_capacity_rejection_does_not_consume_any_of_multiple_buckets() -> None:
    middleware = RateLimitMiddleware(FastAPI(), Settings())
    middleware.MAX_BUCKETS = 1

    assert middleware._consume_limits("client-a", [("air_quality", 5)]) is None
    blocked = middleware._consume_limits(
        "client-b", [("air_quality", 5), ("force_refresh", 1)]
    )

    assert blocked is not None
    assert blocked[0] == 503
    assert len(middleware._buckets) == 1
    assert ("client-b", "air_quality") not in middleware._buckets
    assert ("client-b", "force_refresh") not in middleware._buckets
