"""Open-Meteo Air Quality API client with CPCB AQI, coalescing, 429 backoff, and stale warnings."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from email.utils import parsedate_to_datetime
import logging
import math
import random
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import httpx
from pydantic import ValidationError

from app.core.config import Settings
from app.schemas.air_quality import (
    AirQualityOverviewResponse,
    DataStatus,
    HourlyTrendPoint,
    IndianAQISummary,
    LocationOption,
    PollutantReading,
    ValueKind,
)
from app.services.cache import AsyncRequestCoalescer, TTLCache
from app.services.cpcb_aqi import compute_cpcb_aqi_from_hourly

logger = logging.getLogger(__name__)

_HOURLY_SERIES_KEYS: tuple[str, ...] = (
    "time",
    "pm2_5",
    "pm10",
    "nitrogen_dioxide",
    "ozone",
    "carbon_monoxide",
    "sulphur_dioxide",
    "us_aqi",
)

POLLUTANT_SPECS: list[dict[str, Any]] = [
    {
        "key": "pm2_5",
        "label": "Fine Particulate Matter",
        "formula": "PM2.5",
        "default_unit": "μg/m³",
        "guideline_24h": 15.0,
        "description": "Inhalable fine particles that penetrate deep into lungs during winter smog.",
    },
    {
        "key": "pm10",
        "label": "Coarse Particulate Matter",
        "formula": "PM10",
        "default_unit": "μg/m³",
        "guideline_24h": 45.0,
        "description": "Dust, smoke, and road particulates irritating airways.",
    },
    {
        "key": "nitrogen_dioxide",
        "label": "Nitrogen Dioxide",
        "formula": "NO₂",
        "default_unit": "μg/m³",
        "guideline_24h": 25.0,
        "description": "Traffic and combustion gas linked to respiratory inflammation.",
    },
    {
        "key": "ozone",
        "label": "Ground-Level Ozone",
        "formula": "O₃",
        "default_unit": "μg/m³",
        "guideline_24h": 100.0,
        "description": "Photochemical oxidant that triggers asthma and throat irritation.",
    },
    {
        "key": "sulphur_dioxide",
        "label": "Sulphur Dioxide",
        "formula": "SO₂",
        "default_unit": "μg/m³",
        "guideline_24h": 40.0,
        "description": "Fossil-fuel and industrial emission gas affecting sensitive airways.",
    },
    {
        "key": "carbon_monoxide",
        "label": "Carbon Monoxide",
        "formula": "CO",
        "default_unit": "μg/m³",
        "guideline_24h": 4000.0,
        "description": "Colorless combustion gas elevated near dense traffic and heating.",
    },
]


@dataclass(frozen=True)
class RateLimitState:
    """Negative-cache metadata stored when Open-Meteo returns HTTP 429."""

    retry_after_seconds: int
    reason: str


class OpenMeteoUpstreamError(Exception):
    """Structured error raised when Open-Meteo fetch fails after bounded retries."""

    def __init__(
        self,
        message: str,
        *,
        rate_limited: bool = False,
        retry_after_seconds: int | None = None,
        error_code: str = "upstream_unavailable",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.rate_limited = rate_limited
        self.retry_after_seconds = retry_after_seconds
        self.error_code = error_code


def parse_retry_after_seconds(header_value: str | None) -> int | None:
    """Parse HTTP Retry-After header (seconds or HTTP-date) into bounded integer seconds."""
    if not header_value:
        return None
    cleaned = header_value.strip()
    if not cleaned:
        return None
    try:
        numeric = float(cleaned)
        if math.isfinite(numeric):
            return max(1, min(3600, math.ceil(numeric)))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(cleaned)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = (target.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
        return max(1, min(3600, math.ceil(delta)))
    except (TypeError, ValueError):
        return None


def round_aqi_value(value: float | int | None) -> int | None:
    """Round a finite, non-negative AQI value half-up to an integer.

    Uses ``int(math.floor(value + 0.5))`` so backend classification, risk
    mapping, and fallback text match JavaScript ``Math.round()`` on every
    category boundary while keeping ingested two-decimal floats intact.
    Returns ``None`` for ``None``, booleans, non-finite values, or negatives.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return int(math.floor(numeric + 0.5))


def classify_us_aqi(us_aqi: float | None) -> str:
    """Map US AQI numeric value to standard EPA category label."""
    rounded = round_aqi_value(us_aqi)
    if rounded is None:
        return "Unavailable"
    if rounded <= 50:
        return "Good"
    if rounded <= 100:
        return "Moderate"
    if rounded <= 150:
        return "Unhealthy for Sensitive Groups"
    if rounded <= 200:
        return "Unhealthy"
    if rounded <= 300:
        return "Very Unhealthy"
    return "Hazardous"


