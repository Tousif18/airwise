"""Deterministic decision engine for Urban Air Quality household safety rules.

Evaluates US AQI, European AQI (EAQI), and Indian CPCB AQI independently without
mixing scales or fabricating missing CPCB values. Keeps safety-critical decisions
independent of Gemini and generates deterministic rule-based fallback responses.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import math
from typing import Any, Callable, Iterable

from app.core.config import Settings
from app.schemas.air_quality import (
    AirQualityOverviewResponse,
    DataStatus,
    HourlyTrendPoint,
    IndianAQISummary,
    PollutantReading,
    ValueKind,
)
from app.schemas.assistant import (
    AQIScaleReading,
    AssistantStructuredResponse,
    CurrentConditionsSummary,
    PollutantSnapshot,
    PriorityLevel,
    RecommendationItem,
    ResponseSourceMode,
    RiskLevel,
)
from app.schemas.family import CommuteMethod, FamilyProfile, SensitivityLevel, VentilationPreference
from app.services.cpcb_aqi import (
    CPCB_PARAMETERS,
    calculate_cpcb_sub_index,
    classify_cpcb_aqi,
)
from app.services.open_meteo import (
    classify_us_aqi,
    evaluate_observation_staleness,
    resolve_observation_tzinfo,
    round_aqi_value,
)

_RISK_ORDER: dict[RiskLevel, int] = {
    RiskLevel.UNKNOWN: 0,
    RiskLevel.LOW: 1,
    RiskLevel.MODERATE: 2,
    RiskLevel.SENSITIVE_CAUTION: 3,
    RiskLevel.HIGH: 4,
    RiskLevel.VERY_HIGH: 5,
    RiskLevel.HAZARDOUS: 6,
}


def _max_risk(levels: Iterable[RiskLevel]) -> RiskLevel:
    return max(levels, key=lambda lvl: _RISK_ORDER[lvl], default=RiskLevel.UNKNOWN)


def classify_european_aqi(eaqi: float | None) -> str:
    """Map Open-Meteo European AQI (EAQI) numeric value to official EEA bands."""
    rounded = round_aqi_value(eaqi)
    if rounded is None:
        return "Unavailable"
    if rounded <= 20:
        return "Good"
    if rounded <= 40:
        return "Fair"
    if rounded <= 60:
        return "Moderate"
    if rounded <= 80:
        return "Poor"
    if rounded <= 100:
        return "Very Poor"
    return "Extremely Poor"


def _risk_from_us_aqi(us_aqi: float | None) -> RiskLevel:
    rounded = round_aqi_value(us_aqi)
    if rounded is None:
        return RiskLevel.UNKNOWN
    if rounded <= 50:
        return RiskLevel.LOW
    if rounded <= 100:
        return RiskLevel.MODERATE
    if rounded <= 150:
        return RiskLevel.SENSITIVE_CAUTION
    if rounded <= 200:
        return RiskLevel.HIGH
    if rounded <= 300:
        return RiskLevel.VERY_HIGH
    return RiskLevel.HAZARDOUS


def _risk_from_european_aqi(eaqi: float | None) -> RiskLevel:
    """Map rounded Open-Meteo European AQI (EAQI) to calibrated AirWise base RiskLevel.

    Official EEA labels (`Good`, `Fair`, `Moderate`, `Poor`, `Very Poor`, `Extremely Poor`)
    are preserved separately in `classify_european_aqi()`. Sensitive-household escalation
    for `Very Poor` (81-100) is applied explicitly in `DeterministicDecisionEngine.assess()`.
    """
    rounded = round_aqi_value(eaqi)
    if rounded is None:
        return RiskLevel.UNKNOWN
    if rounded <= 40:
        return RiskLevel.LOW
    if rounded <= 60:
        return RiskLevel.MODERATE
    if rounded <= 100:
        return RiskLevel.HIGH
    return RiskLevel.VERY_HIGH


def _valid_cpcb_aqi(indian_aqi: IndianAQISummary) -> int | float | None:
    """Return finite, non-negative CPCB AQI only when Indian AQI summary is available."""
    if indian_aqi.status not in (DataStatus.LIVE, DataStatus.CACHED):
        return None
    aqi = indian_aqi.aqi
    if aqi is None or isinstance(aqi, bool):
        return None
    try:
        numeric = float(aqi)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return aqi


def _risk_from_cpcb_aqi(cpcb_aqi: int | float | None) -> RiskLevel:
    rounded = round_aqi_value(cpcb_aqi)
    if rounded is None:
        return RiskLevel.UNKNOWN
    if rounded <= 50:
        return RiskLevel.LOW
    if rounded <= 100:
        return RiskLevel.MODERATE
    if rounded <= 200:
        return RiskLevel.SENSITIVE_CAUTION
    if rounded <= 300:
        return RiskLevel.HIGH
    if rounded <= 400:
        return RiskLevel.VERY_HIGH
    return RiskLevel.HAZARDOUS


def _valid_non_negative_float(value: Any) -> float | None:
    """Return finite, non-negative float value or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return numeric


def _validated_hour_counts(
    is_valid: bool,
    valid_hours: Any,
    required_hours: Any,
) -> tuple[int | None, int | None]:
    """Validate valid/required hour counts only when the associated averaged value is valid."""
    if not is_valid:
        return None, None
    valid = (
        valid_hours
        if isinstance(valid_hours, int)
        and not isinstance(valid_hours, bool)
        and valid_hours >= 0
        else None
    )
    required = (
        required_hours
        if isinstance(required_hours, int)
        and not isinstance(required_hours, bool)
        and required_hours > 0
        else None
    )
    return valid, required


def _valid_pollutant_value(reading: PollutantReading) -> float | None:
    """Return finite, non-negative concentration for eligible LIVE/CACHED pollutant readings."""
    if reading.status not in (DataStatus.LIVE, DataStatus.CACHED):
        return None
    return _valid_non_negative_float(reading.value)


def _risk_from_pm25(pm25: float | None) -> RiskLevel:
    if pm25 is None:
        return RiskLevel.UNKNOWN
    if pm25 > 120:
        return RiskLevel.VERY_HIGH
    if pm25 > 60:
        return RiskLevel.HIGH
    if pm25 > 35:
        return RiskLevel.SENSITIVE_CAUTION
    if pm25 > 15:
        return RiskLevel.MODERATE
    return RiskLevel.UNKNOWN


def _risk_from_pm10(pm10: float | None) -> RiskLevel:
    if pm10 is None:
        return RiskLevel.UNKNOWN
    if pm10 > 250:
        return RiskLevel.HIGH
    if pm10 > 100:
        return RiskLevel.SENSITIVE_CAUTION
    if pm10 > 45:
        return RiskLevel.MODERATE
    return RiskLevel.UNKNOWN


def _risk_from_no2(no2: float | None) -> RiskLevel:
    if no2 is None:
        return RiskLevel.UNKNOWN
    if no2 > 180:
        return RiskLevel.HIGH
    if no2 > 80:
        return RiskLevel.SENSITIVE_CAUTION
    if no2 > 25:
        return RiskLevel.MODERATE
    return RiskLevel.UNKNOWN


def _risk_from_ozone(o3: float | None) -> RiskLevel:
    if o3 is not None and o3 > 100:
        return RiskLevel.SENSITIVE_CAUTION
    return RiskLevel.UNKNOWN


def _risk_from_pollutants(pollutants: list[PollutantReading]) -> RiskLevel:
    """Assess acute pollutant elevation against existing AirWise thresholds."""
    by_key: dict[str, float] = {}
    for p in pollutants:
        val = _valid_pollutant_value(p)
        if val is not None:
            by_key[p.key] = val
    risks = [
        _risk_from_pm25(by_key.get("pm2_5")),
        _risk_from_pm10(by_key.get("pm10")),
        _risk_from_no2(by_key.get("nitrogen_dioxide")),
        _risk_from_ozone(by_key.get("ozone")),
    ]
    return _max_risk([r for r in risks if r != RiskLevel.UNKNOWN])


class PollutantEvaluationState(str, Enum):
    """Per-pollutant evaluation outcome separating assessed evidence from unassessed gaps."""

    ELEVATED = "elevated"
    ASSESSED_BELOW_THRESHOLD = "assessed_below_threshold"
    UNASSESSED = "unassessed"


CORE_POLLUTANT_KEYS: tuple[str, ...] = (
    "pm2_5",
    "pm10",
    "nitrogen_dioxide",
    "ozone",
    "sulphur_dioxide",
    "carbon_monoxide",
)

_POLLUTANT_FORMULAS: dict[str, str] = {
    key: meta.formula for key, meta in CPCB_PARAMETERS.items()
}


class PollutantSignalAttribution(str, Enum):
    """Identifies which validated pollutant signals or opaque composite AQI drove risk."""

    PARTICULATE_SIGNAL_DETECTED = "particulate_signal_detected"
    OZONE_SIGNAL_DETECTED = "ozone_signal_detected"
    OTHER_GAS_SIGNAL_DETECTED = "other_gas_signal_detected"
    MIXED_POLLUTANT_SIGNALS = "mixed_pollutant_signals"
    UNATTRIBUTED_COMPOSITE_AQI = "unattributed_composite_aqi"
    NO_DETECTED_SIGNAL_OR_UNKNOWN = "no_detected_signal_or_unknown"


_PARTICULATE_KEYS = frozenset({"pm2_5", "pm10"})
_OTHER_GAS_KEYS = frozenset({"nitrogen_dioxide", "sulphur_dioxide", "carbon_monoxide"})


