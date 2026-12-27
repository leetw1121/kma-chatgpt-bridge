import datetime as dt
import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from create_notification import KST, notice


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.issue = dt.datetime(2026, 12, 27, 17, tzinfo=KST)
        self.commit = "a" * 40
        self.pdf = b"%PDF-1.4\n" + b"a" * 1024 + b"%%EOF\n"

    def make(self, issue=None, minutes=31, read_after=48, **changes):
        issue = issue or self.issue
        def stamp(n):
            return (issue + dt.timedelta(minutes=n)).isoformat()
        status = dict(source_issue_at_kst=stamp(0), source_generated_at_kst=stamp(30),
                      pdf_generated_at_kst=stamp(minutes), status_generated_at_kst=stamp(minutes),
                      notification_at_kst=stamp(50), regions_succeeded=256, regions_checked=256,
                      county_succeeded=82, coverage_partial=False, pdf_ready=minutes<=90,
                      integrity_checks_passed=True, checks_passed=True, failed_integrity_checks=[],
                      pdf_sha256=hashlib.sha256(self.pdf).hexdigest(), pdf_size_bytes=len(self.pdf),
                      late_pdf_for_alert_slot=minutes>90,
                      failed_slot_checks=["pdf_generated_after_target_slot"] if minutes>90 else [])
        return notice({**status, **changes}, self.commit, self.pdf,
                      issue + dt.timedelta(minutes=read_after))

    def test_early_read_can_use_the_1731_pdf_at_1748(self):
        result = self.make()
        self.assertEqual(result["notification_at_kst"], "2026-12-27T17:50:00+09:00")
        self.assertIn("/raw/" + self.commit + "/", result["pdf_url"])
        self.assertIn("12월 27일 17시", result["title"])

    def test_night_issue_does_not_move_to_tomorrow(self):
        night = self.issue.replace(day=26, hour=23)
        result = self.make(night, minutes=33, read_after=360)
        self.assertEqual(result["notification_at_kst"], "2026-12-26T23:50:00+09:00")
        self.assertIn("12월 26일 23시", result["title"])

    def test_late_pdf_is_allowed_only_after_publication(self):
        with self.assertRaises(ValueError):
            self.make(minutes=95, read_after=90)
        self.assertEqual(self.make(minutes=95, read_after=100)["status"], "verified_full")

    def test_false_positives_are_rejected(self):
        for overrides in ({"coverage_partial": True}, {"county_succeeded": 81},
                          {"regions_succeeded": 255}, {"pdf_sha256": "0"*64},
                          {"failed_slot_checks": ["kma_issue_hour_mismatch"]},
                          {"integrity_checks_passed": False}, {"issue": self.issue.replace(hour=14)},
                          {"notification_at_kst": "2026-12-27T18:30:00+09:00"}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.make(**overrides)

    def test_incomplete_pdf_and_bad_revision_are_rejected(self):
        self.commit = "main"
        with self.assertRaises(ValueError):
            self.make()
        self.commit = "a" * 40
        self.pdf = self.pdf[:-5]
        with self.assertRaises(ValueError):
            self.make()
