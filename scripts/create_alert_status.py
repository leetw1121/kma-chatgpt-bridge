#!/usr/bin/env python3
"""Publish one tiny deterministic PDF status for each scheduled ChatGPT reminder.

Only official KMA issue hours 23,05,11,17 can satisfy the next matching
23:50/05:50/11:50/17:50 reminder; intermediate issues 02/08/14/20 cannot
be advertised as the latest for a reminder. No network access needed.
"""
import datetime as dt
import hashlib
import json
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT=Path(__file__).resolve().parents[1]
KST=ZoneInfo("Asia/Seoul")
PDF=ROOT/"data/rain_snow_latest.pdf"
STATUS=ROOT/"data/alert_status.json"

def slot_for_issue(issue):
    issue=issue.astimezone(KST)
    h=issue.hour
    if h in (20,23):
        return dt.datetime.combine(issue.date()+dt.timedelta(days=1),
                                   dt.time(0,30,tzinfo=KST)),23
    if h in (2,5):
        return dt.datetime.combine(issue.date(),dt.time(6,30,tzinfo=KST)),5
    if h in (8,11):
        return dt.datetime.combine(issue.date(),dt.time(12,30,tzinfo=KST)),11
    if h in (14,17):
        return dt.datetime.combine(issue.date(),dt.time(18,30,tzinfo=KST)),17
    raise ValueError("UNRECOGNIZED_KMA_ISSUE_HOUR")

EXPECTED_REGION_LEVEL_COUNTS={"gu":109,"city":65,"gun":82}
EXPECTED_KMA_REGION_COUNT=sum(EXPECTED_REGION_LEVEL_COUNTS.values())

def national_coverage_safe(forecast):
    """Only the complete official 256-region gu/city/gun snapshot is alert-ready."""
    checked=forecast.get("locations_checked")
    succeeded=forecast.get("locations_succeeded")
    locations=forecast.get("locations")
    if (checked!=EXPECTED_KMA_REGION_COUNT or
        succeeded!=EXPECTED_KMA_REGION_COUNT or
        not isinstance(locations,list) or
        len(locations)!=EXPECTED_KMA_REGION_COUNT):
        return False
    names=[item.get("name") for item in locations if isinstance(item,dict)]
    if len(names)!=EXPECTED_KMA_REGION_COUNT or any(not name for name in names):
        return False
    if len(set(names))!=EXPECTED_KMA_REGION_COUNT:
        return False
    levels={level:sum(item.get("level")==level for item in locations)
            for level in EXPECTED_REGION_LEVEL_COUNTS}
    return levels==EXPECTED_REGION_LEVEL_COUNTS


def status_mismatch(status,expected):
    """Compare all publisher fields, including nulls and JSON types (true != 1)."""
    for field,value in expected.items():
        if field not in status or type(status[field]) is not type(value) or status[field]!=value:
            return field
    return None


