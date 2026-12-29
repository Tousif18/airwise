export async function fetchWithTimeout(url, options = {}, timeoutMs = 30_000, fetchImpl = fetch) {
  const controller = new AbortController();
  const externalSignal = options.signal;
  let timedOut = false;

  const forwardExternalAbort = () => {
    if (!controller.signal.aborted) {
      controller.abort(externalSignal?.reason);
    }
  };

  if (externalSignal) {
    if (externalSignal.aborted) {
      forwardExternalAbort();
    } else {
      externalSignal.addEventListener("abort", forwardExternalAbort, { once: true });
    }
  }

  const timeoutId = setTimeout(() => {
    timedOut = true;
    if (!controller.signal.aborted) {
      controller.abort();
    }
  }, timeoutMs);

  try {
    return await fetchImpl(url, {
      ...options,
      signal: controller.signal,
    });
  } catch (error) {
    if (timedOut) {
      const timeoutError = new Error(
        `AirWise request timed out after ${Math.ceil(timeoutMs / 1000)} seconds. Please try again.`
      );
      timeoutError.name = "TimeoutError";
      timeoutError.isTimeoutError = true;
      throw timeoutError;
    }
    if (externalSignal?.aborted || error?.name === "AbortError") {
      const abortError = new Error("Request cancelled.");
      abortError.name = "AbortError";
      abortError.isAbortError = true;
      abortError.cause = error;
      throw abortError;
    }
    throw error;
  } finally {
    clearTimeout(timeoutId);
    if (externalSignal) {
      externalSignal.removeEventListener("abort", forwardExternalAbort);
    }
  }
}
