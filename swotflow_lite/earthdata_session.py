"""Renew only Earthdata authentication. Source verification owns download completion."""
import os
import re
import threading
import time
from urllib.parse import urlsplit

from swotflow_lite.earthdata_credentials import CredentialFile, Login


class SignInNeeded(RuntimeError):
    pass


class ExpiredDownloadSession(RuntimeError):
    pass


class TemporaryDownload(RuntimeError):
    """A transfer may be retried later, with no request URLs in the receipt."""

    def __init__(self, message, response=None):
        super().__init__(message)
        from urllib3.exceptions import InvalidHeader
        from urllib3.util.retry import Retry
        try:
            self.retry_after = (Retry().get_retry_after(response) or 0) if response is not None else 0
        except (InvalidHeader, ValueError, OverflowError):
            self.retry_after = 0


def transient_proxy_error(error):
    """Never relax TLS checks or loop on a proxy's authentication challenge."""
    detail = str(error).lower()
    if any(s in detail for s in ("certificate", "authentication", "permission denied", "forbidden",
                                 "access denied", "ssl", "hostname mismatch", "unauthorized",
                                 "policy", "unsupported", "invalid proxy", "wrong version number", "tls")):
        return False
    status = re.search(r"(?:tunnel connection failed:|http(?: error)?|status(?: code)?)\s*[:=]?\s*(\d{3})\b", detail)
    if status:
        return int(status[1]) in {408, 429, 500, 502, 503, 504}
    if re.search(r"\b(?:400|401|403|407)\b", detail):
        return False
    # ProxyError is a requests.ConnectionError. A dropped connection can
    # surface without any gateway response, or with only a transport message.
    return True


class DownloadAccessError(RuntimeError):
    """Explicit refusal or untrusted connection. Do not retry unattended."""


class LoginUnavailable(RuntimeError):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


SIGN_IN = "NASA sign-in required. Open Process → Authenticate NASA."


def external_login():
    """Keep support for existing earthaccess environment and netrc configurations."""
    from earthaccess.auth import Netrc, NetrcParseError, netrc_path

    token = os.environ.get("EARTHDATA_TOKEN", "")
    user, password = os.environ.get("EARTHDATA_USERNAME"), os.environ.get("EARTHDATA_PASSWORD")
    if token or (user and password):
        return Login(user or "", password or "", token)
    try:
        entry = Netrc(str(netrc_path()))["urs.earthdata.nasa.gov"]
    except (OSError, NetrcParseError):
        return None
    if entry and entry.get("login") and entry.get("password"):
        return Login(entry["login"], entry["password"])
    return None


def check_download_response(response, **kwargs):
    if not kwargs.get("stream"):
        return response
    url = urlsplit(response.url)
    challenge = response.headers.get("WWW-Authenticate", "").lower()
    token_rejected = (response.status_code in {401, 403}
                      and "bearer" in challenge and "invalid_token" in challenge)
    login_form = (url.hostname == "urs.earthdata.nasa.gov" and response.status_code == 200
                  and url.path.rstrip("/") in {"/login", "/users/sign_in", "/oauth/authorize"}
                  and "text/html" in response.headers.get("Content-Type", "").lower())
    if token_rejected or login_form:
        response.close()
        raise ExpiredDownloadSession("NASA requested a new download session.")
    if response.status_code in {408, 429, 500, 502, 503, 504} and response.headers.get("Retry-After"):
        # Keep the server delay before the SDK turns the response into a
        # status-only transfer error. Do not retain the signed URL.
        response.close()
        raise TemporaryDownload(f"NASA download returned HTTP {response.status_code}.", response)
    return response


