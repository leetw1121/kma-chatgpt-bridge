import assert from "node:assert/strict";
import { test } from "node:test";
import {
  expectedIssueUTC, isFresh, isActiveWorkflowRun,
  EXPECTED_KMA_REGION_COUNT, EXPECTED_KMA_COUNTY_COUNT,
} from "./worker.mjs";

const time = Date.parse("2026-11-14T12:12:00+09:00");
const latest = {
  issue_at_kst: "2026-11-14T11:00:00+09:00",
  generated_at_kst: "2026-11-14T11:49:00+09:00",
  locations_checked: EXPECTED_KMA_REGION_COUNT,
  locations_succeeded: EXPECTED_KMA_REGION_COUNT,
};
const modelEntry = (count) => ({
  status: "verified",
  cities_requested: count,
  cities_succeeded: count,
  fresh_succeeded: count,
  cached_succeeded: 0,
  records: Array.from({length: count}, (_, index) => ({city: `지역-${index}`})),
});
const ecmwf = {
  generated_at_kst: "2026-11-14T11:49:00+09:00",
  last_attempt_at_kst: "2026-11-14T11:49:00+09:00",
  cities_targeted: 167,
  districts_targeted: 109,
  rate_limited: false,
  partial_recent_reuse: false,
  cached_recent_succeeded: 0,
  models: {
    IFS: modelEntry(167),
    "AIFS Single": modelEntry(167),
  },
  district_models: {
    IFS: modelEntry(109),
    "AIFS Single": modelEntry(109),
  },
};
const pdf = {
  scope: "city_only",
  coverage_scope: "city_district_county",
  source_generated_at_kst: latest.generated_at_kst,
  source_issue_at_kst: latest.issue_at_kst,
  pdf_generated_at_utc: "2026-11-14T02:50:41.000Z",
  model_generated_at_kst: ecmwf.generated_at_kst,
  regions_checked: EXPECTED_KMA_REGION_COUNT,
  regions_succeeded: EXPECTED_KMA_REGION_COUNT,
  county_regions_succeeded: EXPECTED_KMA_COUNTY_COUNT,
  ecmwf_models_included: true,
  ecmwf_gu_models_included: true,
  pdf_size_bytes: 104512,
};
const pdfBytes = new Uint8Array(pdf.pdf_size_bytes);
pdfBytes.set([0x25, 0x50, 0x44, 0x46, 0x2d]); // %PDF-

const check = (forecast = latest, manifest = pdf, models = ecmwf, bytes = pdfBytes) =>
  isFresh(forecast, manifest, models, bytes, time);

test("Cloudflare backup checks official expected 11:00 KST issue at 12:12", () => {
  assert.equal(expectedIssueUTC(time), Date.parse("2026-11-14T11:00:00+09:00"));
});

test("Cloudflare backup checks official 23:00 previous-day issue near midnight", () => {
  assert.equal(expectedIssueUTC(Date.parse("2026-11-14T00:12:00+09:00")),
    Date.parse("2026-11-13T23:00:00+09:00"));
});

test("complete 256-region KMA + 82 counties + full IFS/AIFS + real PDF skips dispatch", () => {
  assert.deepEqual(check(), { ok: true, reason: "already_current" });
});

test("legacy 174-region snapshot is not considered nationally fresh", () => {
  const old = {...latest, locations_checked:174, locations_succeeded:174};
  const oldManifest = {...pdf, regions_checked:174, regions_succeeded:174};
  assert.equal(check(old, oldManifest).reason, "incomplete_kma_coverage");
});

test("incomplete 256-region KMA snapshot triggers fallback", () => {
  assert.equal(check({...latest, locations_succeeded:255}).reason, "incomplete_kma_coverage");
});

test("missing one county triggers fallback", () => {
  assert.equal(check(latest, {...pdf, county_regions_succeeded:81}).reason,
    "incomplete_kma_county_coverage");
});

test("older KMA issue triggers external fallback", () => {
  const old = {...latest, issue_at_kst:"2026-11-14T05:00:00+09:00"};
  const oldManifest = {...pdf, source_issue_at_kst:old.issue_at_kst};
  assert.equal(check(old, oldManifest).reason, "new_kma_issue_missing");
});

test("PDF and JSON timestamp mismatch triggers fallback", () => {
  assert.equal(check(latest, {...pdf, source_generated_at_kst:"2026-11-14T06:00:00+09:00"}).reason,
    "pdf_not_matching_forecast");
});

test("missing ECMWF data triggers fallback", () => {
  assert.equal(check(latest, pdf, null).reason, "missing_ecmwf_data");
});

test("partial IFS city coverage triggers fallback", () => {
  const partial = structuredClone(ecmwf);
  partial.models.IFS = modelEntry(166);
  assert.equal(check(latest, pdf, partial).reason, "ecmwf_incomplete_models_IFS");
});

test("partial AIFS gu coverage triggers fallback", () => {
  const partial = structuredClone(ecmwf);
  partial.district_models["AIFS Single"] = modelEntry(108);
  assert.equal(check(latest, pdf, partial).reason,
    "ecmwf_incomplete_district_models_AIFS_Single");
});

test("cached ECMWF values cannot masquerade as current live model data", () => {
  const cached = {...ecmwf, partial_recent_reuse:true, cached_recent_succeeded:1};
  assert.equal(check(latest, pdf, cached).reason, "ecmwf_cached_or_partial_reuse");
});

test("stale ECMWF model data triggers fallback", () => {
  const stale = {
    ...ecmwf,
    generated_at_kst:"2026-11-14T08:00:00+09:00",
    last_attempt_at_kst:"2026-11-14T08:00:00+09:00",
  };
  const staleManifest = {...pdf, model_generated_at_kst:stale.generated_at_kst};
  assert.equal(check(latest, staleManifest, stale).reason, "stale_ecmwf_data");
});

test("PDF signature must be the real PDF magic header", () => {
  const invalid = new Uint8Array(pdfBytes);
  invalid[0] = 0x4e; // N
  assert.equal(check(latest, pdf, ecmwf, invalid).reason, "invalid_or_missing_pdf_bytes");
});

test("PDF body size must match the published manifest", () => {
  assert.equal(check(latest, pdf, ecmwf, new Uint8Array(104511)).reason,
    "invalid_or_missing_pdf_bytes");
});

test("future workflow start timestamps do not block a legitimate fallback", () => {
  const now = Date.parse("2026-11-27T18:12:00+09:00");
  const run = { run_started_at:"2026-11-27T18:13:00+09:00" };
  assert.equal(isActiveWorkflowRun(run, now), false);
});

test("an active run older than seven minutes is still considered active", () => {
  const now = Date.parse("2026-11-27T18:12:00+09:00");
  const run = { run_started_at:"2026-11-27T18:00:00+09:00" };
  assert.equal(isActiveWorkflowRun(run, now), true);
});

test("an active run beyond the workflow timeout plus grace can be recovered", () => {
  const now = Date.parse("2026-11-27T18:20:00+09:00");
  const run = { run_started_at:"2026-11-27T18:00:00+09:00" };
  assert.equal(isActiveWorkflowRun(run, now), false);
});
