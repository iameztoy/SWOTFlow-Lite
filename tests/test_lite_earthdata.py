"""Use synthetic credentials and source bytes, including the real pinned SDK transport."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from unittest import TestCase, mock, skipUnless
from urllib.parse import urlsplit

from swotflow.processing import automation, download
from swotflow_lite import earthdata_session as nasa
from swotflow_lite.earthdata_credentials import CredentialFile, Login
from swotflow_lite.download_recovery import pending_source
from tests import test_download_integrity as fixtures
from tests.test_download_tool import FakePagedEarthaccess


class SessionTests(TestCase):
    def setUp(self):
        self.login = Login("fixture-user", "fixture-password")
        self.vault = mock.Mock(spec=CredentialFile)
        self.vault.read.return_value = self.login
        self.session = nasa.EarthdataSession(self.vault)
        self.enterContext(mock.patch.object(nasa, "external_login", return_value=None))

    def test_expired_concurrent_session_is_replaced_once(self):
        with mock.patch.object(nasa, "open_store", side_effect=[object(), object()]) as connect:
            old = self.session.acquire()
            with ThreadPoolExecutor(4) as pool:
                stores = list(pool.map(lambda _: self.session.acquire(previous=old), range(4)))
        self.assertIsNot(old, stores[0])
        self.assertTrue(all(s is stores[0] for s in stores))
        self.assertEqual(connect.call_count, 2)

    def test_extended_outage_waits_with_stop_and_reuses_sign_in(self):
        waits, messages = [], []
        store = object()
        with mock.patch.object(nasa, "open_store", side_effect=[nasa.LoginUnavailable("Outage", 30)] * 4 + [store]), \
                mock.patch.object(nasa, "wait_to_retry", side_effect=lambda n, _: waits.append(n)):
            self.assertIs(self.session.acquire(notify=messages.append), store)
        self.assertEqual(waits, [30, 30, 30, 40])
        self.assertEqual(len(messages), 4)
        stop = threading.Event()
        with mock.patch.object(nasa, "open_store", side_effect=nasa.LoginUnavailable("Outage")) as connect:
            with self.assertRaises(InterruptedError):
                self.session.acquire(previous=store, stop=stop, notify=lambda _: stop.set())
            connect.assert_called_once()

    def test_rejected_password_is_not_replayed_or_saved_and_explicit_replacement_works(self):
        with mock.patch.object(nasa, "open_store", side_effect=nasa.SignInNeeded(nasa.SIGN_IN)) as connect:
            for _ in range(3):
                with self.assertRaises(nasa.SignInNeeded):
                    self.session.acquire()
            connect.assert_called_once()
            with self.assertRaises(nasa.SignInNeeded):
                self.session.sign_in(Login("other", "failed"), True)
        self.vault.save.assert_not_called()
        self.vault.forget.assert_not_called()
        with mock.patch.object(nasa, "open_store", return_value="verified"):
            self.session.sign_in(self.login, remember=False)
        self.assertEqual(self.session.acquire(), "verified")
        self.vault.forget.assert_called_once()
        self.vault.save.assert_not_called()

    def test_missing_sign_in_is_actionable_without_terminal_input(self):
        self.vault.read.return_value = None
        with mock.patch("builtins.input", side_effect=AssertionError), mock.patch.object(nasa, "open_store") as connect:
            with self.assertRaisesRegex(nasa.SignInNeeded, "Authenticate NASA"):
                self.session.acquire()
            connect.assert_not_called()

    def test_unsupported_platform_never_saves_plaintext(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "login"
            with mock.patch.object(CredentialFile, "supported", new_callable=mock.PropertyMock, return_value=False):
                with self.assertRaisesRegex(RuntimeError, "Windows"):
                    CredentialFile(path).save(self.login)
                self.assertIsNone(CredentialFile(path).read())
            self.assertEqual(list(path.parent.iterdir()), [])

    @skipUnless(os.name == "nt", "Windows DPAPI")
    def test_opt_in_windows_roundtrip_relaunch_atomic_replace_and_forget(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(nasa, "open_store", return_value="ok") as connect:
            path = Path(tmp) / "private" / "login.dpapi"
            first = nasa.EarthdataSession(CredentialFile(path))
            first.sign_in(self.login, False)
            self.assertFalse(path.exists())
            first.sign_in(self.login, True)
            data = path.read_bytes()
            self.assertNotIn(self.login.password.encode(), data)
            self.assertNotIn(self.login.username.encode(), data)
            # A different interpreter has no access to the first manager's memory.
            check = ("from pathlib import Path; import sys; "
                     "from swotflow_lite.earthdata_credentials import CredentialFile, Login; "
                     "assert CredentialFile(Path(sys.argv[1])).read() == Login('fixture-user','fixture-password')")
            subprocess.run([sys.executable, "-B", "-c", check, str(path)], check=True,
                           cwd=Path(__file__).resolve().parents[1], timeout=20)
            restarted = nasa.EarthdataSession(CredentialFile(path))
            self.assertEqual(restarted.acquire(), "ok")
            connect.assert_called_with(self.login)
            with mock.patch("os.replace", side_effect=OSError("cannot commit")):
                with self.assertRaises(OSError):
                    first.sign_in(Login("changed", "other"), True)
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(list(path.parent.iterdir()), [path])
            path.write_bytes(b"damaged")
            with self.assertRaisesRegex(RuntimeError, "Authenticate NASA"):
                CredentialFile(path).read()
            restarted.forget()
            self.assertFalse(path.exists())
            self.assertTrue(restarted.active())

    def test_pinned_sdk_uses_bounded_connections_and_downloads_with_returned_token(self):
        import requests
        import earthaccess

        calls = []
        def respond(adapter, request, **kwargs):
            host = urlsplit(request.url).hostname
            calls.append((host, request.method, request.headers.get("Authorization", ""), kwargs.get("timeout")))
            response = requests.Response()
            response.status_code = 200
            if request.url.endswith("find_or_create_token"):
                content = b'{"access_token":"synthetic-token"}'
            elif host == "169.254.169.254":
                content = b"off-site"
            else:
                content = b"source-bytes"
            response.url = request.url
            response.request = request
            response.connection = adapter
            response.raw = io.BytesIO(content)
            return response
        with mock.patch.object(requests.adapters.HTTPAdapter, "send", respond), tempfile.TemporaryDirectory() as tmp:
            store = nasa.open_store(self.login)
            self.assertIsInstance(store, earthaccess.Store)
            paths = store.get(["https://archive.podaac.earthdata.nasa.gov/synthetic.nc"], tmp, threads=1,
                              show_progress=False)
            self.assertEqual(paths[0].read_bytes(), b"source-bytes")
        self.assertTrue(all(t for _, _, _, t in calls))
        self.assertTrue(any(h == "urs.earthdata.nasa.gov" and m == "POST" and a.startswith("Basic ")
                            for h, m, a, _ in calls))
        self.assertIn(("archive.podaac.earthdata.nasa.gov", "GET", "Bearer synthetic-token", (10, 90)), calls)
        self.assertFalse(any(a for h, _, a, _ in calls if h == "169.254.169.254"))

    def test_login_http_errors_are_classified_with_no_response_body_disclosure(self):
        import requests
        for code, kind in [(401, nasa.SignInNeeded), (403, nasa.SignInNeeded), (429, nasa.LoginUnavailable),
                           (502, nasa.LoginUnavailable), (400, RuntimeError), (302, RuntimeError)]:
            reply = requests.Response()
            reply.status_code = code
            reply._content_consumed = True
            reply._content = b"private-response"
            reply.headers["Retry-After"] = "75"
            with self.subTest(code=code), mock.patch.object(requests, "post", return_value=reply) as post:
                with self.assertRaises(kind) as raised:
                    nasa.open_store(self.login)
                self.assertNotIn("private-response", str(raised.exception))
                self.assertNotIn(self.login.password, str(raised.exception))
                self.assertFalse(post.call_args.kwargs["allow_redirects"])
                if kind is nasa.LoginUnavailable:
                    self.assertEqual(raised.exception.retry_after, 75)

    def test_explicit_expiry_and_login_redirect_are_distinct_from_a_file_access_denial(self):
        import requests
        response = requests.Response()
        response._content_consumed = True
        response.url = "https://urs.earthdata.nasa.gov/login?ticket=private"
        response.status_code = 200
        response.headers["Content-Type"] = "text/html; charset=utf-8"
        with self.assertRaises(nasa.ExpiredDownloadSession):
            nasa.check_download_response(response, stream=True)
        self.assertIs(nasa.check_download_response(response, stream=False), response)
        response.url = "https://archive.podaac.earthdata.nasa.gov/fixture.nc"
        response.status_code = 403
        self.assertIs(nasa.check_download_response(response, stream=True), response)
        response.headers["WWW-Authenticate"] = 'Bearer error="invalid_token"'
        with self.assertRaises(nasa.ExpiredDownloadSession):
            nasa.check_download_response(response, stream=True)


class DownloadRecoveryTests(TestCase):
    setUp = fixtures.VerifiedDownloadTests.setUp
    granule = fixtures.VerifiedDownloadTests.granule

    def test_partial_401_retries_only_checksum_failure_and_resume_reuses_both(self):
        first, second = self.granule(), self.granule(scene="002F", concept="G2")
        catalogue = FakePagedEarthaccess([first, second])
        config = replace(self.config, lite_earthdata=True)
        store1, store2 = mock.Mock(), mock.Mock()
        def partial(files, local_path, **_):
            (Path(local_path) / first.name).write_bytes(b"downloaded")
            (Path(local_path) / second.name).write_bytes(b"wrongbytes")
            raise RuntimeError("Download failed for https://data.invalid/example?token=private. Status code: 401")
        store1.get.side_effect = partial
        store2.get.side_effect = catalogue.download
        verified = []
        with mock.patch.object(nasa.session, "acquire", side_effect=[store1, store2]) as acquire:
            result = download.run_download(config, catalogue, on_verified=verified.extend)
            self.assertTrue(result.all_complete, result.failures)
            self.assertEqual(set(verified), {first.name, second.name})
            self.assertEqual(catalogue.download_batches, [[second.name]])
            self.assertEqual((config.output_folder / (second.name + ".incomplete")).read_bytes(), b"wrongbytes")
            self.assertIs(acquire.call_args.kwargs["previous"], store1)
            names = [first.name, second.name]
            stamps = [(config.output_folder / name).stat().st_mtime_ns for name in names]
            resumed = download.run_download(config, catalogue)
            self.assertEqual([p.name for p in resumed.downloaded_files], [])
            self.assertEqual(sorted(p.name for p in resumed.skipped_existing), sorted(names))
            self.assertEqual(stamps, [(config.output_folder / name).stat().st_mtime_ns for name in names])
            self.assertEqual(acquire.call_count, 2)
        self.assertNotIn("token=private", config.report_csv.read_text())

    def test_401_rechecks_only_replacements_even_with_identical_windows_timestamps(self):
        from swotflow.verification import download as checks

        good = self.granule()
        repaired = self.granule(scene="002F", concept="G2")
        corrupt = self.granule(scene="003F", concept="G3", data=b"otherbytes")
        catalogue = FakePagedEarthaccess([good, repaired, corrupt])
        config = replace(self.config, lite_earthdata=True)
        old, fresh = mock.Mock(), mock.Mock()
        def partial(files, local_path, **_):
            (Path(local_path) / good.name).write_bytes(b"downloaded")
            for source in (repaired, corrupt):
                (Path(local_path) / source.name).write_bytes(b"wrongbytes")
            raise nasa.ExpiredDownloadSession()
        old.get.side_effect = partial
        fresh.get.side_effect = catalogue.download  # Both replacements contain b"downloaded".

        # NTFS can report matching size and timestamps across a rapid replacement.
        original_stat, observed = Path.stat, {}
        def same_metadata(path, *args, **kwargs):
            current = original_stat(path, *args, **kwargs)
            if path.name in (repaired.name, corrupt.name):
                return observed.setdefault((path, current.st_size), current)
            return current

        with mock.patch.object(Path, "stat", same_metadata), \
             mock.patch.object(nasa.session, "acquire", side_effect=[old, fresh]), \
             mock.patch.object(checks, "verified_file", wraps=checks.verified_file) as verify:
            result = download.run_download(config, catalogue)
        self.assertEqual([g.file_name for g in result.missing_granules], [corrupt.name])
        self.assertEqual(catalogue.download_batches, [[repaired.name, corrupt.name]])
        self.assertCountEqual([call.args[0].name for call in verify.call_args_list],
                              [good.name, repaired.name, repaired.name, corrupt.name, corrupt.name])
        for source in (repaired, corrupt):
            self.assertEqual((config.output_folder / (source.name + ".incomplete")).read_bytes(), b"wrongbytes")

    def test_repeated_401_holds_only_missing_source_and_records_the_pending_stage(self):
        first, second = self.granule(), self.granule(scene="002F", concept="G2")
        endpoint = FakePagedEarthaccess([first, second])
        config = replace(self.config, lite_earthdata=True)
        (config.output_folder).mkdir(parents=True)
        (config.output_folder / first.name).write_bytes(b"downloaded")
        store = mock.Mock()
        store.get.side_effect = RuntimeError("Download failed for https://example.invalid/a?private. Status code: 401")
        state = automation.ensure_run_state(automation.AutomationConfig(
            self.root, {}, ["UTM30R"], config.start_date, config.end_date, run_id="retry", run_dir=self.root / "run"))
        with mock.patch.object(automation, "load_download_config_file", return_value=config), \
                mock.patch.object(download, "import_earthaccess", return_value=endpoint), \
                mock.patch.object(nasa.session, "acquire", return_value=store):
            failed = automation.execute_download_result(state, "UTM30R", self.root / "cfg.yaml")
        self.assertEqual(store.get.call_count, 2)
        self.assertTrue(failed.retry_source_download, failed.message)
        self.assertEqual(failed.unverified_sources, [second.name])
        self.assertNotIn("?private", failed.message)
        state.preflight_ok = True
        automation.append_stage_result(state, failed)
        saved = automation.load_automation_run_state(state.json_path)
        batch = {"expected": {first.name: "a", second.name: "b"}}
        self.assertEqual(pending_source(saved, batch, False)[0], "download_pending")
        self.assertEqual(batch["local_holds"]["download"], [second.name])

    def test_forbidden_source_does_not_refresh_other_downloads(self):
        g = self.granule()
        store = mock.Mock()
        store.get.side_effect = RuntimeError("Download failed for https://example.invalid/a?private. Status code: 403")
        with mock.patch.object(nasa.session, "acquire", return_value=store) as acquire:
            result = download.run_download(replace(self.config, lite_earthdata=True), FakePagedEarthaccess([g]))
            acquire.assert_called_once()
            self.assertFalse(result.all_complete)
            self.assertTrue(automation.source_transfer_error(result.failures[0][1]))
            self.assertNotIn("?private", result.failures[0][1])
