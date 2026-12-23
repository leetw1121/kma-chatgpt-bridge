#!/usr/bin/env python3
"""Decide whether to refresh forecasts, rebuild reports, or repair status only.

Scheduled/manual forecast refresh behavior remains source-driven. Ordinary
code pushes do not overwrite a valid PDF just to rerun the renderer; a report
rebuild requires missing outputs or a changed PDF layout version.
"""
import csv
import datetime as dt
import hashlib
import json
import os
from pathlib import Path

from fetch_kma import KST, issues
from create_alert_status import slot_for_issue, compute_status, status_mismatch, national_coverage_safe
from city_forecast import city_csv, city_markdown

ROOT=Path(__file__).resolve().parents[1]
EXPECTED_PDF_LAYOUT_VERSION="unified_kma_ecmwf_v1_coverage_audit"
REQUIRED_REPORT_FILES=(
    "precipitation_only.csv",
    "city_precipitation.csv",
    "ecmwf_kma_coverage.csv",
    "ecmwf_kma_coverage.md",
    "model_agreement_7day.md",
)

def needs_refresh(now, root=ROOT):
    data=root/"data"
    latest=data/"latest.json"
    manifest=data/"pdf_manifest.json"
    pdf=data/"rain_snow_latest.pdf"
    if not (latest.is_file() and manifest.is_file() and pdf.is_file()):
        return True,"missing_output"
    try:
        forecast=json.loads(latest.read_text(encoding="utf-8"))
        summary=json.loads(manifest.read_text(encoding="utf-8"))
        mapping=root/"locations.csv"
        if mapping.exists() and not source_matches_mapping(forecast,mapping):
            return True,"region_scope_changed"
        expected=issues(now)[0]
        issued=dt.datetime.fromisoformat(forecast["issue_at_kst"]).astimezone(KST)
        generated=dt.datetime.fromisoformat(forecast["generated_at_kst"]).astimezone(KST)
        if issued < expected:
            return True,"new_kma_issue"
        if issued!=expected or generated<issued:
            return True,"inconsistent_kma_time"
        if not isinstance(summary,dict):
            return True,"invalid_data"
        if summary.get("scope")!="city_only":
            return True,"incorrect_pdf_scope"
        if summary.get("source_generated_at_kst") != forecast["generated_at_kst"]:
            return True,"pdf_out_of_sync"
        if (now-generated).total_seconds() < 0 or (now-generated).total_seconds() > 4*3600:
            return True,"stale_data"
        checked=forecast.get("locations_checked",0)
        succeeded=forecast.get("locations_succeeded",0)
        if checked<100 or succeeded<checked:
            return True,"partial_region_coverage"
        if pdf.stat().st_size<1000:
            return True,"invalid_pdf"
        with pdf.open("rb") as stream:
            if stream.read(5)!=b"%PDF-":
                return True,"invalid_pdf"
        return False,"already_current"
    except (ValueError,KeyError,TypeError,OSError,IndexError):
        return True,"invalid_data"

