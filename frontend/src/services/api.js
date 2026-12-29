import { InFlightRequestManager } from "../utils/requestControl.js";
import { fetchWithTimeout } from "../utils/fetchWithTimeout.js";

const API_BASE_URL =
  (import.meta.env?.VITE_API_BASE_URL || "http://127.0.0.1:8000").replace(
    /\/+$/,
    ""
  );
// 35s GET timeout covers Render free-tier cold starts (~22s) + Open-Meteo 10s budget.
const GET_REQUEST_TIMEOUT_MS = 35_000;
// 60s AI POST timeout exceeds backend Open-Meteo (10s) + Gemini total deadline (45s) budgets.
const AI_REQUEST_TIMEOUT_MS = 60_000;
const FAMILY_PROFILE_STORAGE_KEY = "airwise_family_profile_v1";
const DEFAULT_FAMILY_PROFILE = {
  city: "Kolkata",
  location_id: "kolkata-in",
  location_label: "Kolkata, West Bengal, India",
  household_size: 4,
  children_count: 1,
  elderly_count: 0,
  has_respiratory_condition: false,
  respiratory_vulnerability: "",
  sensitivity_level: "moderate",
  commute_method: "public_transit",
  daily_outdoor_commute: true,
  outdoor_activity_schedule: "Morning school commute (7:30-8:30 AM) and late afternoon outdoor time",
  ventilation_preference: "low_smog_windows",
  has_air_purifier: true,
  notes: "",
};
const HOME_ENVIRONMENT_STORAGE_KEY = "airwise_indoor_environment_v1";

const getRequestManager = new InFlightRequestManager({
  defaultCacheTtlMs: 60_000,
});

function parseRetryAfterHeader(headerValue) {
  if (typeof headerValue !== "string") return null;
  const cleaned = headerValue.trim();
  if (!cleaned) return null;
  const numeric = Number(cleaned);
  if (Number.isFinite(numeric)) {
    return numeric > 0 ? Math.ceil(numeric) : 1;
  }
  const timestamp = Date.parse(cleaned);
  if (Number.isFinite(timestamp)) {
    const deltaSeconds = Math.ceil((timestamp - Date.now()) / 1000);
    return deltaSeconds > 0 ? deltaSeconds : 1;
  }
  return null;
}

function isJsonContentType(contentType) {
  return (
    contentType.includes("application/json") ||
    contentType.includes("+json")
  );
}

async function readSafeJson(response) {
  if (typeof response.text === "function") {
    const raw = await response.text();
    if (!raw || !raw.trim()) {
      return null;
    }
    return JSON.parse(raw);
  }
  if (typeof response.json === "function") {
    return response.json();
  }
  return null;
}

async function requestJson(path, options = {}, timeoutMs = 0, fetchImpl = fetch) {
  let response;
  try {
    const fetchOptions = {
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
      ...options,
    };
    response = timeoutMs > 0
      ? await fetchWithTimeout(`${API_BASE_URL}${path}`, fetchOptions, timeoutMs, fetchImpl)
      : await fetchImpl(`${API_BASE_URL}${path}`, fetchOptions);
  } catch (networkErr) {
    if (networkErr?.isTimeoutError) {
      throw networkErr;
    }
    if (networkErr?.isAbortError || networkErr?.name === "AbortError") {
      const abortError = new Error("Request cancelled.");
      abortError.name = "AbortError";
      abortError.isAbortError = true;
      abortError.cause = networkErr;
      throw abortError;
    }
    const err = new Error(
      "Unable to reach the AirWise backend server. Please try again shortly."
    );
    err.isNetworkError = true;
    err.cause = networkErr;
    throw err;
  }

  const contentType = (response.headers?.get?.("content-type") || "").toLowerCase();
  let retryAfterSeconds = parseRetryAfterHeader(response.headers?.get?.("retry-after"));

  if (!response.ok) {
    let jsonDetail = null;
    if (isJsonContentType(contentType)) {
      try {
        const errBody = await readSafeJson(response);
        if (
          retryAfterSeconds === null &&
          typeof errBody?.retry_after_seconds === "number" &&
          Number.isFinite(errBody.retry_after_seconds) &&
          errBody.retry_after_seconds > 0
        ) {
          retryAfterSeconds = Math.ceil(errBody.retry_after_seconds);
        }
        if (errBody?.detail) {
          jsonDetail =
            typeof errBody.detail === "string"
              ? errBody.detail
              : JSON.stringify(errBody.detail);
        } else if (typeof errBody?.message === "string" && errBody.message.trim()) {
          jsonDetail = errBody.message.trim();
        }
      } catch {
        // Malformed JSON error body falls through to safe status-based message
      }
    }

    let message;
    if (jsonDetail) {
      message = jsonDetail;
    } else if (response.status === 429) {
      message = retryAfterSeconds
        ? `Rate limit exceeded (HTTP 429). Please wait ${retryAfterSeconds} seconds before trying again.`
        : "Rate limit exceeded (HTTP 429). Please wait a moment before trying again.";
    } else if (response.status >= 500) {
      message = `The AirWise server or upstream proxy is temporarily unavailable (HTTP ${response.status}). Please try again shortly.`;
    } else {
      message = `Request failed (${response.status})`;
    }

    const err = new Error(message);
    err.status = response.status;
    if (retryAfterSeconds !== null) {
      err.retryAfterSeconds = retryAfterSeconds;
    }
    throw err;
  }

  if (contentType && !isJsonContentType(contentType)) {
    const err = new Error(
      "Received an unexpected non-JSON response from the AirWise server."
    );
    err.status = response.status;
    throw err;
  }

  try {
    return await readSafeJson(response);
  } catch (parseErr) {
    const err = new Error(
      "Received a malformed JSON response from the AirWise server."
    );
    err.status = response.status;
    err.cause = parseErr;
    throw err;
  }
}

