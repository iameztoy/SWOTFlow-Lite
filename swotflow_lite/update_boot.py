"""Stable Windows/ZIP launcher. An update selects another complete application directory."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


VERSION = r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}"
SLOT = re.compile(rf"v({VERSION})-[a-f0-9]{{12}}-[a-f0-9]{{8}}")
RESTART = 75
STARTUP_FAILED = 72


def version_key(version: str) -> tuple[int, ...]:
    if not isinstance(version, str) or not re.fullmatch(VERSION, version):
        raise ValueError("Expected a stable three-part Lite version.")
    return tuple(map(int, version.split(".")))


def source_version(root: Path) -> str:
    source = (root / "swotflow_lite/__init__.py").read_text(encoding="utf-8")
    match = re.search(rf'''(?m)^__version__\s*=\s*["']({VERSION})["']\s*$''', source)
    if not match:
        raise ValueError("The application version is missing or invalid.")
    return match[1]


def installation_root() -> Path:
    return Path(os.environ.get("SWOTFLOW_LITE_INSTALL_ROOT") or Path(__file__).resolve().parents[1]).resolve()


def update_store(root: Path) -> Path:
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(root.resolve())))).hexdigest()[:20]
    profile = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share")
    return profile / "SWOTFlowLite" / "updates" / key


def read_selection(store: Path) -> dict:
    try:
        state = json.loads((store / "selection.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def atomic_write(path: Path, data: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def select_slot(store: Path, selected: str | None, previous: str | None) -> None:
    atomic_write(store / "selection.json", json.dumps({"selected": selected, "previous": previous}).encode())


def active_slot(root: Path, store: Path, slot: object) -> Path | None:
    match = SLOT.fullmatch(slot) if isinstance(slot, str) else None
    if not match or version_key(match[1]) <= version_key(source_version(root)):
        return None
    path = store / slot
    if path.resolve().parent != store.resolve():
        return None
    try:
        if source_version(path / "app") == match[1]:
            return path
    except (OSError, ValueError):
        pass
    return None


def environment_python(folder: Path) -> Path:
    return folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def fallback(root: Path, store: Path, state: dict) -> None:
    from swotflow.project.lock import _operation_lock
    with _operation_lock(store / "installer.lock", "Another Lite update is in progress. Reopen Lite."):
        if read_selection(store) == state:
            previous = active_slot(root, store, state.get("previous"))
            select_slot(store, previous.name if previous and previous.name != state.get("selected") else None, None)


def launch() -> int:
    root = Path(__file__).resolve().parents[1]
    store = update_store(root)
    child_env = dict(os.environ, SWOTFLOW_LITE_INSTALL_ROOT=str(root), SWOTFLOW_LITE_BASE_PYTHON=sys.executable)
    entry = ("import sys, traceback\ntry:\n from swotflow_lite.app import main\n"
             f"except Exception:\n traceback.print_exc(); sys.exit({STARTUP_FAILED})\n"
             "sys.exit(main())")
    while True:
        state = read_selection(store)
        selected = active_slot(root, store, state.get("selected"))
        raw = state.get("selected")
        saved = SLOT.fullmatch(raw) if isinstance(raw, str) else None
        if not selected and saved and version_key(saved[1]) > version_key(source_version(root)):
            fallback(root, store, state)
            child_env["SWOTFLOW_LITE_UPDATE_NOTICE"] = "The selected update is unavailable. Reopening the previous version."
            continue
        app = selected / "app" if selected else root
        if sys.argv[1:] == ["--version"]:
            print(source_version(app))
            return 0
        interpreter = sys.executable
        if selected and (selected / "env").exists():
            interpreter = str(environment_python(selected / "env"))
        try:
            code = subprocess.call([interpreter, "-E", "-c", entry], cwd=app, env=child_env)
        except OSError as exc:
            print(f"Lite could not launch: {exc}", file=sys.stderr)
            code = STARTUP_FAILED
        if code == RESTART:
            continue
        if code != STARTUP_FAILED or not selected:
            return code
        fallback(root, store, state)
        notice = "The updated Lite could not start. Reopening the previous working version."
        print(notice, file=sys.stderr)
        child_env["SWOTFLOW_LITE_UPDATE_NOTICE"] = notice
