/**
 * INDEPENDENT BACKUP SCHEDULER — Cloudflare Worker Cron
 *
 * Does not collect or publish weather. It checks the complete nationwide
 * KMA/ECMWF snapshot AND the actual public PDF bytes. If any required part
 * is missing, stale, partial, or malformed, it dispatches the existing
 * verified GitHub collector.
 *
 * Never put the GitHub token in this file. Set secret GITHUB_ACTIONS_TOKEN.
 * Cron in UTC: 12 3,9,15,21 * * * => KST 00:12/06:12/12:12/18:12.
 */
export const OWNER = "leetw1121";
export const REPO = "kma-chatgpt-bridge";
export const WORKFLOW = "update_kma.yml";
export const EXPECTED_KMA_REGION_COUNT = 256;
export const EXPECTED_KMA_COUNTY_COUNT = 82;
export const EXPECTED_ECMWF_CITY_COUNT = 167;
export const EXPECTED_ECMWF_DISTRICT_COUNT = 109;
const TZ_OFFSET_MS = 9 * 60 * 60 * 1000;
const ISSUE_HOURS = [23, 20, 17, 14, 11, 8, 5, 2];
const RELEASE_GRACE_MS = 18 * 60 * 1000;
const MAX_DATA_AGE_MS = 4 * 60 * 60 * 1000;
const MAX_ECMWF_AGE_MS = 3 * 60 * 60 * 1000;
const MAX_PDF_BYTES = 5 * 1024 * 1024;
// The GitHub collector's job-level timeout is 15 minutes. Do not dispatch
// another copy just because an otherwise valid active run is older than
// seven minutes; that creates a queued duplicate behind the concurrency lock.
export const MAX_ACTIVE_WORKFLOW_AGE_MS = 18 * 60 * 1000;

export function expectedIssueUTC(nowMs) {
  const cutoff = nowMs - RELEASE_GRACE_MS;
  const localCutoff = new Date(cutoff + TZ_OFFSET_MS);
  const yyyy = localCutoff.getUTCFullYear();
  const mm = localCutoff.getUTCMonth();
  const dd = localCutoff.getUTCDate();
  for (const dayBack of [0, 1, 2]) {
    for (const hour of ISSUE_HOURS) {
      const utc = Date.UTC(yyyy, mm, dd - dayBack, hour) - TZ_OFFSET_MS;
      if (utc <= cutoff) return utc;
    }
  }
  throw new Error("Cannot compute current KMA release");
}

