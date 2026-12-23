"""Keep an independent ECMWF PDF separate from every KMA source and release."""
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path

from check_freshness import needs_ecmwf_retry
from create_alert_status import slot_for_issue, KST
from ecmwf_city_locations import build_city_locations, build_district_locations
from fetch_ecmwf import collect, MODELS

ROOT=Path(__file__).resolve().parents[1]


def verify(model,issue,now):
    stamp=dt.datetime.fromisoformat(model["generated_at_kst"])
    if (issue.tzinfo is None or issue.utcoffset()!=dt.timedelta(hours=9)
        or issue.hour!=slot_for_issue(issue)[1] or issue.minute or issue.second or issue.microsecond
        or stamp.tzinfo is None or not issue<=stamp<=now<issue+dt.timedelta(hours=3)
        or model["cities_targeted"]!=167 or model["districts_targeted"]!=109):
        raise ValueError("Wrong ECMWF collection window or mapping")
    counts={}
    for scope,points in [("models",build_city_locations()),("district_models",build_district_locations())]:
        seen=set()
        for name,entry in model[scope].items():
            records=entry.get("records",[])
            if not records:
                continue
            if (name not in MODELS or entry["status"]!="verified"
                or entry["cities_succeeded"]!=len(records)):
                raise ValueError("Unverified ECMWF source")
            names=set()
            for row in records:
                label=row["city"]
                observed=dt.datetime.fromisoformat(row.get("collected_at_kst",stamp.isoformat()))
                if (label not in points or label in names or not row["days"]
                    or row.get("cached_from_previous_run") or not issue<=observed<=now):
                    raise ValueError("Duplicate, stale or unknown model location")
                for date,day in row["days"].items():
                    if (not stamp.date()<=dt.date.fromisoformat(date)<=(stamp+dt.timedelta(hours=168)).date()
                            or not 1<=day["forecast_hours"]<=24):
                        raise ValueError("Invalid model hours")
                    for field in (["precip_mm","snowfall_cm"] if day.get("snowfall_valid") else ["precip_mm"]):
                        v=day[field]
                        if type(v) not in (int,float) or not math.isfinite(v) or v<0:
                            raise ValueError("Invalid model measurement")
                names.add(label)
            seen.update(names)
        counts[scope]=len(seen)
    if not any(counts.values()):
        raise ValueError("No current verified ECMWF data")
    return counts


def already_available(root,issue):
    for name in ("alert_status","provisional_status","ecmwf_only_status"):
        path=root/"data"/(name+".json")
        if not path.exists():
            continue
        status=json.loads(path.read_text(encoding="utf-8"))
        key="target_issue_at_kst" if name=="ecmwf_only_status" else "source_issue_at_kst"
        if dt.datetime.fromisoformat(status[key])>=issue and status.get("integrity_checks_passed"):
            return True
    return False


