import test from "node:test";
import assert from "node:assert/strict";
import { fetchWithTimeout } from "../src/utils/fetchWithTimeout.js";
import {
  AI_REQUEST_TIMEOUT_MS,
  GET_REQUEST_TIMEOUT_MS,
  cachedGet,
  postAssistantRecommendations,
  requestJson,
} from "../src/services/api.js";
import {
  InFlightRequestManager,
  RefreshCooldownTracker,
  classifyTelemetryFeedback,
} from "../src/utils/requestControl.js";

test("InFlightRequestManager deduplicates concurrent identical requests and caches valid GETs", async () => {
  let now = 1_000;
  let calls = 0;
  const manager = new InFlightRequestManager({
    defaultCacheTtlMs: 30_000,
    nowFn: () => now,
  });

  const slowFetcher = async () => {
    calls += 1;
    await new Promise((resolve) => setTimeout(resolve, 15));
    return { data_status: "live", us_aqi: 142 };
  };

  // Concurrent callers share one underlying fetch
  const [a, b, c] = await Promise.all([
    manager.execute("/api/v1/air-quality?location_id=kolkata-in", slowFetcher),
    manager.execute("/api/v1/air-quality?location_id=kolkata-in", slowFetcher),
    manager.execute("/api/v1/air-quality?location_id=kolkata-in", slowFetcher),
  ]);
  assert.equal(calls, 1);
  assert.deepEqual(a, b);
  assert.deepEqual(b, c);

  // Subsequent non-bypassed call within TTL reuses cached response
  const d = await manager.execute(
    "/api/v1/air-quality?location_id=kolkata-in",
    slowFetcher
  );
  assert.equal(calls, 1);
  assert.equal(d.us_aqi, 142);

  // Explicit force refresh (bypassCache=true) triggers a new call
  const e = await manager.execute(
    "/api/v1/air-quality?location_id=kolkata-in",
    slowFetcher,
    { bypassCache: true }
  );
  assert.equal(calls, 2);
  assert.equal(e.us_aqi, 142);
});

test("InFlightRequestManager does not cache unavailable payloads", async () => {
  let calls = 0;
  const manager = new InFlightRequestManager({ defaultCacheTtlMs: 30_000 });
  const unavailableFetcher = async () => {
    calls += 1;
    return { data_status: "unavailable", rate_limited: true };
  };

  await manager.execute("/api/v1/air-quality?x=1", unavailableFetcher);
  await manager.execute("/api/v1/air-quality?x=1", unavailableFetcher);
  assert.equal(calls, 2);
});

test("RefreshCooldownTracker enforces default cooldown and honors server Retry-After", () => {
  let now = 10_000;
  const tracker = new RefreshCooldownTracker({
    defaultCooldownMs: 15_000,
    nowFn: () => now,
  });

  assert.equal(tracker.canRefresh(), true);
  assert.equal(tracker.getRemainingSeconds(), 0);

  const rem1 = tracker.recordAttempt();
  assert.equal(rem1, 15);
  assert.equal(tracker.canRefresh(), false);

  now += 10_000;
  assert.equal(tracker.getRemainingSeconds(), 5);
  assert.equal(tracker.canRefresh(), false);

  now += 5_000;
  assert.equal(tracker.canRefresh(), true);
  assert.equal(tracker.getRemainingSeconds(), 0);

  // Server Retry-After=45 extends cooldown past default 15s
  const rem2 = tracker.recordAttempt({ retryAfterSeconds: 45 });
  assert.equal(rem2, 45);
  assert.equal(tracker.canRefresh(), false);
});

test("classifyTelemetryFeedback separates rate-limited, backend unavailable, no cache, stale, and fresh states", () => {
  const backendDown = classifyTelemetryFeedback({
    airQuality: null,
    error: { message: "Failed to fetch" },
  });
  assert.equal(backendDown.kind, "backend_unavailable");

  const rateLimitedNoCache = classifyTelemetryFeedback({
    airQuality: {
      data_status: "unavailable",
      rate_limited: true,
      retry_after_seconds: 60,
      error_detail: "HTTP 429",
    },
    error: null,
  });
  assert.equal(rateLimitedNoCache.kind, "rate_limited");
  assert.match(rateLimitedNoCache.title, /Rate Limited/i);

  const rateLimitedWithCache = classifyTelemetryFeedback({
    airQuality: {
      data_status: "cached",
      is_stale: true,
      rate_limited: true,
      retry_after_seconds: 30,
      api_warning: "HTTP 429",
    },
    error: null,
  });
  assert.equal(rateLimitedWithCache.kind, "rate_limited");
  assert.match(rateLimitedWithCache.title, /Stale Cached/i);

  const noCache = classifyTelemetryFeedback({
    airQuality: { data_status: "unavailable", rate_limited: false, error_detail: "Down" },
    error: null,
  });
  assert.equal(noCache.kind, "no_cached_data");

  const stale = classifyTelemetryFeedback({
    airQuality: { data_status: "cached", is_stale: true, stale_reason: "12m old" },
    error: null,
  });
  assert.equal(stale.kind, "stale_cached");

  const fresh = classifyTelemetryFeedback({
    airQuality: { data_status: "live", is_stale: false },
    error: null,
  });
  assert.equal(fresh.kind, "fresh_live");
});