def _normalize_cpcb_unit(unit: Any) -> str | None:
    if not isinstance(unit, str):
        return None
    normalized = (
        unit.strip()
        .lower()
        .replace("µ", "μ")
        .replace("ug", "μg")
        .replace("/m3", "/m³")
    )
    return normalized or None


def _validate_cpcb_metadata(
    key: str,
    conc_raw: Any,
    valid_hours: Any,
    required_hours: Any,
    sub_index: Any,
    unit: Any,
    averaging_period: Any,
    *,
    formula: Any = None,
    category: Any = None,
    min_sub_index: int = 0,
) -> bool:
    """Verify CPCB sub-index metadata meets identity, unit, window, and interpolation rules."""
    meta = CPCB_PARAMETERS.get(key)
    if meta is None:
        return False
    if formula is not None and (not isinstance(formula, str) or formula != meta.formula):
        return False
    conc = _valid_non_negative_float(conc_raw)
    if conc is None:
        return False
    if _normalize_cpcb_unit(unit) != _normalize_cpcb_unit(meta.unit):
        return False
    if not isinstance(averaging_period, str) or averaging_period.strip() != meta.averaging_period:
        return False
    if (
        not isinstance(required_hours, int)
        or isinstance(required_hours, bool)
        or required_hours != meta.window_hours
    ):
        return False
    if (
        not isinstance(valid_hours, int)
        or isinstance(valid_hours, bool)
        or valid_hours < meta.min_valid_hours
        or valid_hours > required_hours
    ):
        return False
    if (
        not isinstance(sub_index, int)
        or isinstance(sub_index, bool)
        or sub_index < min_sub_index
        or sub_index > 500
    ):
        return False
    if category is not None and (
        not isinstance(category, str) or category != classify_cpcb_aqi(sub_index)
    ):
        return False
    expected_sub = calculate_cpcb_sub_index(key, conc)
    return expected_sub is not None and abs(sub_index - expected_sub) <= 1


def _validate_cpcb_evidence(
    key: str,
    conc_raw: Any,
    valid_hours: Any,
    required_hours: Any,
    sub_index: Any,
    unit: Any,
    averaging_period: Any,
) -> bool:
    """Verify elevated sub-index metadata (>50) for prominent-pollutant attribution."""
    return _validate_cpcb_metadata(
        key,
        conc_raw,
        valid_hours,
        required_hours,
        sub_index,
        unit,
        averaging_period,
        min_sub_index=51,
    )


def _extract_validated_cpcb_sub_indices(
    air_quality: AirQualityOverviewResponse,
    *,
    envelope_available: bool,
) -> dict[str, int]:
    """Validate individual 0..500 CPCB pollutant sub-indices independently of composite quorum."""
    if not envelope_available:
        return {}

    indian_aqi = air_quality.indian_aqi
    if not isinstance(indian_aqi.sub_indices, list):
        return {}

    readings_by_key: dict[str, list[PollutantReading]] = {}
    for reading in air_quality.pollutants:
        readings_by_key.setdefault(reading.key, []).append(reading)

    sub_counts: dict[str, int] = {}
    for sub in indian_aqi.sub_indices:
        sub_counts[sub.pollutant_key] = sub_counts.get(sub.pollutant_key, 0) + 1

    validated: dict[str, int] = {}
    for sub in indian_aqi.sub_indices:
        key = sub.pollutant_key
        if sub_counts.get(key, 0) != 1:
            continue
        if not _validate_cpcb_metadata(
            key,
            sub.concentration,
            sub.valid_hours,
            sub.required_hours,
            sub.sub_index,
            sub.unit,
            sub.averaging_period,
            formula=sub.formula,
            category=sub.category,
            min_sub_index=0,
        ):
            continue
        matching_readings = readings_by_key.get(key, [])
        if len(matching_readings) > 1:
            continue
        if len(matching_readings) == 1:
            reading = matching_readings[0]
            has_cpcb_meta = any(
                val is not None
                for val in (
                    reading.cpcb_sub_index,
                    reading.cpcb_avg_value,
                    reading.cpcb_avg_unit,
                    reading.cpcb_averaging_period,
                    reading.cpcb_valid_hours,
                    reading.cpcb_required_hours,
                )
            )
            if has_cpcb_meta and (
                reading.cpcb_sub_index != sub.sub_index
                or not _validate_cpcb_metadata(
                    key,
                    reading.cpcb_avg_value,
                    reading.cpcb_valid_hours,
                    reading.cpcb_required_hours,
                    reading.cpcb_sub_index,
                    reading.cpcb_avg_unit,
                    reading.cpcb_averaging_period,
                    formula=reading.formula,
                    category=reading.cpcb_category,
                    min_sub_index=0,
                )
            ):
                continue
        validated[key] = sub.sub_index

    for key, matching_readings in readings_by_key.items():
        if key in validated or sub_counts.get(key, 0) > 0:
            continue
        if len(matching_readings) != 1:
            continue
        reading = matching_readings[0]
        if reading.status not in (DataStatus.LIVE, DataStatus.CACHED):
            continue
        if _validate_cpcb_metadata(
            key,
            reading.cpcb_avg_value,
            reading.cpcb_valid_hours,
            reading.cpcb_required_hours,
            reading.cpcb_sub_index,
            reading.cpcb_avg_unit,
            reading.cpcb_averaging_period,
            formula=reading.formula,
            category=reading.cpcb_category,
            min_sub_index=0,
        ):
            assert reading.cpcb_sub_index is not None
            validated[key] = reading.cpcb_sub_index

    return validated


def _validated_cpcb_prominent_key(
    air_quality: AirQualityOverviewResponse,
    *,
    envelope_available: bool,
    is_stale: bool,
    valid_cpcb_aqi: int | float | None,
    cpcb_risk: RiskLevel,
) -> str | None:
    """Validate CPCB prominent_pollutant_key against summary, freshness, and sub-index evidence."""
    indian_aqi = air_quality.indian_aqi
    if not envelope_available or is_stale:
        return None
    if indian_aqi.status not in (DataStatus.LIVE, DataStatus.CACHED):
        return None
    if valid_cpcb_aqi is None or cpcb_risk in (RiskLevel.LOW, RiskLevel.UNKNOWN):
        return None
    expected_aqi = round_aqi_value(valid_cpcb_aqi)
    if expected_aqi is None:
        return None
    if (
        not isinstance(indian_aqi.valid_pollutant_count, int)
        or isinstance(indian_aqi.valid_pollutant_count, bool)
        or indian_aqi.valid_pollutant_count < 3
    ):
        return None
    prominent_key = indian_aqi.prominent_pollutant_key
    meta = CPCB_PARAMETERS.get(prominent_key) if prominent_key else None
    if meta is None:
        return None
    if indian_aqi.prominent_pollutant is not None and indian_aqi.prominent_pollutant != meta.formula:
        return None

    if indian_aqi.sub_indices:
        matching_subs = [
            sub for sub in indian_aqi.sub_indices if sub.pollutant_key == prominent_key
        ]
        if len(matching_subs) != 1:
            return None
        matching_sub = matching_subs[0]
        if not _validate_cpcb_evidence(
            prominent_key,
            matching_sub.concentration,
            matching_sub.valid_hours,
            matching_sub.required_hours,
            matching_sub.sub_index,
            matching_sub.unit,
            matching_sub.averaging_period,
        ):
            return None
        if matching_sub.sub_index != expected_aqi or _risk_from_cpcb_aqi(matching_sub.sub_index) != cpcb_risk:
            return None
        for other in indian_aqi.sub_indices:
            if other.pollutant_key == prominent_key:
                continue
            if isinstance(other.sub_index, int) and not isinstance(other.sub_index, bool):
                if other.sub_index > matching_sub.sub_index:
                    return None
                if (
                    other.pollutant_key in _PARTICULATE_KEYS
                    and other.sub_index == matching_sub.sub_index
                    and _validate_cpcb_evidence(
                        other.pollutant_key,
                        other.concentration,
                        other.valid_hours,
                        other.required_hours,
                        other.sub_index,
                        other.unit,
                        other.averaging_period,
                    )
                ):
                    return None
        return prominent_key

    matching_readings = [
        p for p in air_quality.pollutants if p.key == prominent_key
    ]
    if len(matching_readings) != 1:
        return None
    matching_reading = matching_readings[0]
    if matching_reading.status not in (DataStatus.LIVE, DataStatus.CACHED):
        return None
    if not _validate_cpcb_evidence(
        prominent_key,
        matching_reading.cpcb_avg_value,
        matching_reading.cpcb_valid_hours,
        matching_reading.cpcb_required_hours,
        matching_reading.cpcb_sub_index,
        matching_reading.cpcb_avg_unit,
        matching_reading.cpcb_averaging_period,
    ):
        return None
    if (
        matching_reading.cpcb_sub_index != expected_aqi
        or _risk_from_cpcb_aqi(matching_reading.cpcb_sub_index) != cpcb_risk
    ):
        return None
    for other_reading in air_quality.pollutants:
        if other_reading.key == prominent_key:
            continue
        if (
            other_reading.status in (DataStatus.LIVE, DataStatus.CACHED)
            and isinstance(other_reading.cpcb_sub_index, int)
            and not isinstance(other_reading.cpcb_sub_index, bool)
            and other_reading.cpcb_sub_index > matching_reading.cpcb_sub_index
        ):
            return None
    return prominent_key


