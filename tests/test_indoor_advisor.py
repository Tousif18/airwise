"""Automated tests for Phase 3: Indoor Air Quality Advisor."""

from pathlib import Path
import sys
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings
from app.core.dependencies import get_air_quality_service, get_indoor_advisor_service
from app.main import app
from app.schemas.air_quality import (
    AirQualityOverviewResponse,
    DataStatus,
    IndianAQISummary,
    LocationOption,
    PollutantReading,
    ValueKind,
)
from app.schemas.assistant import PriorityLevel, ResponseSourceMode
from app.schemas.indoor import (
    GeminiIndoorGuidance,
    HomeEnvironmentProfile,
    HomeType,
    IndoorRecommendationCard,
    IndoorRecommendationCategory,
    KitchenVentilationType,
    WindowVentilationType,
)
from app.services.gemini_service import GeminiAssistantService
from app.services.indoor_advisor import INDOOR_SYSTEM_INSTRUCTION, IndoorAirAdvisorService


def _sample_location() -> LocationOption:
    return LocationOption(
        id="kolkata-in",
        name="Kolkata",
        region="West Bengal",
        country="India",
        latitude=22.5726,
        longitude=88.3639,
        timezone="Asia/Kolkata",
    )


def _sample_outdoor_aq(available: bool = True) -> AirQualityOverviewResponse:
    if not available:
        return AirQualityOverviewResponse(
            location=_sample_location(),
            data_status=DataStatus.UNAVAILABLE,
            telemetry_kind=ValueKind.ESTIMATED,
            aqi_category="Unavailable",
            indian_aqi=IndianAQISummary(
                status=DataStatus.UNAVAILABLE,
                unavailable_reason="Open-Meteo unavailable.",
            ),
            pollutants=[],
            error_detail="Open-Meteo down",
        )
    return AirQualityOverviewResponse(
        location=_sample_location(),
        data_status=DataStatus.LIVE,
        telemetry_kind=ValueKind.ESTIMATED,
        observation_time="2026-11-26T22:00",
        us_aqi=172.0,
        european_aqi=76.0,
        aqi_category="Unhealthy",
        indian_aqi=IndianAQISummary(
            aqi=235,
            category="Poor",
            status=DataStatus.LIVE,
            prominent_pollutant="PM2.5",
            prominent_pollutant_key="pm2_5",
            valid_pollutant_count=3,
        ),
        pollutants=[
            PollutantReading(
                key="pm2_5",
                label="Fine Particulate Matter",
                formula="PM2.5",
                value=78.0,
                unit="μg/m³",
                status=DataStatus.LIVE,
                value_kind=ValueKind.ESTIMATED,
                guideline_24h=15.0,
                description="Fine particles",
            )
        ],
    )


def _sample_home() -> HomeEnvironmentProfile:
    return HomeEnvironmentProfile(
        home_type=HomeType.APARTMENT,
        room_count=3,
        kitchen_ventilation=KitchenVentilationType.WINDOW_ONLY,
        windows_ventilation=WindowVentilationType.SINGLE_SIDE_WINDOWS,
        has_air_purifier=True,
        has_children=True,
        has_older_adults=True,
        has_respiratory_sensitivity=True,
    )


def _valid_gemini_indoor_guidance() -> GeminiIndoorGuidance:
    categories = [
        (IndoorRecommendationCategory.PM25_REDUCTION, "Indoor PM2.5 Reduction", "Seal Exterior Door & Window Gaps"),
        (IndoorRecommendationCategory.SAFE_VENTILATION, "Safe Ventilation", "Keep Windows Closed During Peak Smog"),
        (IndoorRecommendationCategory.KITCHEN_SMOKE, "Kitchen Smoke", "Contain Cooking Smoke Without Chimney"),
        (IndoorRecommendationCategory.DUST_CLEANING, "Dust & Cleaning", "Damp-Mop Floors Instead of Dry Sweeping"),
        (IndoorRecommendationCategory.AIR_PURIFIER, "Air Purifier & Filters", "Place Purifier in Children's Bedroom"),
    ]
    cards = [
        IndoorRecommendationCard(
            category=cat,
            category_label=label,
            title=title,
            description="Practical protective step tailored to your apartment and outdoor air quality.",
            action_steps=["Follow step 1", "Follow step 2"],
            priority=PriorityLevel.HIGH if cat != IndoorRecommendationCategory.DUST_CLEANING else PriorityLevel.MEDIUM,
            reason="Outdoor US AQI is 172 and Indian CPCB AQI is 235 with children and older adults at home.",
            expected_benefit="Reduces indoor particulate exposure without inventing indoor sensor values.",
        )
        for cat, label, title in categories
    ]
    return GeminiIndoorGuidance(
        summary="Keep windows closed during elevated Kolkata smog and isolate kitchen fumes while running your bedroom HEPA purifier.",
        ventilation_verdict="Keep exterior windows closed now; ventilate briefly only during cleaner midday hours.",
        recommendations=cards,
        reasoning="Combined user-provided apartment details with Open-Meteo outdoor estimates.",
        limitations=["Indoor sensor readings are unavailable."],
    )