def compute_status(forecast,manifest,pdf_path,now=None):
    now=now or dt.datetime.now(KST)
    def local(stamp):
        value=dt.datetime.fromisoformat(stamp)
        if value.tzinfo is None:
            raise ValueError("Forecast and PDF timestamps must include timezone")
        return value.astimezone(KST)
    issue=local(forecast["issue_at_kst"])
    generated=local(forecast["generated_at_kst"])
    pdf_time=local(manifest["pdf_generated_at_utc"])
    slot,expected_hour=slot_for_issue(issue)
    # Retain the old +90 minute slot as a file identifier for existing readers.
    notification=slot-dt.timedelta(minutes=40)
    payload=pdf_path.read_bytes() if pdf_path.is_file() else b""
    digest=hashlib.sha256(payload).hexdigest()
    report={
        "schema_version":1,
        "pdf_ready":False,
        "notification_at_kst":notification.isoformat(),
        "pdf_generated_by_notification":pdf_time<=notification,
        "pdf_sha256":digest,
        "ready_for_alert_slot_kst":None,
        "expected_kma_issue_hour_kst":expected_hour,
        "source_issue_at_kst":issue.isoformat(),
        "source_generated_at_kst":generated.isoformat(),
        "pdf_generated_at_kst":pdf_time.isoformat(),
        # Timestamp of this readiness evaluation, distinct from the KMA
        # retrieval and PDF build timestamps. This lets delayed ChatGPT
        # reminder runs distinguish a newer published slot from a missing
        # update for their original scheduled slot.
        "status_generated_at_kst":now.astimezone(KST).isoformat(),
        "pdf_size_bytes":manifest.get("pdf_size_bytes"),
        "regions_succeeded":forecast.get("locations_succeeded"),
        "regions_checked":forecast.get("locations_checked"),
        "county_succeeded":sum(item.get("level")=="gun" for item in (forecast.get("locations") or [])),
        "coverage_partial":not national_coverage_safe(forecast),
        # Do not advertise a PDF generated AFTER its intended alert slot as
        # ready for that already-missed slot. This is not a delivery receipt:
        # GitHub publication and the ChatGPT alert are separate actions.
        "pdf_generated_before_alert_slot":pdf_time<=slot,
        "late_pdf_for_alert_slot":pdf_time>slot,
    }
    integrity_checks={
      "correct_pdf_scope":manifest.get("scope")=="city_only",
      "pdf_matches_source":manifest.get("source_issue_at_kst")==forecast["issue_at_kst"]
                             and manifest.get("source_generated_at_kst")==forecast["generated_at_kst"],
      "times_ordered":issue<=generated<=pdf_time<=now,
      "all_256_regions_complete":national_coverage_safe(forecast),
      "manifest_national_scope_matches":(
          manifest.get("coverage_scope")=="city_district_county"
          and manifest.get("regions_checked")==forecast.get("locations_checked")
          and manifest.get("regions_succeeded")==forecast.get("locations_succeeded")
          and manifest.get("county_regions_succeeded")==EXPECTED_REGION_LEVEL_COUNTS["gun"]),
      "valid_pdf":pdf_path.is_file() and pdf_path.stat().st_size>=1000
                  and pdf_path.stat().st_size==manifest.get("pdf_size_bytes")
                  and payload.startswith(b"%PDF-")
                  and manifest.get("pdf_sha256",digest)==digest,
    }
    # Integrity and alert-slot readiness are deliberately separate:
    # an intermediate KMA issue can be a valid collection/PDF while still
    # being the wrong issue for the next notification.
    slot_checks={
      "kma_issue_hour_matches_expected":issue.hour==expected_hour and not (issue.minute or issue.second or issue.microsecond),
      "pdf_created_before_target_slot":pdf_time<=slot,
    }
    integrity_ok=all(integrity_checks.values())
    slot_ready=all(slot_checks.values())
    failed_integrity=[name for name,passed in integrity_checks.items() if not passed]
    failed_slot=[]
    if not slot_checks["kma_issue_hour_matches_expected"]:
        failed_slot.append("kma_issue_hour_mismatch")
    if not slot_checks["pdf_created_before_target_slot"]:
        failed_slot.append("pdf_generated_after_target_slot")
    failure_codes=failed_integrity+failed_slot

    report.update({
        # Compatibility field: checks_passed has always meant document/source
        # integrity, not that this artifact is ready for a specific alert slot.
        "checks_passed":integrity_ok,
        "integrity_checks_passed":integrity_ok,
        "slot_readiness_checks_passed":slot_ready,
        "target_alert_slot_kst":slot.isoformat(),
        "actual_kma_issue_hour_kst":issue.hour,
        "failed_integrity_checks":failed_integrity,
        "failed_slot_checks":failed_slot,
        "pdf_ready":integrity_ok and slot_ready,
    })
    if report["pdf_ready"]:
        report["ready_for_alert_slot_kst"]=slot.isoformat()
        report["reason"]="all_checks_passed"
    else:
        # Failure names describe the failed condition, never the positive
        # predicate that happened to evaluate to false.
        report["reason"]=",".join(failure_codes) or "alert_slot_not_ready"
    return report

def main():
    forecast=json.loads((ROOT/"data/latest.json").read_text(encoding="utf-8"))
    manifest=json.loads((ROOT/"data/pdf_manifest.json").read_text(encoding="utf-8"))
    status=compute_status(forecast,manifest,PDF)
    STATUS.write_text(json.dumps(status,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print("PDF reminder status:",status["pdf_ready"],
          "slot:",status["ready_for_alert_slot_kst"],
          "issue:",status["source_issue_at_kst"])
    if not status["checks_passed"]:
        raise SystemExit("PDF_STATUS_INVALID: "+status.get("reason","unknown"))

if __name__=="__main__":
    main()
