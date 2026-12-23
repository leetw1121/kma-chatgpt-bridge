#!/usr/bin/env python3
"""KMA village forecast -> safe public GitHub feed. Python stdlib only."""
import csv
import concurrent.futures
import datetime as dt
import gzip
import http.client
import json
import io
import math
import os
import re
import sys
import time
import threading
import ssl
from contextlib import contextmanager
import zlib
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

from create_alert_status import national_coverage_safe, slot_for_issue

KST = ZoneInfo("Asia/Seoul")
ROOT = Path(__file__).resolve().parents[1]
API = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst"
HOURS = (2, 5, 8, 11, 14, 17, 20, 23)
FIELDS = ("PCP", "SNO", "POP", "PTY")
REQUEST_TIMEOUT_SECONDS = 18
MAX_ISSUE_PROBE_SECONDS = 125
MAX_GRID_COLLECTION_SECONDS = 570
PROVIDER_FAILURE_CIRCUIT_THRESHOLD = 16
RETRYABLE_GRID_ERRORS=frozenset({"KMA_READ_TIMEOUT","KMA_OPEN_TIMEOUT","KMA_HEADER_TIMEOUT","NETWORK_ERROR","HTTP_STATUS_500",
               "HTTP_STATUS_502","HTTP_STATUS_503","HTTP_STATUS_504",
               "PARTIAL_KMA_RESPONSE","INVALID_KMA_RESPONSE","KMA_API_ERROR_03"})


class ProbeUnavailable(ValueError):
    """No usable response from any representative grid for the pinned issue."""


class BeforeRequestTimeout(ProbeUnavailable):
    """Every probe timed out before sending a request on this runner."""


def issues(now):
    """Use the latest expected published forecast and three fallbacks."""
    cutoff = now.astimezone(KST) - dt.timedelta(minutes=18)
    result = []
    for delta in (0, 1, 2):
        d = cutoff.date() - dt.timedelta(days=delta)
        for h in reversed(HOURS):
            at = dt.datetime.combine(d, dt.time(h, tzinfo=KST))
            if at <= cutoff:
                result.append(at)
    return sorted(result, reverse=True)[:4]

def xml_forecast_response(payload):
    """Decode the official XML representation of the same getVilageFcst page."""
    root=ET.fromstring(payload)
    code=root.findtext("header/resultCode")
    if code is None:
        raise ValueError("INVALID_KMA_RESPONSE")
    items=[{field.tag:field.text for field in item} for item in root.findall("body/items/item")]
    return {"response":{"header":{"resultCode":code},
                        "body":{"totalCount":root.findtext("body/totalCount"),"items":{"item":items}}}}


_connections=threading.local()


@contextmanager
def open_forecast(request,timeout):
    """Reuse a verified HTTPS connection in one worker, only to the KMA endpoint."""
    target=urllib.parse.urlsplit(request.full_url)
    if target.scheme!="https" or target.netloc!="apis.data.go.kr" or target.path!=urllib.parse.urlsplit(API).path:
        raise ValueError("INVALID_KMA_ENDPOINT")
    conn=getattr(_connections,"conn",None)
    if conn is not None and time.monotonic()-_connections.used>10:
        conn.close()
        conn=None
    _connections.conn=None
    started=time.monotonic()
    phase="connect_tls"
    try:
        reused=conn is not None and conn.sock is not None
        if not reused:
            conn=http.client.HTTPSConnection(target.netloc,timeout=timeout,
                                             context=ssl.create_default_context())
            try:
                conn.connect()
            except TimeoutError:
                # HTTPSConnection sets sock after opening TCP and before TLS.
                phase="tls_handshake" if conn.sock is not None else "open_socket"
                raise
        connected=time.monotonic()
        phase="send"
        _connections.sent=True
        conn.request("GET",request.selector,headers=dict(request.header_items()))
        phase="headers"
        response=conn.getresponse()
        received=time.monotonic()
        if response.status!=200:
            raise urllib.error.HTTPError(API,response.status,"KMA HTTP error",{},None)
        phase="body"
        with response:
            yield response
            if response.isclosed() and not response.will_close and conn.sock is not None:
                _connections.conn=conn
                _connections.used=time.monotonic()
        if not getattr(_connections,"reported",False):
            print("KMA HTTPS timings (seconds)",
                  f"connect_tls={connected-started:.2f} headers={received-connected:.2f}",
                  f"body={time.monotonic()-received:.2f} keep_alive={_connections.conn is not None}",flush=True)
            _connections.reported=True
    except urllib.error.HTTPError:
        raise
    except ssl.SSLCertVerificationError:
        raise ValueError("KMA_TLS_CERTIFICATE_ERROR") from None
    except http.client.IncompleteRead:
        raise
    except (OSError,http.client.HTTPException) as exc:
        # No exception text, URL, body, credentials or runner address in logs.
        print("KMA HTTPS error",phase,type(exc).__name__,
              f"elapsed={time.monotonic()-started:.2f}s",flush=True)
        if isinstance(exc,TimeoutError):
            if phase=="headers":
                raise ValueError("KMA_HEADER_TIMEOUT") from None
            raise TimeoutError() from None
        raise ConnectionError() from None
    finally:
        if conn is not None and _connections.conn is not conn:
            conn.close()


