"""Settings templates must never transfer or overwrite a processing record."""
from copy import deepcopy
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

from swotflow.processing import download
from swotflow_lite import project as model, settings_template as templates, settings_ui as ui
from swotflow_lite.grouping import LABELS, HEMISPHERE
from swotflow_lite.statistics import snapshot as statistics
from tests import test_lite_app as gui
from tests.test_lite_grouping import name


class SettingsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        defaults = mock.patch.object(model, "defaults_path", return_value=self.root / "absent.json")
        defaults.start()
        self.addCleanup(defaults.stop)
        self.source = model.create(self.root / "old", "Old")
        self.target = self.root / "fresh"
        self.path = self.root / "project.swotsettings.json"
        self.doc = templates.snapshot(self.source, self.source.config)

    def test_only_user_controls_travel_and_project_paths_are_rebuilt(self):
        source = self.source
        source.download_history.append({"name": "private-history"})
        source.config["cloud_upload"].update(token="private-token", credentials="private-key")
        source.config["download"].update(password="private-password", start_date="2023-01-01",
                                         end_date="2026-11-30", utm_tiles=["UTM29N", "UTM29P"])
        source.config["lite"]["unattended_recovery"] = True
        source.config["gdal"]["python"] = sys.executable
        source.config["manual_plan"] = "private-plan"
        for file in ("lite_plan.json", "lite_transfer_out.json", "lite_statistics.json"):
            (source.root / "00_logs" / file).write_text("private-record")
        (source.root / "03_mosaics" / "private-data.tif").write_bytes(b"private-data")
        doc = templates.snapshot(source, source.config)
        templates.export(self.path, doc)
        self.assertNotIn("private-", self.path.read_text())
        self.assertEqual(templates.read(self.path), doc)
        self.assertEqual(set(doc["settings"]["lite"]), set(model.LITE_DEFAULTS) - {"schema_version"})
        templates.import_settings(doc, self.target)
        copy = model.open_project(self.target)
        self.assertEqual(templates.snapshot(copy, copy.config)["settings"], doc["settings"])
        self.assertFalse(copy.download_history)
        for section in ("download", "extract", "mosaic"):
            for key, path in copy.config[section].items():
                if key.endswith(("_folder", "_csv")):
                    self.assertTrue(Path(path).is_relative_to(self.target), (section, key, path))
        self.assertEqual(copy.config["cloud_upload"]["auth_mode"], "browser")
        self.assertFalse((self.target / "00_logs/lite_plan.json").exists())
        self.assertFalse(list((self.target / "03_mosaics").iterdir()))
        self.assertEqual(statistics(copy)["batches"], [])
        self.assertEqual((source.root / "00_logs/lite_plan.json").read_text(), "private-record")

    def test_reuse_unused_open_project_only(self):
        project = model.create(self.target, "Keep this title")
        self.doc["settings"]["lite"]["max_prepared_gib"] = 1200
        statistics(project)
        new = templates.import_settings(self.doc, self.target, current=project)
        self.assertEqual(new.name, "Keep this title")
        self.assertEqual(model.open_project(self.target).config["lite"]["max_prepared_gib"], 1200)
        self.assertFalse(templates.can_use_open_project(self.source, self.doc))
        for folder in (self.source.root, self.source.root / "sub", self.target):
            with self.subTest(folder=folder), self.assertRaises(ValueError):
                templates.import_settings(self.doc, folder)

    def test_refuse_plan_transfer_data_or_processing_records(self):
        for index, file in enumerate(("00_logs/lite_plan.json", "00_logs/lite_transfer_out.json",
                                      "01_raw_downloads/granule.nc", "03_mosaics/held.tif", "db")):
            root = self.target / str(index)
            project = model.create(root, "Fresh")
            before = project.project_file.read_bytes()
            if file == "db":
                db = sqlite3.connect(root / "swotflow.sqlite3")
                db.execute("UPDATE metadata SET value='1' WHERE key='revision'")
                db.commit()
                db.close()
            else:
                (root / file).write_text("held")
            with self.subTest(file=file), self.assertRaises(ValueError):
                templates.import_settings(self.doc, root, current=project)
            self.assertEqual(project.project_file.read_bytes(), before)

    def test_changed_project_or_failed_write_does_not_replace_saved_settings(self):
        project = model.create(self.target, "Fresh")
        before = project.project_file.read_bytes()
        with mock.patch("swotflow.project.checkpoint.checkpoint_text", side_effect=PermissionError()):
            with self.assertRaises(PermissionError):
                templates.import_settings(self.doc, self.target, current=project)
        self.assertEqual(before, project.project_file.read_bytes())
        project.config["download"]["threads"] += 1
        with self.assertRaisesRegex(ValueError, "changed"):
            templates.import_settings(self.doc, self.target, current=project)
        self.assertEqual(before, project.project_file.read_bytes())

    def test_invalid_or_unrelated_document_never_writes_project(self):
        for section, key, value in (("download", "utm_tiles", ["not-a-tile"]),
                                    ("download", "start_date", "2026-13-40"),
                                    ("download", "password", "unexpected"),
                                    ("mosaic", "output_folder", "../old"),
                                    ("gdal", "python", "remote.cmd"),
                                    ("lite", "min_free_gib", float("nan")),
                                    ("lite", "unattended_recovery", 1),
                                    ("cloud_upload", "concurrent_uploads", 17),
                                    ("cloud_upload", "prefix", "../prefix")):
            doc = deepcopy(self.doc)
            doc["settings"][section][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                templates.import_settings(doc, self.target)
            self.assertFalse(self.target.exists())
        for text in ('{"format": "transfer"}', '{"schema": 1,"schema": 1}', "z" * (templates.MAX_BYTES + 1)):
            self.path.write_text(text)
            with self.assertRaises(ValueError):
                templates.export(self.path, self.doc)
            self.assertEqual(self.path.read_text(), text)
        self.doc["project_folders"]["logs"] = "../old"
        with self.assertRaises(ValueError):
            templates.import_settings(self.doc, self.target)

    def test_version_d_catalogue_keeps_d0_and_prefers_d2_only_for_same_observation(self):
        self.assertEqual(self.source.config["download"]["collection_short_name"], "SWOT_L2_HR_Raster_100m_D")
        base = name(day="20261118", cycle="059")
        paths = [base.replace("PGD0", version) for version in ("PID0", "PID2")]
        paths.append(name(day="20230330", cycle="475"))
        rows = [download.DownloadGranule(str(i), n, "UTM36P", n.split("_")[-4]) for i, n in enumerate(paths)]
        result = download.apply_product_version_filter(rows, download.PRODUCT_FILTER_BEST)
        self.assertEqual([row.file_name for row in result if row.selected_for_download], paths[1:])
        self.assertEqual(result[0].preferred_file_name, paths[1])


class SettingsUITests(unittest.TestCase):
    setUp = gui.LiteAppTests.setUp
    dispose = gui.LiteAppTests.dispose

    def test_project_tab_export_preview_and_fresh_import(self):
        app = self.app
        before = self.project.project_file.read_bytes()
        path = self.folder / "choices.json"
        new = self.folder / "fresh"
        fields = dict(tiles="UTM35L, UTM35P", start="2023-01-01", end="2026-11-30", gdal=sys.executable,
                      zone_window="Calendar month", grouping=next(k for k, v in LABELS.items() if v == HEMISPHERE),
                      batch_mosaics="200", batch_source_gib="50", max_prepared_gib="1200", min_free_gib="150",
                      download_threads="16", download_batch="50", mosaic_workers="3", extract_workers="6",
                      cloud_project="test-project", bucket="example-bucket", destination="projects/test-project/assets/old",
                      prefix="staging", staging_gib="3", transfers="12", ingestions="10", manual_plan="private.csv")
        for key, value in fields.items():
            app.vars[key].set(value)
        app.mode.set("automatic")
        for flag in (app.unattended_recovery, app.prepare_ahead, app.overlap_ee, app.start_after_plan,
                     app.mosaic_cleanup, app.shared_bucket, app.adaptive_downloads):
            flag.set(True)
        with mock.patch.object(ui.filedialog, "asksaveasfilename", return_value=str(path)), \
             mock.patch.object(ui.messagebox, "showerror") as error:
            app.settings_files.export_settings()
            error.assert_not_called()
        self.assertEqual(self.project.project_file.read_bytes(), before)
        self.assertNotIn("private.csv", path.read_text())
        captured = []
        def select(dialog, *args):
            captured.append(dialog.folder)
            dialog.folder = new
            dialog.target.set(str(new))
            dialog.collection.set("projects/test-project/assets/new")
            dialog.start.set(False)
            dialog.ok()
            if dialog.winfo_exists():
                dialog.cancel()
        with mock.patch.object(model, "defaults_path", return_value=self.folder / "absent.json"), \
             mock.patch.object(ui.ImportPreview, "wait_window", select), \
             mock.patch.object(ui.filedialog, "askopenfilename", return_value=str(path)), \
             mock.patch.object(ui.messagebox, "showerror") as error, mock.patch.object(app, "launch") as launch:
            app.settings_files.import_settings()
            error.assert_not_called()
            launch.assert_not_called()
        self.assertEqual(captured, [None])
        self.assertEqual(app.project.root, new)
        self.assertEqual(app.vars["manual_plan"].get(), "")
        self.assertFalse(app.start_after_plan.get())
        expected = templates.read(path)["settings"]
        expected["destination_parent"] = "projects/test-project/assets/new"
        expected["lite"]["start_after_plan"] = False
        self.assertEqual(templates.snapshot(app.project, app.settings_from_controls())["settings"], expected)
        self.assertEqual(self.project.project_file.read_bytes(), before)

    def test_busy_or_cancelled_import_preserves_source(self):
        app = self.app
        with mock.patch.object(ui.filedialog, "askopenfilename", return_value="") as choose:
            app.busy = True
            app.settings_files.import_settings()
            choose.assert_not_called()
            app.busy = False
            app.settings_files.import_settings()
            choose.assert_called_once()
            self.assertIs(app.project, self.project)

    def test_planned_project_exports_new_collection_without_retargeting_resume(self):
        source = self.project
        plan = source.root / "00_logs/lite_plan.json"
        plan.write_text('{"science": {}}')
        before = source.project_file.read_bytes()
        path = self.folder / "preset.json"
        dest = "projects/test-project/assets/new-collection"
        self.app.vars["destination"].set(dest)
        with mock.patch.object(ui.filedialog, "asksaveasfilename", return_value=str(path)), \
             mock.patch.object(ui.messagebox, "showerror") as error:
            self.app.settings_files.export_settings()
            error.assert_not_called()
            self.assertEqual(templates.read(path)["settings"]["destination_parent"], dest)
            self.assertFalse(self.app.save())
            error.assert_called_once()
        self.assertEqual(source.project_file.read_bytes(), before)
        self.assertEqual(plan.read_text(), '{"science": {}}')