def needs_report_rebuild(root=ROOT):
    """Rebuild on code pushes only when report artifacts/layout are obsolete.

    A code-only deployment must not regenerate an already-current PDF after
    its alert slot: doing so changes pdf_generated_at_kst and can turn a
    previously on-time alert into a false late/not-ready status.
    """
    data=root/"data"
    try:
        forecast=json.loads((data/"latest.json").read_text(encoding="utf-8"))
        manifest=json.loads((data/"pdf_manifest.json").read_text(encoding="utf-8"))
        pdf=data/"rain_snow_latest.pdf"
        if not isinstance(manifest,dict):
            return True,"invalid_report_metadata"
        if not pdf.is_file():
            return True,"missing_pdf"
        if manifest.get("pdf_layout_version")!=EXPECTED_PDF_LAYOUT_VERSION:
            return True,"pdf_layout_changed"
        if manifest.get("scope")!="city_only" or manifest.get("coverage_scope")!="city_district_county":
            return True,"pdf_scope_changed"
        if manifest.get("source_generated_at_kst")!=forecast.get("generated_at_kst"):
            return True,"pdf_source_mismatch"
        if manifest.get("source_issue_at_kst")!=forecast.get("issue_at_kst"):
            return True,"pdf_issue_mismatch"
        if manifest.get("regions_checked")!=forecast.get("locations_checked") or manifest.get("regions_succeeded")!=forecast.get("locations_succeeded"):
            return True,"pdf_region_counts_mismatch"
        if pdf.stat().st_size<1000 or pdf.stat().st_size!=manifest.get("pdf_size_bytes"):
            return True,"invalid_pdf_size"
        with pdf.open("rb") as stream:
            if stream.read(5)!=b"%PDF-":
                return True,"invalid_pdf_signature"
        if "pdf_sha256" in manifest and hashlib.sha256(pdf.read_bytes()).hexdigest()!=manifest["pdf_sha256"]:
            return True,"pdf_digest_mismatch"
        if national_coverage_safe(forecast):
            if manifest.get("county_regions_succeeded")!=82:
                return True,"pdf_county_count_mismatch"
            stamp=dt.datetime.fromisoformat(manifest["pdf_generated_at_utc"])
            if stamp.tzinfo is None or stamp<dt.datetime.fromisoformat(forecast["generated_at_kst"]):
                return True,"invalid_pdf_time"
            for name,render in (("city_precipitation.csv",city_csv),("city_precipitation.md",city_markdown)):
                path=data/name
                if not path.is_file() or path.read_text(encoding="utf-8-sig")!=render(forecast):
                    return True,"stale_"+name
        for name in REQUIRED_REPORT_FILES:
            if not (data/name).is_file() or (data/name).stat().st_size==0:
                return True,"missing_report_file_"+name
        if manifest.get("ecmwf_kma_coverage_rows")!=manifest.get("kma_unified_date_rows"):
            return True,"coverage_audit_rows_mismatch"
        return False,"reports_current"
    except (OSError,ValueError,KeyError,TypeError):
        return True,"invalid_report_metadata"


def needs_alert_status_refresh(root=ROOT,now=None):
    """Recompute the status from the source and published PDF for comparison.

    This deliberately leaves the already-published PDF and its original
    creation time untouched.
    """
    data=root/"data"
    try:
        forecast=json.loads((data/"latest.json").read_text(encoding="utf-8"))
        manifest=json.loads((data/"pdf_manifest.json").read_text(encoding="utf-8"))
        status=json.loads((data/"alert_status.json").read_text(encoding="utf-8"))
        checked=dt.datetime.fromisoformat(status["status_generated_at_kst"])
        if checked.tzinfo is None:
            return True,"status_timestamp_missing_timezone"
        if now is not None and checked>now:
            return True,"future_status_timestamp"
        if status.get("schema_version")!=1 or status.get("checks_passed") is not True:
            return True,"status_schema_or_integrity_mismatch"
        reason=status.get("reason")
        if "reason" not in status:
            return True,"status_reason_missing"
        if status.get("pdf_ready") is True and reason!="all_checks_passed":
            return True,"status_success_reason_mismatch"
        if status.get("pdf_ready") is False and (not isinstance(reason,str) or not reason.strip()):
            return True,"status_failure_reason_missing"
        if "target_alert_slot_kst" not in status:
            return True,"status_slot_diagnostics_missing_or_invalid"
        expected=compute_status(forecast,manifest,data/"rain_snow_latest.pdf",now=checked)
        mismatch=status_mismatch(status,expected)
        if mismatch:
            return True,"status_mismatch_"+mismatch
        return False,"status_current"
    except (OSError,ValueError,KeyError,TypeError):
        return True,"status_needs_refresh"