def render(model,issue,counts,directory):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.platypus import BaseDocTemplate,Frame,PageTemplate
    from create_city_pdf import fonts,styles,P,model_section,paginate,INK
    fonts()
    st=styles()
    path=directory/"rain_snow_ecmwf.pdf"
    when=dt.datetime.fromisoformat(model["generated_at_kst"]).astimezone(KST)
    def header(canvas,doc):
        canvas.saveState()
        canvas.setFillColor(INK)
        canvas.setFont("KoBold",9)
        canvas.drawString(18*mm,282*mm,f"ECMWF 모델 참고용   |   기상청 자료 미수집   |   {when:%Y.%m.%d %H:%M} 수집")
        canvas.drawRightString(192*mm,282*mm,f"{doc.page}쪽")
        canvas.setFont("Ko",8)
        canvas.drawString(18*mm,12*mm,"Open-Meteo.com · ECMWF  |  한국시간  |  미제공은 강수량 0을 의미하지 않습니다.")
        canvas.restoreState()
    doc=BaseDocTemplate(str(path),pagesize=A4,leftMargin=18*mm,rightMargin=18*mm,
                         topMargin=24*mm,bottomMargin=20*mm,title="ECMWF 7일 비·눈 모델 참고 예보")
    frame=Frame(doc.leftMargin,doc.bottomMargin,doc.width,doc.height,
                leftPadding=0,rightPadding=0,topPadding=0,bottomPadding=0)
    doc.addPageTemplates(PageTemplate(id="model",frames=frame,onPage=header))
    story=[P("ECMWF 7일 비·눈 모델 참고 예보",st["title"]),
           P(f"{issue:%Y년 %m월 %d일 %H시} 회차의 기상청 자료를 수집하지 못해 별도로 조회한 모델 예보입니다.",st["note"]),
           P(f"조회 지점   시·군 {counts['models']}/167   구 {counts['district_models']}/109   |   비·눈이 예상되는 지점만 표시합니다.",st["note"])]
    # The join needs a freshness reference only. No KMA forecast is fabricated.
    ref={"generated_at_kst":model["generated_at_kst"]}
    appendix,stats=model_section(ref,model,st)
    if appendix:
        story.extend(appendix[2:])  # omit the appendix's page break and duplicate title
    else:
        story.append(P("조회된 모델 자료에서 비·눈 예상 지점이 확인되지 않았습니다.",st["note"]))
    doc.build(paginate(story))
    pdf=path.read_bytes()
    if len(pdf)<1000 or not pdf.startswith(b"%PDF-") or not pdf.rstrip().endswith(b"%%EOF"):
        raise ValueError("Incomplete model PDF")
    return dict(schema_version=1,status="ecmwf_only",kma_grids_received=0,
                target_issue_at_kst=issue.isoformat(),model_collected_at_kst=when.isoformat(),
                pdf_generated_at_kst=dt.datetime.now(KST).isoformat(),cities_succeeded=counts["models"],
                districts_succeeded=counts["district_models"],wet_date_rows=stats["rows"],
                pdf_filename=path.name,pdf_sha256=hashlib.sha256(pdf).hexdigest(),pdf_size_bytes=len(pdf),
                integrity_checks_passed=True)


def check_empty_throttle(model):
    if model.get("rate_limited") and not any(
        entry.get("records") for scope in ("models","district_models")
        for entry in model[scope].values()
    ):
        delay=max(1800,int(model.get("retry_after_seconds") or 0))
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"],"a",encoding="utf-8") as out:
                print(f"cooldown={delay}",file=out)
        raise ValueError("ECMWF provider HTTP 429 without usable data")


def main():
    issue=dt.datetime.fromisoformat(os.environ["KMA_SCHEDULED_ISSUE"])
    if (os.environ.get("KMA_RETRY_ISSUE")!=issue.isoformat()
            or os.environ.get("KMA_MODEL_ONLY")!="true"):
        raise ValueError("Requires two unsuccessful KMA probe rounds")
    now=dt.datetime.now(KST)
    if not issue<=now<issue+dt.timedelta(hours=3):
        raise ValueError("Expired release")
    if already_available(ROOT,issue):
        print("Current report already exists")
        return 10
    needed,reason=needs_ecmwf_retry(now,ROOT)
    if needed:
        model=collect(now,priorities=[])
        check_empty_throttle(model)
    else:
        print("No new model request:",reason)
        if reason=="reference_429_cooldown":
            raise ValueError("ECMWF reference cooldown still active")
        model=json.loads((ROOT/"data/ecmwf_regional.json").read_text(encoding="utf-8"))
    counts=verify(model,issue,dt.datetime.now(KST))
    status=render(model,issue,counts,ROOT/"data")
    (ROOT/"data/ecmwf_only_status.json").write_text(json.dumps(status,indent=2)+"\n",encoding="utf8")
    print("Verified ECMWF-only report",issue.isoformat(),counts)


if __name__=="__main__":
    raise SystemExit(main())