def _classify_pollutant_signals(
    air_quality: AirQualityOverviewResponse,
    *,
    envelope_available: bool,
    is_available: bool,
    is_stale: bool,
    us_risk: RiskLevel,
    eaqi_risk: RiskLevel,
    cpcb_risk: RiskLevel,
    valid_cpcb_aqi: int | float | None,
    validated_cpcb_subs: dict[str, int],
    standalone_cpcb_risk: RiskLevel,
    effective_risk: RiskLevel,
) -> tuple[PollutantSignalAttribution, bool, bool, bool, bool, bool]:
    """Classify elevated pollutant signals without adding thresholds or assuming PM safety.

    Returns:
        (attribution, pm_telemetry_complete, particulate_signal, ozone_signal, opaque_index_exceeds, standalone_pm_elevated)
    """
    by_key: dict[str, float] = {}
    if envelope_available:
        for p in air_quality.pollutants:
            val = _valid_pollutant_value(p)
            if val is not None:
                by_key[p.key] = val

    pm_telemetry_complete = (
        envelope_available and ("pm2_5" in by_key) and ("pm10" in by_key)
    )
    pm25_risk = _risk_from_pm25(by_key.get("pm2_5"))
    pm10_risk = _risk_from_pm10(by_key.get("pm10"))
    no2_risk = _risk_from_no2(by_key.get("nitrogen_dioxide"))
    o3_risk = _risk_from_ozone(by_key.get("ozone"))

    cpcb_prominent = _validated_cpcb_prominent_key(
        air_quality,
        envelope_available=envelope_available,
        is_stale=is_stale,
        valid_cpcb_aqi=valid_cpcb_aqi,
        cpcb_risk=cpcb_risk,
    )
    standalone_elevated_subs = (
        {key: sub for key, sub in validated_cpcb_subs.items() if sub > 50}
        if (valid_cpcb_aqi is None and not is_stale)
        else {}
    )
    standalone_pm_elevated = (
        any(
            key in _PARTICULATE_KEYS and sub > 50
            for key, sub in validated_cpcb_subs.items()
        )
        if not is_stale
        else False
    )
    cpcb_composite_pm_conflict = (
        (valid_cpcb_aqi is not None)
        and (cpcb_prominent is None)
        and standalone_pm_elevated
    )

    particulate_signal = (
        (pm25_risk not in (RiskLevel.UNKNOWN, RiskLevel.LOW))
        or (pm10_risk != RiskLevel.UNKNOWN)
        or (cpcb_prominent in _PARTICULATE_KEYS)
        or any(key in _PARTICULATE_KEYS for key in standalone_elevated_subs)
    )
    ozone_signal = (
        (o3_risk != RiskLevel.UNKNOWN)
        or (cpcb_prominent == "ozone")
        or ("ozone" in standalone_elevated_subs)
    )
    other_gas_signal = (
        (no2_risk != RiskLevel.UNKNOWN)
        or (cpcb_prominent in _OTHER_GAS_KEYS)
        or any(key in _OTHER_GAS_KEYS for key in standalone_elevated_subs)
    )

    standalone_gas_risk = _max_risk(
        [
            _risk_from_cpcb_aqi(sub)
            for key, sub in standalone_elevated_subs.items()
            if key in ({"ozone"} | _OTHER_GAS_KEYS)
        ]
    )
    identified_gas_risk = _max_risk(
        [
            o3_risk if ozone_signal else RiskLevel.UNKNOWN,
            no2_risk if other_gas_signal else RiskLevel.UNKNOWN,
            cpcb_risk if cpcb_prominent in ({"ozone"} | _OTHER_GAS_KEYS) else RiskLevel.UNKNOWN,
            standalone_gas_risk,
        ]
    )
    cpcb_unattributed = (
        _max_risk([cpcb_risk, standalone_cpcb_risk])
        if (cpcb_prominent is None and not standalone_elevated_subs)
        else RiskLevel.UNKNOWN
    )
    unattributed_composite_risk = _max_risk(
        [
            us_risk,
            eaqi_risk,
            cpcb_unattributed,
        ]
    )
    opaque_index_exceeds = (
        _max_risk([unattributed_composite_risk, identified_gas_risk]) != identified_gas_risk
    )

    if not is_available or effective_risk in (RiskLevel.UNKNOWN, RiskLevel.LOW):
        return (
            PollutantSignalAttribution.NO_DETECTED_SIGNAL_OR_UNKNOWN,
            pm_telemetry_complete,
            particulate_signal,
            ozone_signal,
            False,
            False,
        )

    if cpcb_composite_pm_conflict and not particulate_signal:
        return (
            PollutantSignalAttribution.UNATTRIBUTED_COMPOSITE_AQI,
            pm_telemetry_complete,
            particulate_signal,
            ozone_signal,
            opaque_index_exceeds,
            standalone_pm_elevated,
        )

    detected_count = int(particulate_signal) + int(ozone_signal) + int(other_gas_signal)
    if detected_count >= 2:
        attribution = PollutantSignalAttribution.MIXED_POLLUTANT_SIGNALS
    elif particulate_signal:
        attribution = PollutantSignalAttribution.PARTICULATE_SIGNAL_DETECTED
    elif ozone_signal:
        attribution = PollutantSignalAttribution.OZONE_SIGNAL_DETECTED
    elif other_gas_signal:
        attribution = PollutantSignalAttribution.OTHER_GAS_SIGNAL_DETECTED
    else:
        attribution = PollutantSignalAttribution.UNATTRIBUTED_COMPOSITE_AQI

    return (
        attribution,
        pm_telemetry_complete,
        particulate_signal,
        ozone_signal,
        opaque_index_exceeds,
        standalone_pm_elevated,
    )


def _check_observation_staleness(
    air_quality: AirQualityOverviewResponse,
    settings: Settings,
    now: datetime | None = None,
) -> tuple[bool, str | None]:
    """Detect staleness from cache metadata or aged/missing observation_time."""
    if air_quality.is_stale:
        return True, air_quality.stale_reason or "Telemetry exceeded freshness threshold."

    reference_now = now or datetime.now(timezone.utc)
    if reference_now.tzinfo is None:
        reference_now = reference_now.replace(tzinfo=timezone.utc)

    if air_quality.fetched_at is not None:
        fetched = air_quality.fetched_at
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        age_seconds = (reference_now - fetched).total_seconds()
        if age_seconds > settings.air_quality_stale_warning_seconds and air_quality.data_status == DataStatus.CACHED:
            return True, f"Cached telemetry is {int(age_seconds // 60)} minutes old."

    if air_quality.data_status != DataStatus.UNAVAILABLE:
        resolved_tz = resolve_observation_tzinfo(
            location_timezone=air_quality.location.timezone,
            payload_timezone=air_quality._resolved_timezone_name,
            utc_offset_seconds=air_quality._resolved_utc_offset_seconds,
        )
        obs_is_stale, obs_stale_reason = evaluate_observation_staleness(
            observation_time=air_quality.observation_time,
            reference_time=reference_now,
            stale_minutes=settings.air_quality_observation_stale_minutes,
            default_tz=resolved_tz,
        )
        if obs_is_stale:
            return True, obs_stale_reason

    return False, None


def _summarize_forecast_window(hourly_trend: list[HourlyTrendPoint]) -> dict[str, str | float | None]:
    """Extract safer forecast window info without inventing missing points."""
    forecast_points = [
        pt for pt in hourly_trend
        if pt.value_kind == ValueKind.FORECAST and (pt.us_aqi is not None or pt.pm2_5 is not None)
    ]
    if not forecast_points:
        return {"available": "false", "best_time": None, "best_us_aqi": None, "peak_us_aqi": None}

    with_aqi = [pt for pt in forecast_points if pt.us_aqi is not None]
    if with_aqi:
        best = min(with_aqi, key=lambda p: p.us_aqi if p.us_aqi is not None else float("inf"))
        peak = max(with_aqi, key=lambda p: p.us_aqi if p.us_aqi is not None else float("-inf"))
        return {
            "available": "true",
            "best_time": best.time,
            "best_us_aqi": best.us_aqi,
            "peak_us_aqi": peak.us_aqi,
        }

    best_pm = min(
        forecast_points,
        key=lambda p: p.pm2_5 if p.pm2_5 is not None else float("inf"),
    )
    return {
        "available": "true",
        "best_time": best_pm.time,
        "best_us_aqi": None,
        "peak_us_aqi": None,
    }


def _default_scale_risk_breakdown() -> dict[str, str]:
    return {
        "us_aqi": RiskLevel.UNKNOWN.value,
        "european_aqi": RiskLevel.UNKNOWN.value,
        "indian_cpcb_aqi": RiskLevel.UNKNOWN.value,
        "pollutant_current": RiskLevel.UNKNOWN.value,
        "standalone_cpcb": RiskLevel.UNKNOWN.value,
    }


def _default_cross_index_divergence() -> dict[str, Any]:
    return {
        "detected": False,
        "tier_spread": 0,
        "highest_sources": [],
        "lowest_sources": [],
        "compared_sources": [],
        "explanation": None,
    }


