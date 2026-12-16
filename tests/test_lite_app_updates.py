"""Use real isolated application copies, byte-verified fake releases and no project operations."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from swotflow.project.lock import _operation_lock
from swotflow_lite import app_update as update, enable_updates as enable, update_boot as boot
from swotflow_lite.app import LiteApp


MODULES = Path(boot.__file__).resolve().parents[1]


def fixture(version, char, *, bad_import=False, startup_failure=False):
    release = update.Release(version, char * 40, "b" * 40)
    app = ("raise RuntimeError('broken import')" if bad_import else
           "import os\nfrom pathlib import Path\nclass LiteApp: pass\n"
           f"def main():\n Path(os.environ['LITE_MARKER']).write_text('{version}')\n"
           f" return {boot.STARTUP_FAILED if startup_failure else 0}\n")
    files = {"swotflow_lite/__init__.py": f'__version__ = "{version}"\n'.encode(),
             "swotflow_lite/app.py": app.encode(), "requirements.txt": b"# No test dependencies\n",
             "macos/requirements.txt": b"# No test dependencies\n"}
    listing, content = github_archive(release, files)
    return release, listing, content, files


def github_archive(release, files):
    buf = io.BytesIO()
    rows = []
    with ZipFile(buf, "w") as archive:
        for path, data in files.items():
            sha = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            rows.append(dict(path=path, mode="100644", type="blob", size=len(data), sha=sha))
            archive.writestr(f"SWOTFlow-Lite-{release.commit}/{path}", data)
    return {"truncated": False, "tree": rows}, buf.getvalue()


class ApplicationUpdates(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Lite update test ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "old app"
        self.root.mkdir()
        self.profile = Path(temp.name) / "profile"
        self.marker = Path(temp.name) / "launched.txt"
        for key, value in (("LOCALAPPDATA", self.profile), ("LITE_MARKER", self.marker)):
            previous = os.environ.get(key)
            if previous is None:
                self.addCleanup(os.environ.pop, key, None)
            else:
                self.addCleanup(os.environ.__setitem__, key, previous)
            os.environ[key] = str(value)
        self.store = boot.update_store(self.root)
        self.first = fixture("0.13.0", "1")
        for path, data in self.first[3].items():
            destination = self.root / path
            destination.parent.mkdir(exist_ok=True, parents=True)
            destination.write_bytes(data)
        shutil.copyfile(MODULES / "swotflow_lite/update_boot.py", self.root / "swotflow_lite/update_boot.py")
        shutil.copyfile(MODULES / "swotflow_lite/__main__.py", self.root / "swotflow_lite/__main__.py")
        (self.root / "swotflow/project").mkdir(parents=True)
        (self.root / "swotflow/__init__.py").touch()
        shutil.copyfile(MODULES / "swotflow/project/lock.py", self.root / "swotflow/project/lock.py")
        self.project = Path(temp.name) / "work data"
        self.project.mkdir()
        self.saved = {"project.yaml": b"saved", "00_logs/lite_plan.json": b"checkpoint",
                      "00_logs/stage_history.csv": b"history", "swotflow.sqlite3": b"statistics"}
        for path, data in self.saved.items():
            dest = self.project / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

    def install(self, item, **kwargs):
        release, listing, content, _ = item
        return update.install(self.root, self.first[0].version, release, lambda _: None,
                              base_python=Path(sys.executable),
                              payload=lambda _: (update.file_listing(listing), content), **kwargs)

    def start_app(self):
        result = subprocess.run([sys.executable, "-B", "-m", "swotflow_lite"], cwd=self.root,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.marker.read_text()

    def test_real_launcher_activates_side_by_side_and_reuses_history_and_environment(self):
        self.assertEqual(self.start_app(), "0.13.0")
        candidate = fixture("0.14.0", "2")
        self.assertTrue(self.install(candidate))
        chosen = boot.read_selection(self.store)["selected"]
        self.assertFalse((self.store / chosen / "env").exists())
        self.assertEqual(self.start_app(), "0.14.0")
        self.assertFalse(self.install(candidate))
        self.assertFalse(self.install(fixture("0.12.1", "3")))
        for p, data in self.saved.items():
            self.assertEqual((self.project / p).read_bytes(), data)
        self.assertEqual(boot.source_version(self.root), "0.13.0")

    def test_network_and_interrupted_activation_preserve_the_selected_installation(self):
        self.install(fixture("0.14.0", "2"))
        pointer = (self.store / "selection.json").read_bytes()
        with patch.object(boot, "select_slot", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.install(fixture("0.15.0", "3"))
        with self.assertRaises(OSError):
            update.install(self.root, "0.14.0", fixture("0.15.0", "3")[0], lambda _: None,
                           payload=lambda _: (_ for _ in ()).throw(OSError("offline")))
        self.assertEqual((self.store / "selection.json").read_bytes(), pointer)
        self.assertEqual(self.start_app(), "0.14.0")

    def test_interrupted_slot_is_reclaimed_without_touching_selected_or_unrelated_paths(self):
        self.install(fixture("0.14.0", "2"))
        active = self.store / boot.read_selection(self.store)["selected"]
        abandoned = self.store / ("v0.15.0-" + "0" * 12 + "-" + "0" * 8)
        unrelated = self.store / "work data"
        for folder in (active, abandoned, unrelated):
            folder.mkdir(exist_ok=True)
            (folder / ".lite-installing").touch()
        self.install(fixture("0.15.0", "3"))
        self.assertFalse(abandoned.exists())
        self.assertTrue(unrelated.is_dir())
        self.assertTrue(active.is_dir())

    def test_refuses_bad_import_and_falls_back_on_later_startup_failure(self):
        self.install(fixture("0.14.0", "2"))
        before = boot.read_selection(self.store)
        with self.assertRaisesRegex(ValueError, "startup check"):
            self.install(fixture("0.15.0", "3", bad_import=True))
        self.assertEqual(before, boot.read_selection(self.store))
        self.install(fixture("0.15.0", "3", startup_failure=True))
        self.assertEqual(self.start_app(), "0.14.0")
        self.assertEqual(before, boot.read_selection(self.store))

    def test_rejects_bad_bytes_missing_files_unsafe_paths_and_version(self):
        rel, listing, _, files = fixture("0.14.0", "2")
        bad = dict(files)
        bad["requirements.txt"] = b"x" * len(files["requirements.txt"])
        for case in (bad, {"requirements.txt": files["requirements.txt"]},
                     dict(files, **{"../project.yaml": b"bad"})):
            with self.subTest(case=list(case)), self.assertRaises(ValueError):
                self.install((rel, listing, github_archive(rel, case)[1], case))
        bad["swotflow_lite/__init__.py"] = b'__version__ = "9.0.0"'
        other_listing, other_content = github_archive(rel, bad)
        with self.assertRaisesRegex(ValueError, "version"):
            self.install((rel, other_listing, other_content, bad))
        for path in ("../unrelated", "pkg/CON", "C:/bad", "one\\two", "a.txt:stream", "part. /f"):
            row = dict(listing["tree"][0], path=path)
            with self.subTest(path=path), self.assertRaises(ValueError):
                update.file_listing({"truncated": False, "tree": [row]})
        with self.assertRaises(ValueError):
            update.file_listing(dict(listing, truncated=True))
        with self.assertRaises(ValueError):
            update.file_listing(dict(listing, tree=[dict(listing["tree"][0], mode="120000")]))
        self.assertEqual(self.start_app(), "0.13.0")

    def test_missing_selected_directory_returns_to_preceding_update(self):
        self.install(fixture("0.14.0", "2"))
        self.install(fixture("0.15.0", "3"))
        slot = self.store / boot.read_selection(self.store)["selected"]
        (slot / "app/swotflow_lite/__init__.py").unlink()
        self.assertEqual(self.start_app(), "0.14.0")

    def test_explicit_restart_uses_new_release_through_the_existing_entry_point(self):
        self.install(fixture("0.14.0", "2"))
        pointer = self.store / "selection.json"
        pending = self.store / "ready-for-restart"
        pointer.replace(pending)
        code = ("from pathlib import Path\n"
                f"def main():\n Path({str(pending)!r}).replace(Path({str(pointer)!r}))\n"
                f" return {boot.RESTART}\n")
        (self.root / "swotflow_lite/app.py").write_text(code)
        self.assertEqual(self.start_app(), "0.14.0")

    def test_only_stable_versions_and_one_installer_and_no_downgrade(self):
        with patch.object(update, "metadata", return_value={"tag_name": "v99.0.0", "prerelease": True, "draft": False}):
            with self.assertRaises(ValueError):
                update.latest_release()
        self.store.mkdir(parents=True)
        with _operation_lock(self.store / "installer.lock", "busy"), self.assertRaises(RuntimeError):
            self.install(fixture("0.14.0", "2"))
        self.install(fixture("0.14.0", "2"))
        (self.root / "swotflow_lite/__init__.py").write_text('__version__ = "0.15.0"\n')
        self.assertIsNone(boot.active_slot(self.root, self.store, boot.read_selection(self.store)["selected"]))

    def test_release_builder_preserves_git_blob_bytes_on_a_crlf_checkout(self):
        from tools.build_update_installer import source_archive
        repo = self.root / "release packaging"
        repo.mkdir()
        canonical = b"line one\nline two\n"
        sha = hashlib.sha1(f"blob {len(canonical)}\0".encode() + canonical).hexdigest()
        (repo / "launcher.cmd").write_bytes(canonical.replace(b"\n", b"\r\n"))
        row = dict(path="launcher.cmd", size=len(canonical), sha=sha, mode="100644", type="blob")
        record = f"{sha} blob {len(canonical)}\n".encode() + canonical + b"\n"
        with patch("tools.build_update_installer.subprocess.check_output", return_value=record) as git:
            archive = source_archive(repo, "release/", [row])
        git.assert_called_once_with(["git", "cat-file", "--batch"], cwd=repo, input=(sha + "\n").encode())
        with ZipFile(io.BytesIO(archive)) as bundle:
            self.assertEqual(bundle.read("release/launcher.cmd"), canonical)

    def test_busy_session_never_queries_github_or_requests_stop(self):
        app = LiteApp.__new__(LiteApp)
        app.busy = True
        with patch.object(update, "latest_release") as check:
            app.check_for_updates()
            check.assert_not_called()

    def test_if_dependencies_change_only_the_candidates_environment_is_used(self):
        app = self.root / "candidate/app"
        app.mkdir(parents=True)
        base = Path(sys.executable)
        rel = fixture("0.14.0", "2")[0]
        with patch.object(update, "run_command", side_effect=[1, 0, 0, 0, 0]) as run:
            update.check_runtime(app, base, rel, lambda _: None)
        calls = [call.args[0] for call in run.call_args_list]
        isolated = boot.environment_python(app.parent / "env")
        self.assertEqual(calls[1], [base, "-m", "venv", app.parent / "env"])
        self.assertTrue(all(call[0] == isolated for call in calls[2:]))
        with patch.object(update, "run_command", side_effect=[1, 0, 1]), self.assertRaisesRegex(ValueError, "packages"):
            update.check_runtime(app, base, rel, lambda _: None)

    def test_legacy_button_can_be_bootstrapped_without_replacing_app_or_project(self):
        (self.root / "Start_SWOTFlow_Lite.cmd").write_text("test launcher")
        boot.environment_python(self.root / ".venv").parent.mkdir(parents=True)
        boot.environment_python(self.root / ".venv").touch()
        entry = self.root / "swotflow_lite/__main__.py"
        body = enable.OLD_MAIN.split("\n", 1)[1]
        for path, header in enable.ENTRY_HEADERS.items():
            (self.root / path).write_text(header + "\n" + body)
        (self.root / "swotflow_lite/update_boot.py").unlink()
        rel, listing, content, _ = fixture("0.14.0", "2")
        buf = io.BytesIO()
        with ZipFile(buf, "w") as z:
            z.writestr("launcher-main.py", (MODULES / "swotflow_lite/__main__.py").read_bytes())
            z.write(MODULES / "swotflow_lite/update_boot.py", "swotflow_lite/update_boot.py")
            z.writestr("release.json", json.dumps(dict(listing, version=rel.version, commit=rel.commit, tree_sha=rel.tree)))
            z.writestr("release.zip", content)
        with ZipFile(buf) as z, patch.object(update, "check_runtime"):
            enable.enable(self.root, z, lambda _: None)
            self.assertEqual(self.start_app(), "0.14.0")
            for args in (["swotflow_gui.py"], ["-m", "swotflow"]):
                result = subprocess.check_output([sys.executable, "-B", *args, "--version"], cwd=self.root, text=True)
                self.assertEqual(result.strip(), "0.14.0")
            enable.enable(self.root, z, lambda _: None)
            entry.write_text("# local edit\n")
            with self.assertRaisesRegex(ValueError, "local edits"):
                enable.enable(self.root, z, lambda _: None)
            self.assertEqual(entry.read_text(), "# local edit\n")
        self.assertEqual((self.project / "swotflow.sqlite3").read_bytes(), b"statistics")
