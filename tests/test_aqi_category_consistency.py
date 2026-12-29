"""Regression tests for US AQI and European AQI rounding and category consistency."""

from datetime import datetime, timezone
from pathlib import Path
import sys

import httpx
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings
from app.schemas.air_quality import (
    AirQualityOverviewResponse,
    DataStatus,
    IndianAQISummary,
    LocationOption,
    ValueKind,
)
from app.schemas.assistant import RiskLevel
from app.schemas.family import FamilyProfile, SensitivityLevel
from app.services.decision_engine import (
    DeterministicDecisionEngine,
    _risk_from_cpcb_aqi,
    _risk_from_european_aqi,
    _risk_from_us_aqi,
    classify_european_aqi,
)
from app.services.open_meteo import (
    OpenMeteoAirQualityService,
    _parse_open_meteo_payload,
    _to_float_or_none,
    classify_us_aqi,
    round_aqi_value,
)


def _location() -> LocationOption:
    return LocationOption(
        id="delhi-in",
        name="Delhi",
        region="Delhi",
        country="India",
        latitude=28.6139,
        longitude=77.2090,
        timezone="Asia/Kolkata",
    )


def _standard_profile() -> FamilyProfile:
    return FamilyProfile(
        children_count=0,
        elderly_count=0,
        has_respiratory_condition=False,
        sensitivity_level=SensitivityLevel.STANDARD,
    )


def test_round_aqi_value_half_up_and_preserves_two_decimal_ingestion() -> None:
    # Ingestion retains 2-decimal precision
    assert _to_float_or_none(50.44) == 50.44
    assert _to_float_or_none(50.446) == 50.45
    assert _to_float_or_none(100.5) == 100.5

    # Half-up integer rounding avoids Python round-half-to-even drift on even thresholds
    assert round_aqi_value(0) == 0
    assert round_aqi_value(0.49) == 0
    assert round_aqi_value(0.5) == 1
    assert round_aqi_value(50.4) == 50
    assert round_aqi_value(50.5) == 51
    assert round_aqi_value(50.6) == 51
    assert round_aqi_value(100.4) == 100
    assert round_aqi_value(100.5) == 101
    assert round_aqi_value(20.4) == 20
    assert round_aqi_value(20.5) == 21


@pytest.mark.parametrize(
    "invalid_value",
    [
        None,
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        -0.4,
        -1.0,
        -100.0,
    ],
)
def test_invalid_values_never_produce_misleading_aqi_or_category(invalid_value) -> None:
    assert round_aqi_value(invalid_value) is None
    assert classify_us_aqi(invalid_value) == "Unavailable"
    assert classify_european_aqi(invalid_value) == "Unavailable"
    assert _risk_from_us_aqi(invalid_value) == RiskLevel.UNKNOWN
    assert _risk_from_european_aqi(invalid_value) == RiskLevel.UNKNOWN
    assert _risk_from_cpcb_aqi(invalid_value) == RiskLevel.UNKNOWN


@pytest.mark.parametrize(
    ("threshold", "lower_category", "higher_category", "lower_risk", "higher_risk"),
    [
        (50, "Good", "Moderate", RiskLevel.LOW, RiskLevel.MODERATE),
        (100, "Moderate", "Unhealthy for Sensitive Groups", RiskLevel.MODERATE, RiskLevel.SENSITIVE_CAUTION),
        (150, "Unhealthy for Sensitive Groups", "Unhealthy", RiskLevel.SENSITIVE_CAUTION, RiskLevel.HIGH),
        (200, "Unhealthy", "Very Unhealthy", RiskLevel.HIGH, RiskLevel.VERY_HIGH),
        (300, "Very Unhealthy", "Hazardous", RiskLevel.VERY_HIGH, RiskLevel.HAZARDOUS),
    ],
)
def test_us_aqi_classification_and_risk_match_rounded_integer_across_all_thresholds(
    threshold: int,
    lower_category: str,
    higher_category: str,
    lower_risk: RiskLevel,
    higher_risk: RiskLevel,
) -> None:
    for val in (threshold - 0.1, float(threshold), threshold + 0.4):
        rounded = round_aqi_value(val)
        assert rounded == threshold
        assert classify_us_aqi(val) == lower_category
        assert classify_us_aqi(val) == classify_us_aqi(rounded)
        assert _risk_from_us_aqi(val) == lower_risk
        assert _risk_from_us_aqi(val) == _risk_from_us_aqi(rounded)

    for val in (threshold + 0.5, threshold + 0.6):
        rounded = round_aqi_value(val)
        assert rounded == threshold + 1
        assert classify_us_aqi(val) == higher_category
        assert classify_us_aqi(val) == classify_us_aqi(rounded)
        assert _risk_from_us_aqi(val) == higher_risk
        assert _risk_from_us_aqi(val) == _risk_from_us_aqi(rounded)


