import datetime as dt
import io
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch,MagicMock
from contextlib import redirect_stdout

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import fetch_kma as k
from check_freshness import decide_run


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.issue=dt.datetime(2026,12,16,11,tzinfo=k.KST)
        self.now=self.issue.replace(minute=28)
        self.places=k.load_locations()
        self.connection=MagicMock()
        self.connection.getresponse.return_value.status=200
        self.connection.getresponse.return_value.will_close=False
        self.connection.getresponse.return_value.read.return_value=b'{"response":{"header":{"resultCode":"00"},"body":{"totalCount":0}}}'
        runtime=patch.object(k,"_connections",k.threading.local())
        runtime.start()
        self.addCleanup(runtime.stop)
        clients=patch("fetch_kma.http.client.HTTPSConnection",return_value=self.connection)
        self.client=clients.start()
        self.addCleanup(clients.stop)

    def test_verified_connection_reuse_without_repeating_queries(self):
        with redirect_stdout(io.StringIO()) as out:
            for nx in (92,67):
                k.one_page("private-key",self.issue,nx,131)
        self.assertEqual(self.client.call_count,1)
        self.assertEqual(self.client.call_args.args,("apis.data.go.kr",))
        self.assertTrue(self.client.call_args.kwargs["context"].check_hostname)
        self.assertEqual(self.connection.request.call_count,2)
        self.assertNotIn("private-key",out.getvalue())

    def test_timeout_phases_and_secret_redaction(self):
        for method,code in [(self.connection.connect,"KMA_OPEN_TIMEOUT"),
                            (self.connection.getresponse,"KMA_HEADER_TIMEOUT"),
                            (self.connection.getresponse.return_value.read,"KMA_READ_TIMEOUT")]:
            method.side_effect=TimeoutError("private-key")
            with self.subTest(code=code),redirect_stdout(io.StringIO()) as log:
                with self.assertRaisesRegex(ValueError,"^"+code+"$"):
                    k.one_page("private-key",self.issue,92,131,max_attempts=1)
                self.assertNotIn("private-key",log.getvalue())
                self.assertIsNone(k._connections.conn)
            method.side_effect=None

    def test_timeout_before_first_grid_is_distinct_from_a_dry_forecast(self):
        for error,count in (("KMA_OPEN_TIMEOUT",2),("KMA_READ_TIMEOUT",4),("HTTP_STATUS_503",4)):
            with patch.object(k,"all_pages",side_effect=ValueError(error)) as get:
                with self.assertRaises(k.ProbeUnavailable):
                    k.build("key",self.places,self.now,scheduled_issue=self.issue)
                self.assertEqual(get.call_count,count)
                self.assertTrue(all(c.args[1]==self.issue for c in get.call_args_list))
        from create_precip_report import rows
        self.assertEqual(rows({"locations":[dict(self.places[0],days={"2026-12-16":{"forecast_rain":False,"forecast_snow":False}})]}),[])

    def test_auth_and_quota_never_trigger_second_runner(self):
        for reason in ("HTTP_STATUS_429","HTTP_STATUS_403","KMA_API_ERROR_30"):
            with patch.object(k,"all_pages",side_effect=ValueError(reason)) as get:
                with self.assertRaises(ValueError) as raised:
                    k.build("key",self.places,self.now,scheduled_issue=self.issue)
                self.assertNotIsInstance(raised.exception,k.ProbeUnavailable)
                self.assertEqual(get.call_count,1)

    def test_expired_retry_skips_all_providers(self):
        with patch.dict(os.environ,{"KMA_RETRY_ISSUE":self.issue.isoformat()}):
            for h in (14,17):
                plan=decide_run(self.now.replace(hour=h),"workflow_dispatch")
                self.assertEqual(plan["reason"],"retry_issue_expired")
                self.assertFalse(plan["needed"] or plan["ecmwf_fetch"])

    def test_only_two_pre_send_timeouts_can_trigger_final_connection(self):
        for phase in ("connect","request","getresponse"):
            method=getattr(self.connection,phase)
            method.side_effect=TimeoutError()
            with self.subTest(phase=phase),redirect_stdout(io.StringIO()):
                with self.assertRaises(k.ProbeUnavailable) as error:
                    k.build("key",self.places,self.now,scheduled_issue=self.issue)
                self.assertEqual(isinstance(error.exception,k.BeforeRequestTimeout),phase=="connect")
            method.side_effect=None

    def test_incomplete_first_page_prevents_connection_only_retry(self):
        self.connection.getresponse.return_value.read.return_value=(
            b'{"response":{"header":{"resultCode":"00"},"body":{"totalCount":1800}}}')
        self.connection.request.side_effect=[None,TimeoutError(),TimeoutError()]
        with redirect_stdout(io.StringIO()),self.assertRaises(k.ProbeUnavailable) as error:
            k.build("key",self.places,self.now,scheduled_issue=self.issue)
        self.assertNotIsInstance(error.exception,k.BeforeRequestTimeout)