def _compute_scale_diagnostics(
    *,
    us_risk: RiskLevel,
    eaqi_risk: RiskLevel,
    cpcb_risk: RiskLevel,
    pollutant_risk: RiskLevel,
    standalone_cpcb_risk: RiskLevel,
    base_risk: RiskLevel,
) -> tuple[dict[str, str], list[str], dict[str, Any]]:
    """Build per-source risk provenance, post-coverage base drivers, and cross-index divergence."""
    source_risks: dict[str, RiskLevel] = {
        "us_aqi": us_risk,
        "european_aqi": eaqi_risk,
        "indian_cpcb_aqi": cpcb_risk,
        "pollutant_current": pollutant_risk,
        "standalone_cpcb": standalone_cpcb_risk,
    }
    scale_risk_breakdown = {key: lvl.value for key, lvl in source_risks.items()}

    if base_risk == RiskLevel.UNKNOWN:
        driving_risk_sources: list[str] = []
    else:
        driving_risk_sources = [
            key for key, lvl in source_risks.items() if lvl == base_risk
        ]

    available_composite = {
        key: source_risks[key]
        for key in ("us_aqi", "european_aqi", "indian_cpcb_aqi")
        if source_risks[key] != RiskLevel.UNKNOWN
    }
    if len(available_composite) < 2:
        return (
            scale_risk_breakdown,
            driving_risk_sources,
            _default_cross_index_divergence(),
        )

    orders = {key: _RISK_ORDER[lvl] for key, lvl in available_composite.items()}
    max_order = max(orders.values())
    min_order = min(orders.values())
    tier_spread = max_order - min_order
    detected = tier_spread >= 2
    if tier_spread > 0:
        highest_sources = [key for key, order in orders.items() if order == max_order]
        lowest_sources = [key for key, order in orders.items() if order == min_order]
    else:
        highest_sources = []
        lowest_sources = []

    explanation = (
        "Composite AQI risk tiers diverge by at least two levels. Indices can differ legitimately due to "
        "averaging periods (e.g., 1-hour EAQI vs. 8-hour/24-hour standards), pollutant coverage "
        "(such as EAQI excluding CO), or hourly versus daily smoothing; available data does not establish a single definitive cause."
        if detected
        else None
    )
    return (
        scale_risk_breakdown,
        driving_risk_sources,
        {
            "detected": detected,
            "tier_spread": tier_spread,
            "highest_sources": highest_sources,
            "lowest_sources": lowest_sources,
            "compared_sources": list(available_composite.keys()),
            "explanation": explanation,
        },
    )


@dataclass
class DecisionAssessment:
    """Deterministic safety & guidance posture derived from AQI + family rules."""

    risk_level: RiskLevel
    air_quality_available: bool
    is_stale: bool
    stale_reason: str | None
    is_sensitive_household: bool
    vulnerability_reasons: list[str]
    high_exposure_activities: list[str]
    ventilation_posture: str  # "open_with_local_awareness", "brief_cautious", "keep_closed"
    outdoor_play_posture: str  # "low_risk_routine", "limit_intense", "avoid_prolonged", "stay_indoors", "exercise_caution_unknown"
    mask_recommended: bool
    missing_data_items: list[str]
    limitations: list[str]
    forecast_summary: dict[str, str | float | None]
    current_conditions: CurrentConditionsSummary
    data_timestamp: str
    safety_rules_summary: list[str] = field(default_factory=list)
    signal_attribution: PollutantSignalAttribution = (
        PollutantSignalAttribution.NO_DETECTED_SIGNAL_OR_UNKNOWN
    )
    pm_telemetry_complete: bool = False
    pollutant_evaluation_states: dict[str, PollutantEvaluationState] = field(
        default_factory=dict
    )
    base_risk_level: RiskLevel = RiskLevel.UNKNOWN
    sensitivity_escalated: bool = False
    sensitivity_escalation_reason: str | None = None
    scale_risk_breakdown: dict[str, str] = field(default_factory=_default_scale_risk_breakdown)
    driving_risk_sources: list[str] = field(default_factory=list)
    cross_index_divergence: dict[str, Any] = field(default_factory=_default_cross_index_divergence)