def open_store(login):
    import earthaccess
    import requests

    class DeadlineAdapter(requests.adapters.HTTPAdapter):
        def send(self, request, **kwargs):
            if request.url.startswith("http:"):
                # The SDK's EC2 region probe is plain HTTP and needs no NASA credentials.
                request.headers.pop("Authorization", None)
            if kwargs.get("timeout") is None:
                # Read inactivity timeout, independent of file size or total transfer duration.
                kwargs["timeout"] = (10, 90)
            return super().send(request, **kwargs)

    class DownloadAuth(earthaccess.Auth):
        def get_session(self):
            session = super().get_session()
            session.mount("https://", DeadlineAdapter())
            session.mount("http://", DeadlineAdapter())
            session.hooks["response"].append(check_download_response)
            return session

    class DownloadStore(earthaccess.Store):
        def set_requests_session(self, url, method="get"):
            # Match earthaccess 0.17's URS cookie bootstrap, including its anonymous
            # fallback, with a deadline on both requests. File workers clone this session.
            self._http_session = self.auth.get_session()
            with self._http_session.request(method, url, timeout=(10, 30)) as response:
                if response.status_code in {400, 401, 403}:
                    with requests.Session() as anonymous:
                        with anonymous.request(method, url, timeout=(10, 30)) as fallback:
                            if fallback.status_code in {400, 401, 403}:
                                response.raise_for_status()
                            fallback.raise_for_status()
                            self._requests_cookies.update(anonymous.cookies.get_dict())
                else:
                    response.raise_for_status()
                    self._requests_cookies.update(self._http_session.cookies.get_dict())

    auth = DownloadAuth()
    try:
        if login.token:
            token = login.token
        else:
            # NASA returns an existing valid token when possible. Never revoke a
            # token that might also be in use on the user's other computer.
            with requests.post(auth.EDL_FIND_OR_CREATE_TOKEN_URL, auth=(login.username, login.password),
                               headers={"Accept": "application/json"}, timeout=(10, 30),
                               allow_redirects=False) as response:
                if response.status_code in {401, 403}:
                    raise SignInNeeded("NASA rejected the username or password. " + SIGN_IN)
                response.raise_for_status()
                if response.status_code != 200:
                    raise RuntimeError("Unexpected response from NASA sign-in.")
                token = response.json()["access_token"]
                if not isinstance(token, str) or not token.strip():
                    raise ValueError
        auth.token = {"access_token": token}
        auth.username, auth.password = login.username, login.password
        auth.authenticated = True
        return DownloadStore(auth)
    except (requests.exceptions.SSLError, requests.exceptions.ProxyError) as error:
        if isinstance(error, requests.exceptions.ProxyError) and transient_proxy_error(error):
            raise LoginUnavailable("NASA sign-in is temporarily unavailable through the proxy.") from None
        raise DownloadAccessError("NASA sign-in could not establish a trusted connection. Check the proxy or certificate.") from None
    except (requests.Timeout, requests.ConnectionError):
        raise LoginUnavailable("NASA sign-in is temporarily unavailable.") from None
    except requests.HTTPError as error:
        code = error.response.status_code
        if code in {408, 429} or 500 <= code < 600:
            from urllib3.exceptions import InvalidHeader
            from urllib3.util.retry import Retry
            try:
                delay = Retry().get_retry_after(error.response) or 0
            except InvalidHeader:
                delay = 0
            raise LoginUnavailable(f"NASA sign-in is temporarily unavailable (HTTP {code}).", delay) from None
        if code in {401, 403}:
            raise SignInNeeded("NASA declined access to the Earthdata profile. " + SIGN_IN) from None
        raise RuntimeError(f"NASA sign-in returned HTTP {code}.") from None
    except (ValueError, KeyError, TypeError):
        raise RuntimeError("NASA returned an unreadable sign-in response.") from None


def wait_to_retry(seconds, stop):
    # Cleanup prefetch uses a composite stop signal with is_set() only.
    until = time.monotonic() + seconds
    while stop is None or not stop.is_set():
        remaining = until - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.25))
    raise InterruptedError("NASA reconnect stopped. Verified originals are retained.")


