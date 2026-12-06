"""Exercise the transport actually used by EE discovery and Google token refresh."""
import socketserver
import threading
import unittest
from unittest import mock

import httplib2
import requests
from google_auth_httplib2 import Request
from googleapiclient.errors import HttpError

from swotflow.earthengine.cloud import transport
from swotflow.earthengine.cloud.config import CloudConfig


class EarthEngineNetworkTests(unittest.TestCase):
    def setUp(self):
        self.ee = mock.Mock()
        self.token_uri = "https://oauth2.googleapis.com/token"
        creds = mock.Mock(token_uri=self.token_uri)
        self.cloud = transport.GoogleTransport(CloudConfig("example-project", "example-bucket"),
                                               credentials=creds, http=mock.Mock(), ee_module=self.ee)
        self.http = self.ee.Initialize.call_args.kwargs["http_transport"]
        self.addCleanup(self.http._session.close)
        self.sleep = self.enterContext(mock.patch.object(transport.time, "sleep"))

    def test_oauth_refresh_and_discovery_retry_with_timeouts(self):
        for uri, method in ((self.token_uri, "POST"), ("https://earthengine.googleapis.com/$discovery/rest", "GET")):
            response = requests.Response()
            response.status_code, response._content = 200, b"{}"
            with self.subTest(uri=uri), mock.patch.object(requests.Session, "request", side_effect=[
                requests.ConnectTimeout(), requests.ReadTimeout(), response]) as send:
                wrapped = Request(self.http)(uri, method=method)
                self.assertEqual((wrapped.status, wrapped.data), (200, b"{}"))
                self.assertEqual(send.call_count, 3)
                self.assertTrue(all(call.kwargs["timeout"] == (10, 30) for call in send.call_args_list))

    def test_persistent_dns_failure_is_bounded_and_never_looks_like_an_absent_asset(self):
        with mock.patch.object(requests.Session, "request", side_effect=requests.ConnectionError("host not found")) as send:
            self.ee.data.getAsset.side_effect = lambda _: self.http.request("https://earthengine.googleapis.com/v1/test")
            with self.assertRaises(transport.TransferInterrupted):
                self.cloud.asset("projects/example/assets/image")
        self.assertEqual(send.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [mock.call(1), mock.call(2)])

    def test_stalled_tls_handshake_releases_the_real_http_client(self):
        release, fallback = threading.Event(), threading.Event()

        class SilentPeer(socketserver.BaseRequestHandler):
            def handle(self):
                if not release.wait(5):
                    fallback.set()

        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), SilentPeer) as server:
            peer = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            peer.start()
            self.http._session.trust_env = False  # The fixture is a local socket.
            try:
                url = f"https://127.0.0.1:{server.server_address[1]}/discovery"
                with mock.patch.object(transport, "EE_REQUEST_TIMEOUT", (0.15, 0.3)), \
                     self.assertRaises(transport.TransferInterrupted):
                    self.http.request(url)
                self.assertEqual(self.sleep.call_count, 2)
                self.assertFalse(fallback.is_set(), "The client waited for the server to disconnect.")
            finally:
                release.set()
                server.shutdown()
                peer.join()

    def test_mutation_and_bad_certificate_are_not_replayed(self):
        url = "https://earthengine.googleapis.com/v1/projects/example/image:import"
        with mock.patch.object(requests.Session, "request", side_effect=requests.ReadTimeout()) as send:
            with self.assertRaises(transport.TransferInterrupted):
                self.http.request(url, method="POST")
            send.assert_called_once()
        with mock.patch.object(requests.Session, "request", side_effect=requests.exceptions.SSLError("certificate verify failed")) as send:
            with self.assertRaisesRegex(transport.CloudServiceError, "certificate"):
                self.http.request(self.token_uri, method="POST")
            send.assert_called_once()

    def test_only_a_confirmed_asset_404_permits_missing(self):
        for status in (403, 404, 503):
            def wrapped(_):
                try:
                    raise HttpError(httplib2.Response({"status": str(status)}), b"{}")
                except HttpError:
                    raise RuntimeError("SDK error, resource not found")
            self.ee.data.getAsset.side_effect = wrapped
            with self.subTest(status=status):
                if status == 404:
                    self.assertIsNone(self.cloud.asset("asset"))
                else:
                    with self.assertRaises(RuntimeError):
                        self.cloud.asset("asset")
