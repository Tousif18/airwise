
"""Lightweight in-memory per-client API rate limiting middleware."""

from threading import Lock
from time import monotonic

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from app.core.config import Settings


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Apply fixed-window limits to expensive and externally backed API routes.

    This in-memory limiter is intended for a single backend instance. For multiple
    instances, use a shared store such as Redis.
    """

    MAX_BUCKETS = 4096

    def __init__(self, app, settings: Settings) -> None:
        super().__init__(app)
        self.settings = settings
        self._buckets: dict[tuple[str, str], tuple[int, float]] = {}
        self._lock = Lock()
        self._window_seconds = 60

    def _client_key(self, request: Request) -> str:
        if self.settings.rate_limit_trust_cf_connecting_ip:
            forwarded = request.headers.get("cf-connecting-ip", "").strip()
            if forwarded:
                return forwarded[:64]
        return request.client.host if request.client else "unknown"

    def _limits_for(self, request: Request) -> list[tuple[str, int]]:
        path = request.url.path
        method = request.method.upper()

        if method == "POST" and path in {
            "/api/v1/assistant/chat",
            "/api/v1/assistant/recommendations",
            "/api/v1/indoor/recommendations",
        }:
            return [("ai", self.settings.rate_limit_ai_per_minute)]

        if method == "GET" and path == "/api/v1/locations/search":
            return [("search", self.settings.rate_limit_search_per_minute)]

        if method == "GET" and path == "/api/v1/air-quality":
            limits = [
                ("air_quality", self.settings.rate_limit_air_quality_per_minute)
            ]

            if request.query_params.get("force_refresh", "").lower() in {
                "1",
                "true",
                "yes",
            }:
                limits.append(
                    ("force_refresh", self.settings.rate_limit_force_refresh_per_minute)
                )

            return limits

        return []

    def _consume_limits(
        self,
        client_key: str,
        limits: list[tuple[str, int]],
    ) -> tuple[int, int] | None:
        """Atomically consume buckets; return (status, retry-after) when blocked."""
        now = monotonic()

        with self._lock:
            keys = [(client_key, bucket) for bucket, _ in limits]
            new_keys = [key for key in keys if key not in self._buckets]

            # Reclaim expired entries before a new identity could exceed capacity.
            if len(self._buckets) + len(new_keys) > self.MAX_BUCKETS:
                self._buckets = {
                    key: value for key, value in self._buckets.items()
                    if now < value[1]
                }
                new_keys = [key for key in keys if key not in self._buckets]

            pending: list[tuple[tuple[str, str], int, float]] = []
            retry_after = 0
            for bucket, limit in limits:
                key = (client_key, bucket)
                count, reset_at = self._buckets.get(
                    key, (0, now + self._window_seconds)
                )
                if now >= reset_at:
                    count, reset_at = 0, now + self._window_seconds
                if count >= limit:
                    retry_after = max(retry_after, max(1, int(reset_at - now + 0.999)))
                pending.append((key, count, reset_at))

            if retry_after:
                return (429, retry_after)

            if len(self._buckets) + len(new_keys) > self.MAX_BUCKETS:
                earliest_reset = min(
                    (reset_at for _, reset_at in self._buckets.values()),
                    default=now + self._window_seconds,
                )
                return (503, max(1, int(earliest_reset - now + 0.999)))

            for key, count, reset_at in pending:
                self._buckets[key] = (count + 1, reset_at)
            return None

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        limits = self._limits_for(request)

        if not limits:
            return await call_next(request)

        client_key = self._client_key(request)
        blocked = self._consume_limits(client_key, limits)

        if blocked:
            status_code, retry_after = blocked
            if status_code == 503:
                detail = "Rate limiting is temporarily at capacity. Please retry shortly."
                error_code = "rate_limit_capacity_exceeded"
            else:
                detail = "Too many requests. Please wait before trying again."
                error_code = "rate_limit_exceeded"
            return JSONResponse(
                status_code=status_code,
                content={
                    "detail": detail,
                    "error_code": error_code,
                    "retry_after_seconds": retry_after,
                },
                headers={"Retry-After": str(retry_after)},
            )

        return await call_next(request)