function cachedGet(
  path,
  {
    bypassCache = false,
    cacheTtlMs = 60_000,
    signal,
    timeoutMs = GET_REQUEST_TIMEOUT_MS,
    requestManager = getRequestManager,
    fetchImpl = fetch,
  } = {}
) {
  return requestManager.execute(
    path,
    () => requestJson(path, signal ? { signal } : {}, timeoutMs, fetchImpl),
    { bypassCache, cacheTtlMs }
  );
}

export function loadLocalFamilyProfile() {
  try {
    const raw = window.localStorage.getItem(FAMILY_PROFILE_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

export function saveLocalFamilyProfile(profile) {
  try {
    if (profile && typeof profile === "object") {
      window.localStorage.setItem(FAMILY_PROFILE_STORAGE_KEY, JSON.stringify(profile));
    }
  } catch {
    // Ignore storage quota or private-mode errors
  }
}

export function loadLocalHomeEnvironment() {
  try {
    const raw = window.localStorage.getItem(HOME_ENVIRONMENT_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

export function saveLocalHomeEnvironment(profile) {
  try {
    if (profile && typeof profile === "object") {
      window.localStorage.setItem(HOME_ENVIRONMENT_STORAGE_KEY, JSON.stringify(profile));
    }
  } catch {
    // Ignore storage errors
  }
}

export async function fetchHealth(options = {}) {
  return cachedGet("/api/v1/health", { cacheTtlMs: 30_000, ...options });
}

export async function fetchAssistantHealth(options = {}) {
  return cachedGet("/api/v1/assistant/health", { cacheTtlMs: 30_000, ...options });
}

export async function fetchAssistantStatus(options = {}) {
  return fetchAssistantHealth(options);
}

export async function fetchPresetLocations(options = {}) {
  return cachedGet("/api/v1/locations/presets", { cacheTtlMs: 600_000, ...options });
}

export async function searchLocations(query, options = {}) {
  const params = new URLSearchParams({ q: query.trim() });
  return cachedGet(`/api/v1/locations/search?${params.toString()}`, {
    cacheTtlMs: 300_000,
    ...options,
  });
}


export async function fetchAirQuality(location, { forceRefresh = false, ...options } = {}) {
  const params = new URLSearchParams();

  if (location?.latitude != null && location?.longitude != null) {
    // Custom coordinates take priority.
    // Do not send location_id alongside coordinates.
    params.set("latitude", String(location.latitude));
    params.set("longitude", String(location.longitude));

    if (location.name) params.set("name", location.name);
    if (location.region) params.set("region", location.region);
    if (location.country) params.set("country", location.country);
    if (location.timezone) params.set("timezone", location.timezone);
  } else if (location?.id) {
    // Use preset location ID only when coordinates are absent.
    params.set("location_id", location.id);
  }

  if (forceRefresh) {
    params.set("force_refresh", "true");
  }

  return cachedGet(`/api/v1/air-quality?${params.toString()}`, {
    bypassCache: forceRefresh,
    cacheTtlMs: 60_000,
    ...options,
  });
}


export async function fetchFamilyProfile() {
  return loadLocalFamilyProfile() || { ...DEFAULT_FAMILY_PROFILE };
}

export async function saveFamilyProfile(profile) {
  saveLocalFamilyProfile(profile);
  return profile;
}

export async function postAssistantChat(payload, options = {}) {
  const {
    signal,
    timeoutMs = AI_REQUEST_TIMEOUT_MS,
    fetchImpl = fetch,
  } = options;
  return requestJson(
    "/api/v1/assistant/chat",
    {
      method: "POST",
      body: JSON.stringify(payload),
      ...(signal ? { signal } : {}),
    },
    timeoutMs,
    fetchImpl
  );
}

export async function postAssistantRecommendations(payload, options = {}) {
  const {
    signal,
    timeoutMs = AI_REQUEST_TIMEOUT_MS,
    fetchImpl = fetch,
  } = options;
  return requestJson(
    "/api/v1/assistant/recommendations",
    {
      method: "POST",
      body: JSON.stringify(payload),
      ...(signal ? { signal } : {}),
    },
    timeoutMs,
    fetchImpl
  );
}

export async function postIndoorRecommendations(payload, options = {}) {
  const {
    signal,
    timeoutMs = AI_REQUEST_TIMEOUT_MS,
    fetchImpl = fetch,
  } = options;
  return requestJson(
    "/api/v1/indoor/recommendations",
    {
      method: "POST",
      body: JSON.stringify(payload),
      ...(signal ? { signal } : {}),
    },
    timeoutMs,
    fetchImpl
  );
}

export {
  AI_REQUEST_TIMEOUT_MS,
  API_BASE_URL,
  FAMILY_PROFILE_STORAGE_KEY,
  GET_REQUEST_TIMEOUT_MS,
  HOME_ENVIRONMENT_STORAGE_KEY,
  cachedGet,
  requestJson,
};