@pytest.mark.parametrize(
    ("threshold", "lower_category", "higher_category", "lower_risk", "higher_risk"),
    [
        (20, "Good", "Fair", RiskLevel.LOW, RiskLevel.LOW),
        (40, "Fair", "Moderate", RiskLevel.LOW, RiskLevel.MODERATE),
        (60, "Moderate", "Poor", RiskLevel.MODERATE, RiskLevel.HIGH),
        (80, "Poor", "Very Poor", RiskLevel.HIGH, RiskLevel.HIGH),
        (100, "Very Poor", "Extremely Poor", RiskLevel.HIGH, RiskLevel.VERY_HIGH),
    ],
)
def test_european_aqi_classification_and_risk_match_rounded_integer_across_all_thresholds(
    threshold: int,
    lower_category: str,
    higher_category: str,
    lower_risk: RiskLevel,
    higher_risk: RiskLevel,
) -> None:
    for val in (threshold - 0.1, float(threshold), threshold + 0.4):
        rounded = round_aqi_value(val)
        assert rounded == threshold
        assert classify_european_aqi(val) == lower_category
        assert classify_european_aqi(val) == classify_european_aqi(rounded)
        assert _risk_from_european_aqi(val) == lower_risk
        assert _risk_from_european_aqi(val) == _risk_from_european_aqi(rounded)

    for val in (threshold + 0.5, threshold + 0.6):
        rounded = round_aqi_value(val)
        assert rounded == threshold + 1
        assert classify_european_aqi(val) == higher_category
        assert classify_european_aqi(val) == classify_european_aqi(rounded)
        assert _risk_from_european_aqi(val) == higher_risk
        assert _risk_from_european_aqi(val) == _risk_from_european_aqi(rounded)