class DeterministicDecisionEngine:
    """Evaluates air quality and household vulnerability with zero LLM dependency."""

    def __init__(
        self,
        settings: Settings,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def assess(
        self,
        air_quality: AirQualityOverviewResponse,
        profile: FamilyProfile,
    ) -> DecisionAssessment:
        """Produce deterministic safety assessment and structured conditions."""
        envelope_available = air_quality.data_status != DataStatus.UNAVAILABLE
        valid_us_aqi = round_aqi_value(air_quality.us_aqi) if envelope_available else None
        valid_eaqi = round_aqi_value(air_quality.european_aqi) if envelope_available else None
        valid_cpcb_aqi = _valid_cpcb_aqi(air_quality.indian_aqi) if envelope_available else None
        has_valid_pollutant = envelope_available and any(
            _valid_pollutant_value(p) is not None for p in air_quality.pollutants
        )
        is_stale, stale_reason = _check_observation_staleness(
            air_quality, self._settings, now=self._now_fn()
        )

        validated_cpcb_subs = (
            _extract_validated_cpcb_sub_indices(
                air_quality, envelope_available=envelope_available
            )
            if not is_stale
            else {}
        )

        is_available = envelope_available and (
            valid_us_aqi is not None
            or valid_eaqi is not None
            or valid_cpcb_aqi is not None
            or has_valid_pollutant
            or bool(validated_cpcb_subs)
        )

        us_risk = _risk_from_us_aqi(valid_us_aqi) if is_available else RiskLevel.UNKNOWN
        eaqi_risk = _risk_from_european_aqi(valid_eaqi) if is_available else RiskLevel.UNKNOWN
        cpcb_risk = _risk_from_cpcb_aqi(valid_cpcb_aqi) if is_available else RiskLevel.UNKNOWN
        pollutant_risk = _risk_from_pollutants(air_quality.pollutants) if is_available else RiskLevel.UNKNOWN
        standalone_cpcb_risk = (
            _max_risk([_risk_from_cpcb_aqi(sub_val) for sub_val in validated_cpcb_subs.values()])
            if is_available
            else RiskLevel.UNKNOWN
        )

        by_key: dict[str, float] = {}
        if envelope_available:
            for p in air_quality.pollutants:
                val = _valid_pollutant_value(p)
                if val is not None:
                    by_key[p.key] = val

        current_pollutant_risks = {
            "pm2_5": _risk_from_pm25(by_key.get("pm2_5")),
            "pm10": _risk_from_pm10(by_key.get("pm10")),
            "nitrogen_dioxide": _risk_from_no2(by_key.get("nitrogen_dioxide")),
            "ozone": _risk_from_ozone(by_key.get("ozone")),
        }
        pollutant_evaluation_states: dict[str, PollutantEvaluationState] = {}
        for key in CORE_POLLUTANT_KEYS:
            hourly_elevated = current_pollutant_risks.get(key, RiskLevel.UNKNOWN) not in (
                RiskLevel.UNKNOWN,
                RiskLevel.LOW,
            )
            cpcb_sub = validated_cpcb_subs.get(key)
            if hourly_elevated or (cpcb_sub is not None and cpcb_sub > 50):
                pollutant_evaluation_states[key] = PollutantEvaluationState.ELEVATED
            elif cpcb_sub is not None:
                pollutant_evaluation_states[key] = (
                    PollutantEvaluationState.ASSESSED_BELOW_THRESHOLD
                )
            else:
                pollutant_evaluation_states[key] = PollutantEvaluationState.UNASSESSED

        all_core_covered_below_threshold = all(
            pollutant_evaluation_states[key]
            == PollutantEvaluationState.ASSESSED_BELOW_THRESHOLD
            for key in CORE_POLLUTANT_KEYS
        )

        raw_base_risk = _max_risk(
            [us_risk, eaqi_risk, cpcb_risk, pollutant_risk, standalone_cpcb_risk]
        )
        if not is_available:
            base_risk = RiskLevel.UNKNOWN
        elif raw_base_risk == RiskLevel.LOW and not all_core_covered_below_threshold:
            base_risk = RiskLevel.UNKNOWN
        else:
            base_risk = raw_base_risk

        scale_risk_breakdown, driving_risk_sources, cross_index_divergence = (
            _compute_scale_diagnostics(
                us_risk=us_risk,
                eaqi_risk=eaqi_risk,
                cpcb_risk=cpcb_risk,
                pollutant_risk=pollutant_risk,
                standalone_cpcb_risk=standalone_cpcb_risk,
                base_risk=base_risk,
            )
        )

        vulnerability_reasons: list[str] = []
        if profile.children_count > 0:
            vulnerability_reasons.append(f"{profile.children_count} child(ren) in household")
        if profile.elderly_count > 0:
            vulnerability_reasons.append(f"{profile.elderly_count} older adult(s) in household")
        if profile.has_respiratory_condition:
            vulnerability_reasons.append("respiratory sensitivity flagged")
        if profile.respiratory_vulnerability:
            vulnerability_reasons.append(f"sensitivity context: {profile.respiratory_vulnerability}")
        if profile.sensitivity_level == SensitivityLevel.HIGH:
            vulnerability_reasons.append("high household sensitivity tier")

        is_sensitive = bool(vulnerability_reasons) or profile.sensitivity_level in (
            SensitivityLevel.MODERATE,
            SensitivityLevel.HIGH,
        )

        # Escalate moderate readings to sensitive_caution, and EAQI Very Poor (81-100) to very_high,
        # for sensitive households without modifying base source risk attribution.
        has_escalation_vulnerability = (
            profile.sensitivity_level == SensitivityLevel.HIGH
            or profile.has_respiratory_condition
            or profile.children_count > 0
            or profile.elderly_count > 0
        )
        effective_risk = base_risk
        sensitivity_escalated = False
        sensitivity_escalation_reason: str | None = None
        if is_available and has_escalation_vulnerability:
            if base_risk == RiskLevel.MODERATE:
                effective_risk = RiskLevel.SENSITIVE_CAUTION
                sensitivity_escalated = True
                sensitivity_escalation_reason = (
                    "Household sensitivity escalated post-coverage base risk from moderate to sensitive_caution."
                )
            elif (
                base_risk == RiskLevel.HIGH
                and valid_eaqi is not None
                and 81 <= valid_eaqi <= 100
            ):
                effective_risk = RiskLevel.VERY_HIGH
                sensitivity_escalated = True
                sensitivity_escalation_reason = (
                    f"Household sensitivity escalated EAQI Very Poor ({valid_eaqi}) from high to very_high."
                )

        (
            signal_attribution,
            pm_telemetry_complete,
            particulate_signal,
            ozone_signal,
            opaque_index_exceeds,
            standalone_pm_elevated,
        ) = _classify_pollutant_signals(
            air_quality,
            envelope_available=envelope_available,
            is_available=is_available,
            is_stale=is_stale,
            us_risk=us_risk,
            eaqi_risk=eaqi_risk,
            cpcb_risk=cpcb_risk,
            valid_cpcb_aqi=valid_cpcb_aqi,
            validated_cpcb_subs=validated_cpcb_subs,
            standalone_cpcb_risk=standalone_cpcb_risk,
            effective_risk=effective_risk,
        )

        # Ventilation & outdoor postures
        particulate_precaution_needed = (
            particulate_signal
            or standalone_pm_elevated
            or signal_attribution == PollutantSignalAttribution.UNATTRIBUTED_COMPOSITE_AQI
            or not pm_telemetry_complete
            or opaque_index_exceeds
        )
        if not is_available or effective_risk == RiskLevel.UNKNOWN:
            ventilation_posture = "brief_cautious"
            outdoor_play_posture = "exercise_caution_unknown"
            mask_recommended = False
        elif effective_risk == RiskLevel.LOW:
            ventilation_posture = "open_with_local_awareness"
            outdoor_play_posture = "low_risk_routine"
            mask_recommended = False
        elif effective_risk == RiskLevel.MODERATE:
            ventilation_posture = "open_with_local_awareness"
            outdoor_play_posture = "low_risk_routine"
            mask_recommended = False
        elif effective_risk == RiskLevel.SENSITIVE_CAUTION:
            ventilation_posture = "brief_cautious"
            outdoor_play_posture = "limit_intense"
            mask_recommended = particulate_precaution_needed and (
                profile.has_respiratory_condition
                or profile.sensitivity_level == SensitivityLevel.HIGH
            )
        elif effective_risk == RiskLevel.HIGH:
            ventilation_posture = "keep_closed"
            outdoor_play_posture = "avoid_prolonged"
            mask_recommended = particulate_precaution_needed
        elif effective_risk in (RiskLevel.VERY_HIGH, RiskLevel.HAZARDOUS):
            ventilation_posture = "keep_closed"
            outdoor_play_posture = "stay_indoors"
            mask_recommended = particulate_precaution_needed
        else:
            ventilation_posture = "brief_cautious"
            outdoor_play_posture = "exercise_caution_unknown"
            mask_recommended = False

        # Identify potentially high-exposure activities
        high_exposure: list[str] = []
        if effective_risk in (
            RiskLevel.SENSITIVE_CAUTION,
            RiskLevel.HIGH,
            RiskLevel.VERY_HIGH,
            RiskLevel.HAZARDOUS,
        ):
            if profile.children_count > 0:
                high_exposure.append(
                    "Prolonged or vigorous outdoor play for children during elevated particulate/smog levels"
                )
            if profile.daily_outdoor_commute and profile.commute_method in (
                CommuteMethod.WALKING,
                CommuteMethod.CYCLING,
                CommuteMethod.TWO_WHEELER,
            ):
                high_exposure.append(
                    f"Unprotected {profile.commute_method.value.replace('_', ' ')} commute along busy traffic corridors"
                )
            elif profile.daily_outdoor_commute:
                high_exposure.append("Peak-hour traffic commute exposure near major roadways")
            if profile.ventilation_preference == VentilationPreference.NATURAL_CROSS_VENTILATION:
                high_exposure.append(
                    "Leaving windows wide open for natural cross-ventilation while outdoor pollution is elevated"
                )
            if not profile.has_air_purifier:
                high_exposure.append(
                    "Indoor cooking smoke, incense, or unventilated particulates accumulating without mechanical filtration"
                )
        elif not is_available:
            high_exposure.append(
                "Unverified outdoor exertion while live air-quality telemetry is unavailable"
            )
        elif effective_risk == RiskLevel.UNKNOWN:
            high_exposure.append(
                "Unverified outdoor exertion while available partial telemetry cannot establish overall risk"
            )

        # Missing data & limitations audit
        missing_data_items: list[str] = []
        limitations: list[str] = []

        if not is_available:
            missing_data_items.append("All live/cached air-quality readings are currently unavailable")
            limitations.append(
                air_quality.error_detail
                or "Open-Meteo air quality telemetry could not be retrieved; no readings were fabricated."
            )
        else:
            limitations.append(
                "Current and historical readings come from Open-Meteo CAMS atmospheric model estimates rather than direct street-level ground monitors."
            )

        if valid_us_aqi is None:
            missing_data_items.append("US AQI (EPA scale)")
        if valid_eaqi is None:
            missing_data_items.append("European AQI (EAQI)")
        if valid_cpcb_aqi is None:
            reason = (
                air_quality.indian_aqi.unavailable_reason
                or "Required 24h/8h pollutant inputs missing for CPCB NAQI."
            )
            missing_data_items.append("Indian CPCB AQI (NAQI)")
            limitations.append(reason)

        missing_pollutants = [
            p.formula
            for p in air_quality.pollutants
            if not envelope_available or _valid_pollutant_value(p) is None
        ]
        if missing_pollutants:
            missing_data_items.append("Missing pollutants: " + ", ".join(missing_pollutants))

        unassessed_core = [
            _POLLUTANT_FORMULAS[key]
            for key in CORE_POLLUTANT_KEYS
            if pollutant_evaluation_states.get(key) == PollutantEvaluationState.UNASSESSED
        ]
        if is_available and unassessed_core:
            if raw_base_risk == RiskLevel.LOW and not all_core_covered_below_threshold:
                limitations.append(
                    "Overall risk remains UNKNOWN because full six-pollutant coverage is not established "
                    f"(unassessed: {', '.join(unassessed_core)}). Scalar composite AQI or incomplete CPCB averages "
                    "cannot confirm lower overall risk without verified component coverage (EAQI also excludes CO)."
                )
            elif any(k in unassessed_core for k in ("SO₂", "CO")):
                limitations.append(
                    "Current SO₂ and CO snapshots lack time-compatible short-term thresholds; only validated 24-hour SO₂ / 8-hour CO CPCB sub-indices can assess those gases directly."
                )

        if is_available and effective_risk == RiskLevel.LOW:
            limitations.append(
                "Lower detected regional risk reflects CAMS model estimates and partial CPCB averaging windows "
                "(16–24h or 6–8h), which can miss brief or street-level pollution spikes and do not establish clean air or WHO guideline compliance."
            )

        if is_stale:
            limitations.append(
                f"Stale environmental data warning: {stale_reason}"
            )
        if signal_attribution in (
            PollutantSignalAttribution.OZONE_SIGNAL_DETECTED,
            PollutantSignalAttribution.OTHER_GAS_SIGNAL_DETECTED,
            PollutantSignalAttribution.MIXED_POLLUTANT_SIGNALS,
        ):
            if not pm_telemetry_complete:
                limitations.append(
                    "PM2.5/PM10 telemetry is incomplete or unavailable; absence of a particulate trigger does not establish safe particulate exposure."
                )
            elif signal_attribution in (
                PollutantSignalAttribution.OZONE_SIGNAL_DETECTED,
                PollutantSignalAttribution.OTHER_GAS_SIGNAL_DETECTED,
            ):
                limitations.append(
                    "Standard N95/KN95 respirators filter particulate matter and do not protect against gaseous ozone, NO₂, SO₂, or CO."
                )
        if cross_index_divergence.get("detected") and cross_index_divergence.get("explanation"):
            limitations.append(str(cross_index_divergence["explanation"]))
        if air_quality.api_warning and air_quality.api_warning not in " ".join(limitations):
            limitations.append(air_quality.api_warning)

        forecast_summary = _summarize_forecast_window(air_quality.hourly_trend)

        us_scale = AQIScaleReading(
            standard_name="US AQI (EPA Scale)",
            value=air_quality.us_aqi if valid_us_aqi is not None else None,
            category=classify_us_aqi(air_quality.us_aqi if valid_us_aqi is not None else None),
            status=air_quality.data_status if valid_us_aqi is not None else DataStatus.UNAVAILABLE,
            value_kind=air_quality.telemetry_kind if valid_us_aqi is not None else None,
            unavailable_reason=None if valid_us_aqi is not None else "US AQI reading unavailable.",
        )
        eaqi_scale = AQIScaleReading(
            standard_name="European AQI (EAQI)",
            value=air_quality.european_aqi if valid_eaqi is not None else None,
            category=classify_european_aqi(air_quality.european_aqi if valid_eaqi is not None else None),
            status=air_quality.data_status if valid_eaqi is not None else DataStatus.UNAVAILABLE,
            value_kind=air_quality.telemetry_kind if valid_eaqi is not None else None,
            unavailable_reason=None if valid_eaqi is not None else "European AQI reading unavailable.",
        )
        cpcb_scale = AQIScaleReading(
            standard_name="Indian CPCB AQI (NAQI)",
            value=valid_cpcb_aqi,
            category=air_quality.indian_aqi.category if valid_cpcb_aqi is not None else "Unavailable",
            status=air_quality.indian_aqi.status if valid_cpcb_aqi is not None else DataStatus.UNAVAILABLE,
            value_kind=air_quality.indian_aqi.value_kind if valid_cpcb_aqi is not None else None,
            prominent_pollutant=air_quality.indian_aqi.prominent_pollutant if valid_cpcb_aqi is not None else None,
            unavailable_reason=(
                None
                if valid_cpcb_aqi is not None
                else (air_quality.indian_aqi.unavailable_reason or "Indian CPCB AQI reading unavailable.")
            ),
        )

        key_pollutants: list[PollutantSnapshot] = []
        for p in air_quality.pollutants:
            valid_val = _valid_pollutant_value(p) if envelope_available else None
            valid_cpcb_avg = (
                _valid_non_negative_float(p.cpcb_avg_value) if envelope_available else None
            )
            has_cpcb_avg = valid_cpcb_avg is not None
            valid_hours, required_hours = _validated_hour_counts(
                envelope_available and has_cpcb_avg,
                p.cpcb_valid_hours,
                p.cpcb_required_hours,
            )
            valid_trailing_24h = (
                _valid_non_negative_float(p.trailing_24h_avg_value)
                if envelope_available
                else None
            )
            has_trailing_24h = valid_trailing_24h is not None
            trailing_24h_valid_hours, trailing_24h_required_hours = _validated_hour_counts(
                envelope_available and has_trailing_24h,
                p.trailing_24h_valid_hours,
                p.trailing_24h_required_hours,
            )
            valid_rolling_8h_max = (
                _valid_non_negative_float(p.rolling_8h_max_24h_value)
                if envelope_available
                else None
            )
            has_rolling_8h_max = valid_rolling_8h_max is not None
            rolling_8h_valid_windows, rolling_8h_required_windows = _validated_hour_counts(
                envelope_available and has_rolling_8h_max,
                p.rolling_8h_max_24h_valid_windows,
                p.rolling_8h_max_24h_required_windows,
            )
            key_pollutants.append(
                PollutantSnapshot(
                    key=p.key,
                    formula=p.formula,
                    value=valid_val,
                    unit=p.unit,
                    guideline_24h=p.guideline_24h,
                    status=p.status if valid_val is not None else DataStatus.UNAVAILABLE,
                    value_kind=p.value_kind,
                    cpcb_sub_index=p.cpcb_sub_index if envelope_available else None,
                    cpcb_category=p.cpcb_category if envelope_available else None,
                    cpcb_avg_value=valid_cpcb_avg,
                    cpcb_avg_unit=p.cpcb_avg_unit if envelope_available and has_cpcb_avg else None,
                    cpcb_averaging_period=(
                        p.cpcb_averaging_period if envelope_available and has_cpcb_avg else None
                    ),
                    cpcb_valid_hours=valid_hours,
                    cpcb_required_hours=required_hours,
                    trailing_24h_avg_value=valid_trailing_24h,
                    trailing_24h_avg_unit=(
                        p.trailing_24h_avg_unit if envelope_available and has_trailing_24h else None
                    ),
                    trailing_24h_averaging_period=(
                        p.trailing_24h_averaging_period
                        if envelope_available and has_trailing_24h
                        else None
                    ),
                    trailing_24h_valid_hours=trailing_24h_valid_hours,
                    trailing_24h_required_hours=trailing_24h_required_hours,
                    rolling_8h_max_24h_value=valid_rolling_8h_max,
                    rolling_8h_max_24h_unit=(
                        p.rolling_8h_max_24h_unit
                        if envelope_available and has_rolling_8h_max
                        else None
                    ),
                    rolling_8h_max_24h_unit_provenance=(
                        p.rolling_8h_max_24h_unit_provenance
                        if envelope_available and has_rolling_8h_max
                        else None
                    ),
                    rolling_8h_max_24h_period=(
                        p.rolling_8h_max_24h_period
                        if envelope_available and has_rolling_8h_max
                        else None
                    ),
                    rolling_8h_max_24h_valid_windows=rolling_8h_valid_windows,
                    rolling_8h_max_24h_required_windows=rolling_8h_required_windows,
                )
            )

        current_conditions = CurrentConditionsSummary(
            location_name=air_quality.location.name,
            region=air_quality.location.region,
            country=air_quality.location.country,
            data_status=air_quality.data_status,
            telemetry_kind=air_quality.telemetry_kind,
            is_stale=is_stale,
            stale_reason=stale_reason,
            risk_level=effective_risk,
            us_aqi=us_scale,
            european_aqi=eaqi_scale,
            indian_cpcb_aqi=cpcb_scale,
            key_pollutants=key_pollutants,
            source=air_quality.source,
        )

        data_timestamp = (
            air_quality.observation_time
            or (air_quality.fetched_at.isoformat() if air_quality.fetched_at else None)
            or "Unavailable"
        )

        if mask_recommended:
            mask_rule = (
                "Particulate mask advisory (N95/KN95): recommended outdoors solely for particulate or unverified-PM risk "
                "(N95/KN95 filters particles only and does NOT protect against gaseous ozone, NO2, SO2, or CO)."
            )
        elif signal_attribution in (
            PollutantSignalAttribution.OZONE_SIGNAL_DETECTED,
            PollutantSignalAttribution.OTHER_GAS_SIGNAL_DETECTED,
            PollutantSignalAttribution.MIXED_POLLUTANT_SIGNALS,
        ) and effective_risk in (
            RiskLevel.SENSITIVE_CAUTION,
            RiskLevel.HIGH,
            RiskLevel.VERY_HIGH,
            RiskLevel.HAZARDOUS,
        ):
            mask_rule = (
                "Particulate mask advisory (N95/KN95): not recommended for ozone or gaseous signals because standard N95 respirators "
                "do not filter gases (and no particulate trigger does not guarantee safe PM exposure)."
            )
        else:
            mask_rule = (
                "Particulate mask advisory (N95/KN95): optional/not currently required "
                "(N95/KN95 filters particles only, not gaseous pollutants such as ozone)."
            )

        safety_rules_summary = [
            f"Deterministic risk posture: {effective_risk.value} (post-coverage base risk: {base_risk.value})",
            f"Pollutant signal attribution: {signal_attribution.value} (PM telemetry complete: {'yes' if pm_telemetry_complete else 'no'})",
            f"Outdoor play posture: {outdoor_play_posture}",
            f"Ventilation posture: {ventilation_posture}",
            mask_rule,
            "Never describe LOW risk or Good AQI as guaranteeing safe air, clean air, or WHO guideline compliance; CAMS model estimates and partial 6–8h/16–24h averaging windows can miss brief or street-level spikes.",
            "Do not use visible haze or clear skies to judge invisible gases like ozone; do not treat US AQI/PM2.5-only forecasts as ozone-safe ventilation windows.",
            "Never claim masks or purifiers eliminate 100% of exposure; never claim houseplants remove indoor air pollution; never diagnose or prescribe treatment.",
        ]
        if sensitivity_escalation_reason:
            safety_rules_summary.append(sensitivity_escalation_reason)
        if cross_index_divergence.get("detected"):
            safety_rules_summary.append(
                "Cross-index divergence detected across available composite AQI scales; explain possible averaging-period, pollutant-coverage, or smoothing differences without inventing an unverified cause."
            )
        if is_stale:
            safety_rules_summary.append(
                "Telemetry staleness warning: readings are stale or lack verified freshness; do not present them as confirmed current conditions."
            )

        return DecisionAssessment(
            risk_level=effective_risk,
            air_quality_available=is_available,
            is_stale=is_stale,
            stale_reason=stale_reason,
            is_sensitive_household=is_sensitive,
            vulnerability_reasons=vulnerability_reasons,
            high_exposure_activities=high_exposure,
            ventilation_posture=ventilation_posture,
            outdoor_play_posture=outdoor_play_posture,
            mask_recommended=mask_recommended,
            missing_data_items=missing_data_items,
            limitations=limitations,
            forecast_summary=forecast_summary,
            current_conditions=current_conditions,
            data_timestamp=data_timestamp,
            safety_rules_summary=safety_rules_summary,
            signal_attribution=signal_attribution,
            pm_telemetry_complete=pm_telemetry_complete,
            pollutant_evaluation_states=pollutant_evaluation_states,
            base_risk_level=base_risk,
            sensitivity_escalated=sensitivity_escalated,
            sensitivity_escalation_reason=sensitivity_escalation_reason,
            scale_risk_breakdown=scale_risk_breakdown,
            driving_risk_sources=driving_risk_sources,
            cross_index_divergence=cross_index_divergence,
        )

    def build_fallback_response(
        self,
        assessment: DecisionAssessment,
        air_quality: AirQualityOverviewResponse,
        profile: FamilyProfile,
        question: str | None = None,
        focus_area: str = "daily_plan",
        fallback_reason: str | None = None,
        primary_model: str | None = None,
        attempted_models: list[str] | None = None,
    ) -> AssistantStructuredResponse:
        """Generate a complete, question-aware rule-based response when Gemini is unavailable."""
        loc = air_quality.location.name
        risk = assessment.risk_level
        envelope_available = air_quality.data_status != DataStatus.UNAVAILABLE
        pm25 = (
            next(
                (_valid_pollutant_value(p) for p in air_quality.pollutants if p.key == "pm2_5"),
                None,
            )
            if envelope_available
            else None
        )
        no2 = (
            next(
                (
                    _valid_pollutant_value(p)
                    for p in air_quality.pollutants
                    if p.key == "nitrogen_dioxide"
                ),
                None,
            )
            if envelope_available
            else None
        )
        q_lower = (question or "").lower()

        # Build clear scale-separated reading snippet
        scale_parts: list[str] = []
        if envelope_available:
            rounded_us_aqi = round_aqi_value(air_quality.us_aqi)
            if rounded_us_aqi is not None:
                us_category = classify_us_aqi(air_quality.us_aqi)
                scale_parts.append(f"US AQI {rounded_us_aqi} ({us_category})")
            valid_cpcb_aqi = _valid_cpcb_aqi(air_quality.indian_aqi)
            if valid_cpcb_aqi is not None:
                scale_parts.append(
                    f"Indian CPCB AQI {valid_cpcb_aqi} ({air_quality.indian_aqi.category})"
                )
            rounded_eaqi = round_aqi_value(air_quality.european_aqi)
            if rounded_eaqi is not None:
                scale_parts.append(
                    f"European AQI {rounded_eaqi} ({classify_european_aqi(air_quality.european_aqi)})"
                )
            if pm25 is not None:
                scale_parts.append(f"PM2.5 {pm25} μg/m³")
        readings_text = ", ".join(scale_parts) if scale_parts else "No live readings available"

        # Question-aware summary
        if not assessment.air_quality_available:
            summary = (
                f"Rule-based guidance for {loc}: Live air-quality readings are currently unavailable, "
                "so AirWise will not estimate or invent AQI numbers. Take basic precautions for sensitive "
                "household members and retry Refresh Live or check local official monitoring stations before "
                "prolonged outdoor exertion."
            )
        elif "child" in q_lower or "play" in q_lower:
            if assessment.outdoor_play_posture == "low_risk_routine":
                summary = (
                    f"Rule-based guidance for {loc} ({readings_text}): Detected regional model risk is currently lower "
                    "(based on CAMS model estimates and partial averaging windows that can miss brief local spikes); "
                    "usual outdoor play is generally reasonable away from traffic, though sensitive children should pause if irritated."
                )
            elif assessment.outdoor_play_posture == "limit_intense":
                summary = (
                    f"Rule-based guidance for {loc} ({readings_text}): Outdoor play should be kept short and low-intensity "
                    "for children today, away from busy roadways and traffic buildup."
                )
            elif assessment.outdoor_play_posture == "exercise_caution_unknown":
                summary = (
                    f"Rule-based guidance for {loc} ({readings_text}): Available telemetry is insufficient to verify overall "
                    "outdoor air-quality risk for children. Favor brief, lower-intensity outdoor play away from traffic "
                    "and verify local official monitoring stations before prolonged exertion."
                )
            else:
                summary = (
                    f"Rule-based guidance for {loc} ({readings_text}): Prolonged outdoor play is not advised for children "
                    "under current air-quality conditions. Shift play indoors with filtered air."
                )
        elif "ventilate" in q_lower or "window" in q_lower or focus_area == "indoor":
            if assessment.ventilation_posture == "open_with_local_awareness":
                summary = (
                    f"Rule-based guidance for {loc} ({readings_text}): Detected regional model risk is currently lower; "
                    "brief cross-ventilation is reasonable away from idling traffic and local smoke, though model averages "
                    "may miss brief street-level spikes."
                )
            elif assessment.ventilation_posture == "brief_cautious":
                summary = (
                    f"Rule-based guidance for {loc} ({readings_text}): Keep windows mostly closed; if brief airing is necessary "
                    "to refresh stale indoor air, limit opening to 10–15 minutes away from traffic and combustion sources, noting "
                    "invisible gases such as ozone cannot be judged visually."
                )
            else:
                summary = (
                    f"Rule-based guidance for {loc} ({readings_text}): Keep exterior windows and doors closed right now "
                    "to limit outdoor PM2.5 intrusion, and run indoor air cleaning if available."
                )
        elif "commut" in q_lower or "emission" in q_lower or focus_area in ("commute", "sustainability"):
            summary = (
                f"Rule-based guidance for {loc} ({readings_text}): Shifting from private fuel vehicles to enclosed metro/bus "
                "transit or carpooling reduces personal traffic-corridor exposure and cuts household tailpipe emissions."
            )
        elif risk == RiskLevel.UNKNOWN:
            summary = (
                f"Rule-based guidance for {loc} ({readings_text}): Household risk posture is UNKNOWN because available "
                "partial readings are insufficient to establish overall air-quality risk. Exercise caution with prolonged "
                "outdoor exertion for sensitive members and check local official stations before intense activity."
            )
        else:
            summary = (
                f"Rule-based guidance for {loc} ({readings_text}): Household risk posture is "
                f"{risk.value.replace('_', ' ').upper()}. "
                + (
                    "Prioritize indoor air protection and shorter, well-timed outdoor trips."
                    if risk in (RiskLevel.SENSITIVE_CAUTION, RiskLevel.HIGH, RiskLevel.VERY_HIGH, RiskLevel.HAZARDOUS)
                    else "Detected regional risk is lower; standard routines can proceed with roadside traffic awareness, noting modeled partial-window estimates do not establish WHO guideline compliance."
                )
            )
        if assessment.is_stale and assessment.air_quality_available:
            summary = (
                f"Stale telemetry notice ({assessment.stale_reason or 'readings may be outdated'}): "
                f"verify current local conditions before relying on these figures. {summary}"
            )

        recommendations: list[RecommendationItem] = []

        # 1. Outdoor activity / children recommendation
        if not assessment.air_quality_available:
            recommendations.append(
                RecommendationItem(
                    title="Verify Local Air Quality Before Prolonged Outdoor Activity",
                    description=(
                        "Because live Open-Meteo readings are unavailable, avoid intense outdoor exertion for "
                        "children, older adults, or sensitive members until local conditions are confirmed."
                    ),
                    priority=PriorityLevel.HIGH,
                    reason="Missing environmental telemetry prevents safe exposure verification.",
                    expected_benefit="Prevents accidental high-pollution exposure during blind telemetry gaps.",
                )
            )
        elif assessment.outdoor_play_posture in ("avoid_prolonged", "stay_indoors"):
            forecast_metric_label = (
                "US AQI"
                if assessment.forecast_summary.get("best_us_aqi") is not None
                else "PM2.5"
            )
            recommendations.append(
                RecommendationItem(
                    title="Move Outdoor Play & Exercise Indoors Today",
                    description=(
                        f"Avoid strenuous outdoor activity in {loc}. "
                        + (
                            f"If brief outdoor time is unavoidable, lowest modeled {forecast_metric_label} hour is around {assessment.forecast_summary['best_time']} "
                            "(ozone forecast coverage excluded; do not treat as an ozone-safe ventilation window)."
                            if assessment.forecast_summary.get("best_time")
                            else "Keep essential outdoor trips brief and away from main roads."
                        )
                    ),
                    priority=PriorityLevel.HIGH,
                    reason=f"Current risk level is {risk.value.replace('_', ' ')} ({readings_text}).",
                    expected_benefit="Substantially lowers inhaled particulate dose for children and sensitive adults.",
                )
            )
        elif assessment.outdoor_play_posture == "limit_intense":
            recommendations.append(
                RecommendationItem(
                    title="Shorten Outdoor Play & Avoid Traffic Corridors",
                    description=(
                        "Choose lower-intensity outdoor play in parks away from busy roads and monitor local conditions "
                        f"around your family routine ({profile.outdoor_activity_schedule or 'when exertion can stay light'})."
                    ),
                    priority=PriorityLevel.MEDIUM,
                    reason="Elevated pollution or gas/particulate triggers increase respiratory dose during vigorous exertion.",
                    expected_benefit="Allows light outdoor activity while limiting inhaled pollutant dose.",
                )
            )
        elif assessment.outdoor_play_posture == "exercise_caution_unknown":
            recommendations.append(
                RecommendationItem(
                    title="Exercise Caution With Partial Air Quality Telemetry",
                    description=(
                        f"Available partial readings in {loc} are insufficient to confirm overall outdoor risk. "
                        "Keep prolonged strenuous exertion moderate for sensitive members and verify local conditions."
                    ),
                    priority=PriorityLevel.MEDIUM,
                    reason="Partial telemetry cannot verify complete AQI exposure risk.",
                    expected_benefit="Encourages proportionate caution without overstating safety when overall risk is unknown.",
                )
            )
        else:
            recommendations.append(
                RecommendationItem(
                    title="Standard Outdoor Routines With Local Awareness",
                    description=(
                        f"Detected regional model risk in {loc} is currently lower, though CAMS estimates and partial 6–8h/16–24h "
                        "averaging windows can miss brief or street-level pollution spikes and do not prove WHO compliance; stay alert for local smoke or roadside exhaust."
                    ),
                    priority=PriorityLevel.LOW,
                    reason=f"Assessed regional indicators report {risk.value.replace('_', ' ')} detected risk.",
                    expected_benefit="Supports outdoor movement while maintaining local smoke and traffic awareness.",
                )
            )

        # 2. Indoor air & ventilation recommendation
        if assessment.ventilation_posture == "keep_closed":
            purifier_tip = (
                "Run your HEPA purifier continuously for airborne particles (noting HEPA does not remove gaseous ozone or NO₂; "
                "dedicated sorbent carbon media is required for gases, without guaranteed removal)."
                if profile.has_air_purifier
                else "Use kitchen exhaust fans when cooking, damp-mop dust instead of dry sweeping, and avoid incense or smoke indoors."
            )
            recommendations.append(
                RecommendationItem(
                    title="Keep Windows Closed & Protect Indoor Air",
                    description=f"Keep exterior windows and doors closed while outdoor pollution is elevated. {purifier_tip} Air cleaners reduce—but do not eliminate—all exposure.",
                    priority=PriorityLevel.HIGH,
                    reason=f"Outdoor pollutant levels ({readings_text}) can infiltrate indoor rooms.",
                    expected_benefit="Reduces indoor pollution accumulation while household members remain indoors.",
                )
            )
        elif assessment.ventilation_posture == "brief_cautious":
            recommendations.append(
                RecommendationItem(
                    title="Keep Windows Mostly Closed & Limit Brief Airing",
                    description=(
                        "Keep windows mostly closed and avoid relying on fixed times of day or clear-sky appearance. "
                        "If brief airing (about 10–15 minutes) is necessary to refresh stale indoor air, keep it away from traffic "
                        "and combustion sources—clear skies do not prove invisible gases like ozone are absent."
                    ),
                    priority=PriorityLevel.MEDIUM,
                    reason="Brief cautious airing avoids stagnant indoor air while limiting outdoor particulate and gas intrusion.",
                    expected_benefit="Balances brief indoor air exchange against outdoor pollution intrusion without assuming fixed time-of-day safety.",
                )
            )
        else:
            recommendations.append(
                RecommendationItem(
                    title="Cross-Ventilate Living Spaces With Local Awareness",
                    description=(
                        "Open opposite windows for 15–30 minutes to refresh indoor air while detected regional risk is lower, "
                        "away from idling traffic and local smoke (model estimates can miss brief street-level spikes)."
                    ),
                    priority=PriorityLevel.LOW,
                    reason="Assessed regional model indicators show lower detected risk, though brief street-level spikes may go undetected.",
                    expected_benefit="Clears indoor cooking fumes and CO₂ buildup naturally while maintaining local traffic/smoke awareness.",
                )
            )

        # 3. Commute & sustainable alternative recommendation
        commute_label = profile.commute_method.value.replace("_", " ")
        if assessment.mask_recommended:
            mask_commute_note = (
                "during elevated particulate or unverified composite risk, wear a well-fitted N95/KN95 mask outdoors for particulate filtration "
                "(masks do not protect against gaseous ozone or gases and do not eliminate 100% of exposure)."
            )
            commute_description = (
                f"Current commute mode is {commute_label}. Enclosed metro/bus transit or carpooling reduces corridor inhalation; {mask_commute_note}"
            )
        elif assessment.signal_attribution in (
            PollutantSignalAttribution.OZONE_SIGNAL_DETECTED,
            PollutantSignalAttribution.OTHER_GAS_SIGNAL_DETECTED,
            PollutantSignalAttribution.MIXED_POLLUTANT_SIGNALS,
        ) and risk in (
            RiskLevel.SENSITIVE_CAUTION,
            RiskLevel.HIGH,
            RiskLevel.VERY_HIGH,
            RiskLevel.HAZARDOUS,
        ):
            commute_description = (
                f"Current commute mode is {commute_label}. Standard N95/KN95 masks filter particles, not ozone or gases; "
                "favor enclosed low-exposure transit or shorter lower-exertion routes when gas signals are elevated."
            )
        else:
            commute_description = (
                f"Current commute mode is {commute_label}. Combine errands, favor metro/bus, walking/cycling on low-traffic side streets, "
                "or carpooling to reduce local NO₂ and particulate emissions."
            )
        if assessment.signal_attribution == PollutantSignalAttribution.UNATTRIBUTED_COMPOSITE_AQI:
            commute_reason = "Elevated composite AQI does not identify the driving pollutant; reducing roadside traffic exposure protects against unattributed particulates or gases."
        else:
            commute_reason = (
                f"Road traffic raises roadside PM2.5 and NO₂"
                + (f" (current NO₂: {no2} μg/m³)." if no2 is not None else ".")
            )
        recommendations.append(
            RecommendationItem(
                title="Choose Low-Exposure & Low-Emission Commute Habits",
                description=commute_description,
                priority=PriorityLevel.HIGH if assessment.mask_recommended else PriorityLevel.MEDIUM,
                reason=commute_reason,
                expected_benefit="Lowers both personal corridor exposure and neighborhood tailpipe emissions.",
            )
        )

        # Action lists
        indoor_actions: list[str] = []
        if profile.has_air_purifier:
            indoor_actions.append(
                "Run your air purifier in bedrooms and main living areas with doors closed; true-HEPA media captures particulates (not gaseous ozone/NO₂), and no filter removes 100% of exposure."
            )
        else:
            indoor_actions.append(
                "Avoid indoor smoke sources (incense, candles, tobacco, unvented cooking) and use exhaust fans while cooking."
            )
        indoor_actions.append(
            "Use damp cloths and mops for cleaning so settled particulate dust is not kicked back into indoor air."
        )
        if assessment.ventilation_posture == "open_with_local_awareness":
            indoor_actions.append("Cross-ventilate away from idling traffic and local smoke sources while detected regional risk stays lower.")
        elif assessment.ventilation_posture == "keep_closed":
            indoor_actions.append(
                "Keep exterior windows closed and seal large door/window gaps while outdoor pollution remains elevated."
            )
        else:
            indoor_actions.append(
                "Keep windows mostly closed; if brief airing (10–15 minutes) is needed, keep it away from traffic and note invisible gases like ozone cannot be detected visually."
            )

        outdoor_actions: list[str] = []
        if assessment.outdoor_play_posture in ("avoid_prolonged", "stay_indoors"):
            outdoor_actions.append(
                "Postpone vigorous outdoor sports and children's playground sessions until readings improve."
            )
        elif assessment.outdoor_play_posture == "limit_intense":
            outdoor_actions.append(
                "Keep outdoor sessions brief and moderate-paced; avoid busy intersections and construction dust."
            )
        elif assessment.outdoor_play_posture == "exercise_caution_unknown":
            outdoor_actions.append(
                "Available partial telemetry cannot verify overall AQI risk; keep strenuous outdoor exertion moderate and avoid heavy traffic corridors."
            )
        else:
            outdoor_actions.append(
                "Lower detected regional risk supports usual outdoor walks and play; prefer green corridors away from heavy traffic and stop if smoke or irritation occurs."
            )

        if assessment.mask_recommended:
            outdoor_actions.append(
                "Wear a snug, well-fitted N95/KN95/FFP2 mask for unavoidable outdoor particulate exposure (note: particulate masks do not filter gaseous ozone/NO₂ and do not guarantee zero exposure)."
            )
        elif assessment.signal_attribution in (
            PollutantSignalAttribution.OZONE_SIGNAL_DETECTED,
            PollutantSignalAttribution.OTHER_GAS_SIGNAL_DETECTED,
            PollutantSignalAttribution.MIXED_POLLUTANT_SIGNALS,
        ) and risk in (
            RiskLevel.SENSITIVE_CAUTION,
            RiskLevel.HIGH,
            RiskLevel.VERY_HIGH,
            RiskLevel.HAZARDOUS,
        ):
            outdoor_actions.append(
                "Standard N95/KN95 masks filter particles rather than ozone or gaseous pollutants; minimize intense outdoor exertion while gas signals are elevated."
            )
        if assessment.forecast_summary.get("best_time"):
            forecast_metric_label = (
                "US AQI"
                if assessment.forecast_summary.get("best_us_aqi") is not None
                else "PM2.5"
            )
            outdoor_actions.append(
                f"Forecast check: lowest upcoming modeled {forecast_metric_label} hour is around {assessment.forecast_summary['best_time']} (ozone forecast coverage excluded; do not treat as an ozone-safe ventilation window)."
            )

        sustainable_alternatives = [
            "Prefer metro, bus, or carpooling over single-occupant car or idling two-wheeler trips to cut urban PM2.5 and NO₂.",
            "Bundle errands into a single trip and switch off vehicle engines at long red lights.",
            "Avoid burning dry leaves, household waste, or biomass; report local open burning where municipal channels exist.",
        ]

        reasoning_parts = [
            f"Evaluated {loc} telemetry ({air_quality.data_status.value}, {air_quality.telemetry_kind.value}) independently across available scales without mixing US AQI, European AQI, and Indian CPCB AQI.",
            f"Household context: {profile.household_size} member(s), {profile.children_count} child(ren), {profile.elderly_count} older adult(s), sensitivity '{profile.sensitivity_level.value}', commute '{commute_label}', air purifier={'yes' if profile.has_air_purifier else 'no'}.",
        ]
        if assessment.high_exposure_activities:
            reasoning_parts.append(
                "Identified higher-exposure routines: " + "; ".join(assessment.high_exposure_activities) + "."
            )
        if assessment.is_stale:
            reasoning_parts.append(f"Staleness flagged: {assessment.stale_reason}")
        if not assessment.air_quality_available:
            reasoning_parts.append("No environmental readings were invented during telemetry unavailability.")

        return AssistantStructuredResponse(
            summary=summary,
            current_conditions=assessment.current_conditions,
            recommendations=recommendations,
            indoor_actions=indoor_actions,
            outdoor_actions=outdoor_actions,
            sustainable_alternatives=sustainable_alternatives,
            reasoning=" ".join(reasoning_parts),
            estimated_environmental_impact=(
                "Replacing 2 short urban car/two-wheeler trips per week with metro, bus, carpooling, or walking when outdoor conditions permit "
                "helps reduce neighborhood tailpipe NO₂ and fine particulate emissions, especially during stagnant winter air."
            ),
            limitations=assessment.limitations,
            data_timestamp=assessment.data_timestamp,
            response_source=ResponseSourceMode.RULE_BASED_FALLBACK,
            is_ai_generated=False,
            model_used=None,
            primary_model=primary_model,
            model_fallback_used=False,
            attempted_models=list(attempted_models or []),
            fallback_reason=fallback_reason,
        )