def one_page(secret, issue, nx, ny, page=1, max_attempts=3, page_size=1500, response_format="JSON"):
    """One official KMA page with bounded retries for *both* connection and
    response-body read timeouts. Never log the URL (it includes serviceKey).
    """
    args = {"serviceKey": secret, "dataType": response_format, "pageNo": page,
            "numOfRows": page_size, "base_date": issue.strftime("%Y%m%d"),
            "base_time": issue.strftime("%H%M"), "nx": nx, "ny": ny}
    url = API + "?" + urllib.parse.urlencode(args)
    request = urllib.request.Request(url, headers={"Accept": "application/"+response_format.lower(),
                                                    "Cache-Control": "no-cache",
                                                    "User-Agent": "KMA-Weather-Bridge/1.0"})
    if not 1 <= max_attempts <= 3:
        raise ValueError("INVALID_KMA_RETRY_COUNT")
    for trial in range(max_attempts):
        opened=False
        try:
            with open_forecast(request,timeout=REQUEST_TIMEOUT_SECONDS) as response:
                opened=True
                payload=response.read(10000000)
                body=(xml_forecast_response(payload) if response_format=="XML" else
                      json.loads(payload.decode("utf-8-sig")))
            if str(body["response"]["header"]["resultCode"]) != "00":
                raise ValueError("KMA_API_ERROR_" + re.sub(
                    "[^0-9A-Za-z]","",str(body["response"]["header"]["resultCode"])))
            data = body["response"]["body"]
            if not isinstance(data,dict):
                raise ValueError("INVALID_KMA_RESPONSE")
            items = data.get("items") or {}
            if not isinstance(items,dict):
                raise ValueError("INVALID_KMA_RESPONSE")
            rows = items.get("item") or []
            try:
                total = int(data["totalCount"])
            except (TypeError,ValueError,OverflowError):
                raise ValueError("INVALID_KMA_RESPONSE") from None
            return (rows if isinstance(rows,list) else [rows]), total
        except urllib.error.HTTPError as exc:
            # 429 is an explicit provider throttle, NOT an invitation to
            # hammer the same endpoint again. Slow 5xx can be retried.
            if exc.code in (500,502,503,504) and trial+1 < max_attempts:
                time.sleep(2*(trial+1))
                continue
            raise ValueError("HTTP_STATUS_"+str(exc.code)) from None
        except ValueError as exc:
            if str(exc)=="KMA_HEADER_TIMEOUT" and trial+1<max_attempts:
                time.sleep(2*(trial+1))
                continue
            if isinstance(exc,(json.JSONDecodeError,UnicodeError)):
                raise ValueError("INVALID_KMA_RESPONSE") from None
            raise
        except http.client.IncompleteRead:
            if trial+1 < max_attempts:
                time.sleep(2*(trial+1))
                continue
            raise ValueError("PARTIAL_KMA_RESPONSE") from None
        except (TimeoutError,ConnectionError) as exc:
            if trial+1 < max_attempts:
                time.sleep(2*(trial+1))
                continue
            if not isinstance(exc,TimeoutError):
                raise ValueError("NETWORK_ERROR") from None
            raise ValueError("KMA_READ_TIMEOUT" if opened else "KMA_OPEN_TIMEOUT") from None
        except (KeyError,TypeError,json.JSONDecodeError,UnicodeError,ET.ParseError):
            raise ValueError("INVALID_KMA_RESPONSE") from None
    raise ValueError("KMA_RETRIES_EXHAUSTED")


def all_pages(secret, issue, nx, ny, max_attempts=3, page_size=1500, deadline=None,
              window_start=None,response_format="JSON"):
    def read_page(number):
        if deadline is not None and time.monotonic() >= deadline:
            raise ValueError("KMA_READ_TIMEOUT")
        return one_page(secret, issue, nx, ny, number, max_attempts, page_size, response_format)

    rows,total = read_page(1)
    for page in range(2,math.ceil(total/page_size)+1):
        more,page_total = read_page(page)
        if page_total != total:
            raise ValueError("PARTIAL_KMA_RESPONSE")
        rows.extend(more)
    if len(rows) != total or total < 50:
        raise ValueError("PARTIAL_KMA_RESPONSE")
    validate_grid_rows(rows,issue,nx,ny,window_start or issue)
    return rows


def validate_grid_rows(rows,issue,nx,ny,start):
    """Reject shifted pages, mismatched grids and empty rain/snow coverage."""
    issue_date,issue_time=issue.strftime("%Y%m%d"),issue.strftime("%H%M")
    end=start+dt.timedelta(hours=168)
    seen=set()
    fields_in_window=set()
    in_window={}
    for row in rows:
        if (not isinstance(row,dict) or str(row.get("baseDate"))!=issue_date
            or str(row.get("baseTime")).zfill(4)!=issue_time
            or str(row.get("nx"))!=str(nx) or str(row.get("ny"))!=str(ny)):
            raise ValueError("INVALID_KMA_RESPONSE")
        category=row.get("category")
        if not isinstance(category,str) or not category:
            raise ValueError("INVALID_KMA_RESPONSE")
        date=str(row.get("fcstDate"))
        hour=str(row.get("fcstTime")).zfill(4)
        key=(date,hour,category)
        if key in seen:
            raise ValueError("PARTIAL_KMA_RESPONSE")
        seen.add(key)
        if category in FIELDS:
            stamp=(date,hour)
            if stamp not in in_window:
                try:
                    at=dt.datetime.strptime(date+hour,"%Y%m%d%H%M").replace(tzinfo=KST)
                except ValueError:
                    raise ValueError("INVALID_KMA_RESPONSE") from None
                in_window[stamp]=start<=at<end
            if in_window[stamp] and row.get("fcstValue") not in (None,""):
                fields_in_window.add(category)
    if fields_in_window!=set(FIELDS):
        raise ValueError("PARTIAL_KMA_RESPONSE")

def interval(value, category):
    s = str(value).replace(" ","").strip()
    unit = "mm" if category == "PCP" else "cm"
    if s in ("강수없음","적설없음","없음","0","0.0","0mm","0cm","0.0mm","0.0cm"):
        return 0.0,0.0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(?:mm|cm)?",s)
    if m: return float(m[1]),float(m[1])
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(?:mm|cm)미만",s)
    if m: return 0.0,float(m[1])
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(?:~|～|-)(\d+(?:\.\d+)?)(?:mm|cm)",s)
    if m: return float(m[1]),float(m[2])
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(?:mm|cm)이상",s)
    if m: return float(m[1]),None
    return None,None