function parseTimestamp(value) {
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function hasPdfSignature(bytes) {
  return bytes instanceof Uint8Array &&
    bytes.byteLength >= 1000 &&
    bytes.byteLength <= MAX_PDF_BYTES &&
    bytes[0] === 0x25 && // %
    bytes[1] === 0x50 && // P
    bytes[2] === 0x44 && // D
    bytes[3] === 0x46 && // F
    bytes[4] === 0x2d;   // -
}

function modelEntryComplete(entry, expectedCount) {
  if (!entry || entry.status !== "verified") return false;
  if (entry.cities_requested !== expectedCount ||
      entry.cities_succeeded !== expectedCount ||
      entry.fresh_succeeded !== expectedCount ||
      entry.cached_succeeded !== 0) return false;
  if (!Array.isArray(entry.records) || entry.records.length !== expectedCount) return false;
  const labels = entry.records.map((record) => record && record.city);
  return labels.every((label) => typeof label === "string" && label.length > 0) &&
    new Set(labels).size === expectedCount;
}

function ecmwfFreshness(ecmwf, manifest, nowMs) {
  if (!ecmwf || typeof ecmwf !== "object") return "missing_ecmwf_data";
  if (ecmwf.rate_limited) return "ecmwf_provider_rate_limited";
  if (ecmwf.partial_recent_reuse || Number(ecmwf.cached_recent_succeeded || 0) > 0) {
    return "ecmwf_cached_or_partial_reuse";
  }
  const generated = parseTimestamp(ecmwf.generated_at_kst);
  const attempted = parseTimestamp(ecmwf.last_attempt_at_kst || ecmwf.generated_at_kst);
  if (generated === null || attempted === null) return "invalid_ecmwf_timestamp";
  if (generated - nowMs > 5 * 60 * 1000 || attempted - nowMs > 5 * 60 * 1000) {
    return "future_ecmwf_timestamp";
  }
  if (nowMs - generated > MAX_ECMWF_AGE_MS) return "stale_ecmwf_data";
  if (manifest.model_generated_at_kst !== ecmwf.generated_at_kst) {
    return "ecmwf_manifest_timestamp_mismatch";
  }
  if (ecmwf.cities_targeted !== EXPECTED_ECMWF_CITY_COUNT ||
      ecmwf.districts_targeted !== EXPECTED_ECMWF_DISTRICT_COUNT) {
    return "ecmwf_region_scope_mismatch";
  }
  for (const [scope, expected] of [
    ["models", EXPECTED_ECMWF_CITY_COUNT],
    ["district_models", EXPECTED_ECMWF_DISTRICT_COUNT],
  ]) {
    for (const modelName of ["IFS", "AIFS Single"]) {
      if (!modelEntryComplete(ecmwf[scope]?.[modelName], expected)) {
        return `ecmwf_incomplete_${scope}_${modelName.replaceAll(" ", "_")}`;
      }
    }
  }
  if (manifest.ecmwf_models_included !== true ||
      manifest.ecmwf_gu_models_included !== true) {
    return "ecmwf_pdf_appendix_missing";
  }
  return null;
}

export function isFresh(publicForecast, manifest, ecmwf, pdfBytes, nowMs) {
  if (!publicForecast || !manifest) return { ok: false, reason: "missing_result" };
  if (manifest.scope !== "city_only" ||
      manifest.coverage_scope !== "city_district_county") {
    return { ok: false, reason: "wrong_pdf_scope" };
  }
  if (manifest.source_generated_at_kst !== publicForecast.generated_at_kst) {
    return { ok: false, reason: "pdf_not_matching_forecast" };
  }
  if (manifest.source_issue_at_kst !== publicForecast.issue_at_kst) {
    return { ok: false, reason: "pdf_issue_mismatch" };
  }
  const published = parseTimestamp(publicForecast.generated_at_kst);
  const issue = parseTimestamp(publicForecast.issue_at_kst);
  const pdfGenerated = parseTimestamp(manifest.pdf_generated_at_utc);
  if (published === null || issue === null || pdfGenerated === null) {
    return { ok: false, reason: "invalid_timestamp" };
  }
  if (nowMs - published < -5 * 60_000 || nowMs - published > MAX_DATA_AGE_MS) {
    return { ok: false, reason: "stale_or_future_data" };
  }
  if (pdfGenerated < published || pdfGenerated - nowMs > 5 * 60_000 ||
      nowMs - pdfGenerated > MAX_DATA_AGE_MS) {
    return { ok: false, reason: "stale_or_future_pdf" };
  }
  if (issue < expectedIssueUTC(nowMs)) return { ok: false, reason: "new_kma_issue_missing" };

  const attempted = Number(publicForecast.locations_checked);
  const succeeded = Number(publicForecast.locations_succeeded);
  if (attempted !== EXPECTED_KMA_REGION_COUNT ||
      succeeded !== EXPECTED_KMA_REGION_COUNT ||
      Number(manifest.regions_checked) !== EXPECTED_KMA_REGION_COUNT ||
      Number(manifest.regions_succeeded) !== EXPECTED_KMA_REGION_COUNT) {
    return { ok: false, reason: "incomplete_kma_coverage" };
  }
  if (Number(manifest.county_regions_succeeded) !== EXPECTED_KMA_COUNTY_COUNT) {
    return { ok: false, reason: "incomplete_kma_county_coverage" };
  }

  const pdfSize = Number(manifest.pdf_size_bytes);
  if (!hasPdfSignature(pdfBytes) || pdfBytes.byteLength !== pdfSize) {
    return { ok: false, reason: "invalid_or_missing_pdf_bytes" };
  }

  const modelProblem = ecmwfFreshness(ecmwf, manifest, nowMs);
  if (modelProblem) return { ok: false, reason: modelProblem };
  return { ok: true, reason: "already_current" };
}

async function fetchJson(path) {
  const url = `https://raw.githubusercontent.com/${OWNER}/${REPO}/main/data/${path}`;
  const response = await fetch(url, {
    method: "GET",
    headers: { "Accept": "application/json", "Cache-Control": "no-cache" },
    cf: { cacheTtl: 0 },
  });
  if (!response.ok) throw new Error(`Unable to fetch ${path}: HTTP ${response.status}`);
  return response.json();
}

async function fetchPdfBytes() {
  const url = `https://raw.githubusercontent.com/${OWNER}/${REPO}/main/data/rain_snow_latest.pdf`;
  const response = await fetch(url, {
    method: "GET",
    headers: { "Accept": "application/pdf", "Cache-Control": "no-cache" },
    cf: { cacheTtl: 0 },
  });
  if (!response.ok) throw new Error(`Unable to fetch rain_snow_latest.pdf: HTTP ${response.status}`);
  const declaredLength = Number(response.headers.get("content-length"));
  if (Number.isFinite(declaredLength) && declaredLength > MAX_PDF_BYTES) {
    throw new Error("Published PDF exceeds the 5 MiB validation limit");
  }
  const bytes = new Uint8Array(await response.arrayBuffer());
  if (bytes.byteLength > MAX_PDF_BYTES) {
    throw new Error("Published PDF exceeds the 5 MiB validation limit");
  }
  return bytes;
}

export function isActiveWorkflowRun(run, nowMs) {
  const start = Date.parse(run.run_started_at || run.created_at);
  const age = nowMs - start;
  return Number.isFinite(start) && age >= 0 && age < MAX_ACTIVE_WORKFLOW_AGE_MS;
}

async function maybeInProgress(token, nowMs) {
  const url = `https://api.github.com/repos/${OWNER}/${REPO}/actions/workflows/${WORKFLOW}/runs?status=in_progress&per_page=5`;
  try {
    const response = await fetch(url, { headers: {
      "Accept": "application/vnd.github+json",
      "Authorization": `Bearer ${token}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "kma-forecast-external-watchdog",
    }, cf: { cacheTtl: 0 } });
    if (!response.ok) return false;
    const data = await response.json();
    return (data.workflow_runs || []).some((x) => isActiveWorkflowRun(x, nowMs));
  } catch {
    // Status lookup is advisory; do not prevent the fallback on network errors.
    return false;
  }
}

async function dispatch(token) {
  const url = `https://api.github.com/repos/${OWNER}/${REPO}/actions/workflows/${WORKFLOW}/dispatches`;
  const response = await fetch(url, {
    method: "POST",
    headers: {
      "Accept": "application/vnd.github+json",
      "Authorization": `Bearer ${token}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "kma-forecast-external-watchdog",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: "main" }),
  });
  if (response.status !== 204) {
    throw new Error(`GitHub workflow_dispatch failed HTTP ${response.status}`);
  }
}

export async function checkAndDispatch(env, nowMs = Date.now()) {
  if (!env.GITHUB_ACTIONS_TOKEN) throw new Error("Cloudflare Worker secret missing: GITHUB_ACTIONS_TOKEN");
  let result;
  try {
    const [forecast, manifest, ecmwf, pdfBytes] = await Promise.all([
      fetchJson("latest.json"),
      fetchJson("pdf_manifest.json"),
      fetchJson("ecmwf_regional.json"),
      fetchPdfBytes(),
    ]);
    result = isFresh(forecast, manifest, ecmwf, pdfBytes, nowMs);
  } catch (error) {
    // Fail open to the existing collector; never pretend the PDF was checked.
    result = { ok: false, reason: "unable_to_validate_public_feed" };
    console.warn("Source check failed:", String(error).slice(0, 250));
  }
  if (result.ok) {
    console.log("No dispatch; nationwide KMA/ECMWF/PDF are fresh", JSON.stringify(result));
    return "already_current";
  }
  if (await maybeInProgress(env.GITHUB_ACTIONS_TOKEN, nowMs)) {
    console.log("Existing KMA job is active; avoiding duplicate", result.reason);
    return "collector_in_progress";
  }
  await dispatch(env.GITHUB_ACTIONS_TOKEN);
  console.log("Backup GitHub workflow dispatch sent:", result.reason);
  return "dispatched";
}

export default {
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(checkAndDispatch(env, controller.scheduledTime));
  },
};