def needs_ecmwf_retry(now,root=ROOT):
    """Retry external models when KMA PDF is current but ECMWF is incomplete.

    Never re-fetch KMA or accept stale KMA source solely for a model retry.
    Calls are rate-limited by the last model collection attempt (>=7 min).
    """
    # A failed model-only run never overwrites verified regional data.
    try:
        notice=json.loads((root/"data/last_failed_issue.json").read_text(encoding="utf-8"))
        if (notice.get("status")=="failed" and notice.get("ecmwf_retry_at_kst")
                and dt.datetime.fromisoformat(notice["failed_at_kst"])<=now
                <dt.datetime.fromisoformat(notice["ecmwf_retry_at_kst"])):
            return False,"reference_429_cooldown"
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        pass
    path=root/"data/ecmwf_regional.json"
    if not path.is_file():
        return True,"missing_model_output"
    try:
        result=json.loads(path.read_text(encoding="utf-8"))
        last_attempt=result.get("last_attempt_at_kst",result["generated_at_kst"])
        attempted=dt.datetime.fromisoformat(last_attempt).astimezone(KST)
        elapsed=(now-attempted).total_seconds()
        if elapsed<0:
            return False,"invalid_future_model_timestamp"
        if result.get("rate_limited"):
            # Respect upstream HTTP 429 instead of triggering fresh national
            # requests every ten minutes. Retry-After takes precedence;
            # otherwise a conservative 30-minute cooling period.
            delay=max(30*60,result.get("retry_after_seconds",0))
            if elapsed<delay:
                return False,"provider_429_cooldown"
        if elapsed<7*60:
            return False,"recent_model_attempt"
        if (result.get("cities_targeted")!=167 or
            result.get("districts_targeted")!=109):
            return True,"model_region_scope_changed"
        if result.get("fallback_recent_success") or result.get("partial_recent_reuse"):
            # Cached locations are not confirmed fresh provider responses;
            # schedule retries after the appropriate cooldown.
            return True,"cached_model_needs_fresh_sample"
        generated=dt.datetime.fromisoformat(result["generated_at_kst"]).astimezone(KST)
        if (now-generated).total_seconds()>3*3600:
            return True,"model_data_stale"
        for collection,target in (("models",167),("district_models",109)):
            for model in ("IFS","AIFS Single"):
                entry=(result.get(collection) or {}).get(model) or {}
                if (entry.get("cities_requested")!=target or
                    entry.get("cities_succeeded",0)<target):
                    return True,"partial_ecmwf_coverage"
        return False,"all_models_complete"
    except (ValueError,KeyError,TypeError,OSError):
        return True,"invalid_model_status"

def source_matches_mapping(source,mapping):
    with mapping.open(encoding="utf-8-sig",newline="") as stream:
        expected=list(csv.DictReader(stream))
    def identities(rows):
        return sorted((r["name"],r["level"],str(r["nx"]),str(r["ny"])) for r in rows)
    return (national_coverage_safe(source) and
            identities(source["locations"])==identities(expected))


def reusable_current_source(root,now,latest):
    """Missing reports alone should not cause a nationwide API refresh."""
    try:
        source=json.loads((root/"data/latest.json").read_text(encoding="utf-8"))
        issued=dt.datetime.fromisoformat(source["issue_at_kst"])
        generated=dt.datetime.fromisoformat(source["generated_at_kst"])
        return (issued==latest and issued<=generated<=now and
                now-generated<=dt.timedelta(hours=4) and
                source_matches_mapping(source,root/"locations.csv"))
    except (OSError,ValueError,KeyError,TypeError):
        return False


def can_render_existing_snapshot(root):
    """A code-only push may reuse valid source even if a new issue is due.

    The normal scheduled run remains responsible for freshness. Never treat
    an invalid/missing KMA JSON as a usable report source.
    """
    path=root/"data/latest.json"
    try:
        source=json.loads(path.read_text(encoding="utf-8"))
        labels=source.get("locations")
        checked=source["locations_checked"]
        succeeded=source["locations_succeeded"]
        if (not isinstance(labels,list) or checked<100 or succeeded<100
            or succeeded>checked or len(labels)!=succeeded):
            return False
        observed=[entry["name"] for entry in labels]
        if len(observed)!=len(set(observed)):
            return False
        if (dt.datetime.fromisoformat(source["generated_at_kst"]).tzinfo is None
            or dt.datetime.fromisoformat(source["issue_at_kst"]).tzinfo is None):
            return False
        mapping=root/"locations.csv"
        if mapping.is_file() and not source_matches_mapping(source,mapping):
            return False
        return True
    except (OSError,ValueError,KeyError,TypeError):
        return False