class EarthdataSession:
    def __init__(self, credentials=None):
        self.credentials = credentials or CredentialFile()
        self._lock = threading.Lock()
        self._store = None
        self._login = None
        self._rejection = ""

    def active(self):
        return self._store is not None

    def sign_in(self, login, remember):
        with self._lock:
            store = open_store(login)
            if remember:
                self.credentials.save(login)
            else:
                self.credentials.forget()
            self._login, self._store, self._rejection = login, store, ""

    def forget(self):
        with self._lock:
            self.credentials.forget()

    def acquire(self, *, previous=None, stop=None, notify=None):
        delay = 5
        while stop is None or not stop.is_set():
            try:
                with self._lock:
                    if self._store is not None and self._store is not previous:
                        return self._store
                    self._store = None
                    if self._rejection:
                        raise SignInNeeded(self._rejection)
                    login = self._login or self.credentials.read() or external_login()
                    if login is None:
                        raise SignInNeeded(SIGN_IN)
                    try:
                        self._store = open_store(login)
                    except SignInNeeded as error:
                        # Do not keep attempting a rejected password for every source.
                        self._rejection = str(error)
                        raise
                    self._login = login
                    return self._store
            except LoginUnavailable as error:
                seconds = max(delay, error.retry_after)
                if notify:
                    notify(f"{error} Retrying in {seconds:g} s. Stop after current stage ends this wait.")
                wait_to_retry(seconds, stop)
                delay = min(60, delay * 2)
        raise InterruptedError("NASA reconnect stopped. Verified originals are retained.")


session = EarthdataSession()


def http_status(error):
    """Read a requests response or the pinned SDK's final transfer status."""
    response = getattr(error, "response", None)
    if response is not None:
        return response.status_code
    match = re.search(r"\. Status code: (\d{3})\s*$", str(error))
    return int(match[1]) if match else None


def download_verified_batch(config, batch, stop, notify):
    import requests
    from swotflow.processing.download import local_complete_path, move_incomplete_download

    try:
        store = session.acquire(stop=stop, notify=notify)
    except SignInNeeded as error:
        if notify:
            notify(str(error))
        raise
    pending = batch
    for attempt in range(2):
        if stop is not None and stop.is_set():
            return []
        try:
            return store.get([g.source for g in pending], local_path=str(config.output_folder),
                             threads=config.threads, show_progress=False)
        except Exception as error:
            if isinstance(error, TemporaryDownload):
                raise
            code = 401 if isinstance(error, ExpiredDownloadSession) else http_status(error)
            if code != 401 or attempt:
                if code == 401:
                    raise SignInNeeded("NASA data access still requires sign-in after reconnecting. "
                                       "The unverified sources are pending.") from None
                if code == 403 or type(error).__name__ == "EulaNotAccepted":
                    raise DownloadAccessError("NASA denied access to source data. Review your Earthdata account permissions or data agreements.") from None
                if code == 407:
                    raise DownloadAccessError("NASA download requires proxy authentication. Check your network access.") from None
                if code in {408, 429, 500, 502, 503, 504}:
                    raise TemporaryDownload(f"NASA download returned HTTP {code}.", getattr(error, "response", None)) from None
                if code:
                    raise RuntimeError(f"NASA download returned HTTP {code}.") from None
                if isinstance(error, requests.exceptions.ProxyError) and transient_proxy_error(error):
                    raise TemporaryDownload("NASA transfer temporarily unavailable through the proxy.") from None
                if isinstance(error, (requests.exceptions.SSLError, requests.exceptions.ProxyError)):
                    raise DownloadAccessError("NASA download needs a trusted connection. Check the proxy or certificate.") from None
                if isinstance(error, OSError) and not isinstance(error, requests.exceptions.RequestException):
                    if not isinstance(error, (TimeoutError, ConnectionError)):
                        raise OSError("NASA download could not write a local file. Check permissions and disk space.") from None
                if isinstance(error, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError, TimeoutError, ConnectionError)):
                    raise TemporaryDownload("NASA transfer temporarily unavailable. The unverified originals are retained for retry.") from None
                # Keep signed URLs and query parameters out of download history.
                detail = re.sub(r"https?://[^\s]+", "[NASA URL]", str(error))
                raise RuntimeError(detail) from None
        pending = [g for g in pending if local_complete_path(config, g) is None]
        if not pending or (stop is not None and stop.is_set()):
            return []
        if notify:
            notify(f"NASA requested a fresh session. Reconnecting for {len(pending)} unverified original(s).")
        store = session.acquire(previous=store, stop=stop, notify=notify)
        for granule in pending:
            move_incomplete_download(config, granule)