@pytest.mark.parametrize(
    ("us_aqi", "eaqi", "expected_us_snippet", "expected_eaqi_snippet", "expected_risk"),
    [
        # Without 6-pollutant component coverage, scalar LOW AQIs classify conservatively as UNKNOWN
        (50.4, 20.4, "US AQI 50 (Good)", "European AQI 20 (Good)", RiskLevel.UNKNOWN),
        (50.5, 20.5, "US AQI 51 (Moderate)", "European AQI 21 (Fair)", RiskLevel.MODERATE),
        (100.4, 40.4, "US AQI 100 (Moderate)", "European AQI 40 (Fair)", RiskLevel.MODERATE),
        (
            100.5,
            40.5,
            "US AQI 101 (Unhealthy for Sensitive Groups)",
            "European AQI 41 (Moderate)",
            RiskLevel.SENSITIVE_CAUTION,
        ),
        (200.4, 80.4, "US AQI 200 (Unhealthy)", "European AQI 80 (Poor)", RiskLevel.HIGH),
        (
            200.5,
            80.5,
            "US AQI 201 (Very Unhealthy)",
            "European AQI 81 (Very Poor)",
            RiskLevel.VERY_HIGH,
        ),
    ],
)
def test_fallback_response_and_assessment_match_rounded_values(
    us_aqi: float,
    eaqi: float,
    expected_us_snippet: str,
    expected_eaqi_snippet: str,
    expected_risk: RiskLevel,
) -> None:
    fixed_now = datetime(2026, 12, 13, 12, 30, tzinfo=timezone.utc)
    engine = DeterministicDecisionEngine(Settings(), now_fn=lambda: fixed_now)
    aq = AirQualityOverviewResponse(
        location=_location(),
        data_status=DataStatus.LIVE,
        telemetry_kind=ValueKind.ESTIMATED,
        observation_time="2026-12-13T18:00",
        fetched_at=fixed_now,
        us_aqi=us_aqi,
        european_aqi=eaqi,
        aqi_category=classify_us_aqi(us_aqi),
        indian_aqi=IndianAQISummary(status=DataStatus.UNAVAILABLE),
        pollutants=[],
        hourly_trend=[],
    )
    profile = _standard_profile()

    assessment = engine.assess(aq, profile)
    fallback = engine.build_fallback_response(assessment, aq, profile, question="Air check")

    assert assessment.risk_level == expected_risk
    assert assessment.current_conditions.us_aqi.value == us_aqi
    assert assessment.current_conditions.us_aqi.category == classify_us_aqi(round_aqi_value(us_aqi))
    assert assessment.current_conditions.european_aqi.value == eaqi
    assert assessment.current_conditions.european_aqi.category == classify_european_aqi(
        round_aqi_value(eaqi)
    )
    assert expected_us_snippet in fallback.summary
    assert expected_eaqi_snippet in fallback.summary


def test_fallback_response_handles_non_finite_direct_values_safely() -> None:
    fixed_now = datetime(2026, 12, 13, 12, 30, tzinfo=timezone.utc)
    engine = DeterministicDecisionEngine(Settings(), now_fn=lambda: fixed_now)
    aq = AirQualityOverviewResponse(
        location=_location(),
        data_status=DataStatus.LIVE,
        telemetry_kind=ValueKind.ESTIMATED,
        observation_time="2026-12-13T18:00",
        fetched_at=fixed_now,
        us_aqi=float("nan"),
        european_aqi=-5.0,
        aqi_category="Unavailable",
        indian_aqi=IndianAQISummary(status=DataStatus.UNAVAILABLE),
        pollutants=[],
        hourly_trend=[],
    )
    profile = _standard_profile()
    assessment = engine.assess(aq, profile)
    fallback = engine.build_fallback_response(assessment, aq, profile)

    assert assessment.risk_level == RiskLevel.UNKNOWN
    assert "US AQI" not in fallback.summary
    assert "European AQI" not in fallback.summary


def test_fallback_response_ignores_inconsistent_us_aqi_category() -> None:
    fixed_now = datetime(2026, 12, 13, 12, 30, tzinfo=timezone.utc)
    engine = DeterministicDecisionEngine(Settings(), now_fn=lambda: fixed_now)
    aq = AirQualityOverviewResponse(
        location=_location(),
        data_status=DataStatus.LIVE,
        telemetry_kind=ValueKind.ESTIMATED,
        observation_time="2026-12-13T18:00",
        fetched_at=fixed_now,
        us_aqi=50.4,
        european_aqi=None,
        aqi_category="Unhealthy",
        indian_aqi=IndianAQISummary(status=DataStatus.UNAVAILABLE),
        pollutants=[],
        hourly_trend=[],
    )
    profile = _standard_profile()
    assessment = engine.assess(aq, profile)
    fallback = engine.build_fallback_response(assessment, aq, profile, question="Air check")

    assert "US AQI 50 (Good)" in fallback.summary
    assert "Unhealthy" not in fallback.summary


