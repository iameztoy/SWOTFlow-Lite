"""Platform boundaries only. The Mac also runs the shared Lite workflow tests."""
from contextlib import contextmanager
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from uuid import uuid4

import yaml

from swotflow.core import gdal, macos_keychain, power
from swotflow.earthengine.cloud import auth, secrets
from swotflow_lite import app_update, portable, project, settings_ui, update_boot
from swotflow_lite.earthdata_credentials import CredentialFile, Login


class MacBoundaries(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(project, "defaults_path", return_value=self.home / "missing.json"))

    def test_native_gdal_layout_and_environment(self):
        root = self.home / "app folder" / ".conda" / "swot_gdal"
        for sub in ("share/gdal", "share/proj", "lib/gdalplugins"):
            (root / sub).mkdir(parents=True)
        env = gdal.build_gdal_runtime_env(root / "bin/python3.11", {"PATH": "rest", "PROJ_DATA": "unrelated"})
        self.assertEqual(env["CONDA_PREFIX"], str(root))
        self.assertEqual(env["PATH"], str(root / "bin") + os.pathsep + "rest")
        self.assertEqual(env["GDAL_DATA"], str(root / "share/gdal"))
        self.assertEqual(env["PROJ_LIB"], str(root / "share/proj"))
        self.assertEqual(env["PROJ_DATA"], env["PROJ_LIB"])
        self.assertEqual(env["GDAL_DRIVER_PATH"], str(root / "lib/gdalplugins"))

    def test_cross_platform_checkpoint_and_settings_choose_local_gdal(self):
        # Exercise the actual checkpoint restoration code using the other OS's paths.
        foreign = PurePosixPath("/Users/example/Water survey") if os.name == "nt" else PureWindowsPath("D:/Water survey")
        exe = str(foreign.parent / ("bin/python" if os.name == "nt" else "python.exe"))
        stage = self.home / "stage"
        target = self.home / "new location"
        app = project.create(stage, "Transfer")
        doc = yaml.safe_load(app.project_file.read_text(encoding="utf-8"))

        def to_foreign(value):
            if isinstance(value, dict):
                return {k: to_foreign(v) for k, v in value.items()}
            if isinstance(value, list):
                return [to_foreign(v) for v in value]
            if isinstance(value, str) and value.startswith(str(stage)):
                return str(foreign.joinpath(*Path(value).relative_to(stage).parts))
            return value

        doc = to_foreign(doc)
        doc["config"]["gdal"]["python"] = exe
        app.project_file.write_text(yaml.safe_dump(doc), encoding="utf-8")
        history = stage / "00_logs/lite_plan.json"
        history.write_text(json.dumps({"local": str(foreign / "03_mosaics" / "sample.tif"),
                                       "asset": "projects/example/assets/a/image", "files": ["expected.nc"]}))
        manifest = {"root": str(foreign), "files": ["project.yaml", "00_logs/lite_plan.json"]}
        restored = portable._restore_paths(stage, target, manifest, sys.executable, lambda _: None)
        self.assertEqual(restored["config"]["gdal"]["python"], sys.executable)
        self.assertEqual(restored["project"]["root"], str(target))
        self.assertEqual(json.loads(history.read_text()), {
            "local": str(target / "03_mosaics" / "sample.tif"), "asset": "projects/example/assets/a/image",
            "files": ["expected.nc"]})
        with mock.patch.object(portable, "local_gdal", return_value=sys.executable):
            self.assertEqual(settings_ui._suggest_gdal(exe), sys.executable)
            if os.name != "nt":
                self.assertEqual(settings_ui._suggest_gdal(r".conda\swot_gdal\python.exe"), sys.executable)
            self.assertEqual(settings_ui._suggest_gdal(str(self.home / "bin/python")), str(self.home / "bin/python"))

    def test_mac_update_checks_the_additional_requirements_only_on_mac(self):
        calls = []
        def run(args, *_):
            calls.append(args)
            return int(len(calls) == 1)
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(app_update, "run_command", run):
            app_update.check_runtime(self.home, Path(sys.executable), mock.Mock(version="fixture"), lambda _: None)
        self.assertIn("macos/requirements.txt", calls[0][-1])
        self.assertIn(self.home / "macos/requirements.txt", calls[2])
        self.assertIn(self.home / "requirements.txt", calls[2])

    def test_stop_releases_only_the_job_sleep_assertion(self):
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(subprocess, "Popen") as popen:
            helper = popen.return_value.__enter__.return_value
            helper.poll.return_value = None
            with self.assertRaisesRegex(ValueError, "interrupted"):
                with power.macos_activity():
                    helper.terminate.assert_not_called()
                    raise ValueError("interrupted")
            self.assertEqual(popen.call_args.args[0], ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
            helper.terminate.assert_called_once()
            helper.wait.assert_called_once()

    @contextmanager
    def user_directory(self):
        with mock.patch.object(Path, "home", return_value=self.home), \
             mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.home)}), \
             mock.patch.object(sys, "platform", "darwin"):
            yield

    def test_keychain_roundtrip_and_refusal_do_not_expose_secrets(self):
        from cryptography.fernet import Fernet  # load native modules before simulating macOS
        store = mock.Mock()
        values = {}
        store.get_password.side_effect = lambda service, name: values.get((service, name))
        store.set_password.side_effect = lambda service, name, key: values.update({(service, name): key})
        login = Login("sample", "private-nasa-example")
        with self.user_directory(), mock.patch.object(macos_keychain, "_keyring", return_value=store):
            private = CredentialFile()
            self.assertFalse(private.exists())
            private.save(login)
            self.assertEqual(CredentialFile().read(), login)
            self.assertNotIn(login.password.encode(), private.location().read_bytes())
            auth._save_token("sample-project", "private-refresh-example")
            saved = auth._credential_path("sample-project").read_bytes()
            self.assertNotIn(b"private-refresh-example", saved)
            self.assertEqual(secrets.protect(saved, True), b"private-refresh-example")
            sessions = secrets.SessionSecrets("sample")
            sessions.save("a", "private-upload-url")
            self.assertNotIn(b"private-upload-url", sessions.path("a").read_bytes())
            self.assertEqual(sessions.load("a"), "private-upload-url")
            store.set_password.assert_called_once()
            with self.assertRaises(OSError):
                secrets.protect(saved[:-4], True)
            values.clear()
            with self.assertRaises(RuntimeError):
                private.read()
            store.set_password.assert_called_once()
            store.get_password.side_effect = PermissionError("private-error")
            with self.assertRaises(OSError) as exc:
                auth._save_token("sample-project", "other")
            self.assertNotIn("private-error", str(exc.exception))
            self.assertEqual(auth._credential_path("sample-project").read_bytes(), saved)
            private.forget()
            self.assertFalse(private.exists())

    @unittest.skipUnless(sys.platform == "darwin" and os.environ.get("GITHUB_ACTIONS") == "true",
                         "Only the temporary GitHub macOS runner may create this test Keychain item")
    def test_real_native_keychain_isolated_item(self):
        with mock.patch.object(macos_keychain, "_SERVICE", "SWOTFlow-CI-" + uuid4().hex), self.user_directory():
            backend = macos_keychain._keyring()
            try:
                vault = CredentialFile()
                vault.save(Login("synthetic", "offline-example"))
                self.assertEqual(CredentialFile().read(), Login("synthetic", "offline-example"))
                vault.forget()
            finally:
                if backend.get_password(macos_keychain._SERVICE, macos_keychain._ACCOUNT):
                    backend.delete_password(macos_keychain._SERVICE, macos_keychain._ACCOUNT)

    @unittest.skipUnless(sys.platform == "darwin", "Requires the native app and GDAL installation")
    def test_aqua_quit_and_small_trackpad_events(self):
        import tkinter as tk
        from types import SimpleNamespace
        from swotflow_lite.app import LiteApp, _mac_scroll
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        app = LiteApp(root, auto_statistics=False)
        self.assertEqual(root.tk.call("tk", "windowingsystem"), "aqua")
        form = app.tabs["Process"]
        with mock.patch.object(form.master, "yview_scroll") as scroll:
            _mac_scroll(SimpleNamespace(widget=form, delta=1))
            scroll.assert_called_once_with(-1, "units")
        app.busy = True
        with mock.patch("swotflow_lite.app.messagebox.askyesno", return_value=False) as confirm:
            root.tk.call("tk::mac::Quit")
            confirm.assert_called_once()
            self.assertFalse(app.stop.is_set())
        for token in root.tk.call("after", "info"):
            root.after_cancel(token)

    @unittest.skipUnless(sys.platform == "darwin", "Requires the native app and GDAL installation")
    def test_new_mac_project_uses_the_installed_runtime_across_updates(self):
        alias = self.home / "alias"
        alias.symlink_to(self.home, target_is_directory=True)
        job = project.create(alias / "project", "Fresh Mac")
        self.assertEqual(project.open_project(alias / "project").root, self.home / "project")
        self.assertEqual(project.open_project(self.home / "project").root, job.root)
        exe = Path(job.config["gdal"]["python"])
        self.assertEqual(exe, update_boot.installation_root() / gdal.DEFAULT_GDAL_PYTHON)
        check = gdal.check_gdal_runtime(exe)
        self.assertTrue(check.ok, check.stderr)
        self.assertEqual(subprocess.call([sys.executable, "-E", "-c", app_update._REQUIREMENTS_CHECK],
                                         cwd=update_boot.installation_root()), 0)
        with power.macos_activity():
            self.assertTrue(exe.is_file())
