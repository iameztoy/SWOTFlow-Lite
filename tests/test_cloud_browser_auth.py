"""CLI-free OAuth uses the same uploader and keeps credentials outside project records."""
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse
import urllib.request

from swotflow.earthengine.cloud import auth
from swotflow.earthengine.cloud.config import CloudConfig
from swotflow.earthengine.cloud.transport import GoogleTransport


class BrowserAuthenticationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.project = "example-project"

    def test_sdk_loopback_exchange_and_private_reload(self):
        # Use the actual SDK listener/PKCE exchange parameters. Only Google and user consent are simulated.
        callbacks = []
        def consent(url):
            parts = urllib.parse.urlsplit(url)
            self.assertEqual(parts.hostname, "accounts.google.com")
            query = urllib.parse.parse_qs(parts.query)
            self.assertEqual(set(query["scope"][0].split()), set(auth.SCOPES))
            self.assertEqual(query["code_challenge_method"], ["S256"])
            self.assertEqual(query["access_type"], ["offline"])
            redirect = query["redirect_uri"][0]
            self.assertEqual(urllib.parse.urlsplit(redirect).hostname, "localhost")
            def reply():
                local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with local.open(redirect + "/?code=synthetic-code", timeout=5) as response:
                    response.read()
            callback = threading.Thread(target=reply, daemon=True)
            callback.start()
            callbacks.append(callback)
            return True

        with mock.patch.object(auth.webbrowser, "open", side_effect=consent), \
             mock.patch("ee.oauth.request_token", return_value="fixture-refresh-token") as exchange, \
             mock.patch("google.oauth2.credentials.Credentials.refresh"), \
             mock.patch("google.auth.default", side_effect=AssertionError("unexpected ADC")), \
             mock.patch("ee.oauth.write_private_json", side_effect=AssertionError("shared credential write")):
            self.assertEqual(auth._authorize(self.project), 0)
        callbacks[0].join(5)
        self.assertFalse(callbacks[0].is_alive())
        self.assertEqual(exchange.call_args.args[0], "synthetic-code")
        self.assertTrue(exchange.call_args.args[1])
        creds = auth.browser_credentials(self.project)
        self.assertEqual(creds.refresh_token, "fixture-refresh-token")
        self.assertEqual(creds.quota_project_id, self.project)
        self.assertEqual(set(creds.scopes), set(auth.SCOPES))
        if os.name == "nt":
            self.assertNotIn(b"fixture-refresh-token", auth._credential_path(self.project).read_bytes())
        with self.assertRaisesRegex(ValueError, "Sign in with Google"):
            auth.browser_credentials("another-project")

    def test_declined_browser_or_scopes_preserves_previous_credential(self):
        auth._save_token(self.project, "previous-fixture")
        with mock.patch("ee.oauth.Flow") as factory, mock.patch.object(auth.webbrowser, "open", return_value=False):
            factory.return_value.auth_url = "https://accounts.google.com/test?"
            self.assertEqual(auth._authorize(self.project), 2)
        with mock.patch("ee.oauth.Flow") as factory, mock.patch.object(auth.webbrowser, "open", return_value=True), \
             mock.patch("ee.oauth.request_token", return_value="new-fixture"), mock.patch.object(auth, "_credentials") as creds:
            factory.return_value.auth_url = "https://accounts.google.com/test?"
            creds.return_value.granted_scopes = []
            self.assertEqual(auth._authorize(self.project), 3)
        self.assertEqual(auth.browser_credentials(self.project).refresh_token, "previous-fixture")

    def test_browser_workers_use_controller_identity_and_independent_credentials(self):
        auth._save_token(self.project, "selected-fixture")
        config = CloudConfig(self.project, "bucket-example", auth_mode="browser")
        with mock.patch("google.auth.default", side_effect=AssertionError("unexpected ADC")), \
             mock.patch("ee.Initialize") as initialize, mock.patch.object(GoogleTransport, "upload", return_value="generation") as upload:
            transport = GoogleTransport(config)
            try:
                controller = initialize.call_args.kwargs["credentials"]
                auth._save_token(self.project, "changed-after-start")
                with mock.patch("google.auth.transport.requests.AuthorizedSession") as sessions:
                    self.assertEqual(transport.upload_isolated({}, None, None, None), "generation")
                isolated = sessions.call_args.args[0]
                self.assertIsNot(isolated, controller)
                self.assertEqual(isolated.refresh_token, controller.refresh_token)
                self.assertEqual(isolated.refresh_token, "selected-fixture")
                upload.assert_called_once()
            finally:
                transport.http.close()

    def test_missing_browser_signin_never_falls_back_to_adc(self):
        config = CloudConfig(self.project, "bucket-example", auth_mode="browser")
        with mock.patch("google.auth.default") as adc, self.assertRaisesRegex(ValueError, "Sign in with Google"):
            GoogleTransport(config)
        adc.assert_not_called()
        for value in ({}, {"auth_mode": "adc"}, {"auth_mode": "service_account"}, {"auth_mode": "browser"}):
            with self.subTest(value=value), mock.patch("google.auth.default") as fallback:
                migrated = CloudConfig.from_dict({"project":self.project, "bucket":"bucket-example", **value})
                self.assertEqual(migrated.auth_mode, "browser")
                with self.assertRaisesRegex(ValueError, "Sign in with Google"):
                    GoogleTransport(migrated)
                fallback.assert_not_called()

    def test_cancelled_helper_is_reaped_without_exposing_output(self):
        stop = mock.Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = True
        with mock.patch.object(auth.subprocess, "Popen") as popen:
            child = popen.return_value.__enter__.return_value
            child.poll.return_value = None
            self.assertFalse(auth.sign_in(self.project, stop))
        child.kill.assert_called_once()
        child.wait.assert_called_once()
        self.assertEqual(popen.call_args.kwargs["stderr"], auth.subprocess.DEVNULL)
