"""Optional, per-user Earthdata credentials outside every Lite project."""
from dataclasses import dataclass
import json
import os
import sys
from pathlib import Path
import tempfile

from swotflow.earthengine.cloud.secrets import protect


@dataclass(frozen=True, repr=False)
class Login:
    username: str
    password: str
    token: str = ""


class CredentialFile:
    def __init__(self, path=None):
        self.path = path

    @property
    def supported(self):
        return sys.platform == "darwin" or (os.name == "nt" and bool(os.environ.get("LOCALAPPDATA")))

    def location(self):
        if not self.supported:
            raise RuntimeError("Remembering NASA sign-in requires Windows user protection or macOS Keychain.")
        if sys.platform == "darwin":
            return self.path or Path.home() / ".config" / "SWOTFlowLite" / "earthdata-signin" / "login.enc"
        return self.path or Path(os.environ["LOCALAPPDATA"]) / "SWOTFlowLite" / "earthdata-signin" / "login.dpapi"

    def exists(self):
        return self.supported and self.location().is_file()

    def read(self):
        if not self.exists():
            return None
        try:
            data = json.loads(protect(self.location().read_bytes(), decrypt=True))
            if not all(isinstance(data[k], str) and data[k] for k in ("username", "password")):
                raise ValueError
            return Login(data["username"], data["password"])
        except (OSError, ValueError, KeyError, TypeError):
            raise RuntimeError("Could not read the saved credentials. NASA sign-in required. Open Process → Authenticate NASA.") from None

    def save(self, login):
        path = self.location()
        encrypted = protect(json.dumps(dict(username=login.username, password=login.password)).encode())
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".login-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            Path(temp).unlink(missing_ok=True)

    def forget(self):
        if self.supported:
            self.location().unlink(missing_ok=True)