test("fetchWithTimeout aborts stalled requests and returns a clear timeout error", async () => {
  let observedAbort = false;
  const stalledFetch = (_url, options) => new Promise((_resolve, reject) => {
    options.signal.addEventListener("abort", () => {
      observedAbort = true;
      reject(new DOMException("The operation was aborted.", "AbortError"));
    }, { once: true });
  });

  await assert.rejects(
    fetchWithTimeout("/assistant/chat", {}, 10, stalledFetch),
    (error) => {
      assert.equal(error.name, "TimeoutError");
      assert.equal(error.isTimeoutError, true);
      assert.match(error.message, /timed out after 1 seconds/i);
      return true;
    }
  );
  assert.equal(observedAbort, true);
});

test("fetchWithTimeout preserves non-timeout network errors", async () => {
  const networkError = new TypeError("Network unavailable");
  await assert.rejects(
    fetchWithTimeout("/assistant/chat", {}, 100, async () => { throw networkError; }),
    (error) => error === networkError
  );
});

test("fetchWithTimeout forwards external AbortSignal cancellation without masking as timeout", async () => {
  const externalController = new AbortController();
  const cancellingFetch = (_url, options) => new Promise((_resolve, reject) => {
    options.signal.addEventListener("abort", () => {
      reject(new DOMException("Aborted by user", "AbortError"));
    }, { once: true });
    externalController.abort();
  });

  await assert.rejects(
    fetchWithTimeout("/api/v1/health", { signal: externalController.signal }, 5000, cancellingFetch),
    (error) => {
      assert.equal(error.name, "AbortError");
      assert.equal(error.isAbortError, true);
      assert.notEqual(error.isTimeoutError, true);
      return true;
    }
  );
});

test("cachedGet applies bounded GET timeout, handles success, user abort, and preserves coalescing", async () => {
  assert.equal(GET_REQUEST_TIMEOUT_MS, 35_000);

  // 1. Successful GET with bounded timeout + in-flight coalescing
  let calls = 0;
  const manager = new InFlightRequestManager({ defaultCacheTtlMs: 30_000 });
  const okFetch = async (_url, options) => {
    calls += 1;
    assert.ok(options.signal instanceof AbortSignal);
    await new Promise((resolve) => setTimeout(resolve, 10));
    return {
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/json" }),
      text: async () => JSON.stringify({ status: "ok", data_status: "live" }),
    };
  };
  const [res1, res2] = await Promise.all([
    cachedGet("/api/v1/health", { requestManager: manager, fetchImpl: okFetch }),
    cachedGet("/api/v1/health", { requestManager: manager, fetchImpl: okFetch }),
  ]);
  assert.equal(calls, 1);
  assert.deepEqual(res1, { status: "ok", data_status: "live" });
  assert.deepEqual(res2, res1);

  // 2. GET timeout surfaces clear TimeoutError
  const stalledFetch = (_url, options) => new Promise((_resolve, reject) => {
    options.signal.addEventListener("abort", () => {
      reject(new DOMException("Aborted", "AbortError"));
    }, { once: true });
  });
  await assert.rejects(
    cachedGet("/api/v1/air-quality", {
      bypassCache: true,
      timeoutMs: 10,
      requestManager: new InFlightRequestManager(),
      fetchImpl: stalledFetch,
    }),
    (err) => {
      assert.equal(err.isTimeoutError, true);
      assert.match(err.message, /timed out/i);
      return true;
    }
  );

  // 3. Caller cancellation aborts cleanly as AbortError (not TimeoutError)
  const cancelController = new AbortController();
  const userAbortFetch = (_url, options) => new Promise((_resolve, reject) => {
    options.signal.addEventListener("abort", () => {
      reject(new DOMException("User aborted", "AbortError"));
    }, { once: true });
    cancelController.abort();
  });
  await assert.rejects(
    cachedGet("/api/v1/locations/presets", {
      bypassCache: true,
      signal: cancelController.signal,
      timeoutMs: 5000,
      requestManager: new InFlightRequestManager(),
      fetchImpl: userAbortFetch,
    }),
    (err) => {
      assert.equal(err.name, "AbortError");
      assert.equal(err.isAbortError, true);
      assert.notEqual(err.isTimeoutError, true);
      return true;
    }
  );
});

