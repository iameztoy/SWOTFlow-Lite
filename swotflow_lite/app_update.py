"""Verify official GitHub release contents, then activate a side-by-side installation."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request
from uuid import uuid4
from zipfile import ZipFile

from swotflow.project.lock import _operation_lock
from swotflow_lite import update_boot as boot


REPOSITORY = "iameztoy/SWOTFlow-Lite"
API = f"https://api.github.com/repos/{REPOSITORY}"
ARCHIVE_LIMIT = 64 * 1024**2
CONTENTS_LIMIT = 192 * 1024**2
SHA = re.compile(r"[a-f0-9]{40}")


class GitHubRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc not in {"api.github.com", "codeload.github.com"}:
            raise ValueError("GitHub redirected the update outside its expected HTTPS endpoints.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str, limit: int) -> bytes:
    request = Request(url, headers={"User-Agent": "SWOTFlow-Lite-updater", "Accept": "application/vnd.github+json"})
    try:
        with build_opener(GitHubRedirects()).open(request, timeout=40) as response:
            data = response.read(limit + 1)
    except URLError as exc:
        raise ValueError(f"GitHub could not be reached ({exc.reason}). Check your connection or workplace proxy, then retry.") from exc
    if len(data) > limit:
        raise ValueError("The GitHub update exceeds the supported download size.")
    return data


def metadata(path: str) -> dict:
    return json.loads(fetch(f"{API}/{path}", 8 * 1024**2))


@dataclass(frozen=True)
class Release:
    version: str
    commit: str
    tree: str


def latest_release() -> Release:
    info = metadata("releases/latest")
    tag = info.get("tag_name", "")
    if info.get("draft") is not False or info.get("prerelease") is not False or not tag.startswith("v"):
        raise ValueError("GitHub did not return a published stable Lite release.")
    boot.version_key(tag[1:])
    ref = metadata("commits/" + tag)
    commit, tree = ref["sha"], ref["commit"]["tree"]["sha"]
    if not SHA.fullmatch(commit) or not SHA.fullmatch(tree):
        raise ValueError("GitHub did not provide the expected release commit and tree.")
    return Release(tag[1:], commit, tree)


def safe_name(name: str) -> bool:
    parts = name.split("/")
    return all(part not in {"", ".", ".."} and not re.search(r'[\\:<>"|?*\x00-\x1f]', part)
               and not part.endswith((".", " ")) and not PureWindowsPath(part).is_reserved()
               for part in parts)


def file_listing(tree: dict) -> dict[str, tuple[int, str]]:
    files = {}
    seen = set()
    if tree.get("truncated") is not False or not 0 < len(tree["tree"]) <= 9000:
        raise ValueError("The complete release file list is unavailable.")
    for row in tree["tree"]:
        path = row["path"]
        if not safe_name(path) or path.casefold() in seen:
            raise ValueError("The release contains duplicate or unsupported paths.")
        seen.add(path.casefold())
        if row["type"] == "tree" and row["mode"] == "040000":
            continue
        if (row["type"] != "blob" or row["mode"] not in {"100644", "100755"}
                or not SHA.fullmatch(row["sha"]) or not isinstance(row["size"], int) or row["size"] < 0):
            raise ValueError("The release contains an unsupported file entry.")
        files[path] = (row["size"], row["sha"])
    if sum(size for size, _ in files.values()) > CONTENTS_LIMIT:
        raise ValueError("The release exceeds the supported unpacked size.")
    return files


def unpack_verified(archive: bytes, release: Release, files: dict, target: Path) -> None:
    prefix = f"SWOTFlow-Lite-{release.commit}/"
    seen = set()
    with ZipFile(io.BytesIO(archive)) as bundle:
        if len(bundle.infolist()) > 9000:
            raise ValueError("Unexpected number of entries in the release ZIP.")
        for item in bundle.infolist():
            path = item.filename.removeprefix(prefix)
            if not item.filename.startswith(prefix):
                raise ValueError("Unexpected release ZIP root.")
            if item.is_dir():
                if path and not safe_name(path.rstrip("/")):
                    raise ValueError("Invalid directory in the release ZIP.")
                continue
            mode = stat.S_IFMT(item.external_attr >> 16)
            if path not in files or path in seen or mode not in {0, stat.S_IFREG}:
                raise ValueError("Unexpected, linked or duplicate file in the release ZIP.")
            size, expected = files[path]
            if item.file_size != size:
                raise ValueError(f"Release size mismatch for {path}.")
            data = bundle.read(item)
            digest = hashlib.sha1(f"blob {size}\0".encode() + data, usedforsecurity=False).hexdigest()
            if digest != expected:
                raise ValueError(f"Release content differs from the published Git commit for {path}.")
            destination = target / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as handle:
                handle.write(data)
            seen.add(path)
    if seen != files.keys() or boot.source_version(target) != release.version:
        raise ValueError("The release is incomplete or its application version differs from the tag.")


def online_payload(release: Release) -> tuple[dict, bytes]:
    listing = metadata(f"git/trees/{release.tree}?recursive=1")
    if listing.get("sha") != release.tree:
        raise ValueError("The published file tree changed.")
    files = file_listing(listing)
    archive = fetch(f"https://codeload.github.com/{REPOSITORY}/zip/{release.commit}", ARCHIVE_LIMIT)
    return files, archive


_REQUIREMENTS_CHECK = """
import importlib.metadata as md, pathlib, re, sys
files = ['requirements.txt']
if sys.platform == 'darwin':
    files.append('macos/requirements.txt')
