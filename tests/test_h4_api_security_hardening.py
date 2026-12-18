"""Regression tests for API validation privacy and browser security headers."""

from pathlib import Path
import sys

from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.main import create_app


EXPECTED_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


def _assert_baseline_security_headers(response) -> None:
    for name, value in EXPECTED_HEADERS.items():
        assert response.headers.get(name) == value


def test_validation_error_does_not_echo_rejected_input() -> None:
    client = TestClient(create_app())
    sensitive_marker = "private-user-submitted-value"

    response = client.post(
        "/api/v1/assistant/chat",
        json={"question": {"unexpected": sensitive_marker}},
    )

    assert response.status_code == 422
    body = response.json()
    assert body["error_code"] == "validation_error"
    assert body["detail"]
    assert body["detail"][0]["loc"][-1] == "question"
    assert "type" in body["detail"][0]
    assert "msg" in body["detail"][0]
    assert sensitive_marker not in response.text


def test_security_headers_are_present_on_success_and_validation_responses() -> None:
    client = TestClient(create_app())

    success = client.get("/api/v1/health/live")
    invalid = client.get("/api/v1/locations/search")

    assert success.status_code == 200
    assert invalid.status_code == 422
    _assert_baseline_security_headers(success)
    _assert_baseline_security_headers(invalid)
    assert "strict-transport-security" not in success.headers


def test_security_headers_are_present_on_unhandled_server_errors() -> None:
    app = create_app()

    @app.get("/_test/security-error")
    async def security_error() -> None:
        raise RuntimeError("private diagnostic detail")

    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/_test/security-error")

    assert response.status_code == 500
    _assert_baseline_security_headers(response)
    assert "private diagnostic detail" not in response.text


def test_hsts_is_added_only_for_https_requests() -> None:
    http_client = TestClient(create_app(), base_url="http://testserver")
    https_client = TestClient(create_app(), base_url="https://testserver")

    http_response = http_client.get("/api/v1/health/live")
    https_response = https_client.get("/api/v1/health/live")

    assert "strict-transport-security" not in http_response.headers
    assert https_response.headers.get("Strict-Transport-Security") == "max-age=31536000"
    _assert_baseline_security_headers(https_response)
