import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import model_only_report as report
from ecmwf_report_gate import combined_model_rows


class IndependentModelTests(unittest.TestCase):
    def setUp(self):
        self.issue=dt.datetime(2026,12,16,11,tzinfo=report.KST)
        self.now=self.issue+dt.timedelta(minutes=35)
        self.row={"city":next(iter(report.build_city_locations())),
                  "days":{"2026-12-16":{"forecast_hours":12,"precip_mm":0,
                           "snowfall_valid":True,"snowfall_cm":0}}}
        self.model={"generated_at_kst":self.now.isoformat(),
                    "cities_targeted":167,"districts_targeted":109,
                    "models":{"IFS":{"status":"verified","cities_succeeded":1,
                                     "records":[self.row]}},"district_models":{}}

    def test_valid_dry_reference_and_no_model_data_are_distinct(self):
        self.assertEqual(report.verify(self.model,self.issue,self.now),{"models":1,"district_models":0})
        self.assertEqual(combined_model_rows(self.model,self.model)[0],[])
        self.model["models"].clear()
        with self.assertRaises(ValueError):
            report.verify(self.model,self.issue,self.now)

    def test_reject_invalid_amounts_and_cached_or_stale_sources(self):
        for amount in [float("nan"),-1,True]:
            with self.subTest(amount=amount),self.assertRaises(ValueError):
                self.row["days"]["2026-12-16"]["precip_mm"]=amount
                report.verify(self.model,self.issue,self.now)
        self.row["days"]["2026-12-16"]["precip_mm"]=5.1
        with self.assertRaises(ValueError):
            report.verify(self.model,self.issue+dt.timedelta(hours=6),self.now)
        self.row["cached_from_previous_run"]=True
        with self.assertRaises(ValueError):
            report.verify(self.model,self.issue,self.now)

    def test_same_or_newer_verified_kma_always_has_priority(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            (root/"data").mkdir()
            for name in ["alert_status","provisional_status"]:
                path=root/"data"/(name+".json")
                path.write_text(json.dumps({"source_issue_at_kst":self.issue.isoformat(),
                                            "integrity_checks_passed":True}))
                self.assertTrue(report.already_available(root,self.issue))
                self.assertFalse(report.already_available(root,self.issue+dt.timedelta(hours=6)))
                path.unlink()

    def test_never_request_models_from_first_probe_failure(self):
        with patch.dict(os.environ,{"KMA_SCHEDULED_ISSUE":self.issue.isoformat(),
                        "KMA_MODEL_ONLY":"true","KMA_RETRY_ISSUE":""}),patch.object(report,"collect") as get:
            with self.assertRaises(ValueError):
                report.main()
            get.assert_not_called()

    def test_429_with_no_data_signals_cooldown_without_suppressing_valid_rows(self):
        self.model["rate_limited"]=True
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)/"out"
            with patch.dict(os.environ,{"GITHUB_OUTPUT":str(out)}):
                report.check_empty_throttle(self.model)
                self.assertFalse(out.exists())
                self.model["models"].clear()
                for delay in (0,2700):
                    self.model["retry_after_seconds"]=delay
                    with self.assertRaisesRegex(ValueError,"HTTP 429"):
                        report.check_empty_throttle(self.model)
                self.assertEqual(out.read_text().splitlines(),["cooldown=1800","cooldown=2700"])
