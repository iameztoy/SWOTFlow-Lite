"""Google JSON API transport with restartable, checksum-checked transfers."""
import base64
import hashlib
import logging
import re
import time
from urllib.parse import parse_qs, quote, urlparse
import requests
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from swotflow.earthengine.cloud.auth import browser_credentials
from swotflow.earthengine.cloud.reconnect import Reconnect, current_reconnect

EE_REQUEST_TIMEOUT = (10, 30)  # Connect (including TLS) and read inactivity, in seconds.
RECONNECT_FIRST_SECONDS = 15
RECONNECT_MAX_SECONDS = 120
TEMPORARY_GOOGLE_STATUS = {408, 429, 500, 502, 503, 504}


class CloudHTTPError(RuntimeError):
    def __init__(self, action, status):
        self.action = action
        self.status = status
        super().__init__(f"{action}: HTTP {status}. Check Cloud permissions, billing and connectivity; retained files are safe.")


class CloudServiceError(RuntimeError):
    """Actionable service diagnostics without bearer URLs or credential values."""
    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


class TransferInterrupted(RuntimeError):
    """A resumable network failure. Messages must never contain a session URL."""


class GoogleReconnectStopped(TransferInterrupted):
    """The operator stopped an automatic connection wait."""


class AssetLookupInterrupted(TransferInterrupted):
    """A read failed. This never establishes that an asset is missing."""

    def __init__(self, status, reason="unconfirmed read"):
        self.status = status
        reason = f"HTTP {status}" if status else reason
        super().__init__(f"EE asset lookup interrupted ({reason}). Staging retained for retry.")


def _lookup_status(error):
    # EEException wraps HttpError. Use the closest explicit response, never
    # a status-looking number in a message, asset name or nested URL.
    for _ in range(5):
        if error is None:
            break
        for value in (getattr(getattr(error, "resp", None), "status", None),
                      getattr(getattr(error, "response", None), "status_code", None)):
            if isinstance(value, int) and 400 <= value <= 599:
                return value
        error = error.__cause__ or error.__context__
    return None


def temporary_google_error(error):
    """Only explicit transient failures qualify for unattended, long waits."""
    if isinstance(error, (GoogleReconnectStopped, requests.exceptions.SSLError)):
        return False
    if isinstance(error, requests.exceptions.ProxyError) and re.search(r"\b(?:403|407)\b", str(error)):
        return False
    status = getattr(error, "status", None) or _lookup_status(error)
    if status is not None:
        return status in TEMPORARY_GOOGLE_STATUS or (status == 403 and bool(re.search(
            r"\b(?:userRateLimitExceeded|rateLimitExceeded|rate limit exceeded)\b", str(error), re.I)))
    if isinstance(error, (CloudServiceError, AssetLookupInterrupted)):
        return False
    return isinstance(error, (TransferInterrupted, requests.Timeout, requests.ConnectionError,
                              requests.exceptions.ChunkedEncodingError, ConnectionError, TimeoutError))


def requested_delay(error):
    for _ in range(5):
        if error is None:
            break
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", None) or getattr(error, "resp", None)
        if hasattr(headers, "get") and (value := headers.get("Retry-After") or headers.get("retry-after")):
            try:
                return Retry().parse_retry_after(value)
            except (InvalidHeader, ValueError, TypeError):
                pass
        error = error.__cause__ or error.__context__
    return 0


def wait_for_service(controller, label, attempt, retry_after=0):
    from swotflow_lite.unattended import delay_for, local_time
    seconds = delay_for(attempt, retry_after)
    controller.report(f"Waiting for Google · {label} · retry {attempt} at {local_time(time.time()+seconds)}.")
    if controller.pause(seconds):
        raise GoogleReconnectStopped("Google reconnect stopped. Resume keeps the saved queue.")


def service_read(label, read):
    """Retry a required, side-effect-free read. Never wrap a submit, transfer or delete."""
    attempt = 0
    while True:
        try:
            value = read()
        except Exception as error:
            controller = current_reconnect()
            if not controller or not controller.extended or not temporary_google_error(error):
                raise
            attempt += 1
            wait_for_service(controller, label, attempt, requested_delay(error))
        else:
            if attempt:
                controller.report(f"Google connection restored · {label}. Continuing the saved run.")
            return value