@pytest.mark.asyncio
async def test_open_meteo_service_preserves_raw_float_and_matches_rounded_category() -> None:
    fixed_now = datetime(2026, 12, 13, 12, 30, tzinfo=timezone.utc)
    payload = {
        "timezone": "Asia/Kolkata",
        "utc_offset_seconds": 19800,
        "current": {
            "time": "2026-12-13T18:00",
            "us_aqi": 50.44,
            "european_aqi": 20.5,
            "pm2_5": 12.0,
        },
        "current_units": {"pm2_5": "μg/m³"},
        "hourly": {
            "time": ["2026-12-13T18:00"],
            "us_aqi": [50.44],
            "pm2_5": [12.0],
            "pm10": [20.0],
            "nitrogen_dioxide": [15.0],
            "ozone": [30.0],
            "sulphur_dioxide": [5.0],
            "carbon_monoxide": [400.0],
        },
    }

    parsed = _parse_open_meteo_payload(payload, _location(), fetched_at=fixed_now)
    assert parsed.us_aqi == 50.44
    assert parsed.aqi_category == "Good"
    assert parsed.european_aqi == 20.5

    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
    service = OpenMeteoAirQualityService(Settings(), now_fn=lambda: fixed_now)
    async with httpx.AsyncClient(transport=transport) as client:
        res = await service.get_air_quality(_location(), client=client)

    assert res.us_aqi == 50.44
    assert res.aqi_category == "Good"
    assert res.european_aqi == 20.5
    assert classify_european_aqi(res.european_aqi) == "Fair"


@pytest.mark.parametrize(
    ("threshold", "lower_risk", "higher_risk"),
    [
        (50, RiskLevel.LOW, RiskLevel.MODERATE),
        (100, RiskLevel.MODERATE, RiskLevel.SENSITIVE_CAUTION),
        (200, RiskLevel.SENSITIVE_CAUTION, RiskLevel.HIGH),
        (300, RiskLevel.HIGH, RiskLevel.VERY_HIGH),
        (400, RiskLevel.VERY_HIGH, RiskLevel.HAZARDOUS),
    ],
)
def test_cpcb_risk_mapping_shares_half_up_rounding_parity(
    threshold: int,
    lower_risk: RiskLevel,
    higher_risk: RiskLevel,
) -> None:
    assert round_aqi_value(threshold + 0.4) == threshold
    assert _risk_from_cpcb_aqi(threshold + 0.4) == lower_risk
    assert round_aqi_value(threshold + 0.5) == threshold + 1
    assert _risk_from_cpcb_aqi(threshold + 0.5) == higher_risk


def test_eaqi_very_poor_sensitive_escalation_respects_half_up_boundary() -> None:
    fixed_now = datetime(2026, 12, 13, 12, 30, tzinfo=timezone.utc)
    engine = DeterministicDecisionEngine(Settings(), now_fn=lambda: fixed_now)
    sensitive = FamilyProfile(
        children_count=1,
        elderly_count=0,
        has_respiratory_condition=True,
        sensitivity_level=SensitivityLevel.HIGH,
    )

    poor_aq = AirQualityOverviewResponse(
        location=_location(),
        data_status=DataStatus.LIVE,
        telemetry_kind=ValueKind.ESTIMATED,
        observation_time="2026-12-13T18:00",
        fetched_at=fixed_now,
        us_aqi=None,
        european_aqi=80.4,
        aqi_category="Unavailable",
        indian_aqi=IndianAQISummary(status=DataStatus.UNAVAILABLE),
        pollutants=[],
        hourly_trend=[],
    )
    poor_assessment = engine.assess(poor_aq, sensitive)
    assert classify_european_aqi(poor_aq.european_aqi) == "Poor"
    assert poor_assessment.risk_level == RiskLevel.HIGH
    assert poor_assessment.sensitivity_escalated is False

    very_poor_aq = poor_aq.model_copy(update={"european_aqi": 80.5})
    very_poor_assessment = engine.assess(very_poor_aq, sensitive)
    assert classify_european_aqi(very_poor_aq.european_aqi) == "Very Poor"
    assert very_poor_assessment.base_risk_level == RiskLevel.HIGH
    assert very_poor_assessment.scale_risk_breakdown["european_aqi"] == "high"
    assert very_poor_assessment.risk_level == RiskLevel.VERY_HIGH
    assert very_poor_assessment.sensitivity_escalated is True