for line in (line for path in files for line in pathlib.Path(path).read_text(encoding='utf-8').splitlines()):
    line = line.partition('#')[0].strip()
    if not line:
        continue
    match = re.fullmatch(r'([A-Za-z0-9._-]+)==([A-Za-z0-9.!+_-]+)', line)
    if not match:
        sys.exit(1)
    try:
        if md.version(match[1]) != match[2]:
            sys.exit(1)
    except md.PackageNotFoundError:
        sys.exit(1)
"""


def run_command(args, app: Path, timeout: int) -> int:
    # Keep index/proxy credentials out of application logs and update error dialogs.
    return subprocess.run(list(map(str, args)), cwd=app, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode


def check_runtime(app: Path, base_python: Path, release: Release, progress) -> None:
    python = base_python
    if run_command([python, "-E", "-c", _REQUIREMENTS_CHECK], app, 60):
        progress("Preparing a separate Python environment for the new requirements…")
        environment = app.parent / "env"
        if run_command([base_python, "-m", "venv", environment], app, 180):
            raise ValueError("The separate update environment could not be created.")
        python = boot.environment_python(environment)
        extra = ["-r", app / "macos/requirements.txt"] if sys.platform == "darwin" else []
        if run_command([python, "-m", "pip", "install", "--no-input", "--disable-pip-version-check",
                        "-r", app / "requirements.txt", *extra], app, 1200):
            raise ValueError("The update's Python packages could not be installed. Check your approved package network and retry.")
        if run_command([python, "-m", "pip", "check"], app, 90):
            raise ValueError("The new release's dependencies did not pass pip check.")
    probe = ("from swotflow_lite import __version__; from swotflow_lite.app import LiteApp; "
             "import sys; sys.exit(__version__ != sys.argv[1])")
    if run_command([python, "-E", "-B", "-c", probe, release.version], app, 90):
        raise ValueError("The new version failed its startup check. The previous installation is still selected.")


def clear_interrupted_installs(store: Path, state: dict) -> None:
    """Only folders marked by an interrupted installer qualify. The install lock is held."""
    for path in store.iterdir():
        if not boot.SLOT.fullmatch(path.name) or path.name in (state.get("selected"), state.get("previous")):
            continue
        if path.resolve() == store.resolve() / path.name and (path / ".lite-installing").is_file():
            shutil.rmtree(path, ignore_errors=True)


def install(root: Path, running: str, release: Release, progress, *, payload=online_payload,
            base_python: Path | None = None) -> bool:
    store = boot.update_store(root)
    store.mkdir(parents=True, exist_ok=True)
    with _operation_lock(store / "installer.lock", "Another copy of Lite is already installing an update."):
        state = boot.read_selection(store)
        clear_interrupted_installs(store, state)
        active = boot.active_slot(root, store, state.get("selected"))
        versions = [running, boot.source_version(root)]
        if active:
            versions.append(boot.source_version(active / "app"))
        if boot.version_key(release.version) <= max(map(boot.version_key, versions)):
            return False
        if not SHA.fullmatch(release.commit):
            raise ValueError("Invalid release commit.")
        progress("Downloading the release and its published file list…")
        files, archive = payload(release)
        slot = store / f"v{release.version}-{release.commit[:12]}-{uuid4().hex[:8]}"
        slot.mkdir()
        try:
            marker = slot / ".lite-installing"
            marker.touch()
            progress("Checking the application files against the release…")
            app = slot / "app"
            app.mkdir()
            unpack_verified(archive, release, files, app)
            progress("Checking the update with the application's Python…")
            python = base_python or Path(os.environ.get("SWOTFLOW_LITE_BASE_PYTHON") or sys.executable)
            check_runtime(app, python, release, progress)
            boot.select_slot(store, slot.name, active.name if active else None)
        except BaseException:
            # This invocation created this unique slot. Never clean any project or older version.
            if slot.resolve().parent == store.resolve() and boot.read_selection(store).get("selected") != slot.name:
                shutil.rmtree(slot, ignore_errors=True)
            raise
        try:
            marker.unlink()
        except OSError:
            pass  # The atomic selection is committed; cleanup keeps selected and previous slots.
        return True
