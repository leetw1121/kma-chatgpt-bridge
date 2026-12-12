import csv
import hashlib
import datetime as dt
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
from validate_generated_outputs import validate
from create_alert_status import compute_status
from city_forecast import city_csv, city_markdown
from create_precip_report import as_csv, rows
from ecmwf_coverage_audit import coverage_rows, csv_report, daily_counts
from ecmwf_report_gate import combined_model_rows
from model_agreement_7day import agreement_by_date, markdown_report


class GeneratedOutputIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.data=self.root/"data"
        self.data.mkdir()
        shutil.copy2(ROOT/"locations.csv",self.root/"locations.csv")
        # Build test reports independently so a missing or damaged derived
        # file in the checkout cannot block its own repair before rendering.
        for name in ("latest.json","ecmwf_regional.json"):
            shutil.copy2(ROOT/"data"/name,self.data/name)
        kma=json.loads((self.data/"latest.json").read_text(encoding="utf-8"))
        model=json.loads((self.data/"ecmwf_regional.json").read_text(encoding="utf-8"))
        events=rows(kma)
        coverage=coverage_rows(kma,model,events)
        (self.data/"precipitation_only.csv").write_text(as_csv(kma),encoding="utf-8-sig")
        (self.data/"ecmwf_kma_coverage.csv").write_text(csv_report(coverage),encoding="utf-8-sig")
        generated=dt.datetime.fromisoformat(kma["generated_at_kst"])
        manifest={
            "scope":"city_only","coverage_scope":"city_district_county",
            "regions_checked":256,"regions_succeeded":256,"county_regions_succeeded":82,
            "pdf_layout_version":"unified_kma_ecmwf_v1_coverage_audit",
            "source_issue_at_kst":kma["issue_at_kst"],"source_generated_at_kst":kma["generated_at_kst"],
            "pdf_generated_at_utc":generated.astimezone(dt.timezone.utc).isoformat(),
            "kma_unified_date_rows":len(events),"ecmwf_kma_coverage_rows":len(coverage),
            "ecmwf_kma_coverage_by_date":daily_counts(coverage),
            "ecmwf_unified_date_rows":len(combined_model_rows(kma,model)[0]),
        }
        pdf_path=self.data/"rain_snow_latest.pdf"
        pdf_path.write_bytes(b"%PDF-1.4"+b"x"*2000)
        manifest["pdf_size_bytes"]=pdf_path.stat().st_size
        manifest["pdf_sha256"]=hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        (self.data/"city_precipitation.csv").write_text(city_csv(kma),encoding="utf-8-sig")
        (self.data/"city_precipitation.md").write_text(city_markdown(kma),encoding="utf-8")
        pdf_time=dt.datetime.fromisoformat(manifest["pdf_generated_at_utc"])
        status_time=pdf_time+dt.timedelta(seconds=5)
        alert=compute_status(kma,manifest,pdf_path,now=status_time)
        alert_path=self.data/"alert_status.json"
        alert_path.write_text(json.dumps(alert,ensure_ascii=False),encoding="utf-8")
        (self.data/"model_agreement_7day.md").write_text(
            markdown_report(agreement_by_date(kma,model),kma),encoding="utf-8")
        manifest_path=self.data/"pdf_manifest.json"
        records=agreement_by_date(kma,model)
        manifest["model_agreement_dates"]=len(records)
        manifest["model_agreement_pairs_checked"]=sum(x["pairs_checked"] for x in records)
        manifest["model_agreement_pairs_partial"]=sum(x["pairs_partial"] for x in records)
        manifest_path.write_text(json.dumps(manifest,ensure_ascii=False),encoding="utf-8")

    def test_consistent_published_256_region_snapshot_passes(self):
        result=validate(self.root)
        self.assertEqual(result["kma_checked"],256)
        self.assertEqual(result["kma_success"],256)
        self.assertEqual(result["kma_wet_date_rows"],result["audit_date_rows"])

    def test_reject_edited_alert_fields_even_when_the_flags_look_valid(self):
        path=self.data/"alert_status.json"
        alert=json.loads(path.read_text())
        for field,value in [("source_issue_at_kst","2000-01-01T05:00:00+09:00"),
                            ("pdf_generated_at_kst","2000-01-01T05:15:00+09:00"),
                            ("schema_version",True),("pdf_sha256","0"*64),
                            ("notification_at_kst","2020-01-01T23:50:00+09:00")]:
            with self.subTest(field=field):
                path.write_text(json.dumps({**alert,field:value}))
                with self.assertRaisesRegex(ValueError,field):
                    validate(self.root)

    def test_stale_city_reports_cannot_publish(self):
        for name in ("city_precipitation.csv","city_precipitation.md"):
            path=self.data/name
            contents=path.read_bytes()
            path.write_text("stale")
            with self.assertRaisesRegex(ValueError,"city report"):
                validate(self.root)
            path.write_bytes(contents)

    def test_wrong_grid_is_rejected_even_with_correct_region_count(self):
        path=self.data/"latest.json"
        kma=json.loads(path.read_text())
        kma["locations"][0]["nx"]=999
        path.write_text(json.dumps(kma))
        with self.assertRaisesRegex(ValueError,"official mapping"):
            validate(self.root)

    def test_missing_status_reason_prevents_publication(self):
        path=self.data/"alert_status.json"
        alert=json.loads(path.read_text(encoding="utf-8"))
        alert.pop("reason",None)
        path.write_text(json.dumps(alert,ensure_ascii=False),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"missing required reason field"):
            validate(self.root)

    def test_ready_status_with_failure_reason_prevents_publication(self):
        path=self.data/"alert_status.json"
        alert=json.loads(path.read_text(encoding="utf-8"))
        # Force the ready-state invariant so this test reaches the specific
        # success-reason guard even when the checked-in sample is an
        # intermediate (non-alert-ready) KMA issue.
        alert["pdf_ready"]=True
        alert["reason"]="pdf_generated_before_alert_slot"
        path.write_text(json.dumps(alert,ensure_ascii=False),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"reason=all_checks_passed"):
            validate(self.root)

    def test_partial_national_region_coverage_prevents_publication(self):
        path=self.data/"latest.json"
        kma=json.loads(path.read_text(encoding="utf-8"))
        kma["locations"]=kma["locations"][:-1]
        kma["locations_succeeded"]=255
        path.write_text(json.dumps(kma,ensure_ascii=False),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"KMA national region coverage must be complete"):
            validate(self.root)

    def test_wrong_kma_region_level_distribution_prevents_publication(self):
        path=self.data/"latest.json"
        kma=json.loads(path.read_text(encoding="utf-8"))
        kma["locations"][0]["level"]="gun"
        path.write_text(json.dumps(kma,ensure_ascii=False),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"KMA region levels must be"):
            validate(self.root)

    def test_manifest_must_confirm_all_82_counties(self):
        path=self.data/"pdf_manifest.json"
        manifest=json.loads(path.read_text(encoding="utf-8"))
        manifest["county_regions_succeeded"]=81
        path.write_text(json.dumps(manifest,ensure_ascii=False),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"county coverage must be 82/82"):
            validate(self.root)

    def test_status_timestamp_before_pdf_prevents_publication(self):
        path=self.data/"alert_status.json"
        alert=json.loads(path.read_text(encoding="utf-8"))
        alert["status_generated_at_kst"]="2026-11-20T00:00:00+09:00"
        path.write_text(json.dumps(alert),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"readiness was evaluated before the PDF"):
            validate(self.root)

    def test_status_timestamp_without_timezone_prevents_publication(self):
        path=self.data/"alert_status.json"
        alert=json.loads(path.read_text(encoding="utf-8"))
        alert["status_generated_at_kst"]="2026-11-20T00:00:00"
        path.write_text(json.dumps(alert),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"alert readiness timestamps must include timezone"):
            validate(self.root)

    def test_edited_model_agreement_is_rejected_before_publication(self):
        path=self.data/"model_agreement_7day.md"
        path.write_text("검증되지 않은 높은 적중률 100%",encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"7-day model agreement report"):
            validate(self.root)

    def test_wrong_partial_day_model_pair_count_prevents_publication(self):
        path=self.data/"pdf_manifest.json"
        manifest=json.loads(path.read_text(encoding="utf-8"))
        manifest["model_agreement_pairs_partial"]+=1
        path.write_text(json.dumps(manifest),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"PDF model agreement partial pairs"):
            validate(self.root)

    def test_wrong_pdf_model_pair_count_prevents_publication(self):
        path=self.data/"pdf_manifest.json"
        manifest=json.loads(path.read_text(encoding="utf-8"))
        manifest["model_agreement_pairs_checked"]+=1
        path.write_text(json.dumps(manifest),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"PDF model agreement checked pairs"):
            validate(self.root)

    def test_missing_or_unexpected_audit_row_prevents_publication(self):
        """The test must work when the live source has ZERO wet regions.

        If source data contains rows, remove a real row. If it is header-only,
        inject a sentinel row instead. In both cases the published audit no
        longer equals the expected KMA wet-region set and must be rejected.
        """
        path=self.data/"ecmwf_kma_coverage.csv"
        content=path.read_text(encoding="utf-8-sig")
        lines=content.splitlines()
        self.assertTrue(lines, "coverage CSV must always contain a header")
        if len(lines)>1:
            corrupted="\n".join(lines[:-1])+"\n"
        else:
            column_count=len(next(csv.reader([lines[0]])))
            corrupted=content+"\n"+",".join(
                ["TEST_ONLY_INJECTED_REGION"]*column_count)+"\n"
        path.write_text(corrupted,encoding="utf-8-sig")
        with self.assertRaisesRegex(ValueError,"per-region ECMWF audit"):
            validate(self.root)

    def test_mismatched_pdf_model_count_prevents_publication(self):
        path=self.data/"pdf_manifest.json"
        m=json.loads(path.read_text(encoding="utf-8"))
        m["ecmwf_unified_date_rows"]+=1
        path.write_text(json.dumps(m),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"actual-model positive-row count"):
            validate(self.root)

    def test_invalid_pdf_bytes_prevent_publication(self):
        path=self.data/"rain_snow_latest.pdf"
        data=path.read_bytes()
        path.write_bytes(b"NOTPDF"+data[6:])
        with self.assertRaisesRegex(ValueError,"invalid PDF signature"):
            validate(self.root)

    def test_kma_region_or_label_tampering_prevents_publication(self):
        path=self.data/"latest.json"
        kma=json.loads(path.read_text(encoding="utf-8"))
        kma["locations"][0]["name"]="가짜 지역"
        path.write_text(json.dumps(kma,ensure_ascii=False),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"unknown/unmapped"):
            validate(self.root)


if __name__=="__main__":
    unittest.main()