@pytest.mark.asyncio
async def test_indoor_advisor_fallback_covers_all_five_domains_and_never_fakes_sensors() -> None:
    settings = Settings(gemini_api_key="")
    gemini = GeminiAssistantService(settings)
    advisor = IndoorAirAdvisorService(settings=settings, gemini_service=gemini)

    res = await advisor.generate_recommendations(
        home=_sample_home(),
        air_quality=_sample_outdoor_aq(available=True),
    )

    assert res.response_source == ResponseSourceMode.RULE_BASED_FALLBACK
    assert res.is_ai_generated is False
    assert res.data_attribution.indoor_sensor_readings_available is False
    assert "not medical advice" in res.disclaimer.lower()
    returned_categories = {rec.category for rec in res.recommendations}
    assert returned_categories == {
        IndoorRecommendationCategory.PM25_REDUCTION,
        IndoorRecommendationCategory.SAFE_VENTILATION,
        IndoorRecommendationCategory.KITCHEN_SMOKE,
        IndoorRecommendationCategory.DUST_CLEANING,
        IndoorRecommendationCategory.AIR_PURIFIER,
    }


@pytest.mark.asyncio
async def test_indoor_advisor_missing_outdoor_data_handled_safely() -> None:
    settings = Settings(gemini_api_key="")
    gemini = GeminiAssistantService(settings)
    advisor = IndoorAirAdvisorService(settings=settings, gemini_service=gemini)

    res = await advisor.generate_recommendations(
        home=_sample_home(),
        air_quality=_sample_outdoor_aq(available=False),
    )

    assert res.outdoor_conditions.data_status == DataStatus.UNAVAILABLE
    assert res.data_attribution.indoor_sensor_readings_available is False
    assert "unavailable" in res.ventilation_verdict.lower()


@pytest.mark.asyncio
async def test_indoor_advisor_gemini_success_and_unsafe_rejection() -> None:
    valid_guidance = _valid_gemini_indoor_guidance()

    class WorkingModels:
        async def generate_content(self, **kwargs):
            return SimpleNamespace(parsed=valid_guidance, text=valid_guidance.model_dump_json())

    settings = Settings(gemini_api_key="test-key", gemini_model="gemini-3.8-flash")
    gemini = GeminiAssistantService(
        settings=settings,
        client_factory=lambda *_: SimpleNamespace(aio=SimpleNamespace(models=WorkingModels())),
    )
    advisor = IndoorAirAdvisorService(settings=settings, gemini_service=gemini)

    ok_res = await advisor.generate_recommendations(
        home=_sample_home(),
        air_quality=_sample_outdoor_aq(available=True),
    )
    assert ok_res.response_source == ResponseSourceMode.GEMINI
    assert ok_res.is_ai_generated is True
    assert ok_res.model_used == "gemini-3.8-flash"
    assert ok_res.fallback_reason is None
    assert len(ok_res.recommendations) == 5

    # Unsafe indoor plant claim triggers deterministic fallback
    unsafe = valid_guidance.model_copy(
        update={"summary": "Use houseplants because plants remove indoor air pollution completely."}
    )

    class UnsafeModels:
        async def generate_content(self, **kwargs):
            return SimpleNamespace(parsed=unsafe, text=unsafe.model_dump_json())

    gemini_unsafe = GeminiAssistantService(
        settings=settings,
        client_factory=lambda *_: SimpleNamespace(aio=SimpleNamespace(models=UnsafeModels())),
    )
    advisor_unsafe = IndoorAirAdvisorService(settings=settings, gemini_service=gemini_unsafe)
    fb_res = await advisor_unsafe.generate_recommendations(
        home=_sample_home(),
        air_quality=_sample_outdoor_aq(available=True),
    )
    assert fb_res.response_source == ResponseSourceMode.RULE_BASED_FALLBACK
    assert fb_res.is_ai_generated is False
    assert "safety guardrail" in (fb_res.fallback_reason or "").lower()
    assert fb_res.primary_model == "gemini-3.8-flash"
    assert fb_res.model_fallback_used is False
    assert fb_res.attempted_models == ["gemini-3.8-flash"]

    # Model fallback diagnostics propagate cleanly when primary rolls over
    from google.genai import errors as genai_errors

    class IndoorRolloverModels:
        async def generate_content(self, **kwargs):
            if kwargs["model"] == "gemini-3.8-flash":
                raise genai_errors.ServerError(
                    503,
                    {"error": {"code": 503, "status": "UNAVAILABLE", "message": "Busy"}},
                    None,
                )
            valid = _valid_gemini_indoor_guidance()
            return SimpleNamespace(parsed=valid, text=valid.model_dump_json())

    rollover_settings = Settings(
        gemini_api_key="test-key",
        gemini_model="gemini-3.8-flash",
        gemini_fallback_models_raw="gemini-3.5-flash-lite,gemini-3.5-flash",
    )
    advisor_rollover = IndoorAirAdvisorService(
        settings=rollover_settings,
        gemini_service=GeminiAssistantService(
            settings=rollover_settings,
            client_factory=lambda *_: SimpleNamespace(aio=SimpleNamespace(models=IndoorRolloverModels())),
        ),
    )
    rollover_res = await advisor_rollover.generate_recommendations(
        home=_sample_home(),
        air_quality=_sample_outdoor_aq(available=True),
    )
    assert rollover_res.is_ai_generated is True
    assert rollover_res.model_used == "gemini-3.5-flash-lite"
    assert rollover_res.primary_model == "gemini-3.8-flash"
    assert rollover_res.model_fallback_used is True
    assert rollover_res.attempted_models == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert rollover_res.fallback_reason is None


