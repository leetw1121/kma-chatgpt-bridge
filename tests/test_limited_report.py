import copy
import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from fetch_kma import KST, build, load_locations,main
from limited_report import verify,publish

class LimitedTests(unittest.TestCase):
    def setUp(self):
        self.issue=dt.datetime(2026,12,15,17,tzinfo=KST)
        self.now=self.issue+dt.timedelta(minutes=43)
        places=[dict(p,days={"2026-12-16":{"hours":24}}) for p in load_locations()
                if (p["nx"],p["ny"])!=(59,125)]
        self.data=dict(locations=places,locations_checked=256,locations_succeeded=254,
                       source="KMA getVilageFcst",unique_grids_checked=224,unique_grids_succeeded=223,
                       issue_at_kst=self.issue.isoformat(),collection_started_at_kst=self.issue.isoformat(),
                       generated_at_kst=self.now.isoformat(),provider_circuit_open=False,
                       collection_time_budget_exceeded=False,failed_grid_reasons={"KMA_API_ERROR_03":1})

    def test_missing_regions_shared_grid_and_separate_file(self):
        expected=["서울특별시 관악구","서울특별시 동작구"]
        self.assertEqual(verify(self.data,self.issue,self.now),expected)
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            (root/"rain_snow_latest.pdf").write_bytes(b"last verified")
            def render(d,i,n,p):
                p.write_bytes(b"%PDF-"+b"x"*1024+b"%%EOF")
            with patch("limited_report.render",side_effect=render),patch("limited_report.dt.datetime",wraps=dt.datetime) as clock:
                clock.now.return_value=self.now
                publish(self.data,self.issue,root)
            result=json.loads((root/"provisional_status.json").read_text())
            self.assertEqual(result["missing_regions"],expected)
            self.assertEqual(result["regions_succeeded"],254)
            self.assertTrue(result["coverage_partial"])
            self.assertEqual((root/"rain_snow_latest.pdf").read_bytes(),b"last verified")
            self.assertFalse((root/"alert_status.json").exists())

    def test_no_mislabelled_partial_reports(self):
        for fields in [dict(locations_succeeded=256),dict(unique_grids_succeeded=224),
                       dict(provider_circuit_open=True),dict(failed_grid_reasons={"HTTP_STATUS_429":1}),
                       dict(issue_at_kst="2026-12-15T11:00:00+09:00"),dict(locations_checked=254)]:
            with self.subTest(fields=fields),self.assertRaises(ValueError):
                verify({**self.data,**fields},self.issue,self.now)
        for changes in [dict(nx=666),dict(days={}),dict(name="잘못된 지역")]:
            data=copy.deepcopy(self.data)
            data["locations"][0].update(changes)
            with self.assertRaises(ValueError):
                verify(data,self.issue,self.now)

    def test_only_temporary_source_on_isolated_gap(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            env=dict(KMA_SERVICE_KEY="dummy",KMA_SCHEDULED_ISSUE=self.issue.isoformat(),
                     KMA_LIMITED_SOURCE=str(root/"limited.json"))
            with patch.dict(os.environ,env),patch("fetch_kma.build",return_value=self.data),patch("fetch_kma.dt.datetime",wraps=dt.datetime) as clock:
                clock.now.return_value=self.now
                self.assertEqual(main(),3)
            self.assertEqual(list(root.iterdir()),[root/"limited.json"])

    def test_resume_only_cannot_restart_national_collection(self):
        with patch.dict(os.environ,{"KMA_RESUME_ONLY":"true"}),patch("fetch_kma.all_pages") as page:
            with self.assertRaisesRegex(ValueError,"KMA_REQUIRES_VERIFIED_CHECKPOINT"):
                build("dummy",load_locations(),self.now,scheduled_issue=self.issue)
            page.assert_not_called()
