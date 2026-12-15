"""Google browser sign-in for a local desktop, using the Earth Engine SDK's loopback flow."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from google.oauth2.credentials import Credentials

from swotflow.earthengine.cloud.config import project_id_error
from swotflow.earthengine.cloud.secrets import protect
from swotflow.paths import APP_ROOT

STORAGE_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
SCOPES = (STORAGE_SCOPE, "https://www.googleapis.com/auth/earthengine")
SIGN_IN_TIMEOUT = 600


class SignInCancelled(RuntimeError):
    """The interactive flow ended without new consent."""


def sign_in_guidance(project: str) -> str:
    """Do not contact Google, decrypt anything or start a browser after cancellation."""
    try:
        saved = _credential_path(project).is_file()
    except (OSError, ValueError):
        saved = False
    if saved:
        return ("A saved sign-in is still on this PC. Choose Check Cloud access to test it. "
                "Start / Resume reuses it if valid. If rejected, choose Sign in with Google again.")
    return "No saved sign-in was found for this project on this PC. Choose Sign in with Google again."


def _credential_path(project: str) -> Path:
    if project_id_error(project):
        raise ValueError("A valid Google Cloud project ID is needed for sign-in.")
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".config")
    return base / "SWOTFlowLite" / "google-signin" / (project + ".credential")


def _save_token(project: str, token: str) -> None:
    """Replace only a successfully exchanged credential, outside project logs and data."""
    path = _credential_path(project)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    data = protect(token.encode("utf-8"))
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".signin-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _credentials(token: str, project: str) -> Credentials:
    from ee import oauth
    from google.oauth2.credentials import Credentials
    return Credentials(None, refresh_token=token, token_uri=oauth.TOKEN_URI,
                       client_id=oauth.CLIENT_ID, client_secret=oauth.CLIENT_SECRET,
                       scopes=list(SCOPES), quota_project_id=project)


def browser_credentials(project: str) -> Credentials:
    """Load only the account explicitly authorized for this Google Cloud project."""
    try:
        token = protect(_credential_path(project).read_bytes(), decrypt=True).decode("utf-8")
        if not token:
            raise ValueError("Empty credential")
    except (OSError, ValueError):
        raise ValueError("Open Cloud and choose Sign in with Google for this project on this computer.") from None
    return _credentials(token, project)


def _authorize(project: str) -> int:
    """Run the pinned EE SDK's PKCE exchange in a cancellable, private helper."""
    from ee import oauth
    from google.auth.transport.requests import Request
    _credential_path(project)
    flow = oauth.Flow("localhost:0", list(SCOPES))
    try:
        if not webbrowser.open(flow.auth_url + "&access_type=offline&prompt=consent%20select_account"):
            return 2
        code = flow.server.fetch_code()
        if not code:
            return 3
        token = oauth.request_token(code, flow.code_verifier, redirect_uri=flow.server.url)
        credentials = _credentials(token, project)
        credentials.refresh(Request())
        if credentials.granted_scopes is not None and not set(SCOPES).issubset(credentials.granted_scopes):
            return 3
        _save_token(project, token)
        return 0
    finally:
        flow.server.server.server_close()


def sign_in(project: str, stop: threading.Event) -> bool:
    """Launch browser consent and return False on cancellation; never log OAuth output."""
    _credential_path(project)
    if stop.is_set():
        return False
    deadline = time.monotonic() + SIGN_IN_TIMEOUT
    with subprocess.Popen([sys.executable, "-m", "swotflow.earthengine.cloud.auth", project],
                          cwd=APP_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        try:
            while child.poll() is None:
                if stop.wait(0.25):
                    return False
                if time.monotonic() >= deadline:
                    raise SignInCancelled("Google sign-in timed out.")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    if child.returncode == 2:
        raise RuntimeError("Google sign-in could not open your default browser.")
    if child.returncode == 3:
        raise SignInCancelled("Google consent was cancelled or required access was declined.")
    if child.returncode:
        raise RuntimeError("Google sign-in could not finish. Check your browser response, local callback, "
                           "approved proxy access and account policy. Then retry from Cloud.")
    return True


if __name__ == "__main__":
    raise SystemExit(_authorize(sys.argv[1]))
