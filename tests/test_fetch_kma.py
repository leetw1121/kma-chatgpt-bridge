import datetime as dt
import tempfile
import time
import io
from contextlib import redirect_stderr
import sys
import unittest
import urllib.error
from unittest.mock import patch, Mock
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from fetch_kma import issues, interval, daily_summary, load_locations, build, render, complete_report, complete_csv, one_page

class ForecastTests(unittest.TestCase):
    def test_issue_rollover(self):
        now=dt.datetime(2026,11,13,0,12,tzinfo=ZoneInfo("Asia/Seoul"))
        self.assertEqual(issues(now)[0].strftime("%Y%m%d%H%M"),"202611122300")

    def test_rain_and_snow_intervals(self):
        self.assertEqual(interval("1mm 미만","PCP"),(0.0,1.0))
        self.assertEqual(interval("강수없음","PCP"),(0.0,0.0))
        self.assertEqual(interval("1~3cm","SNO"),(1.0,3.0))
        self.assertEqual(interval("확인불가","PCP"),(None,None))

    def test_daily_aggregation_without_inventing_midpoints(self):
        now=dt.datetime(2026,11,12,18,tzinfo=ZoneInfo("Asia/Seoul"))
        rows=[]
        for hour,rain in ((19,"1mm 미만"),(20,"2.0mm")):
            for kind,value in (("PCP",rain),("SNO","적설없음"),("POP","80")):
                rows.append({"fcstDate":"20261112","fcstTime":f"{hour:02d}00",
                             "category":kind,"fcstValue":value})
        value=daily_summary(rows,now)["2026-11-12"]
        self.assertEqual(value["rain_mm"]["lower"],2.0)
        self.assertEqual(value["rain_mm"]["upper"],3.0)
        self.assertEqual(value["max_pop_pct"],80)

    def test_snow_is_not_counted_as_rain(self):
        now=dt.datetime(2026,11,12,18,tzinfo=ZoneInfo("Asia/Seoul"))
        rows=[
            {"fcstDate":"20261112","fcstTime":"1900","category":cat,"fcstValue":value}
            for cat,value in (("PCP","2mm"),("SNO","1cm"),("PTY","3"),("POP","80"))
        ]
        values=daily_summary(rows,now)["2026-11-12"]
        self.assertEqual(values["precip_mm"]["lower"],2.0)
        self.assertFalse(values["rain_mm"]["comparable"])
        self.assertFalse(values["full_day"])

    def test_partial_day_not_claimed_as_full_day(self):
        now=dt.datetime(2026,11,12,18,tzinfo=ZoneInfo("Asia/Seoul"))
        rows=[{"fcstDate":"20261112","fcstTime":"1900","category":"PCP","fcstValue":"1mm"}]
        d=daily_summary(rows,now)["2026-11-12"]
        self.assertEqual(d["hours"],1)
        self.assertFalse(d["full_day"])

    def test_shared_grid_fetch_once(self):
        now=dt.datetime(2026,11,12,18,tzinfo=ZoneInfo("Asia/Seoul"))
        places=[
            {"name":"서울특별시 종로구","level":"gu","nx":60,"ny":127},
            {"name":"서울특별시 중구","level":"gu","nx":60,"ny":127},
        ]
        rows=[{"fcstDate":"20261112","fcstTime":"1900","category":"PCP","fcstValue":"1mm"},
              {"fcstDate":"20261112","fcstTime":"1900","category":"SNO","fcstValue":"적설없음"},
              {"fcstDate":"20261112","fcstTime":"1900","category":"POP","fcstValue":"60"}]
        with patch("fetch_kma.all_pages",return_value=rows) as getter:
            data=build("dummy",places,now)
        self.assertEqual(getter.call_count,1)
        self.assertEqual(data["unique_grids_checked"],1)
        self.assertEqual(data["locations_succeeded"],2)
        self.assertIn("동일 격자",render(data))

    def test_complete_output_contains_dry_and_unavailable_regions(self):
        now=dt.datetime(2026,11,13,0,12,tzinfo=ZoneInfo("Asia/Seoul"))
        base={"schema_version":"1.1","issue_at_kst":now.isoformat(),
              "generated_at_kst":now.isoformat(),"locations_succeeded":2,
              "locations_checked":2,"unique_grids_succeeded":2,"unique_grids_checked":2}
        rainy={"from_kst":"2026-11-13T00:00:00+09:00",
               "to_kst":"2026-11-13T23:00:00+09:00","hours":24,"full_day":True,
               "max_pop_pct":80,
               "precip_mm":{"comparable":True,"lower":2,"upper":4},
               "rain_mm":{"comparable":True,"lower":2,"upper":4},
               "snow_cm":{"comparable":True,"lower":0,"upper":0}}
        dry={"from_kst":"2026-11-13T00:00:00+09:00",
             "to_kst":"2026-11-13T23:00:00+09:00","hours":24,"full_day":True,
             "max_pop_pct":10,
             "precip_mm":{"comparable":True,"lower":0,"upper":0},
             "rain_mm":{"comparable":True,"lower":0,"upper":0},
             "snow_cm":{"comparable":True,"lower":0,"upper":0}}
        base["locations"]=[
             {"name":"서울특별시 강남구","level":"gu","nx":61,"ny":126,
              "days":{"2026-11-13":rainy}},
             {"name":"서울특별시 종로구","level":"gu","nx":60,"ny":127,
              "days":{"2026-11-13":dry}}]
        full=complete_report(base)
        self.assertIn("서울특별시 강남구",full)
        self.assertIn("서울특별시 종로구",full)
        self.assertIn("2~4mm",full)
        self.assertIn("0mm",full)
        table=complete_csv(base)
        self.assertEqual(len(table.splitlines()),17)  # 2 regions x 8 calendar dates in a 168h window + header
        self.assertIn("not_provided",table)
        self.assertIn("서울특별시 종로구",table)
        self.assertIn("서울특별시 강남구",table)

    def test_socket_read_timeout_is_retried_instead_of_cancelling_collect(self):
        class Response:
            def __init__(self, fail):
                self.fail=fail
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def read(self,size):
                if self.fail:
                    raise TimeoutError("The read operation timed out")
                return (b'{"response":{"header":{"resultCode":"00"},'
                        b'"body":{"items":{"item":[{"category":"PCP"}]},'
                        b'"totalCount":1}}}')
        now=dt.datetime(2026,11,20,11,tzinfo=ZoneInfo("Asia/Seoul"))
        with patch("fetch_kma.urllib.request.urlopen",
                   side_effect=[Response(True),Response(False)]) as api,\
             patch("fetch_kma.time.sleep") as delay:
            rows,total=one_page("private-key",now,60,127,max_attempts=2)
        self.assertEqual(api.call_count,2)
        self.assertEqual(delay.call_count,1)
        self.assertEqual(total,1)
        self.assertEqual(rows[0]["category"],"PCP")

    def test_repeated_read_timeouts_are_safe_diagnostic_not_uncaught(self):
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def read(self,n):raise TimeoutError("secret url must never be logged")
        now=dt.datetime(2026,11,20,11,tzinfo=ZoneInfo("Asia/Seoul"))
        with patch("fetch_kma.urllib.request.urlopen",return_value=Response()) as api,\
             patch("fetch_kma.time.sleep"):
            with self.assertRaisesRegex(ValueError,"^KMA_READ_TIMEOUT$") as exc:
                one_page("SENSITIVE-PRIVATE-KEY",now,60,127,max_attempts=2)
        self.assertEqual(api.call_count,2)
        self.assertNotIn("SENSITIVE",str(exc.exception))

    def test_first_grid_timeout_tries_different_grid_on_current_issue(self):
        now=dt.datetime(2026,11,20,11,45,tzinfo=ZoneInfo("Asia/Seoul"))
        places=[
            {"name":"가시","level":"city","nx":60,"ny":127},
            {"name":"나군","level":"gun","nx":61,"ny":127},
            {"name":"다구","level":"gu","nx":62,"ny":127}]
        rows=[{"fcstDate":"20261120","fcstTime":"1200",
               "category":"PCP","fcstValue":"1mm"}]
        def getter(secret,issue,nx,ny,**kwargs):
            if nx==60:
                raise ValueError("KMA_READ_TIMEOUT")
            return list(rows)
        with patch("fetch_kma.all_pages",side_effect=getter) as get:
            result=build("private-key",places,now)
        self.assertEqual(result["issue_at_kst"],issues(now)[0].isoformat())
        self.assertEqual(result["locations_succeeded"],2)
        self.assertEqual(result["unique_grids_succeeded"],2)
        self.assertEqual(result["failed_grid_reasons"]["KMA_READ_TIMEOUT"],1)
        self.assertEqual([x["name"] for x in result["locations"]],
                         ["나군","다구"])
        self.assertGreaterEqual(get.call_count,3)

    def test_catastrophic_outage_cannot_overwrite_last_good_national_snapshot(self):
        now=dt.datetime(2026,11,20,11,45,tzinfo=ZoneInfo("Asia/Seoul"))
        places=[{"name":f"지역{i}","level":"city","nx":i+10,"ny":127}
                for i in range(24)]
        rows=[{"fcstDate":"20261120","fcstTime":"1200",
               "category":"PCP","fcstValue":"1mm"}]
        def getter(secret,issue,nx,ny,**kwargs):
            if nx!=10:
                raise ValueError("KMA_READ_TIMEOUT")
            return list(rows)
        with patch("fetch_kma.all_pages",side_effect=getter):
            with self.assertRaisesRegex(
                ValueError,"KMA_INSUFFICIENT_GRID_COVERAGE"):
                build("private-key",places,now)

    def test_upstream_429_does_not_probe_second_grid_or_retry(self):
        now=dt.datetime(2026,11,20,11,45,tzinfo=ZoneInfo("Asia/Seoul"))
        locations=[{"name":"가시","level":"city","nx":60,"ny":127},
                   {"name":"나군","level":"gun","nx":61,"ny":127}]
        with patch("fetch_kma.all_pages",side_effect=ValueError("HTTP_STATUS_429")) as getter:
            with self.assertRaisesRegex(ValueError,"KMA_PROVIDER_RATE_LIMITED"):
                build("PRIVATE",locations,now)
        self.assertEqual(getter.call_count,1)

    def test_national_transient_grid_recovery_reuses_successful_grids(self):
        now=dt.datetime(2026,12,3,12,12,tzinfo=ZoneInfo("Asia/Seoul"))
        places=[{"name":f"지역{i}","level":"city","nx":i+10,"ny":127}
                for i in range(40)]
        rows=[{"fcstDate":"20261203","fcstTime":"1300",
               "category":"PCP","fcstValue":"1mm"}]
        def getter(secret,issue,nx,ny,**kwargs):
            self.assertEqual(issue,issues(now)[0])
            if nx in (20,21) and kwargs.get("max_attempts")!=1:
                raise ValueError("KMA_READ_TIMEOUT")
            return list(rows)
        with patch("fetch_kma.all_pages",side_effect=getter) as get:
            result=build("private-key",places,now)
        self.assertEqual(result["locations_succeeded"],40)
        self.assertEqual(result["failed_grid_reasons"],{})
        self.assertEqual(get.call_count,42)

    def test_national_throttle_prevents_targeted_retry(self):
        now=dt.datetime(2026,12,3,12,12,tzinfo=ZoneInfo("Asia/Seoul"))
        places=[{"name":f"지역{i}","level":"city","nx":i+10,"ny":127}
                for i in range(40)]
        rows=[{"fcstDate":"20261203","fcstTime":"1300",
               "category":"PCP","fcstValue":"1mm"}]
        def getter(secret,issue,nx,ny,**kwargs):
            if nx==20:
                raise ValueError("HTTP_STATUS_429")
            if nx==21:
                raise ValueError("KMA_READ_TIMEOUT")
            return list(rows)
        with patch("fetch_kma.all_pages",side_effect=getter) as get:
            result=build("private-key",places,now)
        self.assertEqual(result["locations_succeeded"],38)
        self.assertEqual(get.call_count,40)

    def test_production_partial_collection_keeps_last_good_files(self):
        from fetch_kma import main
        locations=load_locations()
        partial={"locations_checked":256,"locations_succeeded":255,
                 "locations":locations[:-1],"unique_grids_checked":224,
                 "unique_grids_succeeded":223,
                 "failed_grid_reasons":{"KMA_READ_TIMEOUT":1}}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            data=root/"data"
            data.mkdir()
            originals={"latest.json":b"last good source",
                       "summary.md":b"last good report",
                       "all_regions.md":b"last good all regions",
                       "all_regions.csv":b"last good csv",
                       "rain_snow_latest.pdf":b"last good PDF",
                       "alert_status.json":b"last good status"}
            for name,content in originals.items():
                (data/name).write_bytes(content)
            stderr=io.StringIO()
            with patch("fetch_kma.ROOT",root),\
                 patch("fetch_kma.load_locations",return_value=locations),\
                 patch("fetch_kma.build",return_value=partial),\
                 patch.dict("os.environ",{"KMA_SERVICE_KEY":"private-key"}),\
                 redirect_stderr(stderr):
                self.assertEqual(main(),1)
            self.assertIn("KMA_NATIONAL_COVERAGE_INCOMPLETE",stderr.getvalue())
            self.assertIn("255/256",stderr.getvalue())
            self.assertIn("KMA_READ_TIMEOUT",stderr.getvalue())
            self.assertNotIn("private-key",stderr.getvalue())
            self.assertEqual({p.name:p.read_bytes() for p in data.iterdir()},
                             originals)

    def test_production_complete_collection_writes_outputs(self):
        from fetch_kma import main
        locations=load_locations()
        complete={"locations_checked":256,"locations_succeeded":256,
                  "locations":locations}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch("fetch_kma.ROOT",root),\
                 patch("fetch_kma.load_locations",return_value=locations),\
                 patch("fetch_kma.build",return_value=complete),\
                 patch("fetch_kma.render",return_value="summary"),\
                 patch("fetch_kma.complete_report",return_value="regions"),\
                 patch("fetch_kma.complete_csv",return_value="csv"),\
                 patch.dict("os.environ",{"KMA_SERVICE_KEY":"private-key"}):
                self.assertEqual(main(),0)
            self.assertTrue((root/"data/latest.json").is_file())
            self.assertEqual((root/"data/summary.md").read_text(encoding="utf-8"),
                             "summary")

    def test_december_missing_grid_recovery_keeps_same_issue_and_coordinates(self):
        from collections import Counter
        now=dt.datetime(2026,12,7,6,12,tzinfo=ZoneInfo("Asia/Seoul"))
        locations=load_locations()
        counts=Counter((p["nx"],p["ny"]) for p in locations)
        seen=Counter()

        def get(key,issue,nx,ny,**options):
            self.assertEqual(issue,issues(now)[0])
            grid=(nx,ny)
            seen[grid]+=1
            if grid==shared and seen[grid]==1:
                raise ValueError("KMA_API_ERROR_03")
            if grid==shared:
                self.assertEqual(options["page_size"],500)
            return []

        # Pick a shared grid outside the first probe so the isolated
        # failure occurs during nationwide collection.
        first=(locations[0]["nx"],locations[0]["ny"])
        shared=next(grid for grid,count in counts.items() if count==2 and grid!=first)
        with patch("fetch_kma.all_pages",side_effect=get):
            result=build("dummy",locations,now)
        self.assertEqual(result["locations_succeeded"],256)
        self.assertEqual(result["unique_grids_succeeded"],224)
        self.assertEqual(seen,Counter({g:2 if g==shared else 1 for g in counts}))

    def test_two_slow_probes_still_try_other_grids_on_the_11am_issue(self):
        now=dt.datetime(2026,12,7,12,12,tzinfo=ZoneInfo("Asia/Seoul"))
        with patch("fetch_kma.all_pages",side_effect=[
                ValueError("KMA_READ_TIMEOUT"),ValueError("KMA_READ_TIMEOUT"),
                [],[],[],[]]) as get:
            places=[{"name":str(nx),"nx":nx,"ny":127} for nx in range(4)]
            result=build("dummy",places,now)
        self.assertEqual(result["locations_succeeded"],4)
        self.assertEqual(len({c.args[2] for c in get.call_args_list[:3]}),3)
        self.assertEqual({c.args[1].hour for c in get.call_args_list},{11})
        self.assertEqual(get.call_args_list[1].kwargs["page_size"],500)

    def test_unavailable_alert_issue_cannot_publish_an_older_release(self):
        now=dt.datetime(2026,12,7,12,12,tzinfo=ZoneInfo("Asia/Seoul"))
        places=[{"name":str(nx),"nx":nx,"ny":127} for nx in range(8)]
        with patch("fetch_kma.all_pages",side_effect=ValueError("KMA_READ_TIMEOUT")) as get:
            with self.assertRaisesRegex(ValueError,"NO_AVAILABLE_FORECAST_ISSUE"):
                build("dummy",places,now)
        self.assertEqual(get.call_count,4)
        self.assertEqual({c.args[1].hour for c in get.call_args_list},{11})

    def grid_rows(self,issue,nx=60,ny=127,count=64):
        from fetch_kma import FIELDS
        rows=[]
        for i in range(count):
            at=issue+dt.timedelta(hours=1+i//len(FIELDS))
            rows.append({"baseDate":issue.strftime("%Y%m%d"),"baseTime":issue.strftime("%H%M"),
                         "nx":nx,"ny":ny,"fcstDate":at.strftime("%Y%m%d"),
                         "fcstTime":at.strftime("%H%M"),"category":FIELDS[i%len(FIELDS)],
                         "fcstValue":"0"})
        return rows

    def test_truncated_http_body_is_a_recoverable_grid_failure(self):
        from http.client import IncompleteRead
        now=dt.datetime(2026,12,7,11,tzinfo=ZoneInfo("Asia/Seoul"))
        with patch("fetch_kma.urllib.request.urlopen",side_effect=IncompleteRead(b"partial")):
            with self.assertRaisesRegex(ValueError,"^PARTIAL_KMA_RESPONSE$"):
                one_page("dummy",now,60,127,max_attempts=1)

    def test_wrong_issue_grid_duplicate_and_expired_rows_are_rejected(self):
        from fetch_kma import all_pages
        issue=dt.datetime(2026,12,7,11,tzinfo=ZoneInfo("Asia/Seoul"))
        valid=self.grid_rows(issue)
        for bad in ({"baseTime":"0800"},{"baseDate":"20261206"},{"nx":61},{"ny":128},
                    {"fcstDate":"unknown"}):
            with self.subTest(bad=bad), patch("fetch_kma.one_page",return_value=(
                    [dict(valid[0],**bad),*valid[1:]],len(valid))):
                with self.assertRaisesRegex(ValueError,"INVALID_KMA_RESPONSE"):
                    all_pages("dummy",issue,60,127)
        for rows in ([*valid[:-1],valid[0]],
                     [dict(r,fcstDate="20261206") for r in valid],
                     [r for r in self.grid_rows(issue,count=100) if r["category"]!="SNO"]):
            with patch("fetch_kma.one_page",return_value=(rows,len(rows))):
                with self.assertRaisesRegex(ValueError,"PARTIAL_KMA_RESPONSE"):
                    all_pages("dummy",issue,60,127)

    def test_persistent_no_data_on_shared_grid_cannot_publish(self):
        from collections import Counter
        from threading import Lock
        from create_alert_status import national_coverage_safe
        now=dt.datetime(2026,12,7,5,28,tzinfo=ZoneInfo("Asia/Seoul"))
        locations=load_locations()
        grids=Counter((p["nx"],p["ny"]) for p in locations)
        first=(locations[0]["nx"],locations[0]["ny"])
        missing=next(grid for grid,n in grids.items() if n==2 and grid!=first)
        requests=Counter()
        lock=Lock()
        def respond(key,issue,nx,ny,*args):
            with lock:
                requests[(nx,ny)]+=1
            if (nx,ny)==missing:
                raise ValueError("KMA_API_ERROR_03")
            rows=self.grid_rows(issue,nx,ny)
            return rows,len(rows)
        elapsed=[0]
        def sleep(seconds):
            elapsed[0]+=seconds
        with patch("fetch_kma.one_page",new=respond), patch("fetch_kma.time.sleep",side_effect=sleep) as wait, patch("fetch_kma.time.monotonic",side_effect=lambda:elapsed[0]):
            result=build("dummy",locations,now)
        self.assertEqual(result["locations_succeeded"],254)
        self.assertEqual(result["unique_grids_succeeded"],223)
        self.assertEqual(result["failed_grid_reasons"],{"KMA_API_ERROR_03":1})
        self.assertFalse(national_coverage_safe(result))
        self.assertEqual([item.args[0] for item in wait.call_args_list],[60,120,180,180,180,155])
        self.assertEqual(requests,Counter({grid:9 if grid==missing else 1 for grid in grids}))

    def test_evening_no_data_recovers_after_wait_without_recollecting_nationwide(self):
        from collections import Counter
        from create_alert_status import national_coverage_safe
        now=dt.datetime(2026,12,7,17,28,tzinfo=ZoneInfo("Asia/Seoul"))
        seen=Counter()
        missing=(59,125)
        def respond(key,issue,nx,ny,**options):
            self.assertEqual(issue,now.replace(hour=17,minute=0))
            grid=(nx,ny)
            seen[grid]+=1
            if grid==missing and seen[grid]<=4:
                raise ValueError("KMA_API_ERROR_03")
            return self.grid_rows(issue,nx,ny)
        with patch("fetch_kma.all_pages",side_effect=respond), patch("fetch_kma.time.sleep") as wait:
            result=build("dummy",load_locations(),now)
        self.assertEqual([item.args[0] for item in wait.call_args_list],[60,120])
        self.assertEqual(len(seen),224)
        self.assertEqual(sum(seen.values()),228)
        self.assertTrue(national_coverage_safe(result))
        self.assertEqual(result["failed_grid_reasons"],{})

    def test_dec13_shared_grid_timeout_after_no_data_recovers_without_restarting(self):
        from collections import Counter
        from create_alert_status import national_coverage_safe
        start=dt.datetime(2026,12,13,11,28,tzinfo=ZoneInfo("Asia/Seoul"))
        seen=Counter()
        grid=(59,125)
        def request(key,issue,nx,ny,**kw):
            self.assertEqual(issue,start.replace(minute=0))
            seen[nx,ny]+=1
            if (nx,ny)==grid:
                if seen[grid]<=2:
                    raise ValueError("KMA_API_ERROR_03")
                if seen[grid]==3:
                    self.assertEqual(kw["response_format"],"XML")
                    raise ValueError("KMA_READ_TIMEOUT")
                self.assertEqual(kw["response_format"],"JSON")
                self.assertEqual(kw["max_attempts"],1)
            return self.grid_rows(issue,nx,ny)
        with patch("fetch_kma.all_pages",side_effect=request), patch("fetch_kma.time.sleep"):
            result=build("dummy",load_locations(),start)
        self.assertTrue(national_coverage_safe(result))
        self.assertEqual(sum(seen.values()),224+3)
        self.assertEqual(seen[grid],4)
        self.assertEqual({p["name"] for p in result["locations"] if (p["nx"],p["ny"])==grid},
                         {"서울특별시 관악구","서울특별시 동작구"})

    def test_mixed_timeout_and_no_data_isolate_each_grid_and_stop_on_throttle(self):
        from fetch_kma import retry_unpublished_grids
        issue=dt.datetime(2026,12,13,11,tzinfo=ZoneInfo("Asia/Seoul"))
        failed={(59,125):"KMA_READ_TIMEOUT",(60,127):"KMA_API_ERROR_03"}
        cache={}
        with patch("fetch_kma.time.monotonic",return_value=100), patch("fetch_kma.time.sleep") as wait, \
             patch("fetch_kma.all_pages",side_effect=[["good"],ValueError("NETWORK_ERROR"),
                     ValueError("HTTP_STATUS_429")]) as get:
            retry_unpublished_grids("dummy",issue,issue.replace(minute=28),cache,failed,100)
        self.assertEqual(cache,{(59,125):["good"]})
        self.assertEqual(failed,{(60,127):"HTTP_STATUS_429"})
        self.assertEqual(get.call_count,3)
        self.assertEqual(wait.call_count,1)

    def test_timeout_recovery_stops_at_budget_and_never_retries_auth_errors(self):
        from fetch_kma import retry_unpublished_grids
        issue=dt.datetime(2026,12,13,11,tzinfo=ZoneInfo("Asia/Seoul"))
        for reason,elapsed in [("KMA_READ_TIMEOUT",890),("HTTP_STATUS_403",60),("KMA_API_ERROR_30",60)]:
            with self.subTest(reason=reason),patch("fetch_kma.time.monotonic",return_value=elapsed), \
                 patch("fetch_kma.all_pages") as get,patch("fetch_kma.time.sleep") as wait:
                retry_unpublished_grids("dummy",issue,issue.replace(minute=28),{},{(59,125):reason},0)
                get.assert_not_called()
                wait.assert_not_called()

    def test_slow_national_run_still_rechecks_same_grid_within_time_budget(self):
        from fetch_kma import retry_unpublished_grids
        issue=dt.datetime(2026,12,11,11,tzinfo=ZoneInfo("Asia/Seoul"))
        now=issue.replace(minute=28,second=12)
        elapsed=[168]
        def sleep(delay):
            elapsed[0]+=delay
        grid=(59,125)
        failed={grid:"KMA_API_ERROR_03"}
        cache={(60,127):["keep"]}
        formats=[]
        def get(key,requested,nx,ny,**options):
            self.assertEqual(requested,issue)
            self.assertEqual((nx,ny),grid)
            formats.append(options["response_format"])
            if options["response_format"]=="XML":
                raise ValueError("KMA_API_ERROR_03")
            self.assertLess(now+dt.timedelta(seconds=elapsed[0]+18),issue.replace(minute=43))
            return self.grid_rows(issue,nx,ny)
        with patch("fetch_kma.time.monotonic",side_effect=lambda:elapsed[0]), \
             patch("fetch_kma.time.sleep",side_effect=sleep), patch("fetch_kma.all_pages",side_effect=get):
            retry_unpublished_grids("dummy",issue,now,cache,failed,0)
        self.assertEqual(formats,["XML","XML","XML","JSON"])
        self.assertEqual(failed,{})
        self.assertEqual(cache[(60,127)],["keep"])
        self.assertEqual(len(cache[grid]),64)

    def test_xml_fallback_recovers_only_the_exact_missing_grid(self):
        import xml.etree.ElementTree as ET
        from urllib.parse import parse_qs,urlsplit
        from fetch_kma import retry_unpublished_grids
        now=dt.datetime(2026,12,7,19,50,tzinfo=ZoneInfo("Asia/Seoul"))
        issue=now.replace(hour=17,minute=0)
        grid=(59,125)
        data=self.grid_rows(issue,*grid)
        root=ET.fromstring("<response><header><resultCode>00</resultCode></header>"
                           "<body><totalCount>64</totalCount><items/></body></response>")
        for row in data:
            item=ET.SubElement(root.find("body/items"),"item")
            for name,value in row.items():
                ET.SubElement(item,name).text=str(value)
        cache={(60,127):["already collected"]}
        failed={grid:"KMA_API_ERROR_03"}
        with patch("fetch_kma.urllib.request.urlopen",return_value=io.BytesIO(ET.tostring(root))) as api, patch("fetch_kma.time.monotonic",return_value=1):
            retry_unpublished_grids("dummy",issue,now,cache,failed,1)
        query=parse_qs(urlsplit(api.call_args.args[0].full_url).query)
        for name,value in {"nx":"59","ny":"125","dataType":"XML","base_date":"20261207",
                           "base_time":"1700"}.items():
            self.assertEqual(query[name],[value])
        self.assertEqual(failed,{})
        self.assertEqual(len(cache[grid]),64)
        self.assertEqual(cache[(60,127)],["already collected"])

    def test_late_or_throttled_grid_does_not_keep_polling(self):
        from fetch_kma import retry_unpublished_grids
        issue=dt.datetime(2026,12,7,17,tzinfo=ZoneInfo("Asia/Seoul"))
        for minute,reason,expected_calls in [(37,"KMA_API_ERROR_03",1),
                                             (12,"HTTP_STATUS_429",0),
                                             (12,"KMA_API_ERROR_03",1)]:
            now=issue.replace(minute=minute)
            with self.subTest(minute=minute,reason=reason), patch("fetch_kma.time.monotonic",return_value=100), patch("fetch_kma.time.sleep") as wait, patch("fetch_kma.all_pages",side_effect=ValueError("HTTP_STATUS_429")) as get:
                retry_unpublished_grids("dummy",issue,now,{}, {(59,125):reason},100)
                self.assertEqual(get.call_count,expected_calls)
                self.assertEqual(wait.call_count,0)

    def test_scheduled_plan_keeps_11am_issue_across_release_boundary(self):
        from check_freshness import decide_run
        with tempfile.TemporaryDirectory() as tmp:
            before=dt.datetime(2026,12,7,14,17,tzinfo=ZoneInfo("Asia/Seoul"))
            after=before+dt.timedelta(minutes=2)
            plan=decide_run(before,"schedule",Path(tmp))
        scheduled=dt.datetime.fromisoformat(plan["scheduled_issue"])
        locations=[{"name":"지역","nx":60,"ny":127}]
        with patch("fetch_kma.one_page",return_value=(self.grid_rows(scheduled),64)) as get:
            result=build("dummy",locations,after,scheduled_issue=scheduled)
        self.assertEqual(issues(after)[0].hour,14)
        self.assertEqual(get.call_args.args[1].hour,11)
        self.assertEqual(result["issue_at_kst"],scheduled.isoformat())

    def test_alternate_pages_after_persistent_no_data_keep_grid_and_issue(self):
        from fetch_kma import retry_unpublished_grids
        issue=dt.datetime(2026,12,15,17,tzinfo=ZoneInfo("Asia/Seoul"))
        grid=(59,125)
        failed={grid:"KMA_API_ERROR_03"}
        cache={}
        rows=self.grid_rows(issue,*grid)
        with patch("fetch_kma.one_page",side_effect=[ValueError("KMA_API_ERROR_03"),(rows,len(rows))]) as page, patch("fetch_kma.time.sleep"):
            retry_unpublished_grids("test",issue,issue.replace(minute=28),cache,failed,time.monotonic())
        self.assertEqual([p.args[1:4] for p in page.call_args_list],[(issue,59,125)]*2)
        self.assertEqual([p.args[6:] for p in page.call_args_list],[(500,"XML"),(1200,"XML")])
        self.assertFalse(failed)
        self.assertEqual(cache[grid],rows)

    def test_smaller_pages_require_the_whole_grid(self):
        from fetch_kma import all_pages
        now=dt.datetime(2026,12,7,11,tzinfo=ZoneInfo("Asia/Seoul"))
        valid=self.grid_rows(now,count=501)
        with patch("fetch_kma.one_page",side_effect=[(valid[:500],501),(valid[500:],501)]) as get:
            rows=all_pages("dummy",now,60,127,max_attempts=1,page_size=500)
        self.assertEqual(len(rows),501)
        self.assertEqual([c.args[4:] for c in get.call_args_list],[(1,1,500,"JSON"),(2,1,500,"JSON")])
        with patch("fetch_kma.one_page",side_effect=[([1]*500,501),([],501)]):
            with self.assertRaisesRegex(ValueError,"PARTIAL_KMA_RESPONSE"):
                all_pages("dummy",now,60,127,max_attempts=1,page_size=500)

    def test_23h_grid_returns_after_original_nine_minute_limit(self):
        from fetch_kma import retry_unpublished_grids
        issue=dt.datetime(2026,12,13,23,tzinfo=ZoneInfo("Asia/Seoul"))
        now=issue.replace(minute=28,second=22)
        elapsed=[170]
        grid=(59,125)
        failed={grid:"KMA_API_ERROR_03"}
        cache={}
        calls=[]
        def sleep(seconds):
            elapsed[0]+=seconds
        def get(secret,requested,nx,ny,**kwargs):
            self.assertEqual((requested,nx,ny),(issue,*grid))
            calls.append(now+dt.timedelta(seconds=elapsed[0]))
            if calls[-1]<issue.replace(minute=42):
                raise ValueError("KMA_API_ERROR_03")
            return self.grid_rows(requested,nx,ny)
        with patch("fetch_kma.time.monotonic",side_effect=lambda:elapsed[0]), patch("fetch_kma.time.sleep",side_effect=sleep), patch("fetch_kma.all_pages",side_effect=get):
            retry_unpublished_grids("dummy",issue,now,cache,failed,0)
        self.assertEqual(calls[-1],issue.replace(minute=42,second=35))
        self.assertLessEqual(len(calls),8)
        self.assertFalse(failed)
        self.assertIn(grid,cache)

    def test_backup_validates_and_reuses_223_grids_after_midnight(self):
        import gzip
        import os
        from fetch_kma import restore_checkpoint
        from create_alert_status import national_coverage_safe
        issue=dt.datetime(2026,12,13,23,tzinfo=ZoneInfo("Asia/Seoul"))
        now=issue.replace(minute=28)
        backup=issue+dt.timedelta(hours=2,minutes=3)
        places=load_locations()
        grids=sorted({(p["nx"],p["ny"]) for p in places})
        def respond(secret,requested,nx,ny,**kwargs):
            if (nx,ny)==(59,125):
                raise ValueError("KMA_API_ERROR_03")
            return [dict(row,other=secret) for row in self.grid_rows(requested,nx,ny)]
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"partial.json.gz"
            with patch.dict(os.environ,{"KMA_GRID_CHECKPOINT":str(path)}):
                with patch("fetch_kma.all_pages",side_effect=respond),patch("fetch_kma.time.sleep"):
                    first=build("private-key",places,now,scheduled_issue=issue)
                self.assertFalse(national_coverage_safe(first))
                raw=gzip.decompress(path.read_bytes())
                self.assertNotIn(b"private-key",raw)
                with patch("fetch_kma.all_pages",return_value=self.grid_rows(issue,59,125)) as fetch:
                    result=build("private-key",places,backup,scheduled_issue=issue)
                fetch.assert_called_once_with("private-key",issue,59,125,window_start=backup,page_size=1200,max_attempts=1)
                self.assertTrue(national_coverage_safe(result))
                self.assertEqual(result["unique_grids_succeeded"],224)
                for place in result["locations"]:
                    self.assertEqual(place["days"]["2026-12-14"]["from_kst"],"2026-12-14T02:00:00+09:00")
                with patch.dict(os.environ,{"KMA_ARCHIVE":"true","KMA_RESUME_ONLY":"true"}), patch("fetch_kma.all_pages",return_value=self.grid_rows(issue,59,125)) as archived_fetch:
                    archived=build("private-key",places,backup,scheduled_issue=issue)
                self.assertEqual(archived_fetch.call_count,1)
                for place in archived["locations"]:
                    self.assertEqual(place["days"]["2026-12-14"]["from_kst"],"2026-12-14T00:00:00+09:00")
                with patch.dict(os.environ,{"KMA_FINAL_PASS":"true","KMA_RESUME_ONLY":"true"}), patch("fetch_kma.all_pages",side_effect=ValueError("KMA_API_ERROR_03")) as late:
                    partial=build("private-key",places,backup,scheduled_issue=issue)
                self.assertEqual(late.call_count,1)
                self.assertFalse(national_coverage_safe(partial))
                self.assertIn("전국 256개 지역",render(result))
                self.assertIn("군(郡)",render(result))
                self.assertIn("| 군 | ",complete_report(result))
                self.assertFalse(restore_checkpoint(path,issue+dt.timedelta(hours=6),grids,backup))
                self.assertFalse(restore_checkpoint(path,issue,grids[:-1],backup))
                path.write_bytes(gzip.compress(raw.replace(b'20261213',b'20261212',1)))
                self.assertFalse(restore_checkpoint(path,issue,grids,backup))
                path.write_bytes(b"truncated")
                self.assertFalse(restore_checkpoint(path,issue,grids,backup))

    def test_sample_locations(self):
        self.assertEqual(len(load_locations()),256)
        self.assertEqual(sum(x["level"]=="gun" for x in load_locations()),82)

if __name__=="__main__":
    unittest.main()