def _to_float_or_none(value: Any) -> float | None:
    """Convert a provider reading to a finite, non-negative number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return round(parsed, 2)


def _build_unavailable_response(
    location: LocationOption,
    error_detail: str,
    *,
    rate_limited: bool = False,
    retry_after_seconds: int | None = None,
    error_code: str = "upstream_unavailable",
) -> AirQualityOverviewResponse:
    """Return an explicit unavailable response without fabricating any readings."""
    pollutants = [
        PollutantReading(
            key=spec["key"],
            label=spec["label"],
            formula=spec["formula"],
            value=None,
            unit=spec["default_unit"],
            status=DataStatus.UNAVAILABLE,
            value_kind=ValueKind.ESTIMATED,
            guideline_24h=spec["guideline_24h"],
            description=spec["description"],
        )
        for spec in POLLUTANT_SPECS
    ]
    return AirQualityOverviewResponse(
        location=location,
        data_status=DataStatus.UNAVAILABLE,
        telemetry_kind=ValueKind.ESTIMATED,
        observation_time=None,
        fetched_at=None,
        cached_at=None,
        cache_expires_at=None,
        is_stale=False,
        api_warning=error_detail,
        rate_limited=rate_limited,
        retry_after_seconds=retry_after_seconds,
        error_code=error_code,
        us_aqi=None,
        european_aqi=None,
        aqi_category="Unavailable",
        indian_aqi=IndianAQISummary(
            status=DataStatus.UNAVAILABLE,
            unavailable_reason="Indian CPCB AQI unavailable because Open-Meteo telemetry could not be retrieved.",
        ),
        pollutants=pollutants,
        hourly_trend=[],
        error_detail=error_detail,
    )


def resolve_observation_tzinfo(
    *,
    location_timezone: str | None = None,
    payload_timezone: str | None = None,
    utc_offset_seconds: Any = None,
) -> tzinfo | None:
    """Resolve tzinfo from Open-Meteo payload metadata or configured IANA timezone."""
    for candidate in (payload_timezone,):
        if isinstance(candidate, str):
            cleaned = candidate.strip()
            if cleaned and cleaned.lower() != "auto":
                try:
                    return ZoneInfo(cleaned)
                except (ZoneInfoNotFoundError, ValueError):
                    pass

    if (
        utc_offset_seconds is not None
        and not isinstance(utc_offset_seconds, bool)
        and isinstance(utc_offset_seconds, (int, float))
        and math.isfinite(utc_offset_seconds)
    ):
        offset_float = float(utc_offset_seconds)
        if -86400.0 < offset_float < 86400.0:
            try:
                delta = timedelta(seconds=offset_float)
                if -timedelta(hours=24) < delta < timedelta(hours=24):
                    return timezone(delta)
            except (OverflowError, ValueError):
                logger.warning("Failed to construct timezone from Open-Meteo utc_offset_seconds")
        else:
            logger.warning("Ignoring out-of-range Open-Meteo utc_offset_seconds")

    if isinstance(location_timezone, str):
        cleaned = location_timezone.strip()
        if cleaned and cleaned.lower() != "auto":
            try:
                return ZoneInfo(cleaned)
            except (ZoneInfoNotFoundError, ValueError):
                return None

    return None


# Small clock-skew tolerance for observation timestamps slightly ahead of reference time.
DEFAULT_OBSERVATION_FUTURE_TOLERANCE_MINUTES: int = 5


def _resolve_naive_local_datetime(
    naive_dt: datetime,
    tz: tzinfo,
) -> tuple[datetime | None, str | None]:
    """Convert naive local datetime to UTC, rejecting ambiguous or nonexistent DST times."""
    dt0 = naive_dt.replace(tzinfo=tz, fold=0)
    dt1 = naive_dt.replace(tzinfo=tz, fold=1)
    utc0 = dt0.astimezone(timezone.utc)
    utc1 = dt1.astimezone(timezone.utc)

    # Nonexistent local time (DST spring-forward gap): round-trip shifts wall-clock time.
    if (
        utc0.astimezone(tz).replace(tzinfo=None) != naive_dt
        or utc1.astimezone(tz).replace(tzinfo=None) != naive_dt
    ):
        return None, "nonexistent"

    # Ambiguous local time (DST fall-back fold): fold=0 and fold=1 map to distinct UTC instants.
    if utc0 != utc1:
        return None, "ambiguous"

    return utc0, None


def parse_open_meteo_timestamp(
    value: Any,
    default_tz: tzinfo | None = None,
) -> datetime | None:
    """Parse an ISO timestamp to UTC datetime using default_tz for naive values."""
    if value is None or isinstance(value, bool):
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if cleaned.endswith(("Z", "z")):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc)
    if default_tz is None:
        return None
    resolved, _ = _resolve_naive_local_datetime(parsed, default_tz)
    return resolved


def evaluate_observation_staleness(
    *,
    observation_time: str | None,
    reference_time: datetime,
    stale_minutes: int,
    default_tz: tzinfo | None = None,
    future_tolerance_minutes: int = DEFAULT_OBSERVATION_FUTURE_TOLERANCE_MINUTES,
) -> tuple[bool, str | None]:
    """Evaluate whether an observation timestamp is stale, implausibly future, missing, or unresolvable."""
    if not observation_time or not str(observation_time).strip():
        return (
            True,
            "Observation timestamp is missing; current freshness cannot be verified.",
        )

    cleaned = str(observation_time).strip()
    normalized = f"{cleaned[:-1]}+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return (
            True,
            f"Observation timestamp ({observation_time}) is invalid; freshness cannot be verified.",
        )

    if parsed.tzinfo is None:
        if default_tz is None:
            return (
                True,
                f"Observation timestamp ({observation_time}) lacks a resolvable timezone; freshness cannot be verified.",
            )
        obs_utc, dst_issue = _resolve_naive_local_datetime(parsed, default_tz)
        if obs_utc is None:
            return (
                True,
                f"Observation timestamp ({observation_time}) is {dst_issue} in local timezone; freshness cannot be verified.",
            )
    else:
        obs_utc = parsed.astimezone(timezone.utc)

    ref_utc = (
        reference_time.replace(tzinfo=timezone.utc)
        if reference_time.tzinfo is None
        else reference_time.astimezone(timezone.utc)
    )
    age_minutes = (ref_utc - obs_utc).total_seconds() / 60.0
    tolerance = max(0, future_tolerance_minutes)
    if age_minutes < -tolerance:
        return (
            True,
            f"Observation timestamp ({observation_time}) is {int(math.ceil(-age_minutes))} minutes "
            f"in the future (tolerance: {tolerance} min); freshness cannot be verified.",
        )

    threshold = max(1, stale_minutes)
    if age_minutes > threshold:
        return (
            True,
            f"Observation timestamp ({observation_time}) is {int(age_minutes)} minutes old "
            f"(threshold: {threshold} min).",
        )
    return False, None


def _find_past_slice_end(
    times: list[Any],
    observation_time: str | None,
    default_tz: tzinfo | None = None,
) -> int:
    """Return contiguous historical/current prefix length where hourly slots <= observation_time.

    Validates observation_time first; returns 0 if it is missing, invalid, ambiguous,
    nonexistent, or timezone-unresolvable. Iterates hourly timestamps in strictly
    increasing chronological order and stops at the first unresolvable, duplicate,
    out-of-order, or future slot, preserving all valid preceding entries.
    """
    if not times or not observation_time:
        return 0

    obs_dt = parse_open_meteo_timestamp(observation_time, default_tz=default_tz)
    if obs_dt is None:
        return 0

    end_idx = 0
    prev_ts_dt: datetime | None = None
    for idx, ts in enumerate(times):
        ts_dt = parse_open_meteo_timestamp(ts, default_tz=default_tz)
        if ts_dt is None:
            break
        if prev_ts_dt is not None and ts_dt <= prev_ts_dt:
            break
        if ts_dt <= obs_dt:
            end_idx = idx + 1
            prev_ts_dt = ts_dt
        else:
            break
    return end_idx


_UG_M3_CANONICAL = "μg/m³"
_CO_24H_WINDOW_HOURS = 24
_CO_24H_MIN_VALID_HOURS = 16
_O3_ROLLING_WINDOW_HOURS = 8
_O3_WINDOW_MIN_VALID_HOURS = 6
_O3_TRAILING_PERIOD_HOURS = 24
_O3_MIN_VALID_WINDOWS = 18


def _parse_finite_non_negative_float(raw_val: Any) -> float | None:
    """Convert raw numeric observation to finite, non-negative float without rounding."""
    if raw_val is None or isinstance(raw_val, bool):
        return None
    try:
        numeric = float(raw_val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return numeric


def compute_trailing_24h_average(
    series: list[Any] | None,
    past_slice_end: int,
    *,
    window_hours: int = _CO_24H_WINDOW_HOURS,
    min_valid_hours: int = _CO_24H_MIN_VALID_HOURS,
) -> tuple[float, int, int] | None:
    """Compute a trailing 24-hour arithmetic mean in μg/m³ up to past_slice_end without forecast hours."""
    if not series or past_slice_end <= 0:
        return None
    start_idx = max(0, past_slice_end - window_hours)
    valid_vals: list[float] = []
    for raw_val in series[start_idx:past_slice_end]:
        numeric = _parse_finite_non_negative_float(raw_val)
        if numeric is not None:
            valid_vals.append(numeric)
    if len(valid_vals) < min_valid_hours:
        return None
    return round(sum(valid_vals) / len(valid_vals), 2), len(valid_vals), window_hours


def compute_trailing_24h_rolling_8h_max(
    times: list[Any],
    series: list[Any] | None,
    past_slice_end: int,
    *,
    observation_time: str | None,
    default_tz: tzinfo | None = None,
    period_hours: int = _O3_TRAILING_PERIOD_HOURS,
    window_hours: int = _O3_ROLLING_WINDOW_HOURS,
    min_valid_hours: int = _O3_WINDOW_MIN_VALID_HOURS,
    min_valid_windows: int = _O3_MIN_VALID_WINDOWS,
) -> tuple[float, int, int] | None:
    """Compute trailing-24h peak of hourly-aligned rolling 8-hour ozone means in μg/m³."""
    if not times or not series or not observation_time or past_slice_end <= 0:
        return None

    obs_dt = parse_open_meteo_timestamp(observation_time, default_tz=default_tz)
    if obs_dt is None:
        return None

    limit = min(past_slice_end, len(times), len(series))
    parsed_points: list[tuple[datetime, float | None]] = []
    prev_dt: datetime | None = None
    for idx in range(limit):
        ts_dt = parse_open_meteo_timestamp(times[idx], default_tz=default_tz)
        if ts_dt is None or (prev_dt is not None and ts_dt <= prev_dt) or ts_dt > obs_dt:
            break
        prev_dt = ts_dt
        parsed_points.append((ts_dt, _parse_finite_non_negative_float(series[idx])))

    if not parsed_points:
        return None

    period_start = obs_dt - timedelta(hours=period_hours)
    eligible_endpoints = [
        pt_dt for pt_dt, _ in parsed_points if period_start < pt_dt <= obs_dt
    ]
    if not eligible_endpoints:
        return None

    anchor_dt = eligible_endpoints[-1]
    window_means: list[float] = []
    for end_dt in eligible_endpoints:
        anchor_delta = int((anchor_dt - end_dt).total_seconds())
        if anchor_delta < 0 or anchor_delta >= period_hours * 3600 or anchor_delta % 3600 != 0:
            continue

        slot_values: dict[int, float] = {}
        for pt_dt, pt_val in parsed_points:
            if pt_val is None:
                continue
            delta_sec = int((end_dt - pt_dt).total_seconds())
            if 0 <= delta_sec < window_hours * 3600 and delta_sec % 3600 == 0:
                slot_values[delta_sec // 3600] = pt_val

        if len(slot_values) >= min_valid_hours:
            window_means.append(sum(slot_values.values()) / len(slot_values))

    if len(window_means) < min_valid_windows:
        return None

    return round(max(window_means), 2), len(window_means), period_hours


def _normalize_micrograms_per_cubic_meter(raw_unit: Any) -> str | None:
    """Normalize equivalent μg/m³ unit strings; return None for unknown or incompatible units."""
    if not isinstance(raw_unit, str):
        return None
    normalized = (
        raw_unit.strip()
        .lower()
        .replace("\u00b5", "u")
        .replace("\u03bc", "u")
        .replace("\u00b3", "3")
    )
    if normalized == "ug/m3":
        return _UG_M3_CANONICAL
    return None


def _is_hourly_unit_eligible_for_cpcb(
    pollutant_key: str,
    hourly_units: dict[str, Any] | None,
    has_hourly_values: bool,
) -> bool:
    """Verify hourly pollutant unit compatibility without falling back to current_units.

    CO requires explicit hourly_units confirmation of μg/m³ before CPCB's * 0.001 conversion runs.
    """
    if hourly_units is None:
        if pollutant_key == "carbon_monoxide":
            if has_hourly_values:
                logger.warning(
                    "Excluding hourly %s from CPCB calculation: 'hourly_units' missing so μg/m³ cannot be confirmed",
                    pollutant_key,
                )
            return False
        return True

    raw_unit = hourly_units.get(pollutant_key)
    if _normalize_micrograms_per_cubic_meter(raw_unit) == _UG_M3_CANONICAL:
        return True

    if has_hourly_values or raw_unit is not None:
        logger.warning(
            "Excluding hourly %s from CPCB calculation due to incompatible or unknown unit: %r",
            pollutant_key,
            raw_unit,
        )
    return False


def _validate_open_meteo_sections(
    payload: Any,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Validate Open-Meteo payload root and top-level sections before indexing."""
    if not isinstance(payload, dict):
        logger.warning(
            "Open-Meteo air-quality payload has non-object root (%s)",
            type(payload).__name__,
        )
        raise OpenMeteoUpstreamError(
            "Air-quality data is temporarily unavailable due to an invalid provider response.",
            error_code="invalid_upstream_payload",
        )

    if payload.get("error") is True:
        logger.warning("Open-Meteo air-quality payload reported an upstream error object")
        raise OpenMeteoUpstreamError(
            "Air-quality data is temporarily unavailable due to an invalid provider response.",
            error_code="invalid_upstream_payload",
        )

    raw_current = payload.get("current")
    if raw_current is not None and not isinstance(raw_current, dict):
        logger.warning(
            "Open-Meteo air-quality 'current' section is not an object (%s)",
            type(raw_current).__name__,
        )
        raise OpenMeteoUpstreamError(
            "Air-quality data is temporarily unavailable due to an invalid provider response.",
            error_code="invalid_upstream_payload",
        )

    raw_units = payload.get("current_units")
    if raw_units is not None and not isinstance(raw_units, dict):
        logger.warning(
            "Open-Meteo air-quality 'current_units' section is not an object (%s)",
            type(raw_units).__name__,
        )
        raise OpenMeteoUpstreamError(
            "Air-quality data is temporarily unavailable due to an invalid provider response.",
            error_code="invalid_upstream_payload",
        )

    raw_hourly = payload.get("hourly")
    if raw_hourly is not None and not isinstance(raw_hourly, dict):
        logger.warning(
            "Open-Meteo air-quality 'hourly' section is not an object (%s)",
            type(raw_hourly).__name__,
        )
        raise OpenMeteoUpstreamError(
            "Air-quality data is temporarily unavailable due to an invalid provider response.",
            error_code="invalid_upstream_payload",
        )

    raw_hourly_units = payload.get("hourly_units")
    if raw_hourly_units is not None and not isinstance(raw_hourly_units, dict):
        logger.warning(
            "Open-Meteo air-quality 'hourly_units' section is not an object (%s)",
            type(raw_hourly_units).__name__,
        )
        raise OpenMeteoUpstreamError(
            "Air-quality data is temporarily unavailable due to an invalid provider response.",
            error_code="invalid_upstream_payload",
        )

    hourly = raw_hourly if raw_hourly is not None else {}
    for field_name in _HOURLY_SERIES_KEYS:
        series = hourly.get(field_name)
        if series is not None and not isinstance(series, list):
            logger.warning(
                "Open-Meteo air-quality hourly['%s'] is not a list (%s)",
                field_name,
                type(series).__name__,
            )
            raise OpenMeteoUpstreamError(
                "Air-quality data is temporarily unavailable due to an invalid provider response.",
                error_code="invalid_upstream_payload",
            )

    return (
        raw_current if raw_current is not None else {},
        raw_units if raw_units is not None else {},
        hourly,
        raw_hourly_units if isinstance(raw_hourly_units, dict) else None,
    )


