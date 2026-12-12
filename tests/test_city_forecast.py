import csv
import datetime as dt
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from city_forecast import group_rows, rank, fmt, city_csv, city_markdown
from fetch_kma import KST, daily_summary
from create_precip_report import rows as pdf_rows

def day(rain=True,snow=False,low=0,high=5):
    return {
        "forecast_rain":rain,"forecast_snow":snow,"forecast_mixed":False,
        "precip_mm":{"comparable":True,"lower":low,"upper":high},
        "rain_mm":{"comparable":True,"lower":low,"upper":high},
        "snow_cm":{"comparable":True,"lower":1 if snow else 0,"upper":3 if snow else 0},
        "max_pop_pct":60,"from_kst":"2026-11-14T00:00:00+09:00",
        "to_kst":"2026-11-14T23:00:00+09:00","hours":24,"full_day":True}

class CityForecastTests(unittest.TestCase):
    def test_open_snow_bound_from_kma_through_reports(self):
        now=dt.datetime(2026,12,12,17,28,tzinfo=KST)
        fields={"SNO":"5cm 이상","PCP":"2mm","PTY":"3","POP":"90"}
        days=daily_summary([{"fcstDate":"20261212","fcstTime":"1800",
                             "category":key,"fcstValue":v} for key,v in fields.items()],now)
        data={"locations":[{"name":"강원특별자치도 원주시","level":"city",
              "nx":76,"ny":122,"days":days}],"locations_succeeded":1,"locations_checked":1,
              "issue_at_kst":now.replace(minute=0).isoformat(),"generated_at_kst":now.isoformat()}
        snow=group_rows(data)[0]["snow_cm"]
        self.assertEqual(snow,{"lower":5,"upper":None,"comparable":True,"partial":False})
        self.assertIn("5cm 이상",city_markdown(data))
        self.assertIn("5.0cm 이상",pdf_rows(data)[0]["snow"])
        row=next(csv.DictReader(city_csv(data).splitlines()))
        self.assertEqual(float(row["snow_lower_cm"]),5)
        self.assertEqual(row["snow_upper_cm"],"")

    def test_mixed_open_and_closed_grids_keep_open_max_and_sort_by_known_amount(self):
        data={"locations":[{"name":name,"level":"gu","nx":nx,"ny":100,
              "days":{"2026-11-14":day(low=lo,high=hi)}}
              for name,nx,lo,hi in [("대전광역시 동구",67,10,None),
                                    ("대전광역시 서구",68,15,35),("서울특별시 중구",60,40,40)]]}
        first,second=rank(group_rows(data),"rain")
        self.assertEqual(first["city"],"서울특별시")
        for field in ("precip","rain_mm"):
            self.assertEqual(fmt(second[field],"mm"),"15mm 이상(상한 없음)")

    def test_max_gu_grids_not_sum(self):
        loc=[
          {"name":"대전광역시 동구","level":"gu","nx":67,"ny":100,"days":{"2026-11-14":day(low=10,high=20)}},
          {"name":"대전광역시 중구","level":"gu","nx":67,"ny":100,"days":{"2026-11-14":day(low=10,high=20)}},
          {"name":"대전광역시 서구","level":"gu","nx":68,"ny":100,"days":{"2026-11-14":day(low=15,high=35)}},
          {"name":"제주특별자치도 제주시","level":"city","nx":52,"ny":38,"days":{"2026-11-14":day(low=30,high=45)}},
        ]
        data={"locations":loc,"generated_at_kst":"2026-11-13T11:00:00+09:00",
              "issue_at_kst":"2026-11-13T08:00:00+09:00","locations_succeeded":4,"locations_checked":4}
        result=group_rows(data)
        self.assertEqual(len(result),2)
        metro=next(r for r in result if r["city"]=="대전광역시")
        self.assertEqual(metro["precip"]["lower"],15)
        self.assertEqual(metro["precip"]["upper"],35)
        self.assertEqual(metro["grid_count"],2)
        self.assertEqual(metro["gu_count"],2)
        self.assertEqual(rank(result,"rain")[0]["city"],"제주특별자치도 제주시")
        self.assertEqual(len(city_csv(data).splitlines()),3)

    def test_gun_is_not_collapsed_into_parent_province(self):
        sample={"locations":[
          {"name":"울산광역시 울주군","level":"gun","nx":60,"ny":103,
           "days":{"2026-11-14":day(low=4,high=8)}},
          {"name":"울산광역시 남구","level":"gu","nx":60,"ny":102,
           "days":{"2026-11-14":day(low=10,high=15)}}]}
        result=group_rows(sample)
        self.assertEqual(len(result),2)
        county=next(x for x in result if x["city"]=="울산광역시 울주군")
        self.assertEqual(county["method"],"군 대표격자")
        self.assertIn("울산광역시",{x["city"] for x in result})

    def test_snow_and_rain_are_ranked_separately(self):
        loc=[
          {"name":"강원특별자치도 원주시","level":"city","nx":76,"ny":122,"days":{"2026-11-14":day(False,True,0,3)}},
          {"name":"강원특별자치도 춘천시","level":"city","nx":73,"ny":134,"days":{"2026-11-14":day(True,False,0,2)}},
        ]
        items=group_rows({"locations":loc})
        self.assertEqual(len(rank(items,"snow")),1)
        self.assertEqual(len(rank(items,"rain")),1)
        self.assertEqual(fmt(rank(items,"snow")[0]["snow_cm"],"cm"),"1~3cm")

    def test_unknown_precip_does_not_become_zero(self):
        x=day()
        x["precip_mm"]={"comparable":False,"lower":None,"upper":None}
        rows=group_rows({"locations":[{"name":"부산광역시 해운대구","level":"gu",
               "nx":99,"ny":76,"days":{"2026-11-14":x}}]})
        self.assertEqual(fmt(rows[0]["precip"],"mm"),"정량 미제공")

if __name__=="__main__":
    unittest.main()
