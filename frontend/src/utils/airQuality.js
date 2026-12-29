/**
 * Pure presentation helpers for AirWise air quality categories and timestamps.
 * Never fabricates readings when values are missing.
 */

/**
 * Round a finite, non-negative AQI value using JavaScript Math.round()
 * semantics so displayed integers align with backend half-up classification.
 */
export function roundAqiValue(value) {
  if (
    value === null ||
    value === undefined ||
    typeof value === "boolean" ||
    (typeof value === "string" && value.trim() === "")
  ) {
    return null;
  }
  const parsed = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(parsed) || parsed < 0) {
    return null;
  }
  return Math.round(parsed);
}

const US_AQI_UNAVAILABLE_APPEARANCE = {
  category: "Unavailable",
  badgeBg: "bg-slate-100 text-slate-700 border-slate-200",
  panelTint: "from-slate-50 to-white",
  summary:
    "Live atmospheric telemetry could not be retrieved. No placeholder AQI values are shown.",
};

const US_AQI_APPEARANCES = {
  Good: {
    category: "Good",
    badgeBg: "bg-emerald-50 text-emerald-800 border-emerald-200",
    panelTint: "from-emerald-50/70 to-white",
    summary:
      "Air quality poses little or no risk. Ideal window for normal outdoor routines and cross-ventilation.",
  },
  Moderate: {
    category: "Moderate",
    badgeBg: "bg-amber-50 text-amber-800 border-amber-200",
    panelTint: "from-amber-50/70 to-white",
    summary:
      "Acceptable for most households, though unusually sensitive individuals should monitor symptoms.",
  },
  "Unhealthy for Sensitive Groups": {
    category: "Unhealthy for Sensitive Groups",
    badgeBg: "bg-orange-50 text-orange-800 border-orange-200",
    panelTint: "from-orange-50/70 to-white",
    summary:
      "Children, older adults, and people with respiratory conditions should limit prolonged outdoor exertion.",
  },
  Unhealthy: {
    category: "Unhealthy",
    badgeBg: "bg-rose-50 text-rose-800 border-rose-200",
    panelTint: "from-rose-50/70 to-white",
    summary:
      "Everyone may experience respiratory effects. Keep windows closed during peak smog hours and wear N95/KN95 masks outdoors.",
  },
  "Very Unhealthy": {
    category: "Very Unhealthy",
    badgeBg: "bg-purple-50 text-purple-800 border-purple-200",
    panelTint: "from-purple-50/70 to-white",
    summary:
      "Health alert: elevated winter smog burden. Run HEPA filtration indoors and avoid outdoor exercise.",
  },
  Hazardous: {
    category: "Hazardous",
    badgeBg: "bg-red-100 text-red-900 border-red-300",
    panelTint: "from-red-50/80 to-white",
    summary:
      "Emergency conditions. Minimize all outdoor exposure, seal drafts, and prioritize indoor air cleaning.",
  },
};

function getExpectedUsAqiCategory(roundedUsAqi) {
  if (roundedUsAqi <= 50) return "Good";
  if (roundedUsAqi <= 100) return "Moderate";
  if (roundedUsAqi <= 150) return "Unhealthy for Sensitive Groups";
  if (roundedUsAqi <= 200) return "Unhealthy";
  if (roundedUsAqi <= 300) return "Very Unhealthy";
  return "Hazardous";
}

export function getAqiAppearance(usAqi, dataStatus, authoritativeCategory = null) {
  const roundedUsAqi = roundAqiValue(usAqi);
  if (dataStatus === "unavailable" || roundedUsAqi === null) {
    return US_AQI_UNAVAILABLE_APPEARANCE;
  }

  const expectedCategory = getExpectedUsAqiCategory(roundedUsAqi);
  const resolvedCategory =
    typeof authoritativeCategory === "string" &&
    authoritativeCategory === expectedCategory &&
    Object.prototype.hasOwnProperty.call(US_AQI_APPEARANCES, authoritativeCategory)
      ? authoritativeCategory
      : expectedCategory;

  return US_AQI_APPEARANCES[resolvedCategory];
}

/**
 * Format an AQIScaleReading pill label consistently with dashboard rounding.
 * Preserves Indian CPCB AQI formatting unchanged.
 */
export function formatAqiScaleDisplay(scale) {
  if (!scale) return null;
  if (
    scale.status === "unavailable" ||
    scale.value === null ||
    scale.value === undefined
  ) {
    return "Unavailable";
  }
  const isCpcb = String(scale.standard_name || "").toUpperCase().includes("CPCB");
  if (isCpcb) {
    return `${scale.value} · ${scale.category}`;
  }
  const rounded = roundAqiValue(scale.value);
  if (rounded === null) {
    return "Unavailable";
  }
  return `${rounded} · ${scale.category}`;
}

export function getCpcbAqiAppearance(cpcbAqi, status) {
  if (status === "unavailable" || cpcbAqi === null || cpcbAqi === undefined) {
    return {
      category: "Unavailable",
      badgeBg: "bg-slate-100 text-slate-700 border-slate-200",
      panelTint: "from-slate-50 to-white",
    };
  }

  if (cpcbAqi <= 50) {
    return {
      category: "Good",
      badgeBg: "bg-emerald-50 text-emerald-800 border-emerald-200",
      panelTint: "from-emerald-50/70 to-white",
    };
  }
  if (cpcbAqi <= 100) {
    return {
      category: "Satisfactory",
      badgeBg: "bg-lime-50 text-lime-800 border-lime-200",
      panelTint: "from-lime-50/70 to-white",
    };
  }
  if (cpcbAqi <= 200) {
    return {
      category: "Moderate",
      badgeBg: "bg-amber-50 text-amber-800 border-amber-200",
      panelTint: "from-amber-50/70 to-white",
    };
  }
  if (cpcbAqi <= 300) {
    return {
      category: "Poor",
      badgeBg: "bg-orange-50 text-orange-800 border-orange-200",
      panelTint: "from-orange-50/70 to-white",
    };
  }
  if (cpcbAqi <= 400) {
    return {
      category: "Very Poor",
      badgeBg: "bg-rose-50 text-rose-800 border-rose-200",
      panelTint: "from-rose-50/70 to-white",
    };
  }

  return {
    category: "Severe",
    badgeBg: "bg-red-100 text-red-900 border-red-300",
    panelTint: "from-red-50/80 to-white",
  };
}

export function getValueKindMeta(valueKind) {
  if (valueKind === "observed") {
    return {
      label: "Observed",
      classes: "bg-emerald-50 text-emerald-800 border-emerald-200",
    };
  }
  if (valueKind === "forecast") {
    return {
      label: "Forecast",
      classes: "bg-indigo-50 text-indigo-800 border-indigo-200",
    };
  }
  return {
    label: "Estimated",
    classes: "bg-amber-50 text-amber-800 border-amber-200",
  };
}

export function formatTimestamp(isoString) {
  if (!isoString) return "—";
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatFetchedLabel(isoString) {
  const formatted = formatTimestamp(isoString);
  if (formatted === "—") return null;
  return `Fetched: ${formatted}`;
}

export function formatObservationTime(isoString) {
  if (!isoString) return "—";
  const parts = String(isoString).split("T");
  if (parts.length === 2) {
    return `${parts[0]} ${parts[1].slice(0, 5)}`;
  }
  return String(isoString);
}

export function formatHourLabel(isoString) {
  if (!isoString) return "";
  const parts = isoString.split("T");
  if (parts.length === 2) {
    return parts[1].slice(0, 5);
  }
  return isoString;
}
