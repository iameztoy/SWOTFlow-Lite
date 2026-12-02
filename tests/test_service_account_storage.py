"""Exercise the real Storage SDK over an offline HTTP adapter and synthetic IAM credentials."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

import requests
from google.auth.credentials import AnonymousCredentials
from google.auth.transport.requests import AuthorizedSession
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from swotflow.earthengine.cloud import service_key
from swotflow.earthengine.cloud.config import CloudConfig
from swotflow.earthengine.cloud.transport import GoogleTransport, file_checksums
from tests.test_cloud_upload import MemorySecrets


class ServiceAccountTests(unittest.TestCase):
    def test_select_rotate_and_missing_key_never_switch_identity(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {"LOCALAPPDATA": temp}):
            root = Path(temp)
            key = root / "synthetic.json"
            signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            info = {"type": "service_account", "client_email": "fixture@example.iam.gserviceaccount.com",
                    "token_uri": "https://oauth2.googleapis.com/token", "project_id": "example-project",
                    "private_key": signer.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                        serialization.NoEncryption()).decode("ascii")}
            key.write_text(json.dumps(info), encoding="utf-8")
            service_key.select_key("example-project", key)
            reference = service_key._reference("example-project")
            self.assertEqual(reference.read_text(encoding="utf-8"), str(key.resolve()))
            config = CloudConfig("example-project", "example-bucket", auth_mode="service_account")
            with mock.patch("google.auth.default", side_effect=AssertionError("unexpected ADC")), mock.patch("ee.Initialize") as ee:
                controller = GoogleTransport(config)
                self.addCleanup(controller.http.close)
                credentials = ee.call_args.kwargs["credentials"]
                self.assertEqual(credentials.service_account_email, info["client_email"])
                key.unlink()
                with self.assertRaisesRegex(ValueError, "readable Google IAM"):
                    GoogleTransport(config)
                with mock.patch("google.auth.transport.requests.AuthorizedSession") as sessions, \
                     mock.patch.object(GoogleTransport, "upload", return_value="1"):
                    controller.upload_isolated({}, None, None, None)
                self.assertIs(sessions.call_args.args[0].signer, credentials.signer)
            key.write_text(json.dumps({**info, "token_uri": "https://example.invalid/token"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Google IAM"):
                service_key.select_key("example-project", key)
            self.assertEqual(reference.read_text(encoding="utf-8"), str(key.resolve()))


class StorageSDKTests(unittest.TestCase):
    def exercise(self, size, interrupt=False, wrong_receipt=False):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fixture.tif"
            path.write_bytes(b"X" * size)
            sha, md5 = file_checksums(path)
            row = dict(bucket="example-bucket", object="fixture.tif", sha256=sha, md5=md5,
                       owner="fixture-owner", secret_id="slot", size=size)
            obj = dict(size=str(size), generation="11", md5Hash="wrong-checksum" if wrong_receipt else md5,
                       metadata={"swotflow_owner": row["owner"], "sha256": sha})
            transport = GoogleTransport.__new__(GoogleTransport)
            transport.config = CloudConfig("example-project", row["bucket"], chunk_mib=1)
            session = AuthorizedSession(AnonymousCredentials())
            self.addCleanup(session.close)
            transport.http = session
            secrets = MemorySecrets()
            session_url = "https://storage.googleapis.com/upload/storage/v1/b/example-bucket/o?upload_id=fixture"
            calls, committed, progress = [], bytearray(), []
            available = False
            fail = interrupt
            def reply(request, **kwargs):
                nonlocal available, fail
                calls.append(request)
                response = requests.Response()
                response.request = request
                response.url = request.url
                status, result = 200, {}
                if request.method == "GET":
                    status, result = (200, obj) if available else (404, {})
                elif request.method == "POST":
                    query = parse_qs(urlparse(request.url).query)
                    self.assertEqual(query["ifGenerationMatch"], ["0"])
                    self.assertIn(b"swotflow_owner", request.body)
                    self.assertIn(md5.encode(), request.body)
                    if query["uploadType"] == ["multipart"]:
                        available = True
                        self.assertIn(path.read_bytes(), request.body)
                        result = obj
                    else:
                        self.assertEqual(query["uploadType"], ["resumable"])
                        response.headers["Location"] = session_url
                elif request.method == "PUT":
                    self.assertEqual(secrets.load("slot"), session_url)
                    byte_range = request.headers["Content-Range"]
                    if byte_range.startswith("bytes */"):
                        self.assertEqual(len(committed), 1024**2)
                        status = 308
                    else:
                        start = int(byte_range.split()[1].split("-")[0])
                        self.assertEqual(start, len(committed))
                        if start and fail:
                            fail = False
                            raise requests.ConnectionError(session_url)
                        committed.extend(request.body)
                        available = len(committed) == size
                        status, result = (200, obj) if available else (308, {})
                    if status == 308:
                        response.headers["Range"] = f"bytes=0-{len(committed)-1}"
                else:
                    self.fail(request.method)
                response.status_code = status
                response._content = json.dumps(result).encode()
                return response
            with mock.patch.object(session.get_adapter(session_url), "send", side_effect=reply):
                if interrupt:
                    with self.assertRaisesRegex(RuntimeError, "Resume") as caught:
                        transport.upload(row, path, secrets, progress.append)
                    self.assertNotIn(session_url, str(caught.exception))
                    self.assertEqual(len(committed), 1024**2)
                if wrong_receipt:
                    with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                        transport.upload(row, path, secrets, progress.append)
                    self.assertTrue(path.is_file())
                    self.assertFalse(any(call.method == "DELETE" for call in calls))
                    return
                self.assertEqual(transport.upload(row, path, secrets, progress.append), "11")
                self.assertEqual(transport.upload(row, path, secrets), "11")
            self.assertEqual(sum(r.method == "POST" for r in calls), 1)
            self.assertEqual(secrets.values, {})
            self.assertEqual(progress[-1], size)
            if committed:
                self.assertEqual(bytes(committed), path.read_bytes())

    def test_small_multipart_upload_and_reuse(self):
        self.exercise(160)

    def test_mismatched_sdk_receipt_retains_files(self):
        self.exercise(160, wrong_receipt=True)

    def test_large_sdk_upload_completes_in_one_session(self):
        self.exercise(9 * 1024**2 + 5)

    def test_large_sdk_upload_restart_uses_exact_offset(self):
        self.exercise(9 * 1024**2 + 5, interrupt=True)