def _parse_open_meteo_payload(
    payload: dict[str, Any],
    location: LocationOption,
    fetched_at: datetime,
    observation_stale_minutes: int = 180,
) -> AirQualityOverviewResponse:
    """Transform Open-Meteo JSON into AirWise overview response with CPCB AQI."""
    current, current_units, hourly, hourly_units = _validate_open_meteo_sections(payload)

    payload_timezone = payload.get("timezone")
    raw_utc_offset = payload.get("utc_offset_seconds")
    resolved_utc_offset: int | float | None = None
    if (
        raw_utc_offset is not None
        and not isinstance(raw_utc_offset, bool)
        and isinstance(raw_utc_offset, (int, float))
        and math.isfinite(raw_utc_offset)
    ):
        offset_float = float(raw_utc_offset)
        if -86400.0 < offset_float < 86400.0:
            resolved_utc_offset = raw_utc_offset
        else:
            logger.warning("Ignoring out-of-range Open-Meteo utc_offset_seconds")
    resolved_tz = resolve_observation_tzinfo(
        location_timezone=location.timezone,
        payload_timezone=payload_timezone if isinstance(payload_timezone, str) else None,
        utc_offset_seconds=resolved_utc_offset,
    )

    raw_obs_time = current.get("time")
    if raw_obs_time is not None and not isinstance(raw_obs_time, str):
        logger.warning(
            "Open-Meteo air-quality current['time'] has unexpected type (%s)",
            type(raw_obs_time).__name__,
        )
    observation_time = (
        raw_obs_time.strip()
        if isinstance(raw_obs_time, str) and raw_obs_time.strip()
        else None
    )
    us_aqi = _to_float_or_none(current.get("us_aqi"))
    european_aqi = _to_float_or_none(current.get("european_aqi"))

    raw_times = hourly.get("time") or []
    times = [ts if isinstance(ts, str) else "" for ts in raw_times]
    past_slice_end = _find_past_slice_end(
        times, observation_time, default_tz=resolved_tz
    )

    hourly_series: dict[str, list[float | None]] = {}
    for key in (
        "pm2_5",
        "pm10",
        "nitrogen_dioxide",
        "ozone",
        "carbon_monoxide",
        "sulphur_dioxide",
    ):
        raw_series = hourly.get(key) or []
        if not _is_hourly_unit_eligible_for_cpcb(
            key,
            hourly_units=hourly_units,
            has_hourly_values=len(raw_series) > 0,
        ):
            continue
        hourly_series[key] = [
            _to_float_or_none(raw_series[idx]) if idx < len(raw_series) else None
            for idx in range(len(times))
        ]

    indian_aqi = compute_cpcb_aqi_from_hourly(
        hourly_series=hourly_series,
        past_slice_end=past_slice_end,
        data_status=DataStatus.LIVE,
        value_kind=ValueKind.ESTIMATED,
    )
    if indian_aqi.aqi is None and times and past_slice_end == 0:
        reason = (
            "Indian CPCB AQI unavailable: observation timestamp is missing or ambiguous, "
            "so historical averaging windows cannot be isolated from forecast hours."
            if not observation_time
            or parse_open_meteo_timestamp(observation_time, default_tz=resolved_tz) is None
            else "Indian CPCB AQI unavailable: no historical or current hourly measurements exist at or before the observation timestamp."
        )
        indian_aqi = indian_aqi.model_copy(update={"unavailable_reason": reason})
    sub_index_map = {item.pollutant_key: item for item in indian_aqi.sub_indices}
    co_trailing_24h = compute_trailing_24h_average(
        hourly_series.get("carbon_monoxide"),
        past_slice_end=past_slice_end,
    )
    o3_rolling_peak = compute_trailing_24h_rolling_8h_max(
        times,
        hourly_series.get("ozone"),
        past_slice_end=past_slice_end,
        observation_time=observation_time,
        default_tz=resolved_tz,
    )
    o3_unit_provenance = (
        ("hourly_units_verified" if hourly_units is not None else "hourly_units_absent_assumed_ug_m3")
        if o3_rolling_peak is not None
        else None
    )

    pollutants: list[PollutantReading] = []
    for spec in POLLUTANT_SPECS:
        key = spec["key"]
        val = _to_float_or_none(current.get(key))
        sub = sub_index_map.get(key)
        raw_unit = current_units.get(key)
        normalized_unit = _normalize_micrograms_per_cubic_meter(raw_unit)
        if normalized_unit is not None:
            unit = normalized_unit
        elif isinstance(raw_unit, str) and raw_unit.strip():
            if val is not None:
                logger.warning(
                    "Excluding current %s reading due to incompatible or unknown unit: %r",
                    key,
                    raw_unit,
                )
            val = None
            unit = raw_unit.strip()
        else:
            unit = spec["default_unit"]
        co_24h = co_trailing_24h if key == "carbon_monoxide" else None
        o3_peak = o3_rolling_peak if key == "ozone" else None
        o3_prov = o3_unit_provenance if key == "ozone" else None
        pollutants.append(
            PollutantReading(
                key=key,
                label=spec["label"],
                formula=spec["formula"],
                value=val,
                unit=unit,
                status=DataStatus.LIVE if val is not None else DataStatus.UNAVAILABLE,
                value_kind=ValueKind.ESTIMATED,
                guideline_24h=spec["guideline_24h"],
                description=spec["description"],
                cpcb_sub_index=sub.sub_index if sub else None,
                cpcb_category=sub.category if sub else None,
                cpcb_avg_value=sub.concentration if sub else None,
                cpcb_avg_unit=sub.unit if sub else None,
                cpcb_averaging_period=sub.averaging_period if sub else None,
                cpcb_valid_hours=sub.valid_hours if sub else None,
                cpcb_required_hours=sub.required_hours if sub else None,
                trailing_24h_avg_value=co_24h[0] if co_24h is not None else None,
                trailing_24h_avg_unit=_UG_M3_CANONICAL if co_24h is not None else None,
                trailing_24h_averaging_period="24-hr trailing average" if co_24h is not None else None,
                trailing_24h_valid_hours=co_24h[1] if co_24h is not None else None,
                trailing_24h_required_hours=co_24h[2] if co_24h is not None else None,
                rolling_8h_max_24h_value=o3_peak[0] if o3_peak is not None else None,
                rolling_8h_max_24h_unit=_UG_M3_CANONICAL if o3_peak is not None else None,
                rolling_8h_max_24h_unit_provenance=o3_prov,
                rolling_8h_max_24h_period=(
                    "24-hr trailing peak of 8-hr rolling averages"
                    if o3_peak is not None
                    else None
                ),
                rolling_8h_max_24h_valid_windows=o3_peak[1] if o3_peak is not None else None,
                rolling_8h_max_24h_required_windows=o3_peak[2] if o3_peak is not None else None,
            )
        )

    hourly_aqi = hourly.get("us_aqi") or []
    hourly_pm25 = hourly_series.get("pm2_5") or []
    hourly_pm10 = hourly_series.get("pm10") or []

    chart_start = max(0, past_slice_end - 18) if times else 0
    chart_end = min(len(times), chart_start + 24)
    if chart_end - chart_start < 24 and len(times) > chart_end - chart_start:
        chart_start = max(0, len(times) - 24)
        chart_end = len(times)

    obs_cmp = parse_open_meteo_timestamp(observation_time, default_tz=resolved_tz)
    hourly_trend: list[HourlyTrendPoint] = []
    for idx in range(chart_start, chart_end):
        ts = times[idx]
        ts_cmp = parse_open_meteo_timestamp(ts, default_tz=resolved_tz)
        if ts_cmp is None:
            continue
        kind = (
            ValueKind.FORECAST
            if obs_cmp is not None and ts_cmp > obs_cmp
            else ValueKind.ESTIMATED
        )
        hourly_trend.append(
            HourlyTrendPoint(
                time=ts,
                us_aqi=_to_float_or_none(hourly_aqi[idx]) if idx < len(hourly_aqi) else None,
                pm2_5=hourly_pm25[idx] if idx < len(hourly_pm25) else None,
                pm10=hourly_pm10[idx] if idx < len(hourly_pm10) else None,
                value_kind=kind,
            )
        )

    any_live = (
        us_aqi is not None
        or european_aqi is not None
        or any(p.value is not None for p in pollutants)
    )
    if not any_live:
        pollutants = [
            p.model_copy(
                update={
                    "cpcb_sub_index": None,
                    "cpcb_category": None,
                    "cpcb_avg_value": None,
                    "cpcb_avg_unit": None,
                    "cpcb_averaging_period": None,
                    "cpcb_valid_hours": None,
                    "cpcb_required_hours": None,
                    "trailing_24h_avg_value": None,
                    "trailing_24h_avg_unit": None,
                    "trailing_24h_averaging_period": None,
                    "trailing_24h_valid_hours": None,
                    "trailing_24h_required_hours": None,
                    "rolling_8h_max_24h_value": None,
                    "rolling_8h_max_24h_unit": None,
                    "rolling_8h_max_24h_unit_provenance": None,
                    "rolling_8h_max_24h_period": None,
                    "rolling_8h_max_24h_valid_windows": None,
                    "rolling_8h_max_24h_required_windows": None,
                }
            )
            for p in pollutants
        ]
    overall_status = DataStatus.LIVE if any_live else DataStatus.UNAVAILABLE
    if any_live:
        obs_is_stale, obs_stale_reason = evaluate_observation_staleness(
            observation_time=observation_time,
            reference_time=fetched_at,
            stale_minutes=observation_stale_minutes,
            default_tz=resolved_tz,
        )
    else:
        obs_is_stale, obs_stale_reason = False, None

    try:
        response = AirQualityOverviewResponse(
            location=location,
            data_status=overall_status,
            telemetry_kind=ValueKind.ESTIMATED,
            observation_time=observation_time,
            fetched_at=fetched_at,
            is_stale=obs_is_stale,
            stale_reason=obs_stale_reason,
            us_aqi=us_aqi,
            european_aqi=european_aqi,
            aqi_category=classify_us_aqi(us_aqi),
            indian_aqi=indian_aqi
            if any_live
            else IndianAQISummary(
                status=DataStatus.UNAVAILABLE,
                unavailable_reason="Indian CPCB AQI unavailable: upstream returned empty sensor readings.",
            ),
            pollutants=pollutants,
            hourly_trend=hourly_trend,
            error_code=None if any_live else "empty_readings",
            error_detail=None if any_live else "Open-Meteo returned empty sensor readings for this location.",
        )
    except ValidationError as exc:
        logger.warning(
            "Open-Meteo air-quality payload failed schema validation (%s)",
            type(exc).__name__,
        )
        raise OpenMeteoUpstreamError(
            "Air-quality data is temporarily unavailable due to an invalid provider response.",
            error_code="invalid_upstream_payload",
        ) from exc
    response._resolved_timezone_name = (
        payload_timezone.strip()
        if isinstance(payload_timezone, str)
        and payload_timezone.strip()
        and payload_timezone.strip().lower() != "auto"
        else None
    )
    response._resolved_utc_offset_seconds = resolved_utc_offset
    return response


