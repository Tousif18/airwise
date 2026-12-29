"""Production deployment configuration tests for Render & Vercel CORS."""

from pathlib import Path
import sys
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings, get_settings
from app.core.dependencies import get_decision_engine, get_gemini_service
from app.main import create_app


def test_settings_loads_from_os_environ_without_env_file(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.setenv("CORS_ORIGINS", "https://airwise.vercel.app/, http://localhost:5173")
    monkeypatch.setenv("FRONTEND_URL", "https://airwise-custom.vercel.app/")
    monkeypatch.setenv("CORS_ORIGIN_REGEX", r"^https://airwise-[a-z0-9-]+\.vercel\.app$")
    monkeypatch.setenv("GEMINI_API_KEY", "")

    settings = Settings(_env_file="/nonexistent/path/.env")

    assert settings.app_env == "production"
    assert settings.backend_port == 10000
    assert settings.resolved_host == "0.0.0.0"
    assert settings.gemini_configured is False
    assert settings.cors_origins == [
        "https://airwise.vercel.app",
        "http://localhost:5173",
        "https://airwise-custom.vercel.app",
    ]
    assert settings.cors_origin_regex == r"^https://airwise-[a-z0-9-]+\.vercel\.app$"


def test_health_endpoints_work_without_gemini_api_key(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    get_settings.cache_clear()
    get_decision_engine.cache_clear()
    get_gemini_service.cache_clear()

    try:
        prod_app = create_app()
        client = TestClient(prod_app)

        health_res = client.get("/api/v1/health")
        assert health_res.status_code == 200
        health_body = health_res.json()
        assert health_body["status"] == "ok"
        assert health_body["environment"] == "production"
        assert health_body["gemini_configured"] is False

        assistant_res = client.get("/api/v1/assistant/health")
        assert assistant_res.status_code == 200
        assistant_body = assistant_res.json()
        assert assistant_body["status"] == "ok"
        assert assistant_body["gemini_configured"] is False
        assert assistant_body["fallback_mode_available"] is True
    finally:
        get_gemini_service.cache_clear()
        get_decision_engine.cache_clear()
        get_settings.cache_clear()


def test_cors_accepts_vercel_origins_and_preview_regex(monkeypatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "https://airwise.vercel.app/")
    monkeypatch.setenv("CORS_ORIGIN_REGEX", r"https://airwise-.*\.vercel\.app")
    get_settings.cache_clear()

    try:
        prod_app = create_app()
        client = TestClient(prod_app)

        prod_res = client.get(
            "/api/v1/health",
            headers={"Origin": "https://airwise.vercel.app"},
        )
        assert prod_res.status_code == 200
        assert prod_res.headers.get("access-control-allow-origin") == "https://airwise.vercel.app"

        preview_res = client.options(
            "/api/v1/assistant/chat",
            headers={
                "Origin": "https://airwise-git-main-user.vercel.app",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert preview_res.status_code == 200
        assert (
            preview_res.headers.get("access-control-allow-origin")
            == "https://airwise-git-main-user.vercel.app"
        )
        assert preview_res.headers.get("access-control-allow-credentials") is None
        assert preview_res.headers.get("access-control-allow-methods") == "GET, POST, OPTIONS"
        assert preview_res.headers.get("access-control-allow-headers") == "Accept, Accept-Language, Content-Language, Content-Type"

        # Similar-looking or suffix-spoofed domains must not match the preview regex.
        spoofed_res = client.options(
            "/api/v1/assistant/chat",
            headers={
                "Origin": "https://airwise-preview.vercel.app.attacker.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert spoofed_res.headers.get("access-control-allow-origin") is None

        # Empty CORS_ORIGIN_REGEX="" must become None and NOT allow arbitrary origins
        monkeypatch.setenv("CORS_ORIGIN_REGEX", "")
        monkeypatch.setenv("CORS_ORIGINS", "https://airwise.vercel.app")
        get_settings.cache_clear()
        strict_app = create_app()
        strict_client = TestClient(strict_app)
        blocked_res = strict_client.get(
            "/api/v1/health",
            headers={"Origin": "https://untrusted.example.com"},
        )
        assert blocked_res.status_code == 200
        assert blocked_res.headers.get("access-control-allow-origin") is None
    finally:
        get_settings.cache_clear()


def test_liveness_and_readiness_endpoints() -> None:
    settings = Settings(
        app_name="Injected AirWise",
        app_env="test",
        open_meteo_air_quality_url="https://air-quality.example/api",
        open_meteo_geocoding_url="https://geocoding.example/search",
    )
    client = TestClient(create_app(settings))

    live = client.get("/api/v1/health/live")
    assert live.status_code == 200
    assert live.json() == {"status": "ok"}

    ready = client.get("/api/v1/health/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert ready.json()["app_name"] == "Injected AirWise"
    assert ready.json()["environment"] == "test"
    assert ready.json()["checks"] == {
        "open_meteo_air_quality_url": True,
        "open_meteo_geocoding_url": True,
    }


def test_health_endpoint_uses_settings_injected_into_app() -> None:
    settings = Settings(
        app_name="Injected AirWise",
        app_env="test",
        open_meteo_air_quality_url="https://air-quality.example/api",
        gemini_api_key="test-key",
        gemini_model="test-model",
        air_quality_cache_ttl_seconds=123,
    )
    client = TestClient(create_app(settings))

    response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "app_name": "Injected AirWise",
        "environment": "test",
        "open_meteo_configured": True,
        "gemini_configured": True,
        "gemini_model": "test-model",
        "cache_ttl_seconds": 123,
    }


def test_readiness_fails_for_invalid_required_configuration() -> None:
    settings = Settings(
        open_meteo_air_quality_url="not-a-url",
        open_meteo_geocoding_url="https://geocoding.example/search",
    )
    client = TestClient(create_app(settings))

    response = client.get("/api/v1/health/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert response.json()["checks"] == {
        "open_meteo_air_quality_url": False,
        "open_meteo_geocoding_url": True,
    }


def test_readiness_does_not_require_gemini_or_live_upstream_access() -> None:
    settings = Settings(gemini_api_key=None)
    client = TestClient(create_app(settings))

    response = client.get("/api/v1/health/ready")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"


def test_render_uses_readiness_endpoint_for_deployment_health_checks() -> None:
    render_config = (Path(__file__).resolve().parents[1] / "render.yaml").read_text()
    assert "healthCheckPath: /api/v1/health/ready" in render_config


def test_request_logging_adds_correlation_id_and_excludes_sensitive_values(caplog) -> None:
    client = TestClient(create_app())
    secret_marker = "private-query-value"

    with caplog.at_level("INFO", logger="airwise.requests"):
        response = client.get(
            "/api/v1/health",
            params={"example": secret_marker},
        )

    assert response.status_code == 422
    request_id = response.headers.get("X-Request-ID")
    assert request_id
    assert len(request_id) == 32
    assert f"request_id={request_id}" in caplog.text
    assert "method=GET" in caplog.text
    assert "path=/api/v1/health" in caplog.text
    assert "status_code=422" in caplog.text
    assert "duration_ms=" in caplog.text
    assert secret_marker not in caplog.text


def test_request_logging_uses_a_new_id_for_each_request() -> None:
    client = TestClient(create_app())

    first = client.get("/api/v1/health/live")
    second = client.get("/api/v1/health/live")

    assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]


def test_request_logging_does_not_log_request_headers_or_bodies(caplog) -> None:
    client = TestClient(create_app())
    secret_marker = "do-not-log-this-token"

    with caplog.at_level("INFO", logger="airwise.requests"):
        response = client.post(
            "/api/v1/assistant/chat",
            content=secret_marker,
            headers={"Authorization": f"Bearer {secret_marker}"},
        )

    assert response.status_code in {400, 413, 422}
    assert secret_marker not in caplog.text
    assert response.headers.get("X-Request-ID")


def test_rate_limit_response_includes_correlation_id_and_completion_log(caplog) -> None:
    settings = Settings(rate_limit_search_per_minute=1)
    client = TestClient(create_app(settings))

    with caplog.at_level("INFO", logger="airwise.requests"):
        # This request consumes the quota before FastAPI validates the query.
        first = client.get("/api/v1/locations/search")
        second = client.get("/api/v1/locations/search")

    assert first.status_code == 422
    assert second.status_code == 429

    body = second.json()
    assert body["error_code"] == "rate_limit_exceeded"

    retry_after = second.headers.get("Retry-After")
    assert retry_after is not None
    assert retry_after == str(body["retry_after_seconds"])
    assert int(retry_after) >= 1

    request_id = second.headers.get("X-Request-ID")
    assert request_id is not None
    assert len(request_id) == 32

    # Verify that the SAME completion log record contains both values.
    assert any(
        f"request_id={request_id}" in record.getMessage()
        and "status_code=429" in record.getMessage()
        for record in caplog.records
    )


def test_unhandled_500_returns_safe_response_with_correlation_id(caplog) -> None:
    app = create_app()

    @app.get("/_test/raise-runtime-error")
    async def _raise_runtime_error() -> None:
        raise RuntimeError("boom secret diagnostic detail")

    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level("ERROR", logger="airwise.requests"):
        response = client.get("/_test/raise-runtime-error")

    assert response.status_code == 500
    body = response.json()
    assert body == {
        "detail": "Internal server error",
        "error_code": "internal_server_error",
    }
    request_id = response.headers.get("X-Request-ID")
    assert request_id is not None
    assert len(request_id) == 32
    assert f"request_id={request_id}" in caplog.text
    assert "exception_type=RuntimeError" in caplog.text
    assert "boom secret diagnostic detail" not in response.text
    assert "boom secret diagnostic detail" not in caplog.text


def test_gemini_and_proxy_defaults_consistent_across_config_render_and_example(
    monkeypatch,
) -> None:
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_FALLBACK_MODELS", raising=False)
    monkeypatch.delenv("GEMINI_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("GEMINI_TOTAL_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("RATE_LIMIT_TRUST_CF_CONNECTING_IP", raising=False)

    settings = Settings(_env_file="/nonexistent/path/.env")
    assert settings.gemini_model == "gemini-3.8-flash"
    assert settings.gemini_fallback_models == [
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
    ]
    assert settings.gemini_timeout_seconds == 14.0
    assert settings.gemini_total_timeout_seconds == 45.0
    # Warm backend budget (Open-Meteo 10s + Gemini total 45s) fits inside 60s frontend AI timeout
    assert settings.air_quality_total_timeout_seconds + settings.gemini_total_timeout_seconds < 60.0
    assert settings.rate_limit_trust_cf_connecting_ip is False

    root = Path(__file__).resolve().parents[1]
    render_yaml = (root / "render.yaml").read_text(encoding="utf-8")
    env_example = (root / "backend" / ".env.example").read_text(encoding="utf-8")

    assert 'value: "gemini-3.8-flash"' in render_yaml
    assert 'value: "gemini-3.5-flash-lite,gemini-3.5-flash"' in render_yaml
    assert 'value: "14.0"' in render_yaml
    assert 'value: "45.0"' in render_yaml
    assert 'value: "false"' in render_yaml
    assert "GEMINI_MODEL=gemini-3.8-flash" in env_example
    assert "GEMINI_FALLBACK_MODELS=gemini-3.5-flash-lite,gemini-3.5-flash" in env_example
    assert "GEMINI_TIMEOUT_SECONDS=14.0" in env_example
    assert "GEMINI_TOTAL_TIMEOUT_SECONDS=45.0" in env_example
    assert "RATE_LIMIT_TRUST_CF_CONNECTING_IP=false" in env_example
