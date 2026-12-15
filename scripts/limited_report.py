"""Publish an explicitly separate KMA-only report from validated grid rows."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path

from create_alert_status import national_coverage_safe, slot_for_issue
from fetch_kma import KST, load_locations, RETRYABLE_GRID_ERRORS

ROOT=Path(__file__).resolve().parents[1]


def verify(data,issue,now,*,archive=False):
    """Determine omissions from the official mapping, never from warnings."""
    official=load_locations()
    if not national_coverage_safe(dict(locations=official,locations_checked=len(official),
                                       locations_succeeded=len(official))):
        raise ValueError("Bad national mapping")
    expected={p["name"]:(p["level"],p["nx"],p["ny"]) for p in official}
    grids={(p["nx"],p["ny"]) for p in official}
    generated=dt.datetime.fromisoformat(data["generated_at_kst"])
    start=dt.datetime.fromisoformat(data["collection_started_at_kst"])
    if (issue.tzinfo is None or issue.utcoffset()!=dt.timedelta(hours=9)
            or issue!=issue.replace(minute=0,second=0,microsecond=0)
            or issue.hour!=slot_for_issue(issue)[1]
            or data["issue_at_kst"]!=issue.isoformat()
            or not issue<=start<=generated<=now or generated-issue>dt.timedelta(days=1)
            or data["source"]!="KMA getVilageFcst"):
        raise ValueError("Wrong forecast issue or collection window")
    seen=set()
    present=set()
    for p in data["locations"]:
        name=p["name"]
        if (name in seen or expected.get(name)!=(p["level"],p["nx"],p["ny"])
                or not p["days"]):
            raise ValueError("Unverified location")
        seen.add(name)
        present.add((p["nx"],p["ny"]))
    absent=grids-present
    missing=sorted(set(expected)-seen)
    reasons=data["failed_grid_reasons"]
    if (not 0<=len(absent)<=4 or (not archive and not absent) or len(grids)!=224
            or not len(seen)>=244 or data["locations_checked"]!=len(official)
            or data["unique_grids_checked"]!=len(grids)
            or data["unique_grids_succeeded"]!=len(present)
            or data["locations_succeeded"]!=len(seen)
            or any(expected[name][1:] not in absent for name in missing)
            or not set(reasons)<=RETRYABLE_GRID_ERRORS or sum(reasons.values())!=len(absent)
            or data["provider_circuit_open"] or data["collection_time_budget_exceeded"]):
        raise ValueError("Invalid partial coverage")
    return missing


def render(data,issue,missing,path):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import BaseDocTemplate,Frame,PageTemplate,Spacer
    from create_city_pdf import fonts,styles,P,kma_unified_tables,INK,MID,paginate
    from create_precip_report import rows
    fonts()
    st=styles()
    title="비·눈 예보 임시본" if missing else "비·눈 예보 복구본"
    tag=f"{title}   |   {issue:%Y.%m.%d  %H시} 발표   |   {len(data['locations'])}/256개 지역"
    accent=colors.HexColor("#9B410A") if missing else MID
    def header(canvas,doc):
        canvas.saveState()
        canvas.setFillColor(accent)
        canvas.setFont("KoBold",9)
        canvas.drawString(18*mm,282*mm,tag)
        canvas.drawRightString(192*mm,282*mm,f"{doc.page}쪽")
        canvas.setStrokeColor(accent)
        canvas.line(18*mm,279*mm,192*mm,279*mm)
        canvas.setFillColor(INK)
        canvas.setFont("Ko",8)
        canvas.drawString(18*mm,12*mm,"기상청 단기예보  ·  한국시간  |  "+(
            "미수집 지역은 첫 페이지 참조  ·  강수 여부 미확인" if missing else "기존 발표 회차 복구 자료"))
        canvas.restoreState()
    doc=BaseDocTemplate(str(path),pagesize=A4,leftMargin=18*mm,rightMargin=18*mm,
                         topMargin=24*mm,bottomMargin=20*mm,title=tag)
    frame=Frame(doc.leftMargin,doc.bottomMargin,doc.width,doc.height,
                leftPadding=0,rightPadding=0,topPadding=0,bottomPadding=0)
    doc.addPageTemplates(PageTemplate(id="limited",frames=frame,onPage=header))
    story=[P(title,st["title"])]
    if missing:
        notice=ParagraphStyle("missing",parent=st["note"],fontName="KoBold",
                              fontSize=10,leading=16,textColor=accent,wordWrap="CJK")
        story.extend([P("미수집 지역  ·  "+" / ".join(missing),notice),
                      P("이 지역은 비·눈 여부를 확인하지 못했습니다. 표에 없더라도 강수량을 0으로 해석하지 마세요.",st["note"])])
    if data.get("historical_window"):
        story.append(P("발표 당시 예보를 복원한 기록입니다. 이미 지난 시간의 예보도 포함합니다.",st["note"]))
    events=rows(data)
    story.extend([P("처리 시작 "+data["collection_started_at_kst"][:16].replace("T"," ")+
                    "  |  수집 완료 "+data["generated_at_kst"][:16].replace("T"," "),st["sub"]),
                  P("수집한 지역 중 비·눈이 예보된 곳만 표시합니다. 총강수량은 눈을 포함하며, 일부 시간대의 수치는 하루 합계가 아닙니다. 최대 POP는 시간별 강수확률의 최댓값입니다.",st["small"]),
                  Spacer(1,6)])
    if events:
        story.extend(kma_unified_tables(data,st,records=events))
    else:
        story.append(P("수집에 성공한 지역에서 비·눈 예보가 확인되지 않았습니다.",st["note"]))
    doc.build(paginate(story))


def publish(data,issue,directory,archive=False):
    missing=verify(data,issue,dt.datetime.now(KST),archive=archive)
    directory.mkdir(parents=True,exist_ok=True)
    path=directory/("forecast.pdf" if archive else "rain_snow_provisional.pdf")
    render(data,issue,missing,path)
    pdf=path.read_bytes()
    if len(pdf)<1000 or not pdf.startswith(b"%PDF-") or not pdf.rstrip().endswith(b"%%EOF"):
        raise ValueError("Incomplete PDF")
    status=dict(schema_version=1,status="provisional" if missing else "recovered",
                source_issue_at_kst=issue.isoformat(),source_generated_at_kst=data["generated_at_kst"],
                pdf_generated_at_kst=dt.datetime.now(KST).isoformat(),pdf_filename=path.name,
                pdf_size_bytes=len(pdf),pdf_sha256=hashlib.sha256(pdf).hexdigest(),
                regions_checked=256,regions_succeeded=len(data["locations"]),
                grids_checked=224,grids_succeeded=data["unique_grids_succeeded"],
                missing_regions=missing,coverage_partial=bool(missing),integrity_checks_passed=True)
    name="status.json" if archive else "provisional_status.json"
    (directory/name).write_text(json.dumps(status,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    print("KMA report checked",issue.isoformat(),status["status"],len(data["locations"]),missing)


if __name__=="__main__":
    issue=dt.datetime.fromisoformat(os.environ["KMA_SCHEDULED_ISSUE"])
    archive=os.getenv("KMA_ARCHIVE")=="true"
    target=ROOT/"data"
    if archive:
        target=target/"recovered"/issue.strftime("%Y%m%d%H")
    source=Path(os.environ["KMA_LIMITED_SOURCE"])
    publish(json.loads(source.read_text(encoding="utf8")),issue,target,archive)