class EarthEngineSession(requests.Session):
    """Bound discovery, OAuth refresh and EE reads, using the usual Requests proxy/TLS settings."""

    def __init__(self, token_uri, reconnect: Reconnect | None = None):
        super().__init__()
        self.token_uri = token_uri
        self.reconnect = reconnect

    def request(self, method, url, **kwargs):
        refresh = method.upper() == "POST" and url == self.token_uri
        read = method.upper() in {"GET", "HEAD"}
        path = urlparse(url).path.rstrip("/")
        bootstrap = refresh or (read and path.endswith(("/$discovery/rest", "/algorithms")))
        reconnect = self.reconnect if bootstrap else None
        delay = RECONNECT_FIRST_SECONDS
        waited = False
        while True:
            retry_after = 0
            try:
                response = self._short_request(method, url, 3 if read or refresh else 1, **kwargs)
            except GoogleReconnectStopped:
                raise
            except TransferInterrupted:
                if reconnect is None:
                    raise
            else:
                if refresh and response.status_code in {400, 401}:
                    try:
                        reason = response.json()
                    except ValueError:
                        reason = None
                    if isinstance(reason, dict) and reason.get("error") == "invalid_grant":
                        response.close()
                        raise CloudServiceError("Google rejected the saved sign-in. Open Cloud and choose Sign in with Google.",
                                                status=response.status_code)
                if reconnect is None or response.status_code not in TEMPORARY_GOOGLE_STATUS:
                    if waited and response.ok:
                        reconnect.report("Google connection restored. Continuing the saved run.")
                    return response
                try:
                    retry_after = Retry().get_retry_after(response) or 0
                except InvalidHeader:
                    pass
                response.close()
            seconds = max(delay, retry_after)
            if reconnect.wait(0):
                raise GoogleReconnectStopped("Google reconnect stopped. The saved queue can resume.")
            reconnect.report(f"Waiting for Google. Automatically retrying the saved sign-in or Earth Engine connection in {seconds:g} seconds.")
            if reconnect.pause(seconds):
                raise GoogleReconnectStopped("Google reconnect stopped. The saved queue can resume.")
            waited = True
            delay = min(delay * 2, RECONNECT_MAX_SECONDS)

    def _short_request(self, method, url, attempts, **kwargs):
        # The Earth Engine SDK's default deadline is zero, including during Initialize.
        kwargs["timeout"] = EE_REQUEST_TIMEOUT
        for attempt in range(1, attempts + 1):
            try:
                return super().request(method, url, **kwargs)
            except requests.exceptions.SSLError as exc:
                # Certificate/configuration errors need attention; never bypass verification.
                error = str(exc).lower()
                if "certificate" in error or "hostname mismatch" in error:
                    raise CloudServiceError("Earth Engine certificate verification failed. Check the connection and trusted certificates.") from None
                if any(reason in error for reason in ("wrong_version_number", "unsupported_protocol", "alert_protocol_version", "no_ciphers_available")):
                    raise CloudServiceError("Google TLS configuration was rejected. Check the network and proxy configuration.") from None
                if attempt == attempts:
                    raise TransferInterrupted("Earth Engine TLS connection interrupted. The saved queue can resume.") from None
            except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
                if isinstance(exc, requests.exceptions.ProxyError) and re.search(r"\b(?:403|407)\b", str(exc)):
                    raise CloudServiceError("The proxy denied the Google connection. Check your proxy access.") from None
                if attempt == attempts:
                    raise TransferInterrupted(f"Earth Engine connection interrupted after {attempts} attempt(s). The saved queue can resume.") from None
            logging.getLogger(__name__).warning("Retrying Earth Engine after a connection interruption (attempt %s of %s).",
                                                attempt + 1, attempts)
            delay = 2 ** (attempt - 1)
            if self.reconnect is None:
                time.sleep(delay)
            elif self.reconnect.wait(delay):
                raise GoogleReconnectStopped("Google reconnect stopped. The saved queue can resume.")