def daily_summary(rows,now):
    window_start = now.astimezone(KST)
    window_end = window_start + dt.timedelta(hours=168)
    times = defaultdict(dict)
    for row in rows:
        cat = row.get("category")
        if cat not in FIELDS: continue
        try:
            at = dt.datetime.strptime(str(row["fcstDate"])+str(row["fcstTime"]).zfill(4),"%Y%m%d%H%M").replace(tzinfo=KST)
        except (ValueError,KeyError,TypeError):
            continue
        if window_start <= at < window_end:
            times[at][cat] = row.get("fcstValue")
    byday = defaultdict(list)
    for at in sorted(times):
        byday[at.date().isoformat()].append((at,times[at]))
    result = {}
    for day,slots in byday.items():
        contiguous = int((slots[-1][0]-slots[0][0]).total_seconds()/3600)+1 == len(slots)
        full_day=(len(slots)==24 and slots[0][0].hour==0 and slots[-1][0].hour==23 and contiguous)
        result[day] = {"from_kst":slots[0][0].isoformat(),"to_kst":slots[-1][0].isoformat(),
                       "hours":len(slots),"full_day":full_day,"max_pop_pct":None}
        pop=[]
        for _,data in slots:
            try: pop.append(int(data["POP"]))
            except (KeyError,ValueError,TypeError): pass
        if pop: result[day]["max_pop_pct"]=max(pop)
        for cat,name,unit in (("PCP","precip_mm","mm"),("SNO","snow_cm","cm")):
            lo=0.0;hi=0.0;valid=contiguous
            for _,data in slots:
                if cat not in data:
                    valid=False
                    continue
                low,high=interval(data[cat],cat)
                if low is None:
                    valid=False
                    continue
                lo+=low
                if hi is not None:
                    hi=None if high is None else hi+high
            result[day][name]={"unit":unit,"comparable":bool(valid),
                                "lower":round(lo,2) if valid else None,
                                "upper":round(hi,2) if valid and hi is not None else None}
        # PCP is TOTAL precipitation (including water-equivalent snow), not rain-only.
        # Keep rain_mm for old consumers, but suppress it whenever snow/mixed type is forecast.
        pty_values={str(row.get("PTY","")).strip() for _,row in slots}
        has_frozen_precip=any(code in {"2","3","6","7"} for code in pty_values)
        original=result[day]["precip_mm"]
        result[day]["rain_mm"]=(dict(original) if not has_frozen_precip else
            {"unit":"mm","comparable":False,"lower":None,"upper":None,
             "reason":"mixed_or_snow_precipitation"})
        result[day]["precip_includes_snow"]=has_frozen_precip
        # Keep explicit KMA precipitation type for the precipitation-only feed.
        # 1 rain, 2 rain/snow, 3 snow, 4 showers, 5 raindrops,
        # 6 rain/snow flurries, 7 snow flurries; 0 is no precip.
        result[day]["forecast_rain"]=bool(pty_values & {"1","2","4","5","6"})
        result[day]["forecast_snow"]=bool(pty_values & {"2","3","6","7"})
        result[day]["forecast_mixed"]=bool(pty_values & {"2","6"})
    return result

def load_locations():
    with (ROOT/"locations.csv").open(encoding="utf-8-sig",newline="") as file:
        lines=list(csv.DictReader(file))
    if not lines: raise ValueError("NO_LOCATIONS")
    locations=[]
    for row in lines:
        nx,ny=int(row["nx"]),int(row["ny"])
        if row["level"] not in ("gu","city","gun") or not (1<=nx<=149 and 1<=ny<=253):
            raise ValueError("INVALID_LOCATION")
        locations.append({"name":row["name"],"level":row["level"],"nx":nx,"ny":ny})
    return locations

def save_checkpoint(path,issue,grids,cache):
    """Persist only official forecast fields, never URLs, headers or credentials."""
    fields=("baseDate","baseTime","nx","ny","fcstDate","fcstTime","category","fcstValue")
    tmp=path.with_suffix(".tmp")
    try:
        payload={"issue":issue.isoformat(),"grids":grids,
                 "entries":[[nx,ny,[{k:row[k] for k in fields} for row in rows
                                    if row["category"] in FIELDS]]
                            for (nx,ny),rows in cache.items()]}
        with gzip.open(tmp,"wt",encoding="utf-8",compresslevel=2) as out:
            json.dump(payload,out,separators=(",",":"),ensure_ascii=False)
        tmp.replace(path)
        print("KMA saved verified grids for retry:",len(cache),flush=True)
    except (OSError,KeyError,ValueError,TypeError):
        print("KMA checkpoint unavailable; keeping the original collection outcome",flush=True)


def restore_checkpoint(path,issue,grids,now):
    """Trust only a complete archive of verified rows for this exact release."""
    if not path.is_file():
        return {}
    try:
        with gzip.open(path,"rb") as stream:
            raw=stream.read(32*1024*1024+1)
        if len(raw)>32*1024*1024:
            return {}
        payload=json.loads(raw)
        if (payload["issue"]!=issue.isoformat() or
            payload["grids"]!=[list(g) for g in grids]):
            return {}
        cache={}
        for nx,ny,rows in payload["entries"]:
            grid=(nx,ny)
            if grid not in grids or grid in cache or not isinstance(rows,list) or not rows:
                return {}
            validate_grid_rows(rows,issue,nx,ny,now)
            if any(row["category"] not in FIELDS or
                   not isinstance(row.get("fcstValue"),(str,int,float)) for row in rows):
                return {}
            cache[grid]=rows
        if not 1<=len(grids)-len(cache)<=4 or len(cache)<0.95*len(grids):
            return {}
        print("KMA restored verified grids",len(cache),"of",len(grids),issue.isoformat(),flush=True)
        return cache
    except (OSError,EOFError,ValueError,TypeError,KeyError,RecursionError,zlib.error):
        print("KMA checkpoint invalid; collecting normally",flush=True)
        return {}


