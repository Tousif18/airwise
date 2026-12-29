import test from "node:test";
import assert from "node:assert/strict";
import {
  formatAqiScaleDisplay,
  formatFetchedLabel,
  formatObservationTime,
  formatTimestamp,
  getAqiAppearance,
  roundAqiValue,
} from "../src/utils/airQuality.js";

test("roundAqiValue applies Math.round half-up semantics and rejects invalid inputs", () => {
  assert.equal(roundAqiValue(0), 0);
  assert.equal(roundAqiValue(50.4), 50);
  assert.equal(roundAqiValue(50.5), 51);
  assert.equal(roundAqiValue(50.6), 51);
  assert.equal(roundAqiValue(100.4), 100);
  assert.equal(roundAqiValue(100.5), 101);
  assert.equal(roundAqiValue(20.4), 20);
  assert.equal(roundAqiValue(20.5), 21);
  assert.equal(roundAqiValue("50.5"), 51);

  assert.equal(roundAqiValue(null), null);
  assert.equal(roundAqiValue(undefined), null);
  assert.equal(roundAqiValue(""), null);
  assert.equal(roundAqiValue(true), null);
  assert.equal(roundAqiValue(Number.NaN), null);
  assert.equal(roundAqiValue(Number.POSITIVE_INFINITY), null);
  assert.equal(roundAqiValue(Number.NEGATIVE_INFINITY), null);
  assert.equal(roundAqiValue(-0.4), null);
  assert.equal(roundAqiValue(-5), null);
});

test("getAqiAppearance matches rounded integer categories across all US AQI thresholds", () => {
  const boundaries = [
    [50, "Good", "Moderate"],
    [100, "Moderate", "Unhealthy for Sensitive Groups"],
    [150, "Unhealthy for Sensitive Groups", "Unhealthy"],
    [200, "Unhealthy", "Very Unhealthy"],
    [300, "Very Unhealthy", "Hazardous"],
  ];

  for (const [threshold, lowerCategory, higherCategory] of boundaries) {
    for (const val of [threshold - 0.1, threshold, threshold + 0.4]) {
      assert.equal(roundAqiValue(val), threshold);
      assert.equal(getAqiAppearance(val, "live").category, lowerCategory);
    }

    for (const val of [threshold + 0.5, threshold + 0.6]) {
      assert.equal(roundAqiValue(val), threshold + 1);
      assert.equal(getAqiAppearance(val, "live").category, higherCategory);
    }
  }
});

test("getAqiAppearance verifies backend category against rounded AQI and rejects inconsistent values", () => {
  const matchingGood = getAqiAppearance(50.4, "live", "Good");
  assert.equal(matchingGood.category, "Good");
  assert.match(matchingGood.badgeBg, /emerald/);

  const inconsistentBackend = getAqiAppearance(50.4, "live", "Unhealthy");
  assert.equal(inconsistentBackend.category, "Good");
  assert.match(inconsistentBackend.badgeBg, /emerald/);

  const matchingHalfUp = getAqiAppearance(
    100.5,
    "live",
    "Unhealthy for Sensitive Groups"
  );
  assert.equal(matchingHalfUp.category, "Unhealthy for Sensitive Groups");
  assert.match(matchingHalfUp.badgeBg, /orange/);

  assert.equal(getAqiAppearance(50.4, "live").category, "Good");
  assert.equal(getAqiAppearance(50.4, "live", null).category, "Good");
  assert.equal(getAqiAppearance(50.4, "live", "NotACategory").category, "Good");
  assert.equal(getAqiAppearance(50.4, "live", "Unavailable").category, "Good");

  assert.equal(getAqiAppearance(null, "live").category, "Unavailable");
  assert.equal(getAqiAppearance(50, "unavailable", "Good").category, "Unavailable");
  assert.equal(getAqiAppearance(Number.NaN, "live", "Good").category, "Unavailable");
  assert.equal(getAqiAppearance(-1, "live", "Good").category, "Unavailable");
});

test("formatAqiScaleDisplay rounds US AQI and EAQI consistently while leaving CPCB unchanged", () => {
  assert.equal(
    formatAqiScaleDisplay({
      standard_name: "US AQI (EPA Scale)",
      value: 50.4,
      category: "Good",
      status: "live",
    }),
    "50 · Good"
  );
  assert.equal(
    formatAqiScaleDisplay({
      standard_name: "US AQI (EPA Scale)",
      value: 100.5,
      category: "Unhealthy for Sensitive Groups",
      status: "live",
    }),
    "101 · Unhealthy for Sensitive Groups"
  );
  assert.equal(
    formatAqiScaleDisplay({
      standard_name: "European AQI (EAQI)",
      value: 20.4,
      category: "Good",
      status: "live",
    }),
    "20 · Good"
  );
  assert.equal(
    formatAqiScaleDisplay({
      standard_name: "European AQI (EAQI)",
      value: 20.5,
      category: "Fair",
      status: "live",
    }),
    "21 · Fair"
  );
  assert.equal(
    formatAqiScaleDisplay({
      standard_name: "Indian CPCB AQI (NAQI)",
      value: 220,
      category: "Poor",
      status: "live",
    }),
    "220 · Poor"
  );
  assert.equal(
    formatAqiScaleDisplay({
      standard_name: "US AQI (EPA Scale)",
      value: Number.NaN,
      category: "Unavailable",
      status: "live",
    }),
    "Unavailable"
  );
  assert.equal(
    formatAqiScaleDisplay({
      standard_name: "US AQI (EPA Scale)",
      value: 80,
      category: "Moderate",
      status: "unavailable",
    }),
    "Unavailable"
  );
});

test("formatFetchedLabel formats local fetched time without misleading UTC suffix while keeping observation time intact", () => {
  const sampleFetchedIso = "2026-12-29T18:00:00Z";
  const expectedLocal = formatTimestamp(sampleFetchedIso);
  const label = formatFetchedLabel(sampleFetchedIso);

  assert.equal(label, `Fetched: ${expectedLocal}`);
  assert.doesNotMatch(label, /UTC/i);
  assert.equal(formatFetchedLabel(null), null);
  assert.equal(formatFetchedLabel("not-a-timestamp"), null);
  assert.equal(formatObservationTime("2026-12-29T23:30"), "2026-12-29 23:30");
});
