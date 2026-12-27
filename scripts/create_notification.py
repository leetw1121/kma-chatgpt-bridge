"""Create a small per-issue link from an already committed, verified PDF."""
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from create_alert_status import KST
from validate_generated_outputs import validate

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://github.com/leetw1121/kma-chatgpt-bridge/raw"
PDF = "data/rain_snow_latest.pdf"
SOURCES = (
    "locations.csv", PDF, "data/alert_status.json", "data/latest.json",
    "data/pdf_manifest.json", "data/ecmwf_regional.json", "data/precipitation_only.csv",
    "data/city_precipitation.csv", "data/city_precipitation.md",
    "data/ecmwf_kma_coverage.csv", "data/model_agreement_7day.md",
)


def notice(status, sha, pdf, now):
    """Use the release timestamp, never the local date or the legacy +90 min slot."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Invalid release commit")
    issue, source, generated, checked = [
        dt.datetime.fromisoformat(status[k]) for k in (
            "source_issue_at_kst", "source_generated_at_kst",
            "pdf_generated_at_kst", "status_generated_at_kst")
    ]
    if any(t.tzinfo is None for t in (issue, source, generated, checked, now)):
        raise ValueError("Missing timezone")
    issue = issue.astimezone(KST)
    scheduled = issue + dt.timedelta(minutes=50)
    if not (issue <= source <= generated <= checked <= now
            and issue.hour in (5, 11, 17, 23)
            and not (issue.minute or issue.second or issue.microsecond)
            and status["notification_at_kst"] == scheduled.isoformat()):
        raise ValueError("Invalid notification window")
    if not (status["checks_passed"] is True and status["integrity_checks_passed"] is True
            and status["failed_integrity_checks"] == []
            and status["regions_checked"] == status["regions_succeeded"] == 256
            and status["county_succeeded"] == 82 and status["coverage_partial"] is False
            and status["pdf_size_bytes"] == len(pdf) >= 1000
            and pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF")
            and status["pdf_sha256"] == hashlib.sha256(pdf).hexdigest()):
        raise ValueError("Invalid nationwide PDF")
    late = generated > issue + dt.timedelta(minutes=90)
    if (status["pdf_ready"] is not (not late) or status["late_pdf_for_alert_slot"] is not late
            or status["failed_slot_checks"] != (["pdf_generated_after_target_slot"] if late else [])):
        raise ValueError("Inconsistent release status")
    return {
        "schema_version": 1, "status": "verified_full",
        "source_issue_at_kst": issue.isoformat(), "notification_at_kst": scheduled.isoformat(),
        "pdf_generated_at_kst": generated.astimezone(KST).isoformat(),
        "regions_succeeded": 256, "county_succeeded": 82,
        "integrity_checks_passed": True, "pdf_size_bytes": len(pdf),
        "pdf_sha256": status["pdf_sha256"], "commit_sha": sha,
        "pdf_url": f"{BASE}/{sha}/{PDF}",
        "title": f"{issue.year}년 {issue.month}월 {issue.day}일 {issue:%H}시 발표 전국 시·구·군 비·눈 예보 PDF 다운로드",
    }


def publish(root, ref="HEAD"):
    # Read the exact Git objects referenced by the URL, not working-tree files.
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)

    sha = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp)
        (snapshot / "data").mkdir()
        for name in SOURCES:
            (snapshot / name).write_bytes(git("show", f"{sha}:{name}"))
        validate(snapshot)
        status = json.loads((snapshot / "data/alert_status.json").read_text(encoding="utf-8"))
        result = notice(status, sha, (snapshot / PDF).read_bytes(), dt.datetime.now(KST))
    issue = dt.datetime.fromisoformat(result["source_issue_at_kst"])
    path = Path("data/alerts") / f"{issue:%Y%m%d%H}.json"
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


if __name__ == "__main__":
    print(publish(ROOT, *sys.argv[1:]))
