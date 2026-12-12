import datetime as dt
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from create_alert_status import compute_status,slot_for_issue
KST=ZoneInfo("Asia/Seoul")

class AlertReadyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.pdf=Path(self.temp.name)/"forecast.pdf"
        self.pdf.write_bytes(b"%PDF-"+b"a"*3000)
        self.size=self.pdf.stat().st_size
        self.now=dt.datetime(2026,11,16,19,35,tzinfo=KST)
        self.forecast={
            "issue_at_kst":"2026-11-16T17:00:00+09:00",
            "generated_at_kst":"2026-11-16T18:14:23+09:00",
            "locations_checked":256,"locations_succeeded":256,
            "locations":(
                [{"name":f"구-{i}","level":"gu"} for i in range(109)]+
                [{"name":f"시-{i}","level":"city"} for i in range(65)]+
                [{"name":f"군-{i}","level":"gun"} for i in range(82)]
            ),
        }
        self.manifest={
            "scope":"city_only",
            "coverage_scope":"city_district_county",
            "regions_checked":256,
            "regions_succeeded":256,
            "county_regions_succeeded":82,
            "source_issue_at_kst":self.forecast["issue_at_kst"],
            "source_generated_at_kst":self.forecast["generated_at_kst"],
            "pdf_generated_at_utc":"2026-11-16T09:15:41+00:00",
            "pdf_size_bytes":self.size,
        }

    def test_actual_success_case_18_30_even_if_reminder_delayed(self):
        status=compute_status(self.forecast,self.manifest,self.pdf,self.now)
        self.assertTrue(status["pdf_ready"])
        self.assertEqual(status["reason"],"all_checks_passed")
        self.assertTrue(status["integrity_checks_passed"])
        self.assertTrue(status["slot_readiness_checks_passed"])
        self.assertEqual(status["target_alert_slot_kst"],"2026-11-16T18:30:00+09:00")
        self.assertEqual(status["actual_kma_issue_hour_kst"],17)
        self.assertEqual(status["failed_slot_checks"],[])
        self.assertEqual(status["ready_for_alert_slot_kst"],"2026-11-16T18:30:00+09:00")
        self.assertEqual(status["source_issue_at_kst"],"2026-11-16T17:00:00+09:00")
        self.assertEqual(status["status_generated_at_kst"],self.now.isoformat())
        self.assertGreaterEqual(
            dt.datetime.fromisoformat(status["status_generated_at_kst"]),
            dt.datetime.fromisoformat(status["pdf_generated_at_kst"]))

    def test_pdf_generated_after_alert_slot_must_not_claim_slot_ready(self):
        self.manifest["pdf_generated_at_utc"]="2026-11-16T09:45:41+00:00"
        status=compute_status(self.forecast,self.manifest,self.pdf,self.now)
        self.assertTrue(status["checks_passed"])
        self.assertFalse(status["pdf_ready"])
        self.assertTrue(status["late_pdf_for_alert_slot"])
        self.assertEqual(status["reason"],"pdf_generated_after_target_slot")
        self.assertTrue(status["integrity_checks_passed"])
        self.assertFalse(status["slot_readiness_checks_passed"])
        self.assertEqual(status["failed_slot_checks"],["pdf_generated_after_target_slot"])
        self.assertFalse(status["pdf_generated_before_alert_slot"])
        self.assertEqual(status["target_alert_slot_kst"],"2026-11-16T18:30:00+09:00")
        self.assertIsNone(status["ready_for_alert_slot_kst"])

    def test_pdf_prepared_before_slot_keeps_readiness_when_alert_runs_late(self):
        status=compute_status(self.forecast,self.manifest,self.pdf,self.now)
        self.assertTrue(status["pdf_ready"])
        self.assertFalse(status["late_pdf_for_alert_slot"])
        self.assertTrue(status["pdf_generated_before_alert_slot"])

    def test_valid_intermediate_issue_is_not_false_success_or_pipeline_failure(self):
        self.forecast["issue_at_kst"]="2026-11-16T14:00:00+09:00"
        self.manifest["source_issue_at_kst"]=self.forecast["issue_at_kst"]
        status=compute_status(self.forecast,self.manifest,self.pdf,self.now)
        self.assertTrue(status["checks_passed"])
        self.assertTrue(status["integrity_checks_passed"])
        self.assertFalse(status["slot_readiness_checks_passed"])
        self.assertFalse(status["pdf_ready"])
        self.assertEqual(status["expected_kma_issue_hour_kst"],17)
        self.assertEqual(status["actual_kma_issue_hour_kst"],14)
        self.assertEqual(status["target_alert_slot_kst"],"2026-11-16T18:30:00+09:00")
        self.assertEqual(status["failed_slot_checks"],["kma_issue_hour_mismatch"])
        self.assertEqual(status["reason"],"kma_issue_hour_mismatch")
        self.assertIsNone(status["ready_for_alert_slot_kst"])

    def test_previous_day_23h_issue_is_midnight_30_slot(self):
        slot,expect=slot_for_issue(dt.datetime(2026,11,16,23,tzinfo=KST))
        self.assertEqual(slot.isoformat(),"2026-11-17T00:30:00+09:00")
        self.assertEqual(expect,23)

    def test_notification_clock_and_legacy_identifier_for_all_releases(self):
        for hour in (5,11,17,23):
            issue=dt.datetime(2026,12,31,hour,tzinfo=KST)
            self.forecast["issue_at_kst"]=self.manifest["source_issue_at_kst"]=issue.isoformat()
            self.forecast["generated_at_kst"]=self.manifest["source_generated_at_kst"]=(issue+dt.timedelta(minutes=30)).isoformat()
            for delay in (49,50,51,91):
                with self.subTest(hour=hour,delay=delay):
                    made=issue+dt.timedelta(minutes=delay)
                    self.manifest["pdf_generated_at_utc"]=made.astimezone(dt.timezone.utc).isoformat()
                    status=compute_status(self.forecast,self.manifest,self.pdf,made)
                    self.assertEqual(status["notification_at_kst"],issue.replace(minute=50).isoformat())
                    self.assertEqual(status["pdf_generated_by_notification"],delay<=50)
                    self.assertEqual(status["target_alert_slot_kst"],(issue+dt.timedelta(minutes=90)).isoformat())
                    self.assertEqual(status["pdf_ready"],delay<=90)
                    self.assertTrue(status["checks_passed"])

    def test_same_size_pdf_with_changed_body_cannot_become_ready(self):
        self.manifest["pdf_sha256"]=hashlib.sha256(self.pdf.read_bytes()).hexdigest()
        self.pdf.write_bytes(b"%PDF-"+b"b"*3000)
        status=compute_status(self.forecast,self.manifest,self.pdf,self.now)
        self.assertIn("valid_pdf",status["failed_integrity_checks"])
        self.assertFalse(status["pdf_ready"])

    def test_old_pdf_manifest_is_rejected(self):
        self.manifest["source_generated_at_kst"]="2026-11-16T12:00:00+09:00"
        self.assertFalse(compute_status(self.forecast,self.manifest,self.pdf,self.now)["pdf_ready"])

    def test_partial_kma_is_rejected(self):
        self.forecast["locations_succeeded"]=255
        self.forecast["locations"]=self.forecast["locations"][:-1]
        status=compute_status(self.forecast,self.manifest,self.pdf,self.now)
        self.assertFalse(status["checks_passed"])
        self.assertFalse(status["pdf_ready"])
        self.assertTrue(status["coverage_partial"])

    def test_legacy_174_region_snapshot_is_not_nationally_ready(self):
        self.forecast["locations_checked"]=174
        self.forecast["locations_succeeded"]=174
        self.forecast["locations"]=self.forecast["locations"][:174]
        status=compute_status(self.forecast,self.manifest,self.pdf,self.now)
        self.assertFalse(status["checks_passed"])
        self.assertFalse(status["pdf_ready"])

    def test_wrong_county_manifest_cannot_claim_national_readiness(self):
        self.manifest["county_regions_succeeded"]=81
        status=compute_status(self.forecast,self.manifest,self.pdf,self.now)
        self.assertFalse(status["checks_passed"])
        self.assertFalse(status["pdf_ready"])

    def test_pdf_not_present_is_rejected(self):
        self.pdf.unlink()
        self.assertFalse(compute_status(self.forecast,self.manifest,self.pdf,self.now)["checks_passed"])

if __name__=="__main__":
    unittest.main()