def test_indoor_recommendations_endpoint_validation_and_response() -> None:
    class StubAQ:
        async def get_air_quality(self, location: LocationOption, force_refresh: bool = False):
            return _sample_outdoor_aq(available=True)

    valid_guidance = _valid_gemini_indoor_guidance()

    class WorkingModels:
        async def generate_content(self, **kwargs):
            return SimpleNamespace(parsed=valid_guidance, text=valid_guidance.model_dump_json())

    settings = Settings(gemini_api_key="test-key", gemini_model="gemini-3.8-flash")
    gemini = GeminiAssistantService(
        settings=settings,
        client_factory=lambda *_: SimpleNamespace(aio=SimpleNamespace(models=WorkingModels())),
    )
    advisor = IndoorAirAdvisorService(settings=settings, gemini_service=gemini)

    app.dependency_overrides[get_air_quality_service] = lambda: StubAQ()
    app.dependency_overrides[get_indoor_advisor_service] = lambda: advisor

    try:
        client = TestClient(app)

        bad_loc = client.post(
            "/api/v1/indoor/recommendations",
            json={"location_id": "non-existent-city"},
        )
        assert bad_loc.status_code == 404

        res = client.post(
            "/api/v1/indoor/recommendations",
            json={
                "location_id": "kolkata-in",
                "home_environment": _sample_home().model_dump(mode="json"),
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["response_source"] == "gemini"
        assert body["is_ai_generated"] is True
        assert body["data_attribution"]["indoor_sensor_readings_available"] is False
        assert len(body["recommendations"]) == 5
        assert "not medical advice" in body["disclaimer"].lower()
    finally:
        app.dependency_overrides.clear()



@pytest.mark.asyncio
async def test_cross_ventilation_advice_stays_cautious_when_outdoor_data_is_unavailable() -> None:
    settings = Settings(gemini_api_key="")
    advisor = IndoorAirAdvisorService(
        settings=settings,
        gemini_service=GeminiAssistantService(settings),
    )
    home = _sample_home().model_copy(
        update={"windows_ventilation": WindowVentilationType.CROSS_VENTILATION}
    )

    response = await advisor.generate_recommendations(
        home=home,
        air_quality=_sample_outdoor_aq(available=False),
    )

    ventilation = next(
        card
        for card in response.recommendations
        if card.category == IndoorRecommendationCategory.SAFE_VENTILATION
    )
    combined_advice = " ".join(
        [ventilation.title, ventilation.description, *ventilation.action_steps]
    ).lower()

    assert "unavailable" in response.ventilation_verdict.lower()
    assert "15–20 minutes" not in combined_advice
    assert "cleaner hours" not in combined_advice
    assert "brief cautious airing" in combined_advice


def test_indoor_advisor_context_distinguishes_current_estimates_and_cpcb_averages() -> None:
    from app.services.indoor_advisor import _to_family_profile

    settings = Settings(gemini_api_key="")
    advisor = IndoorAirAdvisorService(
        settings=settings,
        gemini_service=GeminiAssistantService(settings),
    )
    aq = _sample_outdoor_aq(available=True).model_copy(
        update={
            "pollutants": [
                PollutantReading(
                    key="pm2_5",
                    label="Fine Particulate Matter",
                    formula="PM2.5",
                    value=78.0,
                    unit="μg/m³",
                    status=DataStatus.LIVE,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=15.0,
                    description="Fine particles",
                    cpcb_sub_index=235,
                    cpcb_category="Poor",
                    cpcb_avg_value=100.5,
                    cpcb_avg_unit="μg/m³",
                    cpcb_averaging_period="24-hr avg",
                    cpcb_valid_hours=24,
                    cpcb_required_hours=24,
                ),
                PollutantReading(
                    key="ozone",
                    label="Ground-Level Ozone",
                    formula="O₃",
                    value=52.0,
                    unit="μg/m³",
                    status=DataStatus.LIVE,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=100.0,
                    description="Ozone",
                    cpcb_sub_index=52,
                    cpcb_category="Satisfactory",
                    cpcb_avg_value=52.0,
                    cpcb_avg_unit="μg/m³",
                    cpcb_averaging_period="8-hr avg",
                    cpcb_valid_hours=8,
                    cpcb_required_hours=8,
                ),
            ]
        }
    )
    home = _sample_home()
    assessment = advisor._decision_engine.assess(aq, _to_family_profile(home, aq.location.name))
    ctx = advisor._build_context(home, aq, assessment)
    pollutants = {item["key"]: item for item in ctx["outdoor_telemetry"]["pollutants"]}

    assert pollutants["pm2_5"]["current_hourly_model_estimate"] == 78.0
    assert pollutants["pm2_5"]["value_role"] == "current_hourly_model_estimate"
    assert pollutants["pm2_5"]["who_guideline_period"] == "24-hr avg"
    assert "who_24h_guideline" not in pollutants["pm2_5"]
    assert pollutants["pm2_5"]["cpcb_average"]["value"] == 100.5
    assert pollutants["pm2_5"]["cpcb_average"]["valid_hours"] == 24
    assert "does not establish who guideline compliance" in pollutants["pm2_5"]["cpcb_average"]["who_compliance_note"].lower()

    assert pollutants["ozone"]["current_hourly_model_estimate"] == 52.0
    assert pollutants["ozone"]["who_guideline_period"] == "8-hr daily max"
    assert "who_24h_guideline" not in pollutants["ozone"]
    assert pollutants["ozone"]["cpcb_average"]["averaging_period"] == "8-hr avg"

    # Unavailable envelope suppresses pollutant estimates and CPCB averages in indoor context
    unavail_aq = aq.model_copy(update={"data_status": DataStatus.UNAVAILABLE})
    unavail_assessment = advisor._decision_engine.assess(
        unavail_aq,
        _to_family_profile(home, aq.location.name),
    )
    unavail_ctx = advisor._build_context(home, unavail_aq, unavail_assessment)
    assert unavail_ctx["outdoor_telemetry"]["pollutants"] == []


def test_indoor_advisor_context_distinguishes_8h_cpcb_and_24h_co_averages() -> None:
    from app.services.indoor_advisor import _to_family_profile

    settings = Settings(gemini_api_key="")
    advisor = IndoorAirAdvisorService(
        settings=settings,
        gemini_service=GeminiAssistantService(settings),
    )
    aq = _sample_outdoor_aq(available=True).model_copy(
        update={
            "pollutants": [
                PollutantReading(
                    key="carbon_monoxide",
                    label="Carbon Monoxide",
                    formula="CO",
                    value=2500.0,
                    unit="μg/m³",
                    status=DataStatus.LIVE,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=4000.0,
                    description="Carbon monoxide",
                    cpcb_sub_index=100,
                    cpcb_category="Satisfactory",
                    cpcb_avg_value=2.0,
                    cpcb_avg_unit="mg/m³",
                    cpcb_averaging_period="8-hr avg",
                    cpcb_valid_hours=8,
                    cpcb_required_hours=8,
                    trailing_24h_avg_value=1750.0,
                    trailing_24h_avg_unit="μg/m³",
                    trailing_24h_averaging_period="24-hr trailing average",
                    trailing_24h_valid_hours=20,
                    trailing_24h_required_hours=24,
                )
            ]
        }
    )
    home = _sample_home()
    assessment = advisor._decision_engine.assess(aq, _to_family_profile(home, aq.location.name))
    ctx = advisor._build_context(home, aq, assessment)
    co_ctx = ctx["outdoor_telemetry"]["pollutants"][0]

    assert co_ctx["current_hourly_model_estimate"] == 2500.0
    assert co_ctx["cpcb_average"]["value"] == 2.0
    assert co_ctx["cpcb_average"]["unit"] == "mg/m³"
    assert co_ctx["cpcb_average"]["averaging_period"] == "8-hr avg"
    assert co_ctx["trailing_24h_average"]["value"] == 1750.0
    assert co_ctx["trailing_24h_average"]["unit"] == "μg/m³"
    assert co_ctx["trailing_24h_average"]["averaging_period"] == "24-hr trailing average"
    assert co_ctx["trailing_24h_average"]["valid_hours"] == 20
    assert co_ctx["trailing_24h_average"]["required_hours"] == 24


def test_indoor_advisor_context_includes_ozone_rolling_8h_peak_when_available() -> None:
    from app.services.indoor_advisor import _to_family_profile

    settings = Settings(gemini_api_key="")
    advisor = IndoorAirAdvisorService(
        settings=settings,
        gemini_service=GeminiAssistantService(settings),
    )
    aq = _sample_outdoor_aq(available=True).model_copy(
        update={
            "pollutants": [
                PollutantReading(
                    key="ozone",
                    label="Ground-Level Ozone",
                    formula="O₃",
                    value=52.0,
                    unit="μg/m³",
                    status=DataStatus.LIVE,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=100.0,
                    description="Ozone",
                    cpcb_sub_index=52,
                    cpcb_category="Satisfactory",
                    cpcb_avg_value=52.0,
                    cpcb_avg_unit="μg/m³",
                    cpcb_averaging_period="8-hr avg",
                    cpcb_valid_hours=8,
                    cpcb_required_hours=8,
                    rolling_8h_max_24h_value=128.0,
                    rolling_8h_max_24h_unit="μg/m³",
                    rolling_8h_max_24h_unit_provenance="hourly_units_verified",
                    rolling_8h_max_24h_period="24-hr trailing peak of 8-hr rolling averages",
                    rolling_8h_max_24h_valid_windows=22,
                    rolling_8h_max_24h_required_windows=24,
                )
            ]
        }
    )
    home = _sample_home()
    assessment = advisor._decision_engine.assess(aq, _to_family_profile(home, aq.location.name))
    ctx = advisor._build_context(home, aq, assessment)
    o3_ctx = ctx["outdoor_telemetry"]["pollutants"][0]

    assert o3_ctx["current_hourly_model_estimate"] == 52.0
    assert o3_ctx["cpcb_average"]["value"] == 52.0
    assert o3_ctx["rolling_8h_max_24h_average"]["value"] == 128.0
    assert o3_ctx["rolling_8h_max_24h_average"]["unit_provenance"] == "hourly_units_verified"
    assert o3_ctx["rolling_8h_max_24h_average"]["valid_windows"] == 22
    assert o3_ctx["rolling_8h_max_24h_average"]["required_windows"] == 24


@pytest.mark.parametrize("has_purifier", [True, False])
@pytest.mark.asyncio
async def test_indoor_advisor_ventilation_filtration_and_instructions_meet_batch_3e_rules(
    has_purifier: bool,
) -> None:
    from app.schemas.air_quality import HourlyTrendPoint

    settings = Settings(gemini_api_key="")
    advisor = IndoorAirAdvisorService(
        settings=settings,
        gemini_service=GeminiAssistantService(settings),
    )
    home = _sample_home().model_copy(update={"has_air_purifier": has_purifier})
    aq = _sample_outdoor_aq(available=True).model_copy(
        update={
            "us_aqi": 130.0,
            "european_aqi": 45.0,
            "indian_aqi": IndianAQISummary(status=DataStatus.UNAVAILABLE),
            "pollutants": [
                PollutantReading(
                    key="pm2_5",
                    label="Fine Particulate Matter",
                    formula="PM2.5",
                    value=10.0,
                    unit="μg/m³",
                    status=DataStatus.LIVE,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=15.0,
                    description="PM2.5",
                ),
                PollutantReading(
                    key="pm10",
                    label="Coarse Particulate Matter",
                    formula="PM10",
                    value=20.0,
                    unit="μg/m³",
                    status=DataStatus.LIVE,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=45.0,
                    description="PM10",
                ),
                PollutantReading(
                    key="ozone",
                    label="Ground-Level Ozone",
                    formula="O₃",
                    value=135.0,
                    unit="μg/m³",
                    status=DataStatus.LIVE,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=100.0,
                    description="Ozone",
                ),
            ],
            "hourly_trend": [
                HourlyTrendPoint(
                    time="2026-11-26T23:00",
                    us_aqi=60.0,
                    pm2_5=12.0,
                    value_kind=ValueKind.FORECAST,
                )
            ],
        }
    )

    res = await advisor.generate_recommendations(home=home, air_quality=aq)
    vent_card = next(
        c for c in res.recommendations if c.category == IndoorRecommendationCategory.SAFE_VENTILATION
    )
    pm25_card = next(
        c for c in res.recommendations if c.category == IndoorRecommendationCategory.PM25_REDUCTION
    )
    purifier_card = next(
        c for c in res.recommendations if c.category == IndoorRecommendationCategory.AIR_PURIFIER
    )

    assert "morning/evening" not in " ".join([pm25_card.description, *pm25_card.action_steps]).lower()

    vent_text = " ".join(
        [res.ventilation_verdict, vent_card.title, vent_card.description, *vent_card.action_steps]
    ).lower()
    assert "midday" not in vent_text
    assert "midday sunlight" not in vent_text
    assert "when outdoor haze dips" not in vent_text
    assert "no visible signs of smoke" not in vent_text
    assert "do not treat this as a safe window-opening instruction" in vent_text
    assert "ozone coverage is excluded" in vent_text

    purifier_text = " ".join(
        [purifier_card.title, purifier_card.description, *purifier_card.action_steps]
    ).lower()
    assert "hepa" in purifier_text
    assert (
        "does not remove gaseous ozone" in purifier_text
        or "do not remove gaseous ozone" in purifier_text
    )
    assert "activated-carbon" in purifier_text
    assert "ionizer" in purifier_text

    instr_lower = INDOOR_SYSTEM_INSTRUCTION.lower()
    assert "hepa" in instr_lower
    assert "activated-carbon" in instr_lower
    assert "midday" in instr_lower
    assert "visible haze" in instr_lower
    assert "n95" in instr_lower


@pytest.mark.parametrize("bad_pm25", [-12.0, float("nan"), float("inf")])
def test_indoor_advisor_sanitizes_invalid_and_unavailable_pm25_and_envelope(
    bad_pm25: float,
) -> None:
    from app.services.indoor_advisor import _to_family_profile

    settings = Settings(gemini_api_key="")
    advisor = IndoorAirAdvisorService(
        settings=settings,
        gemini_service=GeminiAssistantService(settings),
    )
    home = _sample_home()

    # 1. Invalid PM2.5 readings (-12, NaN, inf) must not reach context or pm25_card.reason
    invalid_pm_aq = _sample_outdoor_aq(available=True).model_copy(
        update={
            "pollutants": [
                PollutantReading.model_construct(
                    key="pm2_5",
                    label="Fine Particulate Matter",
                    formula="PM2.5",
                    value=bad_pm25,
                    unit="μg/m³",
                    status=DataStatus.LIVE,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=15.0,
                    description="Fine particles",
                )
            ]
        }
    )
    invalid_assess = advisor._decision_engine.assess(invalid_pm_aq, _to_family_profile(home, "Kolkata"))
    invalid_ctx = advisor._build_context(home, invalid_pm_aq, invalid_assess)
    assert invalid_ctx["outdoor_telemetry"]["pollutants"] == []
    invalid_fb = advisor.build_fallback(home, invalid_pm_aq, invalid_assess)
    invalid_pm_card = next(
        c for c in invalid_fb.recommendations if c.category == IndoorRecommendationCategory.PM25_REDUCTION
    )
    assert "Outdoor PM2.5 is" not in invalid_pm_card.reason

    # 2. UNAVAILABLE PM2.5 reading with leftover non-null value must never leak
    unavailable_pm_aq = _sample_outdoor_aq(available=True).model_copy(
        update={
            "pollutants": [
                PollutantReading(
                    key="pm2_5",
                    label="Fine Particulate Matter",
                    formula="PM2.5",
                    value=180.0,
                    unit="μg/m³",
                    status=DataStatus.UNAVAILABLE,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=15.0,
                    description="Fine particles",
                )
            ]
        }
    )
    unavail_pm_assess = advisor._decision_engine.assess(
        unavailable_pm_aq, _to_family_profile(home, "Kolkata")
    )
    unavail_pm_ctx = advisor._build_context(home, unavailable_pm_aq, unavail_pm_assess)
    assert unavail_pm_ctx["outdoor_telemetry"]["pollutants"] == []
    unavail_pm_fb = advisor.build_fallback(home, unavailable_pm_aq, unavail_pm_assess)
    unavail_pm_card = next(
        c for c in unavail_pm_fb.recommendations if c.category == IndoorRecommendationCategory.PM25_REDUCTION
    )
    assert "180" not in unavail_pm_card.reason

    # 3. UNAVAILABLE envelope with leftover AQI and PM2.5 values must expose Unavailable/None only
    leftover_unavail_aq = _sample_outdoor_aq(available=False).model_copy(
        update={
            "us_aqi": 220.0,
            "european_aqi": 90.0,
            "aqi_category": "Very Unhealthy",
            "indian_aqi": IndianAQISummary(
                aqi=260,
                category="Poor",
                status=DataStatus.LIVE,
                prominent_pollutant="PM2.5",
                prominent_pollutant_key="pm2_5",
                valid_pollutant_count=3,
            ),
            "pollutants": [
                PollutantReading(
                    key="pm2_5",
                    label="Fine Particulate Matter",
                    formula="PM2.5",
                    value=150.0,
                    unit="μg/m³",
                    status=DataStatus.LIVE,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=15.0,
                    description="Fine particles",
                )
            ],
        }
    )
    leftover_assess = advisor._decision_engine.assess(
        leftover_unavail_aq, _to_family_profile(home, "Kolkata")
    )
    leftover_ctx = advisor._build_context(home, leftover_unavail_aq, leftover_assess)
    telemetry = leftover_ctx["outdoor_telemetry"]
    assert telemetry["us_aqi"] == {"value": None, "category": "Unavailable"}
    assert telemetry["european_aqi"] == {"value": None, "category": "Unavailable"}
    assert telemetry["indian_cpcb_aqi"]["value"] is None
    assert telemetry["indian_cpcb_aqi"]["category"] == "Unavailable"
    assert telemetry["pollutants"] == []
    leftover_fb = advisor.build_fallback(home, leftover_unavail_aq, leftover_assess)
    leftover_pm_card = next(
        c for c in leftover_fb.recommendations if c.category == IndoorRecommendationCategory.PM25_REDUCTION
    )
    assert "150" not in leftover_pm_card.reason


@pytest.mark.parametrize("status", [DataStatus.LIVE, DataStatus.CACHED])
def test_indoor_advisor_preserves_valid_live_and_cached_readings(status: DataStatus) -> None:
    from datetime import datetime, timezone
    from app.services.indoor_advisor import _to_family_profile

    settings = Settings(gemini_api_key="")
    advisor = IndoorAirAdvisorService(
        settings=settings,
        gemini_service=GeminiAssistantService(settings),
    )
    home = _sample_home()
    aq = _sample_outdoor_aq(available=True).model_copy(
        update={
            "data_status": status,
            "observation_time": datetime.now(timezone.utc).isoformat(),
            "pollutants": [
                PollutantReading(
                    key="pm2_5",
                    label="Fine Particulate Matter",
                    formula="PM2.5",
                    value=78.0,
                    unit="μg/m³",
                    status=status,
                    value_kind=ValueKind.ESTIMATED,
                    guideline_24h=15.0,
                    description="Fine particles",
                )
            ],
        }
    )
    assess = advisor._decision_engine.assess(aq, _to_family_profile(home, "Kolkata"))
    ctx = advisor._build_context(home, aq, assess)
    assert ctx["outdoor_telemetry"]["us_aqi"] == {"value": 172.0, "category": "Unhealthy"}
    assert ctx["outdoor_telemetry"]["european_aqi"] == {"value": 76.0, "category": "Poor"}
    assert ctx["outdoor_telemetry"]["indian_cpcb_aqi"]["value"] == 235
    assert ctx["outdoor_telemetry"]["indian_cpcb_aqi"]["category"] == "Poor"
    assert ctx["outdoor_telemetry"]["pollutants"][0]["value"] == 78.0
    assert ctx["deterministic_posture"]["signal_attribution"] == "particulate_signal_detected"
    assert ctx["deterministic_posture"]["pm_telemetry_complete"] is False

    fb = advisor.build_fallback(home, aq, assess)
    pm_card = next(
        c for c in fb.recommendations if c.category == IndoorRecommendationCategory.PM25_REDUCTION
    )
    assert "Outdoor PM2.5 is 78.0 μg/m³" in pm_card.reason


@pytest.mark.asyncio
async def test_indoor_advisor_low_risk_semantics_and_context_propagation() -> None:
    from datetime import datetime, timezone
    from app.schemas.air_quality import CPCBSubIndex
    from app.services.indoor_advisor import _to_family_profile

    settings = Settings(gemini_api_key="")
    advisor = IndoorAirAdvisorService(
        settings=settings,
        gemini_service=GeminiAssistantService(settings),
    )
    home = _sample_home().model_copy(update={"windows_ventilation": WindowVentilationType.CROSS_VENTILATION})
    low_aq = AirQualityOverviewResponse(
        location=_sample_location(),
        data_status=DataStatus.LIVE,
        telemetry_kind=ValueKind.ESTIMATED,
        observation_time=datetime.now(timezone.utc).isoformat(),
        us_aqi=35.0,
        european_aqi=15.0,
        aqi_category="Good",
        indian_aqi=IndianAQISummary(
            aqi=40,
            category="Good",
            status=DataStatus.LIVE,
            prominent_pollutant="O₃",
            prominent_pollutant_key="ozone",
            valid_pollutant_count=6,
            sub_indices=[
                CPCBSubIndex(pollutant_key="pm2_5", formula="PM2.5", concentration=15.0, unit="μg/m³", averaging_period="24-hr avg", valid_hours=24, required_hours=24, sub_index=25, category="Good"),
                CPCBSubIndex(pollutant_key="pm10", formula="PM10", concentration=30.0, unit="μg/m³", averaging_period="24-hr avg", valid_hours=24, required_hours=24, sub_index=30, category="Good"),
                CPCBSubIndex(pollutant_key="nitrogen_dioxide", formula="NO₂", concentration=20.0, unit="μg/m³", averaging_period="24-hr avg", valid_hours=24, required_hours=24, sub_index=25, category="Good"),
                CPCBSubIndex(pollutant_key="ozone", formula="O₃", concentration=40.0, unit="μg/m³", averaging_period="8-hr avg", valid_hours=8, required_hours=8, sub_index=40, category="Good"),
                CPCBSubIndex(pollutant_key="sulphur_dioxide", formula="SO₂", concentration=16.0, unit="μg/m³", averaging_period="24-hr avg", valid_hours=24, required_hours=24, sub_index=20, category="Good"),
                CPCBSubIndex(pollutant_key="carbon_monoxide", formula="CO", concentration=0.5, unit="mg/m³", averaging_period="8-hr avg", valid_hours=8, required_hours=8, sub_index=25, category="Good"),
            ],
        ),
        pollutants=[
            PollutantReading(
                key="pm2_5",
                label="Fine Particulate Matter",
                formula="PM2.5",
                value=10.0,
                unit="μg/m³",
                status=DataStatus.LIVE,
                value_kind=ValueKind.ESTIMATED,
                guideline_24h=15.0,
                description="Fine particles",
            )
        ],
    )
    assess = advisor._decision_engine.assess(low_aq, _to_family_profile(home, "Kolkata"))
    ctx = advisor._build_context(home, low_aq, assess)
    assert ctx["deterministic_posture"]["pollutant_evaluation_states"]["carbon_monoxide"] == "assessed_below_threshold"
    assert ctx["deterministic_posture"]["outdoor_play_posture"] == "low_risk_routine"
    assert any("safe air, clean air, or who guideline compliance" in r.lower() for r in ctx["deterministic_posture"]["safety_rules"])

    res = await advisor.generate_recommendations(home=home, air_quality=low_aq)
    vent_card = next(
        c for c in res.recommendations if c.category == IndoorRecommendationCategory.SAFE_VENTILATION
    )
    assert "safe to cross-ventilate" not in res.ventilation_verdict.lower()
    assert "lower detected outdoor risk" in res.ventilation_verdict.lower()
    assert "cross-ventilate" in res.ventilation_verdict.lower()
    assert "lower detected regional risk" in vent_card.description.lower()
    assert "brief street-level spikes" in vent_card.description.lower()
    assert "who guideline compliance" in INDOOR_SYSTEM_INSTRUCTION.lower()


@pytest.mark.asyncio
async def test_indoor_advisor_unknown_cross_ventilation_never_gives_low_risk_advice() -> None:
    from datetime import datetime, timezone

    settings = Settings(gemini_api_key="")
    advisor = IndoorAirAdvisorService(
        settings=settings,
        gemini_service=GeminiAssistantService(settings),
    )
    cross_home = _sample_home().model_copy(
        update={"windows_ventilation": WindowVentilationType.CROSS_VENTILATION}
    )

    # Scalar LOW US AQI without 6-pollutant coverage -> air_quality_available=True, risk_level=UNKNOWN
    unknown_aq = AirQualityOverviewResponse(
        location=_sample_location(),
        data_status=DataStatus.LIVE,
        telemetry_kind=ValueKind.ESTIMATED,
        observation_time=datetime.now(timezone.utc).isoformat(),
        us_aqi=35.0,
        aqi_category="Good",
        indian_aqi=IndianAQISummary(status=DataStatus.UNAVAILABLE),
        pollutants=[
            PollutantReading(
                key="pm2_5",
                label="Fine Particulate Matter",
                formula="PM2.5",
                value=10.0,
                unit="μg/m³",
                status=DataStatus.LIVE,
                value_kind=ValueKind.ESTIMATED,
                guideline_24h=15.0,
                description="Fine particles",
            )
        ],
    )
    res = await advisor.generate_recommendations(home=cross_home, air_quality=unknown_aq)
    assert res.outdoor_conditions.risk_level.value == "unknown"
    vent_card = next(
        c for c in res.recommendations if c.category == IndoorRecommendationCategory.SAFE_VENTILATION
    )
    assert "keep windows mostly closed" in res.ventilation_verdict.lower()
    assert "10–15 minutes" in res.ventilation_verdict.lower()
    assert "15–20 minutes" not in vent_card.description.lower()
    assert "lower detected regional risk" not in vent_card.description.lower()
    assert "keep windows mostly closed" in vent_card.description.lower()
    assert "10–15 minutes" in vent_card.description.lower()
    assert "base any brief airing on current verified telemetry" in vent_card.action_steps[0].lower()

    # Preserve HIGH and UNAVAILABLE safeguards for CROSS_VENTILATION
    high_aq = _sample_outdoor_aq(available=True)
    high_res = await advisor.generate_recommendations(home=cross_home, air_quality=high_aq)
    high_vent = next(
        c for c in high_res.recommendations if c.category == IndoorRecommendationCategory.SAFE_VENTILATION
    )
    assert "keep windows mostly closed" in high_vent.description.lower()

    unavail_res = await advisor.generate_recommendations(
        home=cross_home, air_quality=_sample_outdoor_aq(available=False)
    )
    unavail_vent = next(
        c for c in unavail_res.recommendations if c.category == IndoorRecommendationCategory.SAFE_VENTILATION
    )
    assert "avoid routine or prolonged window opening" in unavail_vent.description.lower()


@pytest.mark.asyncio
async def test_indoor_advisor_eaqi_very_poor_escalation_and_divergence_context() -> None:
    from datetime import datetime, timezone
    from app.schemas.assistant import RiskLevel
    from app.services.indoor_advisor import INDOOR_SYSTEM_INSTRUCTION, _to_family_profile

    settings = Settings(gemini_api_key="")
    advisor = IndoorAirAdvisorService(
        settings=settings,
        gemini_service=GeminiAssistantService(settings),
    )

    very_poor_aq = _sample_outdoor_aq(available=True).model_copy(
        update={
            "observation_time": datetime.now(timezone.utc).isoformat(),
            "us_aqi": 75.0,
            "aqi_category": "Moderate",
            "european_aqi": 90.0,
            "indian_aqi": IndianAQISummary(status=DataStatus.UNAVAILABLE),
        }
    )

    standard_home = HomeEnvironmentProfile(
        has_children=False,
        has_older_adults=False,
        has_respiratory_sensitivity=False,
    )
    sensitive_home = _sample_home()

    std_assess = advisor._decision_engine.assess(
        very_poor_aq, _to_family_profile(standard_home, "Kolkata")
    )
    sens_assess = advisor._decision_engine.assess(
        very_poor_aq, _to_family_profile(sensitive_home, "Kolkata")
    )

    assert std_assess.risk_level == RiskLevel.HIGH
    assert std_assess.sensitivity_escalated is False
    assert sens_assess.base_risk_level == RiskLevel.HIGH
    assert sens_assess.risk_level == RiskLevel.VERY_HIGH
    assert sens_assess.sensitivity_escalated is True
    assert sens_assess.scale_risk_breakdown["european_aqi"] == "high"
    assert sens_assess.cross_index_divergence["detected"] is True
    assert sens_assess.cross_index_divergence["tier_spread"] == 2

    ctx = advisor._build_context(sensitive_home, very_poor_aq, sens_assess)
    posture = ctx["deterministic_posture"]
    assert posture["risk_level"] == "very_high"
    assert posture["base_risk_level"] == "high"
    assert posture["sensitivity_escalated"] is True
    assert posture["scale_risk_breakdown"]["us_aqi"] == "moderate"
    assert posture["scale_risk_breakdown"]["european_aqi"] == "high"
    assert posture["scale_risk_breakdown"]["indian_cpcb_aqi"] == "unknown"
    assert posture["scale_risk_breakdown"]["pollutant_current"] == "high"
    assert posture["driving_risk_sources"] == ["european_aqi", "pollutant_current"]
    assert posture["cross_index_divergence"]["detected"] is True
    assert "never translate one index's band name into another index's official category" in INDOOR_SYSTEM_INSTRUCTION.lower()

    fb = await advisor.generate_recommendations(home=sensitive_home, air_quality=very_poor_aq)
    assert fb.outdoor_conditions.risk_level == RiskLevel.VERY_HIGH
    assert fb.outdoor_conditions.european_aqi.category == "Very Poor"
    assert any("diverge" in lim.lower() for lim in fb.limitations)
