"""Publish only the identity of a failed collection, never an unverified PDF."""
import datetime as dt
import json
import os
import sys
from pathlib import Path

from create_alert_status import KST, slot_for_issue


def record(root, issue_text, fetch_outcome, run_id, now, model_outcome="", cooldown=""):
    issue=dt.datetime.fromisoformat(issue_text)
    if issue.tzinfo is None:
        raise ValueError("Missing issue timezone")
    issue=issue.astimezone(KST)
    if (issue.hour!=slot_for_issue(issue)[1] or issue.minute or issue.second or
            issue.microsecond or issue>now or not str(run_id).isdecimal()):
        raise ValueError("Invalid release or run identifier")
    data=root/"data"
    path=data/"last_failed_issue.json"
    # A newer issue or successful replay always wins over a late failing run.
    previous_failure={}
    for file in (data/"alert_status.json",path):
        if not file.exists():
            continue
        prior=json.loads(file.read_text(encoding="utf-8"))
        if file==path:
            previous_failure=prior
        stamp=dt.datetime.fromisoformat(prior["source_issue_at_kst"])
        if stamp>issue or (stamp==issue and file!=path and prior.get("checks_passed") is True):
            return False
    result={"schema_version":1,"status":"failed","source_issue_at_kst":issue.isoformat(),
            "failed_at_kst":now.astimezone(KST).isoformat(),"run_id":str(run_id),
            "stage":{"failure":"kma_fetch","success":"post_collection"}.get(fetch_outcome,"setup")}
    if model_outcome=="failure":
        result["stage"]="model_reference"
        result["kma_grids_received"]=0
    if model_outcome=="failure" and cooldown.isdecimal():
        result["stage"]="ecmwf_http_429"
        result["ecmwf_retry_at_kst"]=(now+dt.timedelta(seconds=int(cooldown))).astimezone(KST).isoformat()
    elif previous_failure.get("ecmwf_retry_at_kst"):
        # A later failure must not renew or erase a still-active cooling period.
        until=dt.datetime.fromisoformat(previous_failure["ecmwf_retry_at_kst"])
        if until>now:
            result["ecmwf_retry_at_kst"]=until.isoformat()
    path.write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
    return True


if __name__=="__main__":
    record(Path(sys.argv[1]),os.environ["ISSUE"],os.environ["FETCH_OUTCOME"],
           os.environ["GITHUB_RUN_ID"],dt.datetime.now(KST),
           os.getenv("MODEL_OUTCOME",""),os.getenv("MODEL_COOLDOWN",""))
