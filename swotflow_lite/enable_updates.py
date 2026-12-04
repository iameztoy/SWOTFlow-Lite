"""One-time entry point for older ZIP installations. Distributed as a Python zipapp."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from zipfile import ZipFile

from swotflow.project.lock import _operation_lock
from swotflow_lite import app_update, update_boot as boot


OLD_MAIN = '''"""Desktop entry point: python -m swotflow_lite."""
from swotflow_lite.app import main

if __name__ == "__main__":
    raise SystemExit(main())
'''


def enable(root: Path, bundle: ZipFile, progress=print) -> str:
    root = root.resolve()
    python = boot.environment_python(root / ".venv")
    if not (root / "Start_SWOTFlow_Lite.cmd").is_file() or not python.is_file():
        raise ValueError("Choose the existing Lite application folder containing Start_SWOTFlow_Lite.cmd and .venv.")
    package = root / "swotflow_lite"
    entry, launcher = package / "__main__.py", package / "update_boot.py"
    if any(p.resolve() != p for p in (package, entry, launcher)):
        raise ValueError("The application launcher is linked elsewhere. Choose the original application folder.")
    new_entry = bundle.read("launcher-main.py")
    new_launcher = bundle.read("swotflow_lite/update_boot.py")
    old_entry = entry.read_text(encoding="utf-8")
    current = boot.source_version(root)
    if old_entry != new_entry.decode() and old_entry != OLD_MAIN:
        raise ValueError("This launcher's local edits were preserved. Enable updates from an official Lite installation.")
    manifest = json.loads(bundle.read("release.json"))
    release = app_update.Release(manifest["version"], manifest["commit"], manifest["tree_sha"])
    if old_entry == new_entry.decode() and boot.version_key(current) >= boot.version_key(release.version):
        return "This installation already has the in-app updater."
    if launcher.exists() and launcher.read_text(encoding="utf-8") != new_launcher.decode():
        raise ValueError("A different updater already exists. Use Check for updates in that installation.")

    def payload(_):
        return app_update.file_listing(manifest), bundle.read("release.zip")

    app_update.install(root, current, release, progress, payload=payload, base_python=python)
    # Commit the old ZIP's launcher last. If interrupted before this point it still opens as before.
    store = boot.update_store(root)
    with _operation_lock(store / "installer.lock", "Another Lite update is in progress."):
        if not launcher.exists():
            boot.atomic_write(launcher, new_launcher)
        if entry.read_text(encoding="utf-8") == OLD_MAIN:
            boot.atomic_write(entry, new_entry)
    return "Updates enabled. Open Start_SWOTFlow_Lite.cmd and use Check for updates for future releases."


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-dir", type=Path, help="Existing Lite application folder")
    args = parser.parse_args()
    root_window = None
    try:
        folder = args.app_dir
        if folder is None:
            import tkinter as tk
            from tkinter import filedialog, messagebox
            root_window = tk.Tk()
            root_window.withdraw()
            selected = filedialog.askdirectory(parent=root_window, title="Select your SWOTFlow Lite application folder")
            if not selected or not messagebox.askokcancel("Enable Lite updates",
                    "Close Lite first. Install the bundled release and enable in-app updates for this application?",
                    parent=root_window):
                return 0
            folder = Path(selected)
        with ZipFile(sys.argv[0]) as bundle:
            message = enable(folder, bundle)
        print(message)
        if root_window is not None:
            messagebox.showinfo("SWOTFlow Lite", message, parent=root_window)
        return 0
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        if root_window is not None:
            messagebox.showerror("Could not enable Lite updates", str(exc), parent=root_window)
        return 1
    finally:
        if root_window is not None:
            root_window.destroy()
