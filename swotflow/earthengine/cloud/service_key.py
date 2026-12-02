"""Service account authentication using a private JSON file selected on this computer."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile

from google.oauth2 import service_account

from swotflow.earthengine.cloud.auth import SCOPES
from swotflow.earthengine.cloud.config import project_id_error


def _reference(project: str) -> Path:
    if project_id_error(project):
        raise ValueError("Enter a valid Google Cloud project ID before selecting a key.")
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".config")
    return base / "SWOTFlowLite" / "service-accounts" / (project + ".path")


def read_credentials(path: Path) -> service_account.Credentials:
    """Parse a Google-issued key locally. Never include key data or paths in errors."""
    try:
        info = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(info, dict) or info.get("type") != "service_account":
            raise ValueError("Invalid credential type")
        if (info.get("token_uri") != "https://oauth2.googleapis.com/token"
                or info.get("universe_domain", "googleapis.com") != "googleapis.com"
                or not str(info.get("client_email", "")).endswith(".gserviceaccount.com")):
            raise ValueError("Invalid Google service account")
        return service_account.Credentials.from_service_account_info(info, scopes=list(SCOPES))
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError("Select a readable Google IAM service account JSON key on this computer.") from None


def select_key(project: str, path: Path) -> None:
    """Validate first, then atomically save only the local file location."""
    target = _reference(project)
    path = path.resolve()
    read_credentials(path)
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".key-location-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(str(path))
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)


def credentials_for_project(project: str) -> service_account.Credentials:
    """A missing selected key requires explicit replacement, never an identity switch."""
    ref = _reference(project)
    try:
        location = ref.read_text(encoding="utf-8") if ref.exists() else os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    except (OSError, UnicodeError):
        location = ""
    if not location:
        raise ValueError("In Cloud, choose Select JSON key for this project on this computer.")
    return read_credentials(Path(location))