def decide_run(now,event_name,root=ROOT):
    """Separate provider collection, report rebuilding and status-only repair.

    A valid code push does not regenerate a current PDF. It rebuilds reports
    only if the published layout/output set is obsolete; if just the alert
    status schema is old, it refreshes alert_status.json without touching the
    PDF creation timestamp. Scheduled/manual collection behavior is unchanged.
    """
    render_only=False
    status_only=False
    latest=issues(now)[0]
    is_alert_issue=latest.hour==slot_for_issue(latest)[1]
    retry_issue=os.getenv("KMA_RETRY_ISSUE")
    if retry_issue:
        if not is_alert_issue or latest.isoformat()!=retry_issue:
            return {"needed":False,"ecmwf_retry":False,"ecmwf_fetch":False,
                    "render_only":False,"status_only":False,"scheduled_issue":"",
                    "reason":"retry_issue_expired","ecmwf_reason":"retry_issue_expired"}
        # Re-read current main before retrying: do not replace a completed
        # release or allow a delayed runner to collect the next release.
        event_name="schedule"
    # A backup dispatch can sit behind another collector. Recheck the
    # published snapshot after acquiring the workflow concurrency lock.
    if (event_name=="workflow_dispatch" and is_alert_issue and
            reusable_current_source(root,now,latest)):
        event_name="schedule"
    if event_name=="schedule":
        if not is_alert_issue:
            # A delayed GitHub cron can land on the intermediate 02/08/14/20
            # release. It cannot produce a PDF for any of the four reminders.
            return {"needed":False,"ecmwf_retry":False,"ecmwf_fetch":False,
                    "render_only":False,"status_only":False,
                    "reason":"outside_alert_issue","ecmwf_reason":"outside_alert_issue"}
    if event_name=="workflow_dispatch":
        kma_needed,reason=True,"manual_kma_refresh"
    elif (event_name=="push" and
          os.getenv("KMA_ONE_SHOT_RECOVERY","false").lower()=="true"):
        kma_needed,reason=True,"explicit_one_shot_kma_recovery"
    elif event_name=="push":
        if can_render_existing_snapshot(root):
            rebuild,why=needs_report_rebuild(root)
            if rebuild:
                kma_needed,reason=False,"code_change_requires_report_rebuild:"+why
                render_only=True
            else:
                kma_needed=False
                status_only,status_reason=needs_alert_status_refresh(root,now)
                reason=("code_change_status_only:"+status_reason if status_only
                        else "code_change_no_data_rebuild")
        else:
            kma_needed,reason=True,"invalid_snapshot_force_refresh"
    else:
        kma_needed,reason=needs_refresh(now,root)
        if (event_name=="schedule" and kma_needed and
                reason in {"missing_output","incorrect_pdf_scope","pdf_out_of_sync","invalid_pdf","invalid_data"}
                and reusable_current_source(root,now,latest)):
            kma_needed=False
    model_needed,model_reason=needs_ecmwf_retry(now,root)
    model_fetch=bool(model_needed and (kma_needed or event_name=="schedule"))
    model_retry=bool(not kma_needed and event_name=="schedule" and model_fetch)
    if event_name=="schedule" and not kma_needed and not model_retry:
        # A fresh KMA snapshot does not imply that its PDF or alert metadata
        # survived publication. Repair locally without another provider call.
        render_only,why=needs_report_rebuild(root)
        if render_only:
            reason="schedule_report_rebuild:"+why
        else:
            status_only,why=needs_alert_status_refresh(root,now)
            if status_only:
                reason="schedule_status_only:"+why
    return {
        # Pin the same release for both the external backup and scheduled
        # collector. Failure notices must refer to exactly what was requested.
        "scheduled_issue":latest.isoformat() if is_alert_issue and kma_needed else "",
        "needed":kma_needed,
        "ecmwf_retry":model_retry,
        "ecmwf_fetch":model_fetch,
        "render_only":render_only,
        "status_only":status_only,
        "reason":reason,
        "ecmwf_reason":model_reason
    }

def main():
    now=dt.datetime.now(KST)
    plan=decide_run(now,os.getenv("GITHUB_EVENT_NAME","schedule"))
    for k,v in plan.items():
        print(k+"="+(str(v).lower() if isinstance(v,bool) else str(v)))

if __name__=="__main__":
    main()