def retry_unpublished_grids(secret,issue,window_start,cache,failed,started):
    """Keep completed grids in memory while the provider fills isolated gaps."""
    _,expected_hour=slot_for_issue(issue)
    if issue.hour!=expected_hour or not 1<=len(failed)<=4:
        return
    # Keep seven minutes for model fetch, validation and publishing. Anchor
    # the last few checks to the release, not to the end of the first sweep.
    cutoff=issue+dt.timedelta(minutes=43)
    if window_start>=cutoff:
        stop_at=min(started+9*60,time.monotonic()+120)
        delays=(0,30)
        checkpoints=()
    else:
        stop_at=started+min(25*60,(cutoff-window_start).total_seconds())
        delays=(0,60,120,180)
        checkpoints=(11*60,6*60,3*60,25)  # :32, :37, :40, :42:35
    for attempt in range(len(delays)+len(checkpoints)):
        if not failed or not all(error in RETRYABLE_GRID_ERRORS for error in failed.values()):
            return
        left=stop_at-time.monotonic()
        if attempt<len(delays):
            delay=delays[attempt]
        else:
            delay=left-checkpoints[attempt-len(delays)]
            if delay<30:
                continue
        remaining=int(left)-REQUEST_TIMEOUT_SECONDS-5
        if remaining<0 or (delay and remaining<30):
            return
        delay=min(delay,remaining)
        if delay:
            print(f"KMA waiting {delay}s for {len(failed)} missing grid(s) of {issue.isoformat()}",
                  flush=True)
            time.sleep(delay)
        for grid in list(failed):
            if time.monotonic()+REQUEST_TIMEOUT_SECONDS>=stop_at:
                return
            # An XML timeout following a no-data reply is still transient.
            # Request the same grid and issue via JSON on the next attempt.
            use_json=attempt>=len(delays)-1 or (attempt>0 and failed[grid]!="KMA_API_ERROR_03")
            response_format="JSON" if use_json else "XML"
            # Avoid repeating exactly the same page after a provider no-data
            # response. all_pages still verifies every page, coordinate and issue.
            page_size=(500,1200,800,1500,1000,1200,800,1500)[attempt]
            if use_json and attempt==1:
                page_size=1000
            try:
                rows=all_pages(secret,issue,*grid,max_attempts=1,page_size=page_size,
                               deadline=stop_at,window_start=window_start,response_format=response_format)
            except (ValueError,OSError) as exc:
                reason="NETWORK_ERROR" if isinstance(exc,OSError) else str(exc)
                # Only log known codes. Do not reclassify authentication, quota
                # or arbitrary provider errors as temporary network failures.
                if reason not in RETRYABLE_GRID_ERRORS and reason!="HTTP_STATUS_429":
                    reason="KMA_NON_RETRYABLE_ERROR"
                failed[grid]=reason
                print(f"KMA {response_format} grid {grid} issue {issue.isoformat()}: {reason}",flush=True)
                if reason not in RETRYABLE_GRID_ERRORS:
                    return
            else:
                cache[grid]=rows
                del failed[grid]
                print(f"KMA recovered delayed grid {grid} issue {issue.isoformat()}",flush=True)


