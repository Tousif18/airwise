"""Automated tests for AirWise FastAPI endpoints and Open-Meteo freshness states."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from zoneinfo import ZoneInfo
import httpx
import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings
from app.main import app
from app.schemas.air_quality import AirQualityOverviewResponse, DataStatus, LocationOption, ValueKind
from app.services.open_meteo import (
    DEFAULT_OBSERVATION_FUTURE_TOLERANCE_MINUTES,
    OpenMeteoAirQualityService,
    _find_past_slice_end,
    evaluate_observation_staleness,
    parse_open_meteo_timestamp,
    resolve_observation_tzinfo,
)


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)



def test_air_quality_route_rejects_unknown_query_parameters(client: TestClient) -> None:
    response = client.get(
        "/api/v1/air-quality",
        params={"time_zone": "Asia/Kolkata"},
    )
    assert response.status_code == 422
    assert response.json()["error_code"] == "validation_error"
    assert "Unknown query parameter" in response.json()["detail"]



def test_http_exception_preserves_detail_and_adds_not_found_code(client: TestClient) -> None:
    response = client.get(
        "/api/v1/air-quality",
        params={"location_id": "not-a-real-location"},
    )
    assert response.status_code == 404
    assert response.json()["error_code"] == "not_found"
    assert "Unknown preset location_id" in response.json()["detail"]


def test_request_validation_returns_structured_error_code(client: TestClient) -> None:
    response = client.get("/api/v1/air-quality", params={"latitude": "999", "longitude": "0"})
    assert response.status_code == 422
    assert response.json()["error_code"] == "validation_error"
    assert isinstance(response.json()["detail"], list)

def test_air_quality_route_accepts_known_query_parameters_and_keeps_default_location(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeService:
        async def get_air_quality(self, location: LocationOption, force_refresh: bool = False):
            return AirQualityOverviewResponse(
                location=location,
                data_status=DataStatus.UNAVAILABLE,
                pollutants=[],
            )

    monkeypatch.setattr(
        "app.api.routes.air_quality.get_air_quality_service",
        lambda: FakeService(),
    )
    response = client.get(
        "/api/v1/air-quality",
        params={"timezone": "Asia/Kolkata", "force_refresh": "false"},
    )
    assert response.status_code == 200
    assert response.json()["location"]["id"] == "kolkata-in"
    assert response.json()["location"]["timezone"] == "Asia/Kolkata"



@pytest.mark.parametrize(
    "path,params",
    [
        ("/api/v1/health", {"unexpected": "1"}),
        ("/api/v1/locations/presets", {"unexpected": "1"}),
        ("/api/v1/locations/search", {"q": "Kolkata", "unexpected": "1"}),
        ("/api/v1/assistant/health", {"unexpected": "1"}),
        ("/api/v1/assistant/status", {"unexpected": "1"}),
    ],
)
def test_get_endpoints_reject_unknown_query_parameters(
    client: TestClient, path: str, params: dict[str, str]
) -> None:
    response = client.get(path, params=params)
    assert response.status_code == 422
    assert "Unknown query parameter" in response.json()["detail"]


def test_location_search_accepts_its_documented_query_parameter(
    client: TestClient
) -> None:
    from app.core.dependencies import get_location_search_service
    from app.schemas.air_quality import LocationSearchResponse

    class FakeLocationService:
        async def search(self, query: str) -> LocationSearchResponse:
            assert query == "Kolkata"
            return LocationSearchResponse(locations=[], data_status=DataStatus.LIVE)

    app.dependency_overrides[get_location_search_service] = lambda: FakeLocationService()
    try:
        response = client.get("/api/v1/locations/search", params={"q": "Kolkata"})
    finally:
        app.dependency_overrides.pop(get_location_search_service, None)

    assert response.status_code == 200
    assert response.json()["locations"] == []


def test_openapi_documents_standard_error_response_models(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    components = schema["components"]["schemas"]

    assert "ErrorResponse" in components
    assert components["ErrorResponse"]["properties"]["error_code"]["type"] == "string"
    assert "detail" in components["ErrorResponse"]["properties"]

    assert "RateLimitErrorResponse" in components
    assert "retry_after_seconds" in components["RateLimitErrorResponse"]["properties"]

    documented_responses = {
        ("/api/v1/air-quality", "get"): {"404", "422", "429"},
        ("/api/v1/assistant/chat", "post"): {"400", "404", "413", "422", "429"},
        ("/api/v1/assistant/recommendations", "post"): {"400", "404", "413", "422", "429"},
        ("/api/v1/indoor/recommendations", "post"): {"400", "404", "413", "422", "429"},
        ("/api/v1/locations/search", "get"): {"422", "429"},
        ("/api/v1/health", "get"): {"422"},
    }
    for (path, method), expected_codes in documented_responses.items():
        responses = schema["paths"][path][method]["responses"]
        assert expected_codes.issubset(responses.keys())
        for code in expected_codes:
            assert "application/json" in responses[code]["content"]
            assert "$ref" in responses[code]["content"]["application/json"]["schema"]

def test_health_endpoint(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["open_meteo_configured"] is True
    assert isinstance(body["gemini_configured"], bool)


def test_preset_locations_default_is_kolkata(client: TestClient) -> None:
    response = client.get("/api/v1/locations/presets")
    assert response.status_code == 200
    body = response.json()
    assert len(body["locations"]) >= 5
    default_loc = body["locations"][0]
    assert default_loc["id"] == "kolkata-in"
    assert default_loc["name"] == "Kolkata"
    assert default_loc["country"] == "India"
    names = [loc["name"] for loc in body["locations"]]
    assert "New Delhi" in names


def test_family_profile_is_not_shared_through_legacy_api(client: TestClient) -> None:
    path = "/api/v1/family-profile"
    assert client.get(path).status_code == 404
    assert client.put(path, json={"city": "Kolkata"}).status_code == 404


@pytest.mark.asyncio
async def test_open_meteo_live_cached_cpcb_and_forecast_tagging() -> None:
    # 24 past/current hours (00:00..23:00 day 1) + 2 forecast hours (day 2)
    times = [f"2026-11-25T{h:02d}:00" for h in range(24)] + [
        "2026-11-26T00:00",
        "2026-11-26T01:00",
    ]
    sample_payload = {
        "current_units": {"pm2_5": "μg/m³", "pm10": "μg/m³", "carbon_monoxide": "μg/m³"},
        "current": {
            "time": "2026-11-25T23:30",
            "us_aqi": 168,
            "european_aqi": 92,
            "pm2_5": 90.0,
            "pm10": 150.0,
            "nitrogen_dioxide": 40.0,
            "ozone": 50.0,
            "sulphur_dioxide": 20.0,
            "carbon_monoxide": 1000.0,
        },
        "hourly": {
            "time": times,
            "us_aqi": [160] * 24 + [172, 175],
            "pm2_5": [90.0] * 24 + [95.0, 98.0],
            "pm10": [150.0] * 24 + [155.0, 160.0],
            "nitrogen_dioxide": [40.0] * 26,
            "ozone": [50.0] * 26,
            "sulphur_dioxide": [20.0] * 26,
            "carbon_monoxide": [1000.0] * 26,
        },
    }

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=sample_payload)

    transport = httpx.MockTransport(handler)
    service = OpenMeteoAirQualityService(
        Settings(air_quality_cache_ttl_seconds=300, air_quality_stale_warning_seconds=300)
    )
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        region="West Bengal",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )

    async with httpx.AsyncClient(transport=transport) as http_client:
        first = await service.get_air_quality(loc, client=http_client)
        second = await service.get_air_quality(loc, client=http_client)
        forced = await service.get_air_quality(loc, force_refresh=True, client=http_client)

    assert calls == 2
    assert first.data_status == DataStatus.LIVE
    assert first.telemetry_kind == ValueKind.ESTIMATED
    assert first.observation_time == "2026-11-25T23:30"
    assert first.us_aqi == 168.0
    assert first.aqi_category == "Unhealthy"

    # Indian CPCB AQI computed independently from trailing 24h/8h concentrations
    assert first.indian_aqi.status == DataStatus.LIVE
    assert first.indian_aqi.aqi == 200
    assert first.indian_aqi.category == "Moderate"
    assert first.indian_aqi.prominent_pollutant == "PM2.5"

    # Forecast vs Estimated classification on hourly trajectory
    estimated_pts = [pt for pt in first.hourly_trend if pt.value_kind == ValueKind.ESTIMATED]
    forecast_pts = [pt for pt in first.hourly_trend if pt.value_kind == ValueKind.FORECAST]
    assert len(estimated_pts) >= 1
    assert len(forecast_pts) == 2

    assert second.data_status == DataStatus.CACHED
    assert second.indian_aqi.status == DataStatus.CACHED
    assert second.cached_at is not None
    assert all(p.status == DataStatus.CACHED for p in second.pollutants)

    assert forced.data_status == DataStatus.LIVE


@pytest.mark.asyncio
async def test_open_meteo_unavailable_never_fakes_readings() -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "upstream down"})

    transport = httpx.MockTransport(failing_handler)
    service = OpenMeteoAirQualityService(Settings())
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
    )

    async with httpx.AsyncClient(transport=transport) as http_client:
        result = await service.get_air_quality(loc, client=http_client)

    assert result.data_status == DataStatus.UNAVAILABLE
    assert result.us_aqi is None
    assert result.european_aqi is None
    assert result.aqi_category == "Unavailable"
    assert result.indian_aqi.status == DataStatus.UNAVAILABLE
    assert result.indian_aqi.aqi is None
    assert result.hourly_trend == []
    assert all(p.value is None and p.status == DataStatus.UNAVAILABLE for p in result.pollutants)
    assert result.api_warning is not None


@pytest.mark.asyncio
async def test_stale_fallback_warning_when_live_refresh_fails() -> None:
    sample_payload = {
        "current": {
            "time": "2026-11-26T10:00",
            "us_aqi": 140,
            "european_aqi": 70,
            "pm2_5": 55.0,
        },
        "hourly": {"time": ["2026-11-26T10:00"], "us_aqi": [140], "pm2_5": [55.0]},
    }
    should_fail = False

    def handler(request: httpx.Request) -> httpx.Response:
        if should_fail:
            return httpx.Response(503, json={"error": "timeout"})
        return httpx.Response(200, json=sample_payload)

    transport = httpx.MockTransport(handler)
    service = OpenMeteoAirQualityService(
        Settings(air_quality_cache_ttl_seconds=600, air_quality_stale_warning_seconds=1)
    )
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
    )

    async with httpx.AsyncClient(transport=transport) as http_client:
        live_res = await service.get_air_quality(loc, client=http_client)
        assert live_res.data_status == DataStatus.LIVE
        # Wait/backdate cached entry to simulate expired cache + API failure
        key = service._cache_key(loc)
        entry = service._cache._store[key]
        entry.cached_at = datetime.now(timezone.utc) - timedelta(minutes=15)
        entry.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)

        should_fail = True
        fallback_res = await service.get_air_quality(loc, force_refresh=True, client=http_client)

    assert fallback_res.data_status == DataStatus.CACHED
    assert fallback_res.is_stale is True
    assert fallback_res.stale_reason is not None
    assert fallback_res.api_warning is not None
    # Insufficient hourly points -> Indian CPCB AQI stays honestly Unavailable
    assert fallback_res.indian_aqi.status == DataStatus.UNAVAILABLE
    assert fallback_res.indian_aqi.aqi is None


def _build_hourly_block(
    start_naive: datetime,
    hours: int,
    *,
    pm2_5: float = 45.0,
    pm10: float = 90.0,
    no2: float = 35.0,
    o3: float = 40.0,
    so2: float = 15.0,
    co: float = 800.0,
    us_aqi: float = 120.0,
) -> dict:
    times = [(start_naive + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(hours)]
    return {
        "time": times,
        "us_aqi": [us_aqi] * hours,
        "pm2_5": [pm2_5] * hours,
        "pm10": [pm10] * hours,
        "nitrogen_dioxide": [no2] * hours,
        "ozone": [o3] * hours,
        "sulphur_dioxide": [so2] * hours,
        "carbon_monoxide": [co] * hours,
    }


@pytest.mark.asyncio
async def test_observation_staleness_asia_kolkata_fresh_and_stale_preserves_live_status() -> None:
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        region="West Bengal",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )
    # 2026-12-13 18:30 IST == 2026-12-13 13:00 UTC
    # Fresh: 17:00 IST (90 min old <= 180); Stale: 14:30 IST (240 min old > 180)
    fixed_now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)

    def make_payload(obs_time: str) -> dict:
        return {
            "timezone": "Asia/Kolkata",
            "utc_offset_seconds": 19800,
            "current": {
                "time": obs_time,
                "us_aqi": 152,
                "european_aqi": 68,
                "pm2_5": 60.0,
                "pm10": 100.0,
                "nitrogen_dioxide": 40.0,
            },
            "hourly": _build_hourly_block(datetime(2026, 12, 12, 18, 0), 24),
        }

    fresh_service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: fixed_now,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=make_payload("2026-12-13T17:00")))
    ) as client:
        fresh_res = await fresh_service.get_air_quality(loc, client=client)

    assert fresh_res.data_status == DataStatus.LIVE
    assert fresh_res.is_stale is False
    assert fresh_res.stale_reason is None

    stale_service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180, air_quality_stale_warning_seconds=600),
        now_fn=lambda: fixed_now,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=make_payload("2026-12-13T14:30")))
    ) as client:
        stale_live = await stale_service.get_air_quality(loc, client=client)
        stale_cached = await stale_service.get_air_quality(loc, client=client)

    # Upstream fetch succeeded (LIVE), yet observation is truthfully marked stale
    assert stale_live.data_status == DataStatus.LIVE
    assert stale_live.is_stale is True
    assert "240 minutes old" in (stale_live.stale_reason or "")
    # Subsequent fresh cache hit must preserve observation staleness
    assert stale_cached.data_status == DataStatus.CACHED
    assert stale_cached.is_stale is True
    assert "240 minutes old" in (stale_cached.stale_reason or "")


@pytest.mark.asyncio
async def test_observation_staleness_aware_timestamp_and_negative_utc_offset() -> None:
    # America/Los_Angeles in December is UTC-8
    # 2026-12-13 17:00 UTC == 2026-12-13 09:00 PST
    fixed_now = datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc)
    loc_la = LocationOption(
        id="la-us",
        name="Los Angeles",
        country="United States",
        latitude=34.0522,
        longitude=-118.2437,
        timezone="America/Los_Angeles",
    )

    def make_payload(obs_time: str) -> dict:
        return {
            "timezone": "America/Los_Angeles",
            "utc_offset_seconds": -28800,
            "current": {"time": obs_time, "us_aqi": 65, "pm2_5": 18.0},
            "hourly": _build_hourly_block(datetime(2026, 12, 12, 9, 0), 25),
        }

    service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: fixed_now,
    )

    # 08:00 PST is 60 min old -> fresh (would look 540 min old if naively treated as UTC)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=make_payload("2026-12-13T08:00")))
    ) as client:
        fresh_la = await service.get_air_quality(loc_la, force_refresh=True, client=client)
    assert fresh_la.data_status == DataStatus.LIVE
    assert fresh_la.is_stale is False

    # 05:00 PST is 240 min old -> stale
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=make_payload("2026-12-13T05:00")))
    ) as client:
        stale_la = await service.get_air_quality(loc_la, force_refresh=True, client=client)
    assert stale_la.data_status == DataStatus.LIVE
    assert stale_la.is_stale is True
    assert "240 minutes old" in (stale_la.stale_reason or "")

    # Explicit UTC-aware timestamp ("Z" or offset): 14:30Z is 150 min old -> fresh; 13:00Z is 240 min old -> stale
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=make_payload("2026-12-13T14:30:00Z")))
    ) as client:
        fresh_aware = await service.get_air_quality(loc_la, force_refresh=True, client=client)
    assert fresh_aware.is_stale is False

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=make_payload("2026-12-13T07:30:00-05:00")))
    ) as client:
        # 07:30-05:00 == 12:30Z -> 270 min before 17:00Z -> stale
        stale_aware = await service.get_air_quality(loc_la, force_refresh=True, client=client)
    assert stale_aware.is_stale is True
    assert "270 minutes old" in (stale_aware.stale_reason or "")


@pytest.mark.asyncio
async def test_observation_staleness_timezone_auto_with_and_without_provider_metadata() -> None:
    fixed_now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)  # 18:30 IST
    loc_auto = LocationOption(
        id="custom-auto",
        name="Kolkata Auto",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="auto",
    )

    # 1. Provider includes utc_offset_seconds (and/or timezone): 17:30 IST is 60 min old -> fresh
    payload_resolved = {
        "timezone": "Asia/Kolkata",
        "utc_offset_seconds": 19800,
        "current": {"time": "2026-12-13T17:30", "us_aqi": 110, "pm2_5": 38.0},
        "hourly": _build_hourly_block(datetime(2026, 12, 12, 18, 0), 24),
    }
    service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: fixed_now,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload_resolved))
    ) as client:
        resolved_fresh = await service.get_air_quality(loc_auto, client=client)

    assert resolved_fresh.data_status == DataStatus.LIVE
    assert resolved_fresh.is_stale is False

    # 2. Provider omits timezone & utc_offset_seconds while location.timezone="auto" -> ambiguous, fails safely as stale
    payload_ambiguous = {
        "current": {"time": "2026-12-13T17:30", "us_aqi": 110, "pm2_5": 38.0},
        "hourly": _build_hourly_block(datetime(2026, 12, 12, 18, 0), 24),
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload_ambiguous))
    ) as client:
        ambiguous_res = await service.get_air_quality(loc_auto, force_refresh=True, client=client)

    assert ambiguous_res.data_status == DataStatus.LIVE
    assert ambiguous_res.is_stale is True
    assert "resolvable timezone" in (ambiguous_res.stale_reason or "").lower()


@pytest.mark.asyncio
async def test_missing_observation_time_isolates_cpcb_aqi_and_flags_stale() -> None:
    fixed_now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )
    payload_missing_time = {
        "timezone": "Asia/Kolkata",
        "utc_offset_seconds": 19800,
        "current": {
            "us_aqi": 140,
            "pm2_5": 55.0,
            "pm10": 110.0,
            "nitrogen_dioxide": 42.0,
        },
        "hourly": _build_hourly_block(datetime(2026, 12, 12, 18, 0), 30, pm2_5=180.0),
    }
    service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: fixed_now,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload_missing_time))
    ) as client:
        res = await service.get_air_quality(loc, client=client)

    assert res.data_status == DataStatus.LIVE
    assert res.is_stale is True
    assert "missing" in (res.stale_reason or "").lower()
    assert res.indian_aqi.status == DataStatus.UNAVAILABLE
    assert res.indian_aqi.aqi is None
    assert "missing or ambiguous" in (res.indian_aqi.unavailable_reason or "").lower()


@pytest.mark.asyncio
async def test_all_hourly_timestamps_later_than_observation_time_isolates_cpcb_and_keeps_forecast() -> None:
    fixed_now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )
    # All hourly timestamps start at 19:00 IST, after observation_time 18:00 IST
    payload_future_only = {
        "timezone": "Asia/Kolkata",
        "utc_offset_seconds": 19800,
        "current": {
            "time": "2026-12-13T18:00",
            "us_aqi": 135,
            "pm2_5": 50.0,
            "pm10": 100.0,
            "nitrogen_dioxide": 40.0,
        },
        "hourly": _build_hourly_block(datetime(2026, 12, 13, 19, 0), 24, pm2_5=280.0, us_aqi=330.0),
    }
    service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: fixed_now,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload_future_only))
    ) as client:
        res = await service.get_air_quality(loc, client=client)

    assert res.is_stale is False
    # Forecast-only hours must NEVER produce a current CPCB AQI
    assert res.indian_aqi.status == DataStatus.UNAVAILABLE
    assert res.indian_aqi.aqi is None
    # Forecast values are preserved and tagged as FORECAST
    assert len(res.hourly_trend) == 24
    assert all(pt.value_kind == ValueKind.FORECAST for pt in res.hourly_trend)


@pytest.mark.asyncio
async def test_mixed_historical_and_forecast_hours_never_leak_forecast_into_cpcb_aqi() -> None:
    fixed_now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)  # 18:30 IST
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )
    # 24 historical/current hours: 2026-12-12 19:00 .. 2026-12-13 18:00 IST (moderate PM2.5=30 -> sub-index 50)
    # Followed by 6 forecast hours: 2026-12-13 19:00 .. 2026-12-14 00:00 IST with extreme PM2.5=350 (Severe)
    hist_times = [
        (datetime(2026, 12, 12, 19, 0) + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M")
        for i in range(24)
    ]
    forecast_times = [
        (datetime(2026, 12, 13, 19, 0) + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M")
        for i in range(6)
    ]
    payload = {
        "timezone": "Asia/Kolkata",
        "utc_offset_seconds": 19800,
        "current": {
            # Explicit UTC timestamp corresponding to 18:00 IST (12:30 UTC)
            "time": "2026-12-13T12:30:00Z",
            "us_aqi": 88,
            "pm2_5": 30.0,
            "pm10": 50.0,
            "nitrogen_dioxide": 40.0,
        },
        "hourly": {
            "time": hist_times + forecast_times,
            "us_aqi": [88.0] * 24 + [400.0] * 6,
            "pm2_5": [30.0] * 24 + [350.0] * 6,
            "pm10": [50.0] * 24 + [450.0] * 6,
            "nitrogen_dioxide": [40.0] * 24 + [300.0] * 6,
        },
    }
    service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: fixed_now,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
    ) as client:
        res = await service.get_air_quality(loc, client=client)

    assert res.is_stale is False
    # CPCB AQI must reflect ONLY the 24 historical hours (PM2.5=30, PM10=50, NO2=40 -> AQI 50 Good),
    # completely isolated from the 350 ug/m3 forecast spike.
    assert res.indian_aqi.status == DataStatus.LIVE
    assert res.indian_aqi.aqi == 50
    assert res.indian_aqi.category == "Good"
    forecast_pts = [pt for pt in res.hourly_trend if pt.value_kind == ValueKind.FORECAST]
    estimated_pts = [pt for pt in res.hourly_trend if pt.value_kind == ValueKind.ESTIMATED]
    assert len(forecast_pts) == 6
    assert all(pt.pm2_5 == 350.0 for pt in forecast_pts)
    assert len(estimated_pts) >= 1
    assert all(pt.pm2_5 == 30.0 for pt in estimated_pts)


@pytest.mark.asyncio
async def test_evaluate_observation_staleness_future_skew_tolerance() -> None:
    ref_utc = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)  # 18:30 IST
    ist = ZoneInfo("Asia/Kolkata")

    # 1. Exactly at reference time -> fresh
    exact_stale, exact_reason = evaluate_observation_staleness(
        observation_time="2026-12-13T18:30",
        reference_time=ref_utc,
        stale_minutes=180,
        default_tz=ist,
    )
    assert exact_stale is False
    assert exact_reason is None

    # 2. Slightly in the future within permitted tolerance -> fresh
    within_tol_time = (ref_utc + timedelta(minutes=DEFAULT_OBSERVATION_FUTURE_TOLERANCE_MINUTES - 1)).astimezone(ist)
    within_stale, within_reason = evaluate_observation_staleness(
        observation_time=within_tol_time.strftime("%Y-%m-%dT%H:%M"),
        reference_time=ref_utc,
        stale_minutes=180,
        default_tz=ist,
    )
    assert within_stale is False
    assert within_reason is None

    # 3. Beyond permitted future tolerance -> rejected as stale/unverified
    beyond_tol_time = (ref_utc + timedelta(minutes=DEFAULT_OBSERVATION_FUTURE_TOLERANCE_MINUTES + 10)).astimezone(ist)
    beyond_stale, beyond_reason = evaluate_observation_staleness(
        observation_time=beyond_tol_time.strftime("%Y-%m-%dT%H:%M"),
        reference_time=ref_utc,
        stale_minutes=180,
        default_tz=ist,
    )
    assert beyond_stale is True
    assert "future" in (beyond_reason or "").lower()

    # 4. Normal old timestamp beyond stale_minutes -> marked stale
    old_stale, old_reason = evaluate_observation_staleness(
        observation_time="2026-12-13T14:30",
        reference_time=ref_utc,
        stale_minutes=180,
        default_tz=ist,
    )
    assert old_stale is True
    assert "240 minutes old" in (old_reason or "")

    # End-to-end check: future observation returned on HTTP 200 is marked stale, never fresh
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )
    service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: ref_utc,
    )
    future_payload = {
        "timezone": "Asia/Kolkata",
        "utc_offset_seconds": 19800,
        "current": {"time": "2026-12-13T19:00", "us_aqi": 120, "pm2_5": 42.0},
        "hourly": _build_hourly_block(datetime(2026, 12, 12, 19, 0), 24),
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=future_payload))
    ) as client:
        res = await service.get_air_quality(loc, client=client)

    assert res.data_status == DataStatus.LIVE
    assert res.is_stale is True
    assert "future" in (res.stale_reason or "").lower()


@pytest.mark.asyncio
async def test_dst_ambiguous_and_nonexistent_local_timestamps_fail_safely() -> None:
    ny_tz = ZoneInfo("America/New_York")
    ny_loc = LocationOption(
        id="nyc-us",
        name="New York",
        country="United States",
        latitude=40.7128,
        longitude=-74.0060,
        timezone="America/New_York",
    )

    # 1. DST fall-back ambiguous time: 2026-11-01 01:30 occurs twice in America/New_York
    ambiguous_ts = "2026-11-01T01:30"
    assert parse_open_meteo_timestamp(ambiguous_ts, default_tz=ny_tz) is None

    fall_ref = datetime(2026, 11, 1, 6, 45, tzinfo=timezone.utc)  # 01:45 EST
    amb_stale, amb_reason = evaluate_observation_staleness(
        observation_time=ambiguous_ts,
        reference_time=fall_ref,
        stale_minutes=180,
        default_tz=ny_tz,
    )
    assert amb_stale is True
    assert "ambiguous" in (amb_reason or "").lower()

    # 2. DST spring-forward nonexistent time: 2026-03-08 02:30 never occurs in America/New_York
    nonexistent_ts = "2026-03-08T02:30"
    assert parse_open_meteo_timestamp(nonexistent_ts, default_tz=ny_tz) is None

    spring_ref = datetime(2026, 3, 8, 7, 45, tzinfo=timezone.utc)  # 03:45 EDT
    nonex_stale, nonex_reason = evaluate_observation_staleness(
        observation_time=nonexistent_ts,
        reference_time=spring_ref,
        stale_minutes=180,
        default_tz=ny_tz,
    )
    assert nonex_stale is True
    assert "nonexistent" in (nonex_reason or "").lower()

    # 3. Historical/forecast boundary calculation preserves valid prefix before DST ambiguity/gap
    ambiguous_hours = [
        (datetime(2026, 10, 31, 2, 0) + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M")
        for i in range(25)  # 23 valid hours (02:00..00:00) before ambiguous 2026-11-01T01:00
    ]
    assert _find_past_slice_end(ambiguous_hours, "2026-11-01T02:00", default_tz=ny_tz) == 23

    nonexistent_hours = [
        (datetime(2026, 3, 7, 3, 0) + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M")
        for i in range(25)  # 23 valid hours (03:00..01:00) before nonexistent 2026-03-08T02:00
    ]
    assert _find_past_slice_end(nonexistent_hours, "2026-03-08T03:00", default_tz=ny_tz) == 23

    # End-to-end service check: ambiguous observation & DST-crossing hourly series fail safely
    service_fall = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: fall_ref,
    )
    fall_payload = {
        "timezone": "America/New_York",
        "current": {
            "time": ambiguous_ts,
            "us_aqi": 55,
            "pm2_5": 15.0,
            "pm10": 30.0,
            "nitrogen_dioxide": 20.0,
        },
        "hourly": {
            "time": ambiguous_hours,
            "us_aqi": [55.0] * len(ambiguous_hours),
            "pm2_5": [15.0] * len(ambiguous_hours),
            "pm10": [30.0] * len(ambiguous_hours),
            "nitrogen_dioxide": [20.0] * len(ambiguous_hours),
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=fall_payload))
    ) as client:
        fall_res = await service_fall.get_air_quality(ny_loc, client=client)

    assert fall_res.is_stale is True
    assert "ambiguous" in (fall_res.stale_reason or "").lower()
    assert fall_res.indian_aqi.status == DataStatus.UNAVAILABLE
    assert fall_res.indian_aqi.aqi is None

    service_spring = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: spring_ref,
    )
    spring_payload = {
        "timezone": "America/New_York",
        "current": {
            "time": nonexistent_ts,
            "us_aqi": 55,
            "pm2_5": 15.0,
            "pm10": 30.0,
            "nitrogen_dioxide": 20.0,
        },
        "hourly": {
            "time": nonexistent_hours,
            "us_aqi": [55.0] * len(nonexistent_hours),
            "pm2_5": [15.0] * len(nonexistent_hours),
            "pm10": [30.0] * len(nonexistent_hours),
            "nitrogen_dioxide": [20.0] * len(nonexistent_hours),
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=spring_payload))
    ) as client:
        spring_res = await service_spring.get_air_quality(ny_loc, client=client)

    assert spring_res.is_stale is True
    assert "nonexistent" in (spring_res.stale_reason or "").lower()
    assert spring_res.indian_aqi.status == DataStatus.UNAVAILABLE
    assert spring_res.indian_aqi.aqi is None


@pytest.mark.asyncio
async def test_dst_preserves_valid_historical_prefix_and_forecast_points() -> None:
    ny_tz = ZoneInfo("America/New_York")
    ny_loc = LocationOption(
        id="nyc-us",
        name="New York",
        country="United States",
        latitude=40.7128,
        longitude=-74.0060,
        timezone="America/New_York",
    )

    # A. Observation 2026-11-01T00:30 (EDT) with 24 valid historical hours ending at 00:00,
    # followed by ambiguous 01:00 and valid 02:00 (EST).
    hist_24 = [
        (datetime(2026, 10, 31, 1, 0) + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M")
        for i in range(24)
    ]
    times_a = hist_24 + ["2026-11-01T01:00", "2026-11-01T02:00"]
    assert _find_past_slice_end(times_a, "2026-11-01T00:30", default_tz=ny_tz) == 24

    ref_a = datetime(2026, 11, 1, 5, 0, tzinfo=timezone.utc)  # 01:00 EDT / 00:00 EST
    service_a = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: ref_a,
    )
    payload_a = {
        "timezone": "America/New_York",
        "current": {"time": "2026-11-01T00:30", "us_aqi": 88, "pm2_5": 30.0},
        "hourly": {
            "time": times_a,
            "us_aqi": [88.0] * 24 + [450.0, 460.0],
            "pm2_5": [30.0] * 24 + [400.0, 410.0],
            "pm10": [50.0] * 24 + [500.0, 500.0],
            "nitrogen_dioxide": [40.0] * 24 + [300.0, 300.0],
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload_a))
    ) as client:
        res_a = await service_a.get_air_quality(ny_loc, client=client)

    assert res_a.indian_aqi.status == DataStatus.LIVE
    assert res_a.indian_aqi.aqi == 50  # Strictly from 24 valid historical hours
    trend_a_map = {pt.time: pt.value_kind for pt in res_a.hourly_trend}
    assert "2026-11-01T01:00" not in trend_a_map
    assert trend_a_map.get("2026-11-01T02:00") == ValueKind.FORECAST

    # B. Observation 2026-11-01T02:00 (EST) when ambiguous 01:00 appears earlier:
    # preserves valid historical prefix before 01:00, stops at 01:00, excludes 01:00 from trend.
    hist_20 = [
        (datetime(2026, 10, 31, 5, 0) + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M")
        for i in range(20)  # 05:00..00:00
    ]
    times_b = hist_20 + ["2026-11-01T01:00", "2026-11-01T02:00", "2026-11-01T03:00"]
    assert _find_past_slice_end(times_b, "2026-11-01T02:00", default_tz=ny_tz) == 20

    ref_b = datetime(2026, 11, 1, 7, 30, tzinfo=timezone.utc)  # 02:30 EST
    service_b = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: ref_b,
    )
    payload_b = {
        "timezone": "America/New_York",
        "current": {"time": "2026-11-01T02:00", "us_aqi": 88, "pm2_5": 30.0},
        "hourly": {
            "time": times_b,
            "us_aqi": [88.0] * 20 + [450.0, 460.0, 470.0],
            "pm2_5": [30.0] * 20 + [400.0, 410.0, 420.0],
            "pm10": [50.0] * 20 + [500.0, 500.0, 500.0],
            "nitrogen_dioxide": [40.0] * 20 + [300.0, 300.0, 300.0],
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload_b))
    ) as client:
        res_b = await service_b.get_air_quality(ny_loc, client=client)

    assert res_b.indian_aqi.status == DataStatus.LIVE
    assert res_b.indian_aqi.aqi == 50
    trend_b_map = {pt.time: pt.value_kind for pt in res_b.hourly_trend}
    assert "2026-11-01T01:00" not in trend_b_map
    assert trend_b_map.get("2026-11-01T02:00") == ValueKind.ESTIMATED
    assert trend_b_map.get("2026-11-01T03:00") == ValueKind.FORECAST

    # C. Observation itself ambiguous (2026-11-01T01:30): must return 0 and Unavailable CPCB AQI
    assert _find_past_slice_end(times_a, "2026-11-01T01:30", default_tz=ny_tz) == 0
    payload_c = {**payload_a, "current": {"time": "2026-11-01T01:30", "us_aqi": 88, "pm2_5": 30.0}}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload_c))
    ) as client:
        res_c = await service_a.get_air_quality(ny_loc, force_refresh=True, client=client)

    assert res_c.is_stale is True
    assert res_c.indian_aqi.status == DataStatus.UNAVAILABLE
    assert res_c.indian_aqi.aqi is None

    # D. Nonexistent hourly timestamp (2026-03-08T02:00 EDT spring-forward):
    # preserves earlier valid prefix, stops at nonexistent entry, excludes later entries from CPCB
    spring_hist_20 = [
        (datetime(2026, 3, 7, 6, 0) + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M")
        for i in range(20)  # 06:00..01:00
    ]
    times_d = spring_hist_20 + ["2026-03-08T02:00", "2026-03-08T03:00"]
    assert _find_past_slice_end(times_d, "2026-03-08T03:00", default_tz=ny_tz) == 20

    ref_d = datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc)  # 03:30 EDT
    service_d = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: ref_d,
    )
    payload_d = {
        "timezone": "America/New_York",
        "current": {"time": "2026-03-08T03:00", "us_aqi": 88, "pm2_5": 30.0},
        "hourly": {
            "time": times_d,
            "us_aqi": [88.0] * 20 + [450.0, 460.0],
            "pm2_5": [30.0] * 20 + [400.0, 410.0],
            "pm10": [50.0] * 20 + [500.0, 500.0],
            "nitrogen_dioxide": [40.0] * 20 + [300.0, 300.0],
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload_d))
    ) as client:
        res_d = await service_d.get_air_quality(ny_loc, client=client)

    assert res_d.indian_aqi.status == DataStatus.LIVE
    assert res_d.indian_aqi.aqi == 50
    trend_d_map = {pt.time: pt.value_kind for pt in res_d.hourly_trend}
    assert trend_d_map.get("2026-03-08T02:00") is None
    assert trend_d_map.get("2026-03-08T03:00") == ValueKind.ESTIMATED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_factory",
    [
        lambda: httpx.Response(200, text="<html>upstream gateway error secret-token</html>"),
        lambda: httpx.Response(200, json=["unexpected", "list", "root"]),
        lambda: httpx.Response(200, json="unexpected-string-root"),
        lambda: httpx.Response(200, json=42),
        lambda: httpx.Response(200, json=None),
        lambda: httpx.Response(200, json={"error": True, "reason": "internal diagnostic secret"}),
        lambda: httpx.Response(200, json={"current": ["not-an-object"], "hourly": {"time": []}}),
        lambda: httpx.Response(200, json={"current": {"time": "2026-12-13T18:00"}, "current_units": "bad", "hourly": {"time": []}}),
        lambda: httpx.Response(200, json={"current": {"time": "2026-12-13T18:00", "us_aqi": 90}, "hourly": ["not-an-object"]}),
        lambda: httpx.Response(200, json={"current": {"time": "2026-12-13T18:00", "us_aqi": 90}, "hourly": "not-an-object"}),
        lambda: httpx.Response(200, json={"current": {"time": "2026-12-13T18:00", "us_aqi": 90}, "hourly": 123}),
        lambda: httpx.Response(200, json={"current": {"time": "2026-12-13T18:00", "us_aqi": 90}, "hourly": {"time": "2026-12-13T18:00"}}),
        lambda: httpx.Response(200, json={"current": {"time": "2026-12-13T18:00", "us_aqi": 90}, "hourly": {"time": ["2026-12-13T18:00"], "pm2_5": {"0": 12.0}}}),
        lambda: httpx.Response(200, json={"current": {"time": "2026-12-13T18:00", "us_aqi": 90}, "hourly": {"time": ["2026-12-13T18:00"], "us_aqi": "not-a-list"}}),
    ],
)
async def test_malformed_open_meteo_payloads_return_safe_unavailable_without_500(
    response_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )
    transport = httpx.MockTransport(lambda req: response_factory())
    service = OpenMeteoAirQualityService(Settings(), now_fn=lambda: fixed_now)

    async with httpx.AsyncClient(transport=transport) as http_client:
        result = await service.get_air_quality(loc, client=http_client)

    assert result.data_status == DataStatus.UNAVAILABLE
    assert result.error_code == "invalid_upstream_payload"
    assert result.us_aqi is None
    assert result.european_aqi is None
    assert result.aqi_category == "Unavailable"
    assert result.indian_aqi.status == DataStatus.UNAVAILABLE
    assert result.indian_aqi.aqi is None
    assert result.hourly_trend == []
    assert all(p.value is None and p.status == DataStatus.UNAVAILABLE for p in result.pollutants)
    assert "secret" not in str(result.model_dump())

    # End-to-end FastAPI route check: never returns HTTP 500
    class _RouteTestService(OpenMeteoAirQualityService):
        async def get_air_quality(self, location, force_refresh=False, client=None):
            async with httpx.AsyncClient(transport=transport) as mock_client:
                return await super().get_air_quality(
                    location, force_refresh=force_refresh, client=mock_client
                )

    route_service = _RouteTestService(Settings(), now_fn=lambda: fixed_now)
    monkeypatch.setattr(
        "app.api.routes.air_quality.get_air_quality_service",
        lambda: route_service,
    )
    api_response = TestClient(app).get("/api/v1/air-quality", params={"location_id": "kolkata-in"})
    assert api_response.status_code == 200
    body = api_response.json()
    assert body["data_status"] == "unavailable"
    assert body["error_code"] == "invalid_upstream_payload"
    assert body["indian_aqi"]["status"] == "unavailable"


@pytest.mark.asyncio
async def test_incomplete_hourly_sections_mismatched_lengths_and_bad_elements_fail_safely() -> None:
    fixed_now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)  # 18:30 IST
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )
    service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: fixed_now,
    )

    # 1. Missing `hourly` section altogether with empty `current` -> safe UNAVAILABLE
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"timezone": "Asia/Kolkata"}))
    ) as client:
        missing_all = await service.get_air_quality(loc, force_refresh=True, client=client)
    assert missing_all.data_status == DataStatus.UNAVAILABLE
    assert missing_all.error_code == "empty_readings"
    assert missing_all.indian_aqi.status == DataStatus.UNAVAILABLE
    assert missing_all.hourly_trend == []

    # 2. Missing `hourly` section with valid `current` -> current LIVE, CPCB safely UNAVAILABLE (not fabricated)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "timezone": "Asia/Kolkata",
                    "current": {"time": "2026-12-13T18:00", "us_aqi": 110, "pm2_5": 38.0},
                },
            )
        )
    ) as client:
        missing_hourly = await service.get_air_quality(loc, force_refresh=True, client=client)
    assert missing_hourly.data_status == DataStatus.LIVE
    assert missing_hourly.us_aqi == 110.0
    assert missing_hourly.indian_aqi.status == DataStatus.UNAVAILABLE
    assert missing_hourly.indian_aqi.aqi is None
    assert missing_hourly.hourly_trend == []

    # 3. Missing required hourly arrays (`hourly: {}` and `hourly: {"time": [...]}` with no pollutants)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "timezone": "Asia/Kolkata",
                    "current": {"time": "2026-12-13T18:00", "us_aqi": 110},
                    "hourly": {"time": ["2026-12-13T17:00", "2026-12-13T18:00"]},
                },
            )
        )
    ) as client:
        missing_arrays = await service.get_air_quality(loc, force_refresh=True, client=client)
    assert missing_arrays.indian_aqi.status == DataStatus.UNAVAILABLE
    assert missing_arrays.indian_aqi.aqi is None
    assert len(missing_arrays.hourly_trend) == 2
    assert all(pt.pm2_5 is None and pt.us_aqi is None for pt in missing_arrays.hourly_trend)

    # 4. Empty but structurally valid arrays
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "timezone": "Asia/Kolkata",
                    "current": {"time": "2026-12-13T18:00", "us_aqi": 95},
                    "hourly": {"time": [], "pm2_5": [], "pm10": [], "us_aqi": []},
                },
            )
        )
    ) as client:
        empty_arrays = await service.get_air_quality(loc, force_refresh=True, client=client)
    assert empty_arrays.data_status == DataStatus.LIVE
    assert empty_arrays.indian_aqi.status == DataStatus.UNAVAILABLE
    assert empty_arrays.hourly_trend == []

    # 5. Mismatched lengths & unexpected element types inside arrays + bad current.time / current_units
    times_24 = [
        (datetime(2026, 12, 12, 19, 0) + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M")
        for i in range(24)
    ]
    mixed_bad_elements = {
        "timezone": "Asia/Kolkata",
        "current_units": {"pm2_5": 12345, "pm10": None},
        "current": {"time": 999999, "us_aqi": "not-num", "pm2_5": 40.0},
        "hourly": {
            "time": [None, 123, {"t": "bad"}, True] + times_24[4:],
            "pm2_5": ["bad", {"v": 1}, True, [1], -5.0, 30.0],  # shorter + bad values
            "pm10": [50.0] * 40,  # longer than time
            "us_aqi": ["oops", False, 90.0],  # shorter + bad values
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=mixed_bad_elements))
    ) as client:
        bad_elems_res = await service.get_air_quality(loc, force_refresh=True, client=client)

    assert bad_elems_res.data_status == DataStatus.LIVE
    assert bad_elems_res.observation_time is None
    assert bad_elems_res.is_stale is True
    assert bad_elems_res.us_aqi is None
    assert bad_elems_res.pollutants[0].unit == "μg/m³"  # Falls back from non-string 12345
    assert bad_elems_res.indian_aqi.status == DataStatus.UNAVAILABLE
    assert bad_elems_res.indian_aqi.aqi is None
    assert len(bad_elems_res.hourly_trend) == 20  # Skips the 4 non-string time elements


@pytest.mark.asyncio
async def test_malformed_payload_followed_by_valid_payload_recovers_and_preserves_cache_fallback() -> None:
    fixed_now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)  # 18:30 IST
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )
    hourly_24 = _build_hourly_block(datetime(2026, 12, 12, 19, 0), 24, pm2_5=30.0, pm10=50.0, no2=40.0)
    valid_payload = {
        "timezone": "Asia/Kolkata",
        "utc_offset_seconds": 19800,
        "current": {
            "time": "2026-12-13T18:00",
            "us_aqi": 88,
            "european_aqi": 40,
            "pm2_5": 30.0,
            "pm10": 50.0,
            "nitrogen_dioxide": 40.0,
        },
        "hourly": hourly_24,
    }

    mode = "malformed"

    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "malformed":
            return httpx.Response(200, json=["bad", "root"])
        if mode == "bad_hourly":
            return httpx.Response(200, json={"current": {"time": "2026-12-13T18:00"}, "hourly": "corrupt"})
        return httpx.Response(200, json=valid_payload)

    service = OpenMeteoAirQualityService(
        Settings(air_quality_cache_ttl_seconds=600, air_quality_observation_stale_minutes=180),
        now_fn=lambda: fixed_now,
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # 1. Initial malformed payload -> safe UNAVAILABLE (and NOT cached)
        first = await service.get_air_quality(loc, client=client)
        assert first.data_status == DataStatus.UNAVAILABLE
        assert first.error_code == "invalid_upstream_payload"

        # 2. Subsequent valid payload -> recovers cleanly to LIVE and caches
        mode = "valid"
        recovered = await service.get_air_quality(loc, client=client)
        assert recovered.data_status == DataStatus.LIVE
        assert recovered.is_stale is False
        assert recovered.us_aqi == 88.0
        assert recovered.indian_aqi.status == DataStatus.LIVE
        assert recovered.indian_aqi.aqi == 50

        # 3. Cached hit returns CACHED
        cached = await service.get_air_quality(loc, client=client)
        assert cached.data_status == DataStatus.CACHED
        assert cached.indian_aqi.status == DataStatus.CACHED

        # 4. Subsequent force_refresh returning malformed hourly falls back to stale CACHED telemetry
        mode = "bad_hourly"
        degraded = await service.get_air_quality(loc, force_refresh=True, client=client)
        assert degraded.data_status == DataStatus.CACHED
        assert degraded.is_stale is True
        assert degraded.error_code == "invalid_upstream_payload"
        assert degraded.us_aqi == 88.0
        assert degraded.indian_aqi.aqi == 50


@pytest.mark.parametrize(
    "invalid_offset",
    [86400, -86400, 86400.0, -86400.0, 100000, -100000, 172800, -172800, 1e20, -1e20, 1e308, -1e308],
)
def test_resolve_observation_tzinfo_rejects_out_of_range_utc_offsets(invalid_offset) -> None:
    # With no valid IANA fallback, out-of-range offsets must safely return None without raising
    assert (
        resolve_observation_tzinfo(
            location_timezone="auto",
            payload_timezone=None,
            utc_offset_seconds=invalid_offset,
        )
        is None
    )
    # When location_timezone is a valid IANA zone, fallback to it safely when offset is invalid
    resolved = resolve_observation_tzinfo(
        location_timezone="Asia/Kolkata",
        payload_timezone="Invalid/Zone",
        utc_offset_seconds=invalid_offset,
    )
    assert resolved == ZoneInfo("Asia/Kolkata")


@pytest.mark.parametrize(
    ("offset_seconds", "expected_delta"),
    [
        (19800, timedelta(seconds=19800)),
        (-28800, timedelta(seconds=-28800)),
        (19800.5, timedelta(seconds=19800.5)),
        (-28800.25, timedelta(seconds=-28800.25)),
    ],
)
def test_resolve_observation_tzinfo_preserves_valid_and_fractional_utc_offsets(
    offset_seconds, expected_delta
) -> None:
    resolved = resolve_observation_tzinfo(
        location_timezone="auto",
        payload_timezone=None,
        utc_offset_seconds=offset_seconds,
    )
    assert resolved == timezone(expected_delta)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_offset", [86400, -86400, 172800, 1e20, -1e308])
async def test_service_handles_malformed_utc_offset_without_500_or_fabricated_cpcb(
    bad_offset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)
    loc_auto = LocationOption(
        id="auto-bad-offset",
        name="Auto Bad Offset",
        country="Unknown",
        latitude=22.5726,
        longitude=88.3639,
        timezone="auto",
    )
    payload = {
        "timezone": "Invalid/Provider_Zone",
        "utc_offset_seconds": bad_offset,
        "current": {"time": "2026-12-13T18:00", "us_aqi": 105, "pm2_5": 35.0},
        "hourly": _build_hourly_block(datetime(2026, 12, 12, 19, 0), 24, pm2_5=30.0, pm10=50.0, no2=40.0),
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
    service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: fixed_now,
    )

    async with httpx.AsyncClient(transport=transport) as client:
        res = await service.get_air_quality(loc_auto, client=client)

    assert res.data_status == DataStatus.LIVE
    assert res.is_stale is True
    assert res.indian_aqi.status == DataStatus.UNAVAILABLE
    assert res.indian_aqi.aqi is None

    # End-to-end FastAPI route must not return HTTP 500
    class _RouteTestService(OpenMeteoAirQualityService):
        async def get_air_quality(self, location, force_refresh=False, client=None):
            async with httpx.AsyncClient(transport=transport) as mock_client:
                return await super().get_air_quality(
                    location, force_refresh=force_refresh, client=mock_client
                )

    route_service = _RouteTestService(Settings(), now_fn=lambda: fixed_now)
    monkeypatch.setattr(
        "app.api.routes.air_quality.get_air_quality_service",
        lambda: route_service,
    )
    api_res = TestClient(app).get(
        "/api/v1/air-quality",
        params={"latitude": 22.5726, "longitude": 88.3639, "timezone": "auto"},
    )
    assert api_res.status_code == 200
    body = api_res.json()
    assert body["is_stale"] is True
    assert body["indian_aqi"]["status"] == "unavailable"
    assert body["indian_aqi"]["aqi"] is None


@pytest.mark.asyncio
async def test_duplicate_hourly_timestamps_stop_cpcb_prefix_and_preserve_valid_sequences() -> None:
    ist = ZoneInfo("Asia/Kolkata")
    fixed_now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)  # 18:30 IST
    loc = LocationOption(
        id="kolkata-in",
        name="Kolkata",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )

    # 1. Valid strictly increasing 24h sequence behaves unchanged
    valid_24 = [
        (datetime(2026, 12, 12, 19, 0) + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M")
        for i in range(24)
    ]
    assert _find_past_slice_end(valid_24, "2026-12-13T18:00", default_tz=ist) == 24

    # 2. Duplicate timestamp at index 18 (19th slot) stops prefix at 18 and blocks post-duplicate spike
    prefix_18 = valid_24[:18]  # 18 valid hours (19:00..12:00) -> >= 16h CPCB minimum
    dup_times = prefix_18 + [prefix_18[-1]] + valid_24[18:]  # duplicate 12:00 at index 18
    assert _find_past_slice_end(dup_times, "2026-12-13T18:00", default_tz=ist) == 18

    # Equivalent UTC/offset duplicate instant must also stop the prefix
    equiv_dup_times = prefix_18 + ["2026-12-13T06:30:00Z"] + valid_24[18:]  # 12:00 IST == 06:30Z
    assert _find_past_slice_end(equiv_dup_times, "2026-12-13T18:00", default_tz=ist) == 18

    # End-to-end CPCB calculation uses only the 18 valid hours before duplicate (AQI 50),
    # never including the duplicate or later extreme 400 ug/m3 entries.
    payload_dup = {
        "timezone": "Asia/Kolkata",
        "utc_offset_seconds": 19800,
        "current": {"time": "2026-12-13T18:00", "us_aqi": 88, "pm2_5": 30.0},
        "hourly": {
            "time": dup_times,
            "us_aqi": [88.0] * 18 + [450.0] * (len(dup_times) - 18),
            "pm2_5": [30.0] * 18 + [400.0] * (len(dup_times) - 18),
            "pm10": [50.0] * 18 + [500.0] * (len(dup_times) - 18),
            "nitrogen_dioxide": [40.0] * 18 + [300.0] * (len(dup_times) - 18),
        },
    }
    service = OpenMeteoAirQualityService(
        Settings(air_quality_observation_stale_minutes=180),
        now_fn=lambda: fixed_now,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload_dup))
    ) as client:
        res_dup = await service.get_air_quality(loc, client=client)

    assert res_dup.indian_aqi.status == DataStatus.LIVE
    assert res_dup.indian_aqi.aqi == 50
    assert res_dup.indian_aqi.category == "Good"

    # If duplicate occurs before 16 valid hours (e.g., at index 10), CPCB stays UNAVAILABLE
    short_dup_times = valid_24[:10] + [valid_24[9]] + valid_24[10:]
    assert _find_past_slice_end(short_dup_times, "2026-12-13T18:00", default_tz=ist) == 10
    payload_short_dup = {
        **payload_dup,
        "hourly": {
            "time": short_dup_times,
            "us_aqi": [88.0] * 10 + [450.0] * (len(short_dup_times) - 10),
            "pm2_5": [30.0] * 10 + [400.0] * (len(short_dup_times) - 10),
            "pm10": [50.0] * 10 + [500.0] * (len(short_dup_times) - 10),
            "nitrogen_dioxide": [40.0] * 10 + [300.0] * (len(short_dup_times) - 10),
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload_short_dup))
    ) as client:
        res_short = await service.get_air_quality(loc, force_refresh=True, client=client)

    assert res_short.indian_aqi.status == DataStatus.UNAVAILABLE
    assert res_short.indian_aqi.aqi is None
