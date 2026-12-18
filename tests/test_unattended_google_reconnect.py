"""Use fixture credentials and isolated network failures. Never submit to Google."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
import requests

from swotflow.earthengine.cloud import reconnect, transport
from swotflow.earthengine.cloud.config import CloudConfig
from swotflow.processing.automation import run_subprocess_stage


TOKEN = "https://oauth2.googleapis.com/token"
DISCOVERY = "https://earthengine.googleapis.com/$discovery/rest?version=v1"


def response(status, content=b"{}", **headers):
    result = requests.Response()
    result.status_code, result._content = status, content
    result._content_consumed = True
    result.headers.update(headers)
    return result


def credentials():
    return Credentials(None, refresh_token="fixture-refresh", token_uri=TOKEN,
                       client_id="fixture-id", client_secret="fixture-secret")


class UnattendedGoogleTests(unittest.TestCase):
    def setUp(self):
        self.stop = mock.Mock(spec=threading.Event)
        self.stop.wait.return_value = False
        self.messages = []
        self.enterContext(reconnect.automatic_reconnect(self.stop, self.messages.append))
        self.session = self.enterContext(transport.EarthEngineSession(TOKEN, reconnect.current_reconnect()))

    def test_same_google_grant_refreshes_after_two_exhausted_rounds_and_reaches_ee_once(self):
        creds = credentials()
        token = response(200, b'{"access_token":"fixture-new","token_type":"Bearer","expires_in":3600}')
        failures = [requests.ConnectTimeout()] * 6
        with mock.patch("webbrowser.open", side_effect=AssertionError("automatic browser login")), \
             mock.patch.object(requests.Session, "request", side_effect=[*failures, token, response(200)]) as send:
            creds.refresh(Request(self.session))
            self.session.get(DISCOVERY)
        self.assertEqual(creds.token, "fixture-new")
        self.assertEqual(creds.refresh_token, "fixture-refresh")
        self.assertEqual([call.args[:2] for call in send.call_args_list],
                         [("POST", TOKEN)] * 7 + [("GET", DISCOVERY)])
        self.assertEqual([c.args[0] for c in self.stop.wait.call_args_list if c.args[0] >= 15], [15, 30])
        self.assertIn("restored", self.messages[-1])

    def test_revoked_grant_reports_action_once_without_wait_or_browser(self):
        with mock.patch.object(requests.Session, "request", return_value=response(400, b'{"error":"invalid_grant"}')) as send, \
             mock.patch("webbrowser.open") as browser, self.assertRaisesRegex(transport.CloudServiceError, "Sign in with Google"):
            credentials().refresh(Request(self.session))
        send.assert_called_once()
        self.stop.wait.assert_not_called()
        browser.assert_not_called()

    def test_discovery_recovers_and_honors_service_retry_after(self):
        with mock.patch.object(requests.Session, "request",
                side_effect=[response(503, **{"Retry-After": "75"}), response(200)]) as send:
            self.assertEqual(self.session.get(DISCOVERY).status_code, 200)
        self.assertEqual(send.call_count, 2)
        self.assertIn(mock.call(75), self.stop.wait.call_args_list)

    def test_stop_during_backoff_prevents_next_attempt(self):
        self.stop.wait.side_effect = lambda seconds: seconds >= 15
        with mock.patch.object(requests.Session, "request", side_effect=requests.ReadTimeout()) as send, \
             self.assertRaisesRegex(transport.TransferInterrupted, "stopped"):
            self.session.post(TOKEN)
        self.assertEqual(send.call_count, 3)

    def test_certificate_denial_permissions_and_mutations_are_not_replayed(self):
        with mock.patch.object(requests.Session, "request", side_effect=requests.exceptions.SSLError("bad certificate")) as send, \
             self.assertRaises(transport.CloudServiceError):
            self.session.post(TOKEN)
        send.assert_called_once()
        with mock.patch.object(requests.Session, "request", side_effect=requests.exceptions.ProxyError("Tunnel connection failed: 407 Proxy Authentication Required")) as send, \
             self.assertRaisesRegex(transport.CloudServiceError, "proxy"):
            self.session.post(TOKEN)
        send.assert_called_once()
        for method, url, status in (("GET", DISCOVERY, 403), ("POST", "https://earthengine.googleapis.com/v1/image:import", 503),
                                    ("DELETE", "https://storage.googleapis.com/storage/v1/object/test", 503)):
            with self.subTest(method=method), mock.patch.object(requests.Session, "request", return_value=response(status)) as send:
                self.assertEqual(self.session.request(method, url).status_code, status)
                send.assert_called_once()
        self.stop.wait.assert_not_called()

    def test_automatic_bucket_checks_resume_the_same_read_only_request(self):
        cloud = transport.GoogleTransport.__new__(transport.GoogleTransport)
        cloud.config = CloudConfig("example-project", "example-bucket", shared_bucket=True)
        cloud.reconnect = reconnect.current_reconnect()
        cloud.http = mock.Mock()
        cloud.http.request.side_effect = [
            response(503, **{"Retry-After": "75"}), response(200, b'{"storageClass":"STANDARD"}'),
            requests.ReadTimeout("private URL"), response(502),
            response(200, b'{"permissions":["storage.objects.create","storage.objects.get",'
                          b'"storage.objects.delete","storage.objects.list"]}'),
            response(200, b'{"nextPageToken":"next"}'), response(429), response(200),
        ]
        self.assertEqual(cloud.bucket_info()["storageClass"], "STANDARD")
        self.assertEqual(cloud.object_sizes(), {})
        self.assertEqual([c.args[0] for c in self.stop.wait.call_args_list], [75, 15, 30, 15])
        calls = cloud.http.request.call_args_list
        self.assertEqual(calls[-1], calls[-2])
        self.assertEqual(calls[-1].kwargs["params"]["pageToken"], "next")
        self.assertTrue(all(c.args[0] == "GET" for c in calls))
        self.assertNotIn("private URL", str(self.messages))

    def test_bucket_check_stops_on_denial_or_stop_and_never_replays_a_write(self):
        cloud = transport.GoogleTransport.__new__(transport.GoogleTransport)
        cloud.config = CloudConfig("example-project", "example-bucket")
        cloud.reconnect = reconnect.current_reconnect()
        cloud.http = mock.Mock()
        cloud.http.request.side_effect = [response(403), requests.exceptions.SSLError("bad certificate"),
                                          requests.exceptions.ProxyError("Denied 407"), response(503), response(503)]
        with self.assertRaises(transport.CloudHTTPError):
            cloud.bucket_info()
        for _ in range(2):
            with self.assertRaises(transport.CloudServiceError):
                cloud.bucket_info()
        self.assertEqual(cloud.request("POST", "fixture", action="upload").status_code, 503)
        self.stop.wait.assert_not_called()
        self.stop.wait.return_value = True
        with self.assertRaises(transport.GoogleReconnectStopped):
            cloud.bucket_info()
        self.assertEqual(cloud.http.request.call_count, 5)

    def test_parallel_storage_worker_inherits_controller_refresh_policy(self):
        cred = credentials()
        ee = mock.Mock()
        cloud = transport.GoogleTransport(CloudConfig("example-project", "example-bucket"), credentials=cred, ee_module=ee)
        self.addCleanup(cloud.http.close)
        self.addCleanup(ee.Initialize.call_args.kwargs["http_transport"]._session.close)
        token = response(200, b'{"access_token":"fixture-new","expires_in":3600}')
        def upload(worker, *_):
            worker.http.credentials.refresh(worker.http._auth_request)
            return worker.http.credentials.token
        with mock.patch.object(requests.Session, "request", side_effect=[requests.ConnectTimeout()] * 3 + [token]), \
             mock.patch.object(transport.GoogleTransport, "upload", upload), \
             reconnect.automatic_reconnect(None, self.messages.append):
            self.assertEqual(cloud.upload_isolated({}, None, None, None), "fixture-new")
        self.assertIn(mock.call(15), self.stop.wait.call_args_list)

    def test_operator_stop_during_initial_sync_records_resumable_pause(self):
        import json
        from types import SimpleNamespace
        from swotflow_lite.staging_recovery import on_run_exit
        stop = threading.Event()
        stop.set()
        with tempfile.TemporaryDirectory() as folder:
            project = SimpleNamespace(root=Path(folder), config={"lite":{"recover_staging":False}})
            (project.root / "00_logs").mkdir()
            plan = {"batches":[{"id":"test-batch", "state":"ee_pending"}]}
            with on_run_exit(project, True, plan, stop, self.messages.append):
                raise transport.GoogleReconnectStopped()
            saved = json.loads((project.root/"00_logs/lite_plan.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["pipeline"]["state"], "paused")
            self.assertEqual(saved["batches"], [{"id":"test-batch", "state":"ee_pending"}])

    def test_upload_and_sync_children_can_recover_and_observe_parent_stop(self):
        child = ("from swotflow.earthengine.cloud.reconnect import current_reconnect; "
                 "r=current_reconnect(); print('paused' if r and r.wait(0.7) else 'active' if r else 'ordinary', flush=True)")
        with tempfile.TemporaryDirectory() as temp:
            for stage, stopped, expected in (("ee_sync", False, "active"), ("upload", True, "paused"),
                                             ("mosaic", False, "ordinary")):
                with self.subTest(stage=stage):
                    self.stop.wait.return_value = stopped
                    result = run_subprocess_stage([sys.executable, "-B", "-c", child], Path(temp)/"stage.log", stage=stage)
                    self.assertEqual(result, (0, expected))
        with reconnect.automatic_reconnect(None, self.messages.append), reconnect.child_reconnect_environment("upload") as env:
            self.assertFalse(env)
            self.assertIsNone(reconnect.current_reconnect())
