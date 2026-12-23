import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from check_freshness import decide_run
from record_failed_issue import KST,record


class FailureNoticeTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        data=self.root/"data"
        data.mkdir()
        self.status=data/"alert_status.json"
        self.note=data/"last_failed_issue.json"
        self.issue=dt.datetime(2026,12,13,11,tzinfo=KST)
        self.now=self.issue+dt.timedelta(minutes=32)
        self.pdf=data/"rain_snow_latest.pdf"
        self.pdf.write_bytes(b"verified PDF")

    def test_dec13_backup_failure_does_not_change_last_good_release(self):
        prior=json.dumps({"source_issue_at_kst":"2026-12-13T05:00:00+09:00","checks_passed":True})
        self.status.write_text(prior)
        plan=decide_run(self.now,"workflow_dispatch",self.root)
        self.assertEqual(plan["scheduled_issue"],self.issue.isoformat())
        self.assertTrue(record(self.root,plan["scheduled_issue"],"failure",49056479284,self.now))
        notice=json.loads(self.note.read_text())
        self.assertEqual(notice["stage"],"kma_fetch")
        self.assertEqual(notice["source_issue_at_kst"],self.issue.isoformat())
        self.assertEqual(self.status.read_text(),prior)
        self.assertEqual(self.pdf.read_bytes(),b"verified PDF")

    def test_verified_replay_or_newer_release_wins(self):
        for hours in (0,6):
            stamp=self.issue+dt.timedelta(hours=hours)
            self.status.write_text(json.dumps({"source_issue_at_kst":stamp.isoformat(),"checks_passed":True}))
            self.assertFalse(record(self.root,self.issue.isoformat(),"failure",1,self.now))
            self.assertFalse(self.note.exists())

    def test_midnight_does_not_relabel_the_issue(self):
        stamp=self.issue.replace(hour=23)
        now=stamp+dt.timedelta(minutes=65)
        self.assertTrue(record(self.root,stamp.isoformat(),"success",2,now))
        note=json.loads(self.note.read_text())
        self.assertEqual(note["source_issue_at_kst"],stamp.isoformat())
        self.assertEqual(note["stage"],"post_collection")
        self.assertFalse(record(self.root,self.issue.isoformat(),"failure",1,now))

    def test_no_notice_for_non_alert_release_or_future_time(self):
        for hour in (8,17):
            with self.assertRaises(ValueError):
                record(self.root,self.issue.replace(hour=hour).isoformat(),"failure",1,self.now)
        self.assertFalse(self.note.exists())

    def test_reference_throttle_survives_later_run_and_expires(self):
        from check_freshness import needs_ecmwf_retry
        def write(at,cooldown):
            record(self.root,self.issue.isoformat(),"success",2,at,"failure",cooldown)
            return json.loads(self.note.read_text())
        notice=write(self.now,"2100")
        self.assertEqual(notice["stage"],"ecmwf_http_429")
        self.assertEqual(notice["kma_grids_received"],0)
        next_try=self.now+dt.timedelta(minutes=5)
        plan=decide_run(next_try,"workflow_dispatch",self.root)
        self.assertTrue(plan["needed"])
        self.assertFalse(plan["ecmwf_fetch"])
        self.assertEqual(plan["ecmwf_reason"],"reference_429_cooldown")
        self.assertEqual(write(next_try,"")["ecmwf_retry_at_kst"],notice["ecmwf_retry_at_kst"])
        self.assertTrue(needs_ecmwf_retry(self.now+dt.timedelta(seconds=2100),self.root)[0])
        self.assertEqual(self.pdf.read_bytes(),b"verified PDF")
