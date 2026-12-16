"""Keep a local encryption key in the macOS login Keychain, never in the project."""
from pathlib import Path
from threading import Lock

_SERVICE = "SWOTFlow Lite"
_ACCOUNT = "local-encryption-v1"
_creation = Lock()


def _keyring():
    # Select the native backend explicitly. Never fall back to a plaintext backend.
    from keyring.backends.macOS import Keyring
    return Keyring()


def _key(store, create):
    from cryptography.fernet import Fernet
    from swotflow.project.lock import _operation_lock

    key = store.get_password(_SERVICE, _ACCOUNT)
    if not key and create:
        # The desktop and the separate Cloud worker may reach first use together.
        path = Path.home() / ".config" / "SWOTFlowLite" / ".keychain.lock"
        with _creation, _operation_lock(path, "Keychain setup in progress. Try again."):
            key = store.get_password(_SERVICE, _ACCOUNT)
            if not key:
                key = Fernet.generate_key().decode("ascii")
                store.set_password(_SERVICE, _ACCOUNT, key)
                if store.get_password(_SERVICE, _ACCOUNT) != key:
                    raise OSError("Keychain write failed.")
    if not key:
        raise OSError("Missing Keychain item.")
    return Fernet(key.encode("ascii"))


def protect(data: bytes, decrypt: bool) -> bytes:
    """Encrypt or authenticate and decrypt. Never return unprotected data on failure."""
    try:
        box = _key(_keyring(), create=not decrypt)
        return box.decrypt(data) if decrypt else box.encrypt(data)
    except Exception:
        raise OSError("Unable to use saved sign-in data. Check access to the SWOTFlow Lite "
                      "item in your macOS login Keychain and sign in again if needed.") from None