class OpenMeteoAirQualityService:
    """Service orchestrating live Open-Meteo fetches, coalescing, 429 backoff, and TTL caching."""

    def __init__(
        self,
        settings: Settings,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._cache: TTLCache[AirQualityOverviewResponse] = TTLCache(
            ttl_seconds=settings.air_quality_cache_ttl_seconds
        )
        self._rate_limit_cache: TTLCache[RateLimitState] = TTLCache(
            ttl_seconds=settings.air_quality_rate_limit_cooldown_seconds
        )
        self._coalescer: AsyncRequestCoalescer[AirQualityOverviewResponse] = (
            AsyncRequestCoalescer()
        )

    @staticmethod
    def _cache_key(location: LocationOption) -> str:
        tz = (location.timezone or "auto").strip()
        return f"{location.latitude.hex()}:{location.longitude.hex()}:{tz}"

    def _to_cached_response(
        self,
        entry: Any,
        location: LocationOption,
        is_expired_fallback: bool = False,
        api_warning: str | None = None,
        rate_limited: bool = False,
        retry_after_seconds: int | None = None,
        error_code: str | None = None,
    ) -> AirQualityOverviewResponse:
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        age_seconds = max(0, int((now - entry.cached_at).total_seconds()))
        cache_is_stale = is_expired_fallback or (
            age_seconds >= self._settings.air_quality_stale_warning_seconds
        )
        resolved_tz = resolve_observation_tzinfo(
            location_timezone=location.timezone,
            payload_timezone=entry.value._resolved_timezone_name,
            utc_offset_seconds=entry.value._resolved_utc_offset_seconds,
        )
        obs_is_stale, obs_stale_reason = evaluate_observation_staleness(
            observation_time=entry.value.observation_time,
            reference_time=now,
            stale_minutes=self._settings.air_quality_observation_stale_minutes,
            default_tz=resolved_tz,
        )
        is_stale = cache_is_stale or obs_is_stale or entry.value.is_stale
        stale_reason: str | None = None
        if is_expired_fallback:
            stale_reason = (
                f"Live refresh failed; displaying stale cached telemetry "
                f"({age_seconds // 60}m {age_seconds % 60}s old)."
            )
            if obs_is_stale and obs_stale_reason:
                stale_reason = f"{stale_reason} {obs_stale_reason}"
        elif obs_is_stale:
            stale_reason = obs_stale_reason
        elif cache_is_stale:
            stale_reason = (
                f"Cached telemetry is {age_seconds // 60} min old. "
                "Use Refresh Live to request current conditions."
            )
        elif entry.value.is_stale:
            stale_reason = entry.value.stale_reason

        cached_pollutants = [
            p.model_copy(
                update={
                    "status": DataStatus.CACHED
                    if p.value is not None
                    else DataStatus.UNAVAILABLE
                }
            )
            for p in entry.value.pollutants
        ]
        cached_indian = entry.value.indian_aqi.model_copy(
            update={
                "status": DataStatus.CACHED
                if entry.value.indian_aqi.aqi is not None
                else DataStatus.UNAVAILABLE
            }
        )

        copied = entry.value.model_copy(
            update={
                "location": location,
                "data_status": DataStatus.CACHED,
                "cached_at": entry.cached_at,
                "cache_expires_at": entry.expires_at,
                "is_stale": is_stale,
                "stale_reason": stale_reason,
                "api_warning": api_warning,
                "rate_limited": rate_limited,
                "retry_after_seconds": retry_after_seconds,
                "error_code": error_code,
                "indian_aqi": cached_indian,
                "pollutants": cached_pollutants,
            }
        )
        copied._resolved_timezone_name = entry.value._resolved_timezone_name
        copied._resolved_utc_offset_seconds = entry.value._resolved_utc_offset_seconds
        return copied

    def _stale_fallback_or_unavailable(
        self,
        entry: Any,
        location: LocationOption,
        *,
        api_warning: str | None = None,
        rate_limited: bool = False,
        retry_after_seconds: int | None = None,
        error_code: str | None = None,
    ) -> AirQualityOverviewResponse:
        """Serve stale telemetry only while its cache age is within the configured limit."""
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        cached_at = entry.cached_at
        if cached_at.tzinfo is None:
            cached_at = cached_at.replace(tzinfo=timezone.utc)
        age_seconds = max(0, int((now - cached_at).total_seconds()))
        max_age_seconds = max(0, self._settings.air_quality_max_stale_age_seconds)

        if age_seconds <= max_age_seconds:
            return self._to_cached_response(
                entry,
                location=location,
                is_expired_fallback=True,
                api_warning=api_warning,
                rate_limited=rate_limited,
                retry_after_seconds=retry_after_seconds,
                error_code=error_code,
            )

        age_minutes = age_seconds // 60
        max_age_minutes = max_age_seconds // 60
        detail = (
            f"Cached air-quality data is too old to display safely "
            f"({age_minutes} minutes old; maximum allowed stale age is "
            f"{max_age_minutes} minutes)."
        )
        if api_warning:
            detail = f"{api_warning} {detail}"
        return _build_unavailable_response(
            location=location,
            error_detail=detail,
            rate_limited=rate_limited,
            retry_after_seconds=retry_after_seconds,
            error_code="stale_cache_expired",
        )

    def _compute_backoff_delay(
        self,
        attempt: int,
        retry_after_seconds: int | None = None,
    ) -> float:
        base = max(0.0, self._settings.air_quality_retry_base_delay_seconds)
        max_delay = max(base, self._settings.air_quality_retry_max_delay_seconds)
        exp_delay = base * (2 ** attempt)
        jitter = random.uniform(0.0, min(0.25, base * 0.5)) if base > 0 else 0.0
        target = exp_delay + jitter
        if retry_after_seconds is not None:
            target = max(target, float(retry_after_seconds))
        return min(max_delay, target)

    async def _fetch_payload_with_backoff(
        self,
        params: dict[str, Any],
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        owns_client = client is None
        active_client = client or httpx.AsyncClient(
            timeout=self._settings.http_timeout_seconds
        )
        max_retries = max(0, self._settings.air_quality_max_retries)
        max_delay = max(0.0, self._settings.air_quality_retry_max_delay_seconds)
        total_timeout = self._settings.air_quality_total_timeout_seconds

        try:
            try:
                async with asyncio.timeout(total_timeout):
                    for attempt in range(max_retries + 1):
                        try:
                            response = await active_client.get(
                                self._settings.open_meteo_air_quality_url,
                                params=params,
                            )
                        except (httpx.TimeoutException, httpx.TransportError) as exc:
                            if attempt < max_retries:
                                await asyncio.sleep(
                                    self._compute_backoff_delay(attempt)
                                )
                                continue
                            raise OpenMeteoUpstreamError(
                                "Air-quality data is temporarily unavailable. Please try again.",
                                error_code="upstream_unreachable",
                            ) from exc

                        status_code = response.status_code
                        if status_code == 429:
                            retry_after = parse_retry_after_seconds(
                                response.headers.get("retry-after")
                            )
                            effective_retry_after = (
                                retry_after
                                or self._settings.air_quality_rate_limit_cooldown_seconds
                            )
                            if (
                                attempt < max_retries
                                and (retry_after is None or retry_after <= max_delay)
                            ):
                                delay = self._compute_backoff_delay(
                                    attempt,
                                    retry_after_seconds=retry_after,
                                )
                                if delay > 0:
                                    await asyncio.sleep(delay)
                                continue
                            raise OpenMeteoUpstreamError(
                                (
                                    f"Open-Meteo Air Quality API rate limit reached (HTTP 429). "
                                    f"Please wait about {effective_retry_after}s before retrying."
                                ),
                                rate_limited=True,
                                retry_after_seconds=effective_retry_after,
                                error_code="rate_limited",
                            )

                        if status_code >= 500:
                            if attempt < max_retries:
                                await asyncio.sleep(
                                    self._compute_backoff_delay(attempt)
                                )
                                continue
                            raise OpenMeteoUpstreamError(
                                f"Open-Meteo Air Quality API returned HTTP {status_code}.",
                                error_code="upstream_server_error",
                            )

                        if status_code >= 400:
                            raise OpenMeteoUpstreamError(
                                f"Open-Meteo Air Quality API returned HTTP {status_code}.",
                                error_code="upstream_client_error",
                            )

                        try:
                            payload = response.json()
                        except ValueError as exc:
                            logger.warning(
                                "Open-Meteo air-quality response was not valid JSON (%s)",
                                type(exc).__name__,
                            )
                            raise OpenMeteoUpstreamError(
                                "Air-quality data is temporarily unavailable due to an invalid provider response.",
                                error_code="invalid_upstream_payload",
                            ) from exc

                        if not isinstance(payload, dict):
                            logger.warning(
                                "Open-Meteo air-quality payload has non-object root (%s)",
                                type(payload).__name__,
                            )
                            raise OpenMeteoUpstreamError(
                                "Air-quality data is temporarily unavailable due to an invalid provider response.",
                                error_code="invalid_upstream_payload",
                            )
                        return payload

                    raise OpenMeteoUpstreamError(
                        "Open-Meteo Air Quality API retries exhausted.",
                        error_code="upstream_unavailable",
                    )
            except TimeoutError as exc:
                raise OpenMeteoUpstreamError(
                    "Air-quality data is temporarily unavailable. Please try again.",
                    error_code="upstream_timeout",
                ) from exc
        finally:
            if owns_client:
                await active_client.aclose()


    async def get_air_quality(
        self,
        location: LocationOption,
        force_refresh: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> AirQualityOverviewResponse:
        """Fetch live Open-Meteo data with coalescing, 429 cooldown, and stale fallback."""
        key = self._cache_key(location)

        if not force_refresh:
            cached = self._cache.get(key)
            if cached is not None:
                return self._to_cached_response(cached, location=location)

        # Negative rate-limit cache prevents request storms during active HTTP 429 cooldowns
        rate_entry = self._rate_limit_cache.get(key)
        if rate_entry is not None:
            now = datetime.now(timezone.utc)
            remaining = max(1, math.ceil((rate_entry.expires_at - now).total_seconds()))
            fallback_entry, _ = self._cache.get_with_staleness(key)
            warning = (
                f"{rate_entry.value.reason} (cooldown active: ~{remaining}s remaining)."
            )
            if fallback_entry is not None:
                return self._stale_fallback_or_unavailable(
                    fallback_entry,
                    location=location,
                    api_warning=warning,
                    rate_limited=True,
                    retry_after_seconds=remaining,
                    error_code="rate_limited",
                )
            return _build_unavailable_response(
                location=location,
                error_detail=warning,
                rate_limited=True,
                retry_after_seconds=remaining,
                error_code="rate_limited",
            )

        async def _execute_fetch() -> AirQualityOverviewResponse:
            if not force_refresh:
                fresh = self._cache.get(key)
                if fresh is not None:
                    return self._to_cached_response(fresh, location=location)

            params = {
                "latitude": location.latitude,
                "longitude": location.longitude,
                "current": (
                    "us_aqi,european_aqi,pm10,pm2_5,carbon_monoxide,"
                    "nitrogen_dioxide,sulphur_dioxide,ozone"
                ),
                "hourly": (
                    "pm10,pm2_5,carbon_monoxide,nitrogen_dioxide,"
                    "sulphur_dioxide,ozone,us_aqi"
                ),
                "past_days": 1,
                "forecast_days": 1,
                "timezone": location.timezone or "auto",
            }

            try:
                payload = await self._fetch_payload_with_backoff(params, client=client)
                fetched_at = self._now_fn()
                if fetched_at.tzinfo is None:
                    fetched_at = fetched_at.replace(tzinfo=timezone.utc)
                parsed = _parse_open_meteo_payload(
                    payload,
                    location=location,
                    fetched_at=fetched_at,
                    observation_stale_minutes=self._settings.air_quality_observation_stale_minutes,
                )
            except OpenMeteoUpstreamError as exc:
                if exc.rate_limited:
                    cooldown = min(
                        3600,
                        max(
                            self._settings.air_quality_rate_limit_cooldown_seconds,
                            exc.retry_after_seconds or 0,
                        ),
                    )
                    self._rate_limit_cache.set(
                        key,
                        RateLimitState(
                            retry_after_seconds=cooldown,
                            reason=exc.message,
                        ),
                        ttl_seconds=cooldown,
                    )
                fallback_entry, _ = self._cache.get_with_staleness(key)
                if fallback_entry is not None:
                    return self._stale_fallback_or_unavailable(
                        fallback_entry,
                        location=location,
                        api_warning=exc.message,
                        rate_limited=exc.rate_limited,
                        retry_after_seconds=exc.retry_after_seconds,
                        error_code=exc.error_code,
                    )
                return _build_unavailable_response(
                    location=location,
                    error_detail=exc.message,
                    rate_limited=exc.rate_limited,
                    retry_after_seconds=exc.retry_after_seconds,
                    error_code=exc.error_code,
                )

            if parsed.data_status == DataStatus.LIVE:
                entry = self._cache.set(key, parsed)
                self._rate_limit_cache.delete(key)
                copied = parsed.model_copy(update={"cache_expires_at": entry.expires_at})
                copied._resolved_timezone_name = parsed._resolved_timezone_name
                copied._resolved_utc_offset_seconds = parsed._resolved_utc_offset_seconds
                return copied
            return parsed

        return await self._coalescer.run(key, _execute_fetch)