def build(secret,locations,now,scheduled_issue=None):
    """Retrieve up to 224 unique official grids, independently and bounded.

    A transient failure at a single grid cannot abort the entire national
    collection. Issue probing can try four distinct representative grids.
    Time and provider-error circuits bound catastrophic upstream outages.
    """
    started=time.monotonic()
    if not locations:
        raise ValueError("NO_LOCATIONS")
    warnings=[]
    issue=None
    cache={}
    grids=sorted({(place["nx"],place["ny"]) for place in locations})
    # Probe separated grids before abandoning an issue. A slow full-page
    # response on one grid does not establish availability on another.
    ordered=list(dict.fromkeys((p["nx"],p["ny"]) for p in locations))
    n=len(ordered)
    probe_grids=list(dict.fromkeys(ordered[i] for i in (0,n//2,n-1,n//3)))
    candidates=[scheduled_issue] if scheduled_issue is not None else issues(now)
    latest=candidates[0]
    if latest.hour == slot_for_issue(latest)[1]:
        # An older release cannot satisfy this PDF reminder.
        candidates=[latest]
    checkpoint=os.getenv("KMA_GRID_CHECKPOINT") if scheduled_issue is not None else None
    resumed=False
    if checkpoint:
        cache=restore_checkpoint(Path(checkpoint),latest,grids,now)
        if cache:
            resumed=True
            issue=latest
            candidates=[]
    if os.getenv("KMA_RESUME_ONLY")=="true" and not resumed:
        raise ValueError("KMA_REQUIRES_VERIFIED_CHECKPOINT")
    deadline=time.monotonic()+MAX_ISSUE_PROBE_SECONDS
    probe_errors=[]
    # Probes are sequential, before the worker pool. Include paginated requests.
    _connections.sent=False
    for candidate in candidates:
        for index,grid in enumerate(probe_grids):
            if time.monotonic()>=deadline:
                warnings.append("KMA_ISSUE_PROBE_TIME_BUDGET_EXCEEDED")
                break
            try:
                options={}
                if scheduled_issue and index>=2:
                    options["response_format"]="XML"
                cache[grid]=all_pages(secret,candidate,*grid,max_attempts=1,
                                      page_size=1500 if index==0 else 500,
                                      deadline=deadline,window_start=now,**options)
                issue=candidate
                break
            except ValueError as exc:
                reason=str(exc)
                if reason=="HTTP_STATUS_429":
                    raise ValueError("KMA_PROVIDER_RATE_LIMITED") from None
                if reason not in RETRYABLE_GRID_ERRORS:
                    raise ValueError("KMA_NON_RETRYABLE_ERROR") from None
                warnings.append(f"issue_{candidate:%Y%m%d%H%M}_grid_{grid[0]}_{grid[1]}_{reason}")
                probe_errors.append(reason)
                # The same host failed before a response arrived. Moving
                # coordinates alone will not repair a broken connection.
                if scheduled_issue and probe_errors[-2:]==["KMA_OPEN_TIMEOUT"]*2:
                    break
        if issue is not None or time.monotonic()>=deadline:
            break
    if issue is None:
        failure=ProbeUnavailable if scheduled_issue and probe_errors else ValueError
        if scheduled_issue and not _connections.sent and probe_errors==["KMA_OPEN_TIMEOUT"]*2:
            failure=BeforeRequestTimeout
        raise failure("NO_AVAILABLE_FORECAST_ISSUE: "+",".join(warnings[-5:]))

    remaining=[grid for grid in grids if grid not in cache]
    if resumed:
        print("KMA resuming",len(remaining),"missing grids on",issue.isoformat(),flush=True)
    failed={}
    circuit_open=False
    budget_exceeded=False
    if remaining:
        # A restored grid set proves a prior national sweep already took
        # place. Only recheck the gaps, using a different first-page size.
        options={"page_size":1200,"max_attempts":1} if resumed else {}
        if resumed and os.getenv("KMA_FINAL_PASS")=="true":
            options={"page_size":1000,"max_attempts":1}
        pool=concurrent.futures.ThreadPoolExecutor(max_workers=4)
        futures={pool.submit(all_pages,secret,issue,*grid,window_start=now,**options):grid
                 for grid in remaining}
        try:
            try:
                for future in concurrent.futures.as_completed(
                    futures,timeout=MAX_GRID_COLLECTION_SECONDS):
                    grid=futures[future]
                    try:
                        cache[grid]=future.result()
                    except (ValueError,OSError) as exc:
                        # No untrusted URL or service key in a diagnostic.
                        reason=str(exc)
                        failed[grid]=reason if reason.startswith((
                            "HTTP_STATUS_","KMA_","NETWORK_ERROR",
                            "INVALID_KMA_","PARTIAL_KMA_")) else "NETWORK_ERROR"
                    # Avoid a 10+ minute stampede when upstream rejects
                    # every grid or rate-limits the key.
                    bad_429=sum(v=="HTTP_STATUS_429" for v in failed.values())
                    if (bad_429>=2 or
                        (len(failed)>=PROVIDER_FAILURE_CIRCUIT_THRESHOLD
                         and len(cache)<=2)):
                        circuit_open=True
                        break
            except concurrent.futures.TimeoutError:
                budget_exceeded=True
            if circuit_open or budget_exceeded:
                for future in futures:
                    future.cancel()
        finally:
            # Running requests complete their own bounded socket timeout;
            # prevent the main job from hanging on hundreds of queued tasks.
            pool.shutdown(wait=False,cancel_futures=True)
        for future,grid in futures.items():
            if grid not in cache and grid not in failed:
                failed[grid]=("PROVIDER_CIRCUIT_OPEN" if circuit_open else
                              "COLLECTION_TIME_BUDGET" if budget_exceeded else
                              "NOT_COLLECTED")

    # An isolated timeout can survive the page-level retries during a
    # nationwide burst. Recover only missing transient grids, same issue,
    # with low concurrency and a separate bounded budget. Never retry a
    # throttled or systemic outage, or restart all successful grids.
    retry_grids=[grid for grid,reason in sorted(failed.items())
                 if reason in RETRYABLE_GRID_ERRORS]
    recovered=0
    if (len(grids)>=20 and len(cache)/len(grids)>=0.95
        and not circuit_open and not budget_exceeded
        and "HTTP_STATUS_429" not in failed.values() and retry_grids
        and os.getenv("KMA_FINAL_PASS")!="true"):
        recovery_started=time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as recovery:
            for offset in range(0,len(retry_grids),2):
                if time.monotonic()-recovery_started>=100:
                    break
                batch={recovery.submit(all_pages,secret,issue,*grid,
                                       max_attempts=1,page_size=500,
                                       deadline=recovery_started+100,window_start=now):grid
                       for grid in retry_grids[offset:offset+2]}
                throttled=False
                for future in concurrent.futures.as_completed(batch):
                    grid=batch[future]
                    try:
                        cache[grid]=future.result()
                        failed.pop(grid,None)
                        recovered+=1
                    except (ValueError,OSError) as exc:
                        reason="NETWORK_ERROR" if isinstance(exc,OSError) else str(exc)
                        failed[grid]=reason if reason in RETRYABLE_GRID_ERRORS or reason=="HTTP_STATUS_429" else "KMA_NON_RETRYABLE_ERROR"
                        throttled=throttled or reason=="HTTP_STATUS_429"
                if throttled:
                    break
        print("KMA targeted grid recovery",recovered,"/",len(retry_grids),
              "remaining",len(failed),flush=True)
        retry_unpublished_grids(secret,issue,now,cache,failed,started)

    if (checkpoint and 1<=len(failed)<=4 and len(cache)>=0.95*len(grids)
        and all(reason in RETRYABLE_GRID_ERRORS for reason in failed.values())):
        save_checkpoint(Path(checkpoint),issue,grids,cache)

    for (nx,ny),reason in sorted(failed.items())[:16]:
        print(f"KMA missing grid ({nx},{ny}) issue {issue.isoformat()}: {reason}",flush=True)

    collected=[]
    # A historical replay includes every hour returned for that release,
    # even if the retry happens after the first forecast day has begun.
    archive=os.getenv("KMA_ARCHIVE")=="true"
    summary_start=issue if archive else now
    for place in locations:
        grid=(place["nx"],place["ny"])
        if grid in cache:
            collected.append({**place,"days":daily_summary(cache[grid],summary_start)})
        else:
            warnings.append("location_failed_"+place["name"]+"_"+
                            failed.get(grid,"UNKNOWN_ERROR"))
    if not collected:
        raise ValueError("NO_SUCCESSFUL_LOCATIONS")
    # Never replace a previously complete 256-region PDF with a nearly
    # empty nationwide snapshot merely because one probe grid worked.
    # A few isolated grid failures can be reported as partial coverage
    # and retried; a systemic provider outage leaves last-good intact.
    if len(grids)>=20 and len(cache)/len(grids)<0.95:
        reason_counts={}
        for reason in failed.values():
            reason_counts[reason]=reason_counts.get(reason,0)+1
        raise ValueError(
            "KMA_INSUFFICIENT_GRID_COVERAGE_"+
            str(len(cache))+"_OF_"+str(len(grids))+
            "_"+json.dumps(reason_counts,ensure_ascii=False))

    finished=dt.datetime.now(KST)
    counts={}
    for reason in failed.values():
        counts[reason]=counts.get(reason,0)+1
    print("KMA grid collection",len(cache),"/",len(grids),
          "failed",len(failed),"issue",issue.isoformat(),
          "circuit",circuit_open,"budget",budget_exceeded,
          "reasons",json.dumps(counts,ensure_ascii=False),flush=True)
    return {"schema_version":"1.2","source":"KMA getVilageFcst",
            "generated_at_kst":finished.isoformat(),
            "collection_started_at_kst":now.astimezone(KST).isoformat(),
            "issue_at_kst":issue.isoformat(),
            "coverage_note":"Only returned KMA short-range forecast hours; not 168h of district totals.",
            "ranking_note":"Representative grids only. Duplicate districts share the same forecast; intervals can overlap.",
            "locations_checked":len(locations),"locations_succeeded":len(collected),
            "unique_grids_checked":len(grids),"unique_grids_succeeded":len(cache),
            "failed_grid_reasons":counts,"provider_circuit_open":circuit_open,
            "collection_time_budget_exceeded":budget_exceeded,
            "warnings":warnings[:30],"locations":collected}

def render(data):
    lines=["# 기상청 시·구·군 단기예보 — 확인된 대표 격자만 비교","",
      "- 수집 시각(KST): **"+data["generated_at_kst"]+"**",
      "- 기상청 발표 기준(KST): **"+data["issue_at_kst"]+"**",
      "- 조회 성공: "+str(data["locations_succeeded"])+"/"+str(data["locations_checked"])+" 지역 / 고유 격자 "+str(data.get("unique_grids_succeeded","?"))+"/"+str(data.get("unique_grids_checked","?"))+"개",
      "- 주의: 시·구·군 전체 평균이 아닌 대표 격자 예보입니다. 조회하지 않은 격자에 대한 전국 전수 순위가 아닙니다.",
      "- 시간별 강수량/적설의 범주를 합산한 것은 범위이며 정확한 단일 수치가 아닙니다.",
      "- 같은 5km 격자를 공유하는 같은 유형의 지역은 하나의 예보로 묶습니다. 예보량 범위가 겹치면 실제 우열은 확정할 수 없습니다.",
      "- 표의 강수량(PCP)은 비/눈을 포함한 총강수량입니다. 눈이 포함된 시점은 비만의 양으로 단정하지 않습니다.",
      "- '최고 시각별 강수확률'은 해당 기간 중 최대 한 시각의 확률이며 일별 누적 확률이 아닙니다.",
      "- 표의 실제 시간 범위만 유효합니다. 7일 전체 지역별 정량 예보가 아닙니다.",
      "- [**전국 "+str(data["locations_checked"])+"개 지역 전체 예보표**](all_regions.md) · [전체 CSV](all_regions.csv) · [기상정보 제공사 연결·실제 조회 결과](source_status.md)",""]
    # Multiple districts can share one 5km grid: never count them as independent forecasts.
    groups=defaultdict(dict)
    for place in data["locations"]:
        for day,values in place["days"].items():
            key=(day,place["level"],values["from_kst"],values["to_kst"],values["hours"])
            grid=(place["nx"],place["ny"])
            if grid in groups[key]:
                merged,previous=groups[key][grid]
                merged["name"] += " · " + place["name"] + " (동일 격자)"
            else:
                groups[key][grid]=({**place},values)
    for key,grid_entries in sorted(groups.items(),key=lambda item:(item[0][0],item[0][1]!="gu",item[0][2])):
        entries=list(grid_entries.values())
        day,level,start,end,hours=key
        tier_name={"gu":"구(區)","city":"시(市)","gun":"군(郡)"}[level]
        lines+=["## "+day+" / "+tier_name+" · "+start[11:16]+"~"+end[11:16]+" KST ("+str(hours)+"개 시각)",""]
        for col,title in (("precip_mm","🌧️ 강수량(비·눈 포함)"),("snow_cm","❄️ 신적설")):
            sortable=[]
            for place,values in entries:
                val=values[col]
                if not val["comparable"] or val["lower"] is None:continue
                if (val["upper"] if val["upper"] is not None else val["lower"])<=0:continue
                sortable.append((place,values,val))
            sortable.sort(key=lambda x:(x[2]["lower"],x[2]["upper"] if x[2]["upper"] is not None else float("inf")),reverse=True)
            complete_day=(hours==24 and start[11:16]=="00:00" and end[11:16]=="23:00")
            label="24시간 전체" if complete_day else "일부 시각만"
            lines+=["### "+title+" · 조회된 고유 격자 "+str(len(sortable))+"개 · "+label,""]
            if sortable:
                lines+=["예보량 범위가 겹치는 지역의 선후 순위는 확정할 수 없습니다.",""]
                lines+=["| 참고순서 | 시·구·군 대표 격자 | 예보량 | 최고 시각별 강수확률 |",
                        "|---:|---|---:|---:|"]
                last_range=None
                shown_rank=0
                for i,(place,values,val) in enumerate(sortable[:10],1):
                    value_range=(val["lower"],val["upper"])
                    if value_range != last_range: shown_rank=i
                    last_range=value_range
                    low,high=val["lower"],val["upper"];unit=val["unit"]
                    amount=(str(low)+unit+" 이상(상한 미확인)" if high is None else
                            str(low)+unit if low==high else str(low)+"~"+str(high)+unit+"(범위)")
                    prob=values["max_pop_pct"]
                    lines.append("| "+str(shown_rank)+" | "+place["name"]+" | "+amount+" | "+(str(prob)+"%" if prob is not None else "미확인")+" |")
            else: lines.append("정량적으로 비교 가능한 비/눈 예보 지역 없음.")
            lines.append("")
    if data["warnings"]:
        lines+=["## 조회 주의","",str(len(data["warnings"]))+"건의 발표본/지역 조회 실패가 있습니다.",""]
    lines+=["---","인증키를 포함하지 않는 공개 예보 자료입니다.",""]
    return "\n".join(lines)


def amount_text(value, unit):
    """Return the full KMA interval, never a fabricated midpoint."""
    if not value or not value.get("comparable") or value.get("lower") is None:
        return "정량 미제공"
    low,high=value["lower"],value.get("upper")
    if high is None:
        return str(low)+unit+" 이상"
    if low==high:
        return str(low)+unit
    return str(low)+"~"+str(high)+unit

def complete_report(data):
    """Full universe of checked district/city rows for each forecast calendar date."""
    places=data["locations"]
    start=dt.datetime.fromisoformat(data.get("collection_started_at_kst",data["generated_at_kst"])).astimezone(KST)
    end=start+dt.timedelta(hours=168)
    all_dates=[(start.date()+dt.timedelta(days=i)).isoformat()
               for i in range((end-dt.timedelta(microseconds=1)).date().__sub__(start.date()).days+1)]
    duplicate_grids=defaultdict(list)
    for p in places:
        duplicate_grids[(p["nx"],p["ny"])].append(p["name"])
    lines=[
        "# 전국 시·구·군별 전체 정량예보 — 실제 조회한 "+str(len(places))+"개 지역",
        "",
        "- KMA 단기예보 발표: **"+data["issue_at_kst"]+"**",
        "- 자동 수집 완료: **"+data["generated_at_kst"]+"**",
        "- 조회 성공: **"+str(data["locations_succeeded"])+"/"+str(data["locations_checked"])+"**, 고유 격자 **"+str(data.get("unique_grids_succeeded","?"))+"/"+str(data.get("unique_grids_checked","?"))+"**",
        "- 모든 행정지역을 각 날짜에 표시합니다. **정량 미제공**은 0mm·0cm를 뜻하지 않습니다.",
        "- 강수량 PCP는 비+눈을 포함한 총강수(mm)이며, SNO는 신적설(cm)입니다.",
        "- 시·구·군 전체가 아니라 **행정지역의 기상청 대표 격자** 값입니다. 같은 격자를 쓰는 지역은 독립 예보가 아닙니다.",
        "- **일부 시간대** 표시가 있으면 24시간 누적 강수량이 아닙니다. 범위가 겹치는 지역은 정확한 우열을 정할 수 없습니다.",
        "- 최고 POP는 조회된 시각 중 한 시각의 최대값이며, 일별 강수 발생 확률이 아닙니다.",
        "- 정량예보가 제공되지 않는 날짜는 별도 기상청 중기예보가 필요합니다.",
        "",
        "## 제공사 상태",
        "",
        "| 제공사 | 자동화 데이터 조회 상태 |",
        "|---|---|",
        "| 기상청 단기예보 API | **연결·실제 수집** |",
        "| 기상청 중기예보·특보 | 이 보고서에는 포함되지 않음 |",
        "| AccuWeather | 자동 수집 미연결 · 최신 수치 수집 성공으로 간주 금지 |",
        "| Weathernews | 자동 수집 미연결 · 최신 수치 수집 성공으로 간주 금지 |",
        "| The Weather Channel | 자동 수집 미연결 · 최신 수치 수집 성공으로 간주 금지 |",
        "| ECMWF IFS/AIFS | [실제 한국 도시별 데이터 조회 상태](source_status.md)에서 성공 여부 확인. 실패한 경우 비교 금지 |",
        "",
        "## 날짜별 전국 시·구·군 전체표",
        "",
    ]
    for day in all_dates:
        lines += ["### "+day+" (한국시간) — 조회 성공 "+str(len(places))+"개 지역","",
          "| 구분 | 지역 | 총강수(mm) | 신적설(cm) | 해당기간 최고 POP | 예보 시간 범위 | 자료상태 | 대표 격자 |",
          "|---|---|---:|---:|---:|---|---|---|"]
        ranked=[]
        for p in places:
            val=p["days"].get(day)
            if val is None:
                ranked.append((p,None))
            else:
                ranked.append((p,val))
        # All places included. Within each tier, place higher lower-bound precipitation first.
        def order(pair):
            p,d=pair
            value=(d or {}).get("precip_mm",{})
            valid=bool(value.get("comparable") and value.get("lower") is not None)
            lower=value.get("lower") or 0
            upper=value.get("upper") if value.get("upper") is not None else lower
            return (p["level"]!="gu",not valid,-lower,-upper,p["name"])
        ranked.sort(key=order)
        for p,v in ranked:
            if v is None:
                total="정량 미제공";snow="정량 미제공";pop="미발표";hrs="—";status="해당 날짜 미제공"
            else:
                total=amount_text(v.get("precip_mm"),"mm")
                snow=amount_text(v.get("snow_cm"),"cm")
                pop=str(v["max_pop_pct"])+"%" if v.get("max_pop_pct") is not None else "미발표"
                start=v["from_kst"][11:16]; end=v["to_kst"][11:16]
                hrs=start+"~"+end+" ("+str(v["hours"])+"개 시각)"
                status="24시간" if v.get("full_day") else "일부 시각·24시간 합산 아님"
            names=duplicate_grids[(p["nx"],p["ny"])]
            duplicate=" (공유 격자)" if len(names)>1 else ""
            lines.append("| "+{"gu":"구","city":"시","gun":"군"}[p["level"]]+" | "+p["name"]+duplicate+
                         " | "+total+" | "+snow+" | "+pop+" | "+hrs+" | "+status+" | "+
                         str(p["nx"])+","+str(p["ny"])+" |")
        lines.append("")
    # Beyond the KMA quantitative horizon, show the absence without inventing data.
    lines += ["## 7일 중기 구간","",
      "기상청 단기예보의 제공 기간을 벗어난 날짜는 **정량 미제공**으로 표시합니다. 이 표에는 중기예보가 포함되지 않습니다.","",
      "원본 공개 JSON: [data/latest.json](latest.json)","",
      "정렬 가능한 전체 CSV: [data/all_regions.csv](all_regions.csv)",""]
    return "\n".join(lines)

def complete_csv(data):
    columns=["date","level","region","nx","ny","grid_shared","from_kst","to_kst",
             "forecast_slots","full_day","max_hourly_pop_pct","total_precip_mm_min",
             "total_precip_mm_max","precip_data_valid","rain_mm_min","rain_mm_max",
             "rain_data_valid","snow_cm_min","snow_cm_max","snow_data_valid","status"]
    out=io.StringIO()
    writer=csv.DictWriter(out,fieldnames=columns,lineterminator="\n")
    writer.writeheader()
    places=data["locations"]
    dup=defaultdict(int)
    for place in places:dup[(place["nx"],place["ny"])]+=1
    start=dt.datetime.fromisoformat(data.get("collection_started_at_kst",data["generated_at_kst"])).astimezone(KST)
    end=start+dt.timedelta(hours=168)
    all_dates=[(start.date()+dt.timedelta(days=i)).isoformat()
               for i in range((end-dt.timedelta(microseconds=1)).date().__sub__(start.date()).days+1)]
    for day in all_dates:
        for place in places:
            val=place["days"].get(day)
            row={"date":day,"level":place["level"],"region":place["name"],
                 "nx":place["nx"],"ny":place["ny"],
                 "grid_shared":int(dup[(place["nx"],place["ny"])]>1)}
            if val is None:
                row["status"]="not_provided"
            else:
                row.update({"from_kst":val["from_kst"],"to_kst":val["to_kst"],
                  "forecast_slots":val["hours"],"full_day":int(val.get("full_day",False)),
                  "max_hourly_pop_pct":val.get("max_pop_pct"),
                  "status":"full_day" if val.get("full_day") else "partial_day"})
                for attr,prefix in (("precip_mm","total_precip_mm"),("rain_mm","rain_mm"),("snow_cm","snow_cm")):
                    d=val.get(attr,{})
                    row[prefix+"_min"]=d.get("lower")
                    row[prefix+"_max"]=d.get("upper")
                    row[("precip_data_valid" if attr=="precip_mm" else "rain_data_valid" if attr=="rain_mm" else "snow_data_valid")]=int(bool(d.get("comparable")))
            writer.writerow(row)
    return out.getvalue()

def main():
    secret=os.getenv("KMA_SERVICE_KEY","").strip()
    if not secret:
        print("Missing KMA_SERVICE_KEY GitHub Actions secret",file=sys.stderr)
        return 2
    try:
        now=dt.datetime.now(KST)
        scheduled=os.getenv("KMA_SCHEDULED_ISSUE")
        issue=dt.datetime.fromisoformat(scheduled) if scheduled else None
        if issue is not None and (issue.tzinfo is None or issue>now or
                issue.hour!=slot_for_issue(issue)[1] or
                issue.minute or issue.second or issue.microsecond):
            raise ValueError("INVALID_SCHEDULED_KMA_ISSUE")
        # Never put an incomplete or archived snapshot in data/latest.json.
        limited=os.getenv("KMA_LIMITED_SOURCE")
        archive=os.getenv("KMA_ARCHIVE")=="true"
        if archive and (not limited or not issue or (os.getenv("KMA_RESUME_ONLY")!="true" and
                        os.getenv("KMA_ARCHIVE_REFETCH")!=issue.strftime("%Y%m%d%H"))):
            raise ValueError("KMA_ARCHIVE_REQUIRES_CHECKPOINT")
        forecast=build(secret,load_locations(),now,scheduled_issue=issue)
        if limited and issue and (archive or not national_coverage_safe(forecast)):
            from limited_report import verify
            if archive:
                forecast["historical_window"]=True
            missing=verify(forecast,issue,dt.datetime.now(KST),archive=archive)
            Path(limited).write_text(json.dumps(forecast,ensure_ascii=False),encoding="utf-8")
            print("KMA separate report",issue.isoformat(),"missing",missing,flush=True)
            return 0 if archive else 3
        # The production publication gate requires all 256 official regions.
        # Fail before writing derived outputs or calling ECMWF if collection
        # cannot satisfy it. Keep the previous published snapshot untouched.
        if not national_coverage_safe(forecast):
            print("KMA_NATIONAL_COVERAGE_INCOMPLETE: regions "
                  +str(forecast.get("locations_succeeded"))+"/"
                  +str(forecast.get("locations_checked"))
                  +"; grids "+str(forecast.get("unique_grids_succeeded"))+"/"
                  +str(forecast.get("unique_grids_checked"))
                  +"; reasons "+json.dumps(forecast.get("failed_grid_reasons",{}),
                                           ensure_ascii=False,sort_keys=True),
                  file=sys.stderr)
            return 1
        directory=ROOT/"data"
        directory.mkdir(exist_ok=True)
        temp=directory/"latest.json.tmp"
        temp.write_text(json.dumps(forecast,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        temp.replace(directory/"latest.json")
        (directory/"summary.md").write_text(render(forecast),encoding="utf-8")
        (directory/"all_regions.md").write_text(complete_report(forecast),encoding="utf-8")
        (directory/"all_regions.csv").write_text(complete_csv(forecast),encoding="utf-8-sig")
        print("KMA data collected: "+str(forecast["locations_succeeded"])+"/"+str(forecast["locations_checked"]))
        return 0
    except ProbeUnavailable as exc:
        print("KMA initial probes exhausted:",exc,file=sys.stderr)
        if isinstance(exc,BeforeRequestTimeout) and os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"],"a",encoding="utf-8") as out:
                print("before_request=true",file=out)
        return 75
    except (ValueError,OSError) as exc:
        # Do not log URLs: the request URL contains a secret.
        print("KMA collection failed: "+str(exc),file=sys.stderr)
        return 1

if __name__=="__main__":
    raise SystemExit(main())