def transient_transfer_error(error):
    return (isinstance(error, (TransferInterrupted, ConnectionError, TimeoutError))
            or isinstance(error, (CloudHTTPError, CloudServiceError)) and error.status is not None
            and (error.status in {408, 429} or 500 <= error.status < 600))


def safe_service_message(error):
    text = re.sub(r"https?://[^\s]+", "[URL omitted]", str(error))
    sensitive = re.search(r"(?i)authorization|access_token|refresh_token|password|upload_id", text)
    if sensitive:
        text = text[:sensitive.start()] + "[credential details omitted]"
    return text[:700]


def file_checksums(path):
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            sha.update(chunk); md5.update(chunk)
    return sha.hexdigest(), base64.b64encode(md5.digest()).decode()


def storage_session(credentials, reconnect):
    from google.auth.transport.requests import AuthorizedSession, Request
    if reconnect is None:
        return AuthorizedSession(credentials)
    auth_request = Request(EarthEngineSession(credentials.token_uri, reconnect))
    return AuthorizedSession(credentials, auth_request=auth_request)


class GoogleTransport:
    reconnect = None

    def __init__(self, config, credentials=None, http=None, ee_module=None):
        import ee
        from ee._cloud_api_utils import _Http
        self.config = config
        if credentials is None:
            credentials = browser_credentials(config.project)
        self.ee = ee_module or ee
        # Reuse the pinned EE SDK's Requests-to-httplib2 adapter. The SDK wraps
        # this same transport for its own OAuth refresh before fetching discovery.
        self.reconnect = current_reconnect()
        session = EarthEngineSession(credentials.token_uri, self.reconnect)
        try:
            self.ee.Initialize(credentials=credentials, project=config.project, http_transport=_Http(session))
        except Exception:
            session.close()
            raise
        self.http = http or storage_session(credentials, self.reconnect)

    def request(self, method, url, *, action, bucket_check=False, **kwargs):
        # Only the automatic controller can wait for read-only bucket checks.
        # Uploads, object checks, deletion and EE submissions have their own journal.
        reconnect = self.reconnect if bucket_check and method == "GET" else None
        delay = RECONNECT_FIRST_SECONDS
        while True:
            retry_after = 0
            try:
                response = self.http.request(method, url, timeout=(30, 180), allow_redirects=False, **kwargs)
            except requests.RequestException as exc:
                # Requests exceptions can include bearer URLs. Never log the exception.
                if isinstance(exc, requests.exceptions.SSLError) or (
                        isinstance(exc, requests.exceptions.ProxyError) and re.search(r"\b(?:403|407)\b", str(exc))):
                    raise CloudServiceError(f"{action}: Check the proxy and trusted certificates.") from None
                if not reconnect or not isinstance(exc, (requests.Timeout, requests.ConnectionError,
                                                          requests.exceptions.ChunkedEncodingError)):
                    raise TransferInterrupted(f"{action}: network interruption; resume the saved queue.") from None
            else:
                if not reconnect or response.status_code not in TEMPORARY_GOOGLE_STATUS:
                    return response
                try:
                    retry_after = Retry().get_retry_after(response) or 0
                except InvalidHeader:
                    pass
                response.close()
            seconds = max(delay, retry_after)
            reconnect.report(f"{action}: temporary Cloud interruption. Retrying in {seconds:g} seconds.")
            if reconnect.pause(seconds):
                raise GoogleReconnectStopped("Cloud check stopped. The saved queue can resume.")
            delay = min(delay * 2, RECONNECT_MAX_SECONDS)

    def bucket_info(self):
        r = self.request("GET", f"https://storage.googleapis.com/storage/v1/b/{quote(self.config.bucket, safe='')}",
                         action="Read bucket", bucket_check=True)
        if r.status_code != 200:
            raise CloudHTTPError("Read bucket", r.status_code)
        result = r.json()
        if result.get("storageClass") != "STANDARD":
            raise ValueError("Use a dedicated Standard-class staging bucket (other classes can charge minimum retention/retrieval).")
        if result.get("retentionPolicy", {}).get("retentionPeriod"):
            raise ValueError("The staging bucket has enforced retention; use a dedicated temporary bucket without retention.")
        required = ["storage.objects.create", "storage.objects.get"]
        if self.config.shared_bucket:
            required.append("storage.objects.list")
        if self.config.delete_after_verification:
            required.append("storage.objects.delete")
        permissions = self.request("GET", f"https://storage.googleapis.com/storage/v1/b/{quote(self.config.bucket, safe='')}/iam/testPermissions",
            action="Check bucket permissions", bucket_check=True, params=[("permissions", name) for name in required])
        if permissions.status_code != 200:
            raise CloudHTTPError("Check bucket permissions", permissions.status_code)
        missing = set(required) - set(permissions.json().get("permissions", []))
        if missing:
            raise ValueError("Cloud Upload lacks bucket permissions: " + ", ".join(sorted(missing)))
        if result.get("billing", {}).get("requesterPays"):
            raise ValueError("Use a dedicated staging bucket without Requester Pays.")
        return result

    def object_sizes(self):
        """Only names, live generations and sizes. Never read or remove another owner's data."""
        url = f"https://storage.googleapis.com/storage/v1/b/{quote(self.config.bucket, safe='')}/o"
        params = {"fields": "nextPageToken,items(name,generation,size)", "maxResults": 1000}
        seen, objects = set(), {}
        while True:
            response = self.request("GET", url, action="Check shared bucket usage", bucket_check=True, params=dict(params))
            if response.status_code != 200:
                raise CloudHTTPError("Check shared bucket usage", response.status_code)
            page = response.json()
            for item in page.get("items", []):
                key = (item["name"], str(item["generation"]))
                size = int(item["size"])
                if key in objects or size < 0:
                    raise ValueError("Unstable shared bucket listing. Retain the queue and retry.")
                objects[key] = size
            token = page.get("nextPageToken")
            if not token:
                return objects
            if token in seen:
                raise ValueError("Repeated bucket page. Retain the queue and retry.")
            seen.add(token)
            params["pageToken"] = token

    def object_url(self, row):
        return f"https://storage.googleapis.com/storage/v1/b/{quote(row['bucket'], safe='')}/o/{quote(row['object'], safe='')}"

    def upload_isolated(self, row, path, secrets, progress):
        """Transfer in a worker-owned HTTP/auth session; never write project state."""
        # Pin the controller's authorized user; keep token refresh isolated per worker.
        credentials = self.http.credentials.with_quota_project(self.config.project)
        worker = GoogleTransport.__new__(GoogleTransport)
        worker.config = self.config
        with storage_session(credentials, self.reconnect) as session:
            worker.http = session
            return worker.upload(row, path, secrets, progress)

    def object(self, row):
        r = self.request("GET", self.object_url(row), action="Read staged object")
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise CloudHTTPError("Read staged object", r.status_code)
        return r.json()

    @staticmethod
    def check_object(row, obj):
        if not (obj.get("metadata", {}).get("swotflow_owner") == row["owner"]
                and obj.get("metadata", {}).get("sha256") == row["sha256"]
                and obj.get("md5Hash") == row["md5"] and int(obj.get("size", -1)) == row["size"]
                and obj.get("generation")):
            raise ValueError("Staging object ownership, length or checksum mismatch; nothing was ingested or deleted.")
        if row.get("generation") and str(row["generation"]) != str(obj["generation"]):
            raise ValueError("Staging object generation changed; manual review required.")
        return str(obj["generation"])

    def _upload_new(self, row, path, secrets, progress):
        """Start a generation-guarded SDK upload and checkpoint its resumable session."""
        from google.api_core.exceptions import GoogleAPIError
        from google.auth.exceptions import GoogleAuthError, TransportError
        from google.cloud import storage

        def checkpoint(response, **kwargs):
            request = response.request
            if (request.method == "POST" and response.status_code in {200, 201}
                    and parse_qs(urlparse(request.url).query).get("uploadType") == ["resumable"]):
                session = response.headers.get("Location", "")
                target = urlparse(session)
                if target.scheme != "https" or target.netloc != "storage.googleapis.com":
                    raise ValueError("Unexpected resumable upload endpoint.")
                secrets.save(row["secret_id"], session)
            elif request.method == "PUT" and response.status_code == 308:
                match = re.fullmatch(r"bytes=0-(\d+)", response.headers.get("Range", ""))
                if match:
                    progress(int(match.group(1)) + 1)

        # Each uploader owns its HTTP session. The hook saves the private URL before
        # the first chunk and also works when the program exits between two chunks.
        client = storage.Client(project=self.config.project, credentials=self.http.credentials, _http=self.http,
                                client_options={"api_endpoint": "https://storage.googleapis.com"})
        blob = client.bucket(row["bucket"]).blob(row["object"], chunk_size=self.config.chunk_mib * 1024**2)
        blob.metadata = {"swotflow_owner": row["owner"], "sha256": row["sha256"]}
        blob.md5_hash = row["md5"]
        hooks = self.http.hooks["response"]
        hooks.append(checkpoint)
        try:
            # Supply the precomputed MD5 for server-side validation. Lite independently
            # checks the returned object and exclusively owns generation-guarded cleanup.
            blob.upload_from_filename(str(path), content_type="image/tiff", if_generation_match=0,
                                      checksum=None, timeout=(30, 180), retry=None)
        except (GoogleAPIError, GoogleAuthError, requests.RequestException) as exc:
            if isinstance(exc, (requests.exceptions.SSLError, requests.exceptions.ProxyError)) and not temporary_google_error(exc):
                raise CloudServiceError("Upload mosaic: check the proxy and trusted certificates.") from None
            code = getattr(exc, "code", None)
            if isinstance(code, int):
                raise CloudHTTPError("Upload mosaic", code) from None
            if isinstance(exc, TransportError):
                raise TransferInterrupted("Storage connection interrupted during authorization.") from None
            if isinstance(exc, GoogleAuthError):
                raise CloudServiceError("Storage authentication failed. Check the Google sign-in.") from None
            if isinstance(exc, requests.RequestException):
                raise TransferInterrupted("Storage SDK transfer interrupted. Resume the saved queue.") from None
            # Only the object transfer was attempted, with ifGenerationMatch=0.
            # The next attempt checks for a completed object before sending bytes.
            raise TransferInterrupted("Storage SDK did not return a usable upload receipt.") from None
        finally:
            hooks.remove(checkpoint)
        # The SDK replaces the blob properties with Google's final object receipt.
        # Compare that receipt directly without charging an extra object read.
        receipt = {"generation": blob.generation, "size": blob.size if blob.size is not None else -1,
                   "md5Hash": blob.md5_hash, "metadata": blob.metadata or {}}
        generation = self.check_object(row, receipt)
        secrets.remove(row["secret_id"])
        progress(row["size"])
        return generation

    def upload(self, row, path, secrets, progress=lambda offset: None):
        obj = self.object(row)
        if obj:
            generation = self.check_object(row, obj)
            secrets.remove(row["secret_id"])
            return generation
        key = row["secret_id"]
        session = secrets.load(key)
        offset = 0
        if session:
            parsed = urlparse(session)
            if parsed.scheme != "https" or parsed.hostname != "storage.googleapis.com":
                raise ValueError("Invalid stored upload endpoint.")
            r = self.request("PUT", session, action="Resume transfer", data=b"",
                             headers={"Content-Length": "0", "Content-Range": f"bytes */{row['size']}"})
            if r.status_code in {404, 410}:
                secrets.remove(key); session = ""
            elif r.status_code in {200, 201}:
                generation = self.check_object(row, r.json()); secrets.remove(key)
                return generation
            elif r.status_code == 308:
                offset = int(r.headers["Range"].rsplit("-", 1)[1]) + 1 if r.headers.get("Range") else 0
            else:
                raise CloudHTTPError("Resume transfer", r.status_code)
        if not session:
            return self._upload_new(row, path, secrets, progress)
        if not 0 <= offset < row["size"]:
            raise ValueError("Invalid resumable offset; retained for review.")
        with path.open("rb") as stream:
            stream.seek(offset)
            while offset < row["size"]:
                chunk = stream.read(min(self.config.chunk_mib * 1024**2, row["size"] - offset))
                if not chunk:
                    raise ValueError("Local file was truncated during upload.")
                end = offset + len(chunk) - 1
                r = self.request("PUT", session, action="Transfer mosaic", data=chunk,
                    headers={"Content-Type": "image/tiff", "Content-Range": f"bytes {offset}-{end}/{row['size']}"})
                if r.status_code in {200, 201}:
                    generation = self.check_object(row, r.json())
                    progress(row["size"]); secrets.remove(key)
                    return generation
                if r.status_code != 308:
                    raise CloudHTTPError("Transfer mosaic", r.status_code)
                acknowledged = int(r.headers["Range"].rsplit("-", 1)[1]) + 1 if r.headers.get("Range") else 0
                if not offset < acknowledged <= end + 1:
                    raise ValueError("Unexpected server upload offset; resume will reconcile it.")
                offset = acknowledged; stream.seek(offset); progress(offset)
        raise TransferInterrupted("Transfer finished without a verified final object response; resume will reconcile it.")

    def delete(self, row):
        obj = self.object(row)
        if obj is None:
            return  # Already deleted after a crash, or externally absent: record as absent.
        self.check_object(row, obj)
        r = self.request("DELETE", self.object_url(row), action="Delete verified staging object",
                         params={"ifGenerationMatch": row["generation"]})
        if r.status_code not in {204, 404}:
            raise CloudHTTPError("Delete verified staging object", r.status_code)

    def asset(self, asset_id):
        try:
            asset = self.ee.data.getAsset(asset_id)
        except Exception as exc:
            if isinstance(exc, (TransferInterrupted, CloudServiceError)):
                raise
            status = _lookup_status(exc)
            if status == 404:
                return None
            # Keep this local to getAsset. In particular, never infer success,
            # absence or a failed ingestion from an opaque SDK exception.
            if status in TEMPORARY_GOOGLE_STATUS or (status == 403 and re.search(
                    r"\b(?:userRateLimitExceeded|rateLimitExceeded|rate limit exceeded)\b", str(exc), re.I)):
                raise AssetLookupInterrupted(status) from None
            if status is None:
                from ee.ee_exception import EEException
                if isinstance(exc, EEException) and not re.search(
                    r"permission|forbidden|unauthori[sz]ed|credentials?|authenticat|invalid.grant|"
                    r"access.denied|certificate|not registered|disabled|billing|\b(?:400|401|403|407)\b",
                    str(exc), re.I,
                ):
                    raise AssetLookupInterrupted(None, "EEException without HTTP status") from None
            raise
        if not isinstance(asset, dict) or not asset:
            raise AssetLookupInterrupted(None, "empty asset metadata")
        return asset

    def submit(self, request_id, manifest):
        # Some EE Python clients accept the ID but omit it from the image:import body.
        # Send the saved ID with the manifest so EE can deduplicate interrupted requests.
        url = f"https://earthengine.googleapis.com/v1/projects/{quote(self.config.project, safe='')}/image:import"
        response = self.request("POST", url, action="EE ingestion request",
                                json={"requestId": request_id, "imageManifest": manifest, "overwrite": False})
        if response.status_code != 200:
            try:
                message = response.json()["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = "No service message returned."
            raise CloudServiceError(f"EE ingestion request: HTTP {response.status_code}. {safe_service_message(message)}",
                                    status=response.status_code)
        try:
            data = response.json()
        except ValueError:
            raise TransferInterrupted("EE returned an unreadable submission receipt. Keep the saved request ID.") from None
        return data.get("name") if isinstance(data, dict) else None

    def operation(self, name):
        return self.ee.data.getOperation(name)