test("requestJson safely handles JSON and non-JSON 429, 5xx, and malformed responses", async () => {
  // 1. JSON 429
  await assert.rejects(
    requestJson("/api/v1/air-quality", {}, 1000, async () => ({
      ok: false,
      status: 429,
      headers: new Headers({ "content-type": "application/json", "retry-after": "25" }),
      text: async () => JSON.stringify({ detail: "Too many requests.", retry_after_seconds: 25 }),
    })),
    (err) => {
      assert.equal(err.status, 429);
      assert.equal(err.retryAfterSeconds, 25);
      assert.equal(err.message, "Too many requests.");
      return true;
    }
  );

  // 2. HTML 429 (Cloudflare challenge markup must never leak)
  await assert.rejects(
    requestJson("/api/v1/health", {}, 1000, async () => ({
      ok: false,
      status: 429,
      headers: new Headers({ "content-type": "text/html; charset=utf-8", "retry-after": "40" }),
      text: async () => "<!DOCTYPE html><html><body>Just a moment... Cloudflare challenge</body></html>",
    })),
    (err) => {
      assert.equal(err.status, 429);
      assert.equal(err.retryAfterSeconds, 40);
      assert.doesNotMatch(err.message, /<html|cloudflare|just a moment/i);
      assert.match(err.message, /429/);
      assert.match(err.message, /40 seconds/);
      return true;
    }
  );

  // 3. Plain-text 429
  await assert.rejects(
    requestJson("/api/v1/health", {}, 1000, async () => ({
      ok: false,
      status: 429,
      headers: new Headers({ "content-type": "text/plain" }),
      text: async () => "error code: 1015",
    })),
    (err) => {
      assert.equal(err.status, 429);
      assert.doesNotMatch(err.message, /1015/);
      assert.match(err.message, /Rate limit exceeded \(HTTP 429\)/);
      return true;
    }
  );

  // 4. JSON 500
  await assert.rejects(
    requestJson("/api/v1/air-quality", {}, 1000, async () => ({
      ok: false,
      status: 500,
      headers: new Headers({ "content-type": "application/json" }),
      text: async () => JSON.stringify({ detail: "Internal server error" }),
    })),
    (err) => {
      assert.equal(err.status, 500);
      assert.equal(err.message, "Internal server error");
      return true;
    }
  );

  // 5. HTML 502 / 503 proxy error
  for (const statusCode of [502, 503]) {
    await assert.rejects(
      requestJson("/api/v1/health", {}, 1000, async () => ({
        ok: false,
        status: statusCode,
        headers: new Headers({ "content-type": "text/html" }),
        text: async () => `<html><body><h1>${statusCode} Bad Gateway</h1></body></html>`,
      })),
      (err) => {
        assert.equal(err.status, statusCode);
        assert.doesNotMatch(err.message, /<html>|Bad Gateway/i);
        assert.match(err.message, new RegExp(`HTTP ${statusCode}`));
        return true;
      }
    );
  }

  // 6. Malformed JSON on 200 OK and on 500
  await assert.rejects(
    requestJson("/api/v1/health", {}, 1000, async () => ({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/json" }),
      text: async () => "{not-valid-json",
    })),
    (err) => {
      assert.equal(err.status, 200);
      assert.match(err.message, /malformed JSON/i);
      return true;
    }
  );

  await assert.rejects(
    requestJson("/api/v1/health", {}, 1000, async () => ({
      ok: false,
      status: 500,
      headers: new Headers({ "content-type": "application/json" }),
      text: async () => "{not-valid-json",
    })),
    (err) => {
      assert.equal(err.status, 500);
      assert.match(err.message, /HTTP 500/);
      return true;
    }
  );
});

test("postAssistantRecommendations aligns AI POST timeout budget and handles abort or HTML 502 cleanly", async () => {
  assert.equal(AI_REQUEST_TIMEOUT_MS, 60_000);
  assert.ok(AI_REQUEST_TIMEOUT_MS > GET_REQUEST_TIMEOUT_MS);

  // 1. Timeout handling
  const stalledPost = (_url, options) => new Promise((_resolve, reject) => {
    options.signal.addEventListener("abort", () => {
      reject(new DOMException("Timed out", "AbortError"));
    }, { once: true });
  });
  await assert.rejects(
    postAssistantRecommendations({ focus_area: "daily_plan" }, { timeoutMs: 10, fetchImpl: stalledPost }),
    (err) => {
      assert.equal(err.isTimeoutError, true);
      assert.match(err.message, /timed out/i);
      return true;
    }
  );

  // 2. User cancellation preserved
  const controller = new AbortController();
  const abortedPost = (_url, options) => new Promise((_resolve, reject) => {
    options.signal.addEventListener("abort", () => {
      reject(new DOMException("User aborted", "AbortError"));
    }, { once: true });
    controller.abort();
  });
  await assert.rejects(
    postAssistantRecommendations({ focus_area: "daily_plan" }, { signal: controller.signal, timeoutMs: 5000, fetchImpl: abortedPost }),
    (err) => {
      assert.equal(err.isAbortError, true);
      assert.notEqual(err.isTimeoutError, true);
      return true;
    }
  );

  // 3. Proxy HTML 502 never leaks markup
  await assert.rejects(
    postAssistantRecommendations(
      { focus_area: "daily_plan" },
      {
        fetchImpl: async () => ({
          ok: false,
          status: 502,
          headers: new Headers({ "content-type": "text/html" }),
          text: async () => "<html><body>Bad Gateway</body></html>",
        }),
      }
    ),
    (err) => {
      assert.equal(err.status, 502);
      assert.doesNotMatch(err.message, /<html|Bad Gateway/i);
      return true;
    }
  );
});
