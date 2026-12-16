"""Lite settings and GUI entry points preserve project data across operations."""
import gc
from copy import deepcopy
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest import mock

from swotflow_lite import project as model
from swotflow_lite.app import LiteApp


class LiteAppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name).resolve()
        with mock.patch.object(model, 'defaults_path', return_value=self.folder/'absent.json'):
            self.project = model.create(self.folder/'data', 'Test Lite')
        self.root = tk.Tk(); self.root.withdraw()
        self.app = LiteApp(self.root,auto_statistics=False)
        self.app.apply(self.project)
        self.addCleanup(self.dispose)

    def dispose(self):
        for timer in self.root.tk.call('after', 'info'):
            self.root.after_cancel(timer)
        self.root.update_idletasks()
        self.root.destroy()
        self.app=None; self.root=None
        gc.collect()

    def test_unattended_recovery_is_opt_in_and_does_not_change_science(self):
        from swotflow_lite.planner import science_identity
        before = science_identity(self.project.config)
        self.assertFalse(self.app.unattended_recovery.get())
        self.app.unattended_recovery.set(True)
        self.assertTrue(self.app.save())
        self.app.apply(model.open_project(self.project.root))
        self.assertTrue(self.app.unattended_recovery.get())
        self.assertEqual(science_identity(self.app.project.config), before)

    def test_accidental_close_does_not_interrupt_work_without_confirmation(self):
        self.app.busy = True
        with mock.patch("swotflow_lite.app.messagebox.askyesno", side_effect=[False, True]) as confirm:
            self.app.close()
            self.assertEqual(confirm.call_args.kwargs["default"], "no")
            self.assertFalse(self.app.stop.is_set())
            self.app.close()
            self.assertTrue(self.app.stop.is_set())
            self.app.close()
            self.assertEqual(confirm.call_count, 2)

    def test_google_consent_retry_guidance_for_stop_decline_and_timeout(self):
        from swotflow.earthengine.cloud import auth
        messages = []
        def run(label, task, **opts):
            messages.append(task(self.project))
        with mock.patch.object(self.app, "launch", side_effect=run), \
             mock.patch.object(auth, "_credential_path") as path, \
             mock.patch.object(auth, "sign_in", side_effect=[False, auth.SignInCancelled("Cancelled."),
                                                            auth.SignInCancelled("Timeout."), True]):
            path.return_value.is_file.return_value = True
            self.app.google_sign_in()
            self.app.google_sign_in()
            path.return_value.is_file.return_value = False
            self.app.google_sign_in()
            self.app.google_sign_in()
        self.assertIn("Check Cloud access", messages[0])
        self.assertIn("Start / Resume", messages[1])
        self.assertIn("Sign in with Google again", messages[2])
        self.assertIn("saved on this computer", messages[3])

    def test_nasa_dialog_masks_password_and_remember_is_opt_in(self):
        from swotflow_lite import earthdata_ui as ui
        dialog = ui.SignInDialog.__new__(ui.SignInDialog)
        tk.Toplevel.__init__(dialog, self.root)
        dialog.withdraw()
        try:
            with mock.patch.object(ui.session.credentials, "exists", return_value=False):
                dialog.body(dialog)
            self.assertFalse(dialog.remember.get())
            self.assertTrue(dialog.password.cget("show"))
            dialog.user.insert(0, "test-user")
            dialog.password.insert(0, "dummy-password")
            self.assertTrue(dialog.validate())
            dialog.apply()
            action, login, remember = dialog.result
            self.assertEqual((action, login.username, remember), ("sign_in", "test-user", False))
            self.assertNotIn("dummy-password", repr(dialog.result))
        finally:
            dialog.destroy()

    def test_nasa_sign_in_can_be_corrected_during_a_run_without_modifying_project(self):
        from swotflow_lite import earthdata_ui as ui
        config = self.project.root / "project.yaml"
        original = config.read_bytes()
        self.app.busy = True
        login = ui.Login("test-user", "dummy-password")
        with mock.patch.object(ui, "SignInDialog") as dialog, mock.patch.object(ui.session, "sign_in") as sign_in:
            dialog.return_value.result = ("sign_in", login, False)
            self.app.nasa_button.invoke()
            kind, (finish, result) = self.app.events.get(timeout=5)
            self.assertEqual(kind, "ui_result")
            finish(result)
            sign_in.assert_called_once_with(login, False)
        self.assertTrue(self.app.busy)
        self.assertFalse(self.app.stop.is_set())
        self.assertEqual(config.read_bytes(), original)
        self.assertNotIn(login.password, str(result))
        self.assertFalse(self.app.nasa_button.instate(["disabled"]))

    def test_update_button_installs_only_after_confirmation_and_can_restart_later(self):
        from swotflow_lite import app_update, update_boot
        from swotflow_lite.update_ui import UpdateDialog

        def finish(dialog, event, task):
            dialog.events.put((event, task()))
            dialog.drain()

        button = next(b for b in self.app.buttons if b.cget("text") == "Check for updates…")
        proof = self.project.root / "project.yaml"
        saved = proof.read_bytes()
        release = app_update.Release("99.0.0", "a" * 40, "b" * 40)
        with mock.patch.object(UpdateDialog, "work", finish), \
             mock.patch.object(update_boot, "update_store", return_value=self.folder / "empty"), \
             mock.patch.object(app_update, "latest_release", return_value=release), \
             mock.patch.object(app_update, "install", return_value=True) as install:
            button.invoke()
            dialog = self.app.update_dialog
            install.assert_not_called()
            self.assertEqual(dialog.action.cget("text"), "Install v99.0.0")
            dialog.action.invoke()
            install.assert_called_once()
            self.assertEqual(dialog.action.cget("text"), "Restart Lite")
            self.app.stats_busy = True
            dialog.action.invoke()
            self.assertFalse(self.app.restart_for_update)
            self.app.stats_busy = False
            dialog.close_button.invoke()
            self.assertIsNone(self.app.update_dialog)
            self.assertEqual(proof.read_bytes(), saved)
            self.assertFalse(self.app.stop.is_set())

    def test_export_controls_request_the_selected_boundary_and_preview_after_worker_exits(self):
        controls = self.app.transfer
        self.app.busy = True
        for choice in (None, True, False):
            with self.subTest(choice=choice):
                self.app.stop.clear()
                controls.refresh("Processing")
                with mock.patch("swotflow_lite.portable_ui.messagebox.askyesnocancel", return_value=choice):
                    controls.export.invoke()
                self.assertEqual(self.app.stop.after_batch.is_set(), choice is True)
                self.assertEqual(self.app.stop.is_set(), choice is False)
                self.assertEqual(controls.queued, choice is not None)
                with mock.patch.object(self.root, "after_idle") as preview:
                    controls.finished()
                    self.assertEqual(preview.call_count, int(choice is not None))
        self.app.busy = False

    def test_browser_signin_updates_only_after_success_and_survives_reopen(self):
        from swotflow_lite.planner import science_identity
        from swotflow_lite import runner
        import yaml
        history = self.project.root / "00_logs" / "existing-proof.json"
        history.write_bytes(b"existing proof")
        self.app.vars["cloud_project"].set("example-project")
        self.app.vars["bucket"].set("bucket-example")
        self.app.vars["destination"].set("projects/example-project/assets/collection")
        self.assertTrue(self.app.save())
        before = science_identity(self.project.config)
        def inline(label, task, **options):
            self.assertTrue(self.app.save())
            return task(deepcopy(self.project))
        with mock.patch.object(self.app, "launch", side_effect=inline), \
             mock.patch("swotflow.earthengine.cloud.auth.sign_in", return_value=False) as signin:
            self.app.google_sign_in()
            self.assertEqual(self.project.config["cloud_upload"]["auth_mode"], "browser")
            signin.return_value = True
            self.app.google_sign_in()
        self.app.drain()
        self.assertNotIn("google_auth", self.app.vars)
        restored = model.open_project(self.project.root)
        self.assertEqual(restored.config["cloud_upload"]["auth_mode"], "browser")
        worker_config = yaml.safe_load(runner.cloud_config_path(restored).read_text(encoding="utf-8"))
        self.assertEqual(worker_config["cloud_upload"]["auth_mode"], "browser")
        self.assertEqual(science_identity(restored.config), before)
        self.assertEqual(history.read_bytes(), b"existing proof")

    def test_open_legacy_project_uses_browser_and_preserves_saved_work(self):
        from swotflow_lite.planner import science_identity
        from swotflow.project.model import save_project
        from swotflow_lite import runner
        import yaml
        before = science_identity(self.project.config)
        for previous in ("adc", "service_account"):
            with self.subTest(previous=previous):
                self.project.config["cloud_upload"]["auth_mode"] = previous
                save_project(self.project)
                original = self.project.project_file.read_bytes()
                reopened = model.open_project(self.project.root)
                self.assertEqual(reopened.config["cloud_upload"]["auth_mode"], "browser")
                self.assertEqual(self.project.project_file.read_bytes(), original)
                self.app.apply(reopened)
                self.assertTrue(self.app.save())
                self.assertEqual(science_identity(reopened.config), before)
                worker = yaml.safe_load(runner.cloud_config_path(reopened).read_text(encoding="utf-8"))
                self.assertEqual(worker["cloud_upload"]["auth_mode"], "browser")

    def test_cloud_access_check_only_reads_bucket_and_collection(self):
        self.project.config["cloud_upload"].update(project="example-project", bucket="bucket-example", auth_mode="browser")
        self.project.config["destination_parent"] = "projects/example-project/assets/collection"
        with mock.patch.object(self.app, "launch", side_effect=lambda label, task, **kw: task(self.project)), \
             mock.patch("swotflow.earthengine.cloud.transport.GoogleTransport") as transport:
            transport.return_value.asset.return_value = {"type": "IMAGE_COLLECTION"}
            self.app.check_cloud_access()
            self.assertEqual(transport.call_args.args[0].auth_mode, "browser")
            self.assertEqual(transport.return_value.method_calls, [
                mock.call.bucket_info(), mock.call.asset(self.project.config["destination_parent"]), mock.call.http.close()])

    def test_planned_project_saves_orbit_types_but_protects_recorded_destination(self):
        from swotflow_lite.planner import science_identity
        from swotflow_lite.runner import cloud_config_path
        from swotflow.earthengine.cloud.config import CloudConfig
        import yaml
        self.app.vars["destination"].set("projects/example/assets/original")
        self.assertTrue(self.app.save())
        before = science_identity(self.project.config)
        path = self.project.root / "00_logs" / "lite_plan.json"
        model.write_json(path, {"science": before, "batches": []})
        saved = path.read_bytes()
        self.assertFalse(self.app.numeric_orbit_ids.get())
        self.app.numeric_orbit_ids.set(True)
        self.assertTrue(self.app.save())
        reopened = model.open_project(self.project.root)
        self.app.apply(reopened)
        self.assertTrue(self.app.numeric_orbit_ids.get())
        settings = yaml.safe_load(cloud_config_path(reopened).read_text(encoding="utf-8"))
        self.assertTrue(CloudConfig.from_dict(settings["cloud_upload"]).numeric_orbit_ids)
        self.assertEqual(science_identity(reopened.config), before)
        self.app.vars["destination"].set("projects/example/assets/new")
        with mock.patch("swotflow_lite.app.messagebox.showerror") as warning:
            self.assertFalse(self.app.save())
        self.assertIn("separate Lite project", warning.call_args.args[1])
        self.assertEqual(model.open_project(self.project.root).config["destination_parent"], "projects/example/assets/original")
        self.assertEqual(path.read_bytes(), saved)

    def test_compression_is_shared_and_does_not_change_plan_science_or_history(self):
        from swotflow_lite.planner import science_identity
        from swotflow.processing.encoding import COMPRESSION_LABEL_BY_VALUE
        before=science_identity(self.project.config)
        evidence=self.project.root/'00_logs'/'retained.json';evidence.write_text('{"unchanged":true}')
        self.assertEqual(self.project.config['mosaic']['compression'],'zstd')
        for codec in ('none','deflate','zstd'):
            self.app.vars['compression'].set(COMPRESSION_LABEL_BY_VALUE[codec])
            self.assertEqual(self.app.compression_combo.get(),COMPRESSION_LABEL_BY_VALUE[codec])
            self.assertTrue(self.app.save())
            restored=model.open_project(self.project.root)
            self.assertEqual(restored.config['mosaic']['compression'],codec)
            self.assertEqual(science_identity(restored.config),before)
            self.assertEqual(evidence.read_text(),'{"unchanged":true}')
        del self.project.config['mosaic']['compression']
        self.app.apply(self.project)
        self.assertEqual(self.app.vars['compression'].get(),COMPRESSION_LABEL_BY_VALUE['none'])

    def test_saved_worker_and_route_choices_preserve_paths_and_metadata(self):
        original = deepcopy(self.project.config)
        self.app.mode.set('automatic')
        self.app.vars['transfers'].set('8')
        self.app.vars['download_threads'].set('20')
        self.app.vars['tiles'].set('UTM35L, UTM36L')
        self.app.vars['start'].set('2023-07-01'); self.app.vars['end'].set('2026-09-30')
        self.app.mosaic_cleanup.set(False)
        self.assertTrue(self.app.save())
        restored = model.open_project(self.project.root)
        self.assertEqual(restored.config['cloud_upload']['concurrent_uploads'], 8)
        self.assertEqual(restored.config['download']['threads'], 20)
        self.assertEqual(restored.config['lite']['mode'], 'automatic')
        self.assertFalse(restored.config['lite']['cleanup_mosaics'])
        for section in ('processing', 'metadata', 'artifacts'):
            self.assertEqual(restored.config[section], original[section])
        self.assertEqual(restored.config['download']['manifest_csv'], original['download']['manifest_csv'])
        self.assertEqual(restored.config['upload']['completion_mode'], 'wait_for_ee')

    def test_operation_uses_frozen_settings_and_blocks_overlapping_launch(self):
        saved = []
        with mock.patch('swotflow_lite.app.threading.Thread') as thread, \
             mock.patch.object(self.app, 'show_stats'):
            self.app.launch('Test', lambda p: saved.append(p.config['lite']['mode']), save=False)
            task = thread.call_args.kwargs['target']
            self.project.config['lite']['mode'] = 'automatic'
            self.app.launch('Second', lambda p: None, save=False)
            self.assertEqual(thread.call_count, 1)
            task()
        self.assertEqual(saved, ['prepare'])
        self.assertTrue(self.app.busy)
        self.app.drain()
        self.assertFalse(self.app.busy)

    def test_catalogue_autostart_uses_one_worker_and_the_selected_route(self):
        prepared = {"batches": [{"id": "example"}]}
        for route in ("prepare", "automatic"):
            with self.subTest(route=route):
                self.app.mode.set(route)
                self.app.vars["cloud_project"].set("sample-project")
                self.app.start_after_plan.set(True)
                with (mock.patch("swotflow_lite.app.planner.build_plan", return_value=prepared) as plan,
                     mock.patch("swotflow_lite.app.runner.run") as resume,
                     mock.patch("swotflow_lite.app.threading.Thread") as thread):
                    self.app.catalogue_plan()
                    self.app.catalogue_plan()
                    thread.assert_called_once()
                    self.app.mode.set("automatic" if route == "prepare" else "prepare")
                    thread.call_args.kwargs["target"]()
                    planned_project = plan.call_args.args[0]
                    self.assertEqual(planned_project.config["lite"]["mode"], route)
                    resume.assert_called_once_with(planned_project, self.app.stop, self.app.emit, on_progress=self.app.report_progress)
                    self.assertIs(resume.call_args.args[0], planned_project)
                    self.app.drain()
                restored = model.open_project(self.project.root)
                self.app.apply(restored)
                self.assertTrue(self.app.start_after_plan.get())

    def test_plan_only_cancellation_empty_and_failed_catalogue_do_not_start(self):
        del self.project.config["lite"]["start_after_plan"]
        self.app.apply(self.project)
        self.assertFalse(self.app.start_after_plan.get())
        for reason in ("plan only", "stop", "empty", "error"):
            with self.subTest(reason=reason):
                self.app.start_after_plan.set(reason != "plan only")
                with (mock.patch("swotflow_lite.app.planner.build_plan") as plan,
                     mock.patch("swotflow_lite.app.runner.run") as resume,
                     mock.patch("swotflow_lite.app.threading.Thread") as thread,
                     mock.patch("swotflow_lite.app.messagebox.showerror") as showerror):
                    plan.return_value = {"batches": [] if reason == "empty" else [{"id": "example"}]}
                    if reason == "error":
                        plan.side_effect = ValueError("Incomplete NASA scan")
                    self.app.catalogue_plan()
                    if reason == "stop":
                        self.app.stop.set()
                    thread.call_args.kwargs["target"]()
                    self.app.drain()
                    plan.assert_called_once()
                    resume.assert_not_called()
                    self.assertEqual(showerror.call_count, int(reason == "error"))
                    self.assertFalse(self.app.busy)

    def test_invalid_number_cannot_partially_save_project(self):
        before = (self.project.root/'project.yaml').read_bytes()
        self.app.vars['transfers'].set('not a number')
        with mock.patch('swotflow_lite.app.messagebox.showerror'):
            self.assertFalse(self.app.save())
        self.assertEqual((self.project.root/'project.yaml').read_bytes(), before)

    def test_overlap_and_worker_settings_roundtrip_without_science_changes(self):
        from swotflow_lite.planner import science_identity
        before=science_identity(self.project.config)
        self.app.mode.set('automatic');self.app.overlap_ee.set(True)
        for key,value in {'max_pending_batches':'2','transfers':'16','download_threads':'30',
                          'extract_workers':'4','mosaic_workers':'4'}.items():
            self.app.vars[key].set(value)
        self.assertTrue(self.app.save())
        restored=model.open_project(self.project.root)
        self.assertEqual(science_identity(restored.config),before)
        self.assertEqual(restored.config['upload']['completion_mode'],'submit_and_continue')
        self.assertEqual(restored.config['cloud_upload']['concurrent_uploads'],16)
        self.app.apply(restored)
        self.assertTrue(self.app.overlap_ee.get())
        self.assertEqual(self.app.vars['max_pending_batches'].get(),'2')
        self.app.mode.set('prepare');self.assertTrue(self.app.save())
        self.assertEqual(self.app.project.config['upload']['completion_mode'],'wait_for_ee')

    def test_continents_manual_and_map_selection_save_same_scope_without_history_changes(self):
        original = deepcopy(self.project.config)
        evidence = self.project.root/'00_logs'/'retained_history.json'
        evidence.write_text('{"existing":true}')
        self.app.vars['tiles'].set('UTM56H')
        self.app.select_continents(['Africa','Europe'])
        selected = self.app.vars['tiles'].get().split(', ')
        self.assertIn('UTM56H', selected)
        selected.remove('UTM35L'); self.app.set_tiles(selected)
        self.assertTrue(self.app.save())
        restored = model.open_project(self.project.root)
        self.assertEqual(restored.config['download']['utm_tiles'],selected)
        self.assertEqual(evidence.read_text(),'{"existing":true}')
        for section in ('artifacts','processing','metadata','lite','cloud_upload'):
            self.assertEqual(restored.config[section],original[section])
        self.assertNotIn('UTM35L',restored.config['download']['utm_tiles'])

    def test_selection_actions_do_not_mutate_active_worker_scope(self):
        self.app.busy=True
        before=self.app.vars['tiles'].get()
        self.app.select_continents(['Africa']);self.app.set_tiles([])
        with mock.patch('swotflow_lite.app.TileMapDialog') as dialog:
            self.app.select_map();dialog.assert_not_called()
        self.assertEqual(self.app.vars['tiles'].get(),before)

    def test_zone_view_shares_route_settings_and_saves_window_without_cloud_changes(self):
        from swotflow_lite.grouping import HEMISPHERE, WINDOWS, LABELS
        original=deepcopy(self.project.config)
        self.assertFalse(self.app.zone_panel.winfo_manager())
        self.app.vars["tiles"].set("UTM35L, UTM35M, UTM35P")
        self.app.vars["grouping"].set(next(k for k, v in LABELS.items() if v == HEMISPHERE))
        self.assertEqual(self.app.zone_panel.winfo_manager(), "grid")
        self.assertEqual(len(self.app.zone_panel.tree.get_children()), 2)
        self.app.vars['zone_window'].set(next(k for k,v in WINDOWS.items() if v=='half_month'))
        self.app.mode.set('prepare')
        self.assertTrue(self.app.save())
        restored=model.open_project(self.project.root)
        self.assertEqual(restored.config['mosaic']['grouping_mode'],HEMISPHERE)
        self.assertEqual(restored.config['lite']['zone_batch_window'],'half_month')
        self.assertEqual(restored.config['cloud_upload'],original['cloud_upload'])
        for section in ('processing','artifacts','metadata'):
            self.assertEqual(restored.config[section],original[section])
        self.app.apply(restored)
        self.assertEqual(WINDOWS[self.app.vars['zone_window'].get()],'half_month')
        self.assertEqual([self.app.notebook.tab(t, "text") for t in self.app.notebook.tabs()],
                         ["Home", "Project", "Process", "Cloud", "Statistics"])

    def test_existing_plan_locks_grouping_and_keeps_window_setting(self):
        from swotflow_lite.grouping import EXACT, HEMISPHERE, LABELS
        model.write_json(self.project.root / "00_logs/lite_plan.json", {"batches": []})
        self.app.apply(self.project)
        self.assertTrue(self.app.grouping_combo.instate(["disabled"]))
        self.app.vars["grouping"].set(next(k for k, v in LABELS.items() if v == HEMISPHERE))
        with mock.patch("swotflow_lite.app.messagebox.showerror"):
            self.assertFalse(self.app.save())
        self.assertEqual(model.open_project(self.project.root).config["mosaic"]["grouping_mode"], EXACT)

    def test_overlap_options_follow_route_without_erasing_saved_values(self):
        self.app.mode.set("automatic")
        self.app.overlap_ee.set(True)
        self.app.vars["max_pending_batches"].set("3")
        self.assertEqual(self.app.pending_options.winfo_manager(), "grid")
        self.app.mode.set("prepare")
        self.assertFalse(self.app.pending_options.winfo_manager())
        self.assertFalse(self.app.overlap_control.winfo_manager())
        self.assertTrue(self.app.save())
        self.app.apply(model.open_project(self.project.root))
        self.app.mode.set("automatic")
        self.assertTrue(self.app.overlap_ee.get())
        self.assertEqual(self.app.vars["max_pending_batches"].get(), "3")
        self.assertEqual(self.app.pending_options.winfo_manager(), "grid")

    def test_optional_controls_round_trip_and_keep_existing_limits(self):
        controls = (self.app.adaptive_downloads, self.app.retry_groups, self.app.shared_bucket)
        self.assertFalse(any(c.get() for c in controls))
        fields = ("staging_gib", "download_threads", "transfers", "ingestions")
        before = {name: float(self.app.vars[name].get()) for name in fields}
        self.assertFalse(self.app.adaptive_control.winfo_manager())
        self.app.mode.set("automatic")
        self.app.prepare_ahead.set(True)
        self.assertEqual(self.app.adaptive_control.winfo_manager(), "grid")
        for control in controls:
            control.set(True)
        self.assertTrue(self.app.save())
        self.app.apply(model.open_project(self.project.root))
        self.assertTrue(all(c.get() for c in controls))
        self.assertEqual({name:float(self.app.vars[name].get()) for name in fields}, before)
        self.app.group_pipeline.set(False)
        self.assertFalse(self.app.adaptive_control.winfo_manager())

    def test_read_only_comparison_survives_local_refresh_and_clears_on_switch(self):
        panel = self.app.statistics_panel
        rows = [dict(asset="a", other_asset="b", match="Same sources")]
        panel.show_comparison((rows, "Explicit check"))
        panel.render({"tables":{}, "definitions":{}})
        self.assertEqual(panel.result["tables"]["collection_comparison"], rows)
        panel.clear()
        self.assertFalse(panel.result)

    def test_one_ahead_is_optional_and_round_trips_without_replanning(self):
        self.assertFalse(self.app.prepare_ahead.get())
        self.app.mode.set("automatic"); self.app.prepare_ahead.set(True)
        self.assertTrue(self.app.overlap_control.instate(["disabled"]))
        self.assertTrue(self.app.save())
        self.app.apply(model.open_project(self.project.root))
        self.assertTrue(self.app.prepare_ahead.get())
        self.assertEqual(self.project.config["upload"]["completion_mode"], "submit_and_continue")
        self.app.mode.set("prepare")
        self.assertFalse(self.app.ahead_control.winfo_manager())

    def test_hidden_invalid_overlap_edit_reuses_saved_limit(self):
        self.app.mode.set("automatic")
        self.app.overlap_ee.set(True)
        self.app.vars["max_pending_batches"].set("three")
        with mock.patch("swotflow_lite.app.messagebox.showerror"):
            self.assertFalse(self.app.save())
        self.app.mode.set("prepare")
        self.assertTrue(self.app.save())
        self.assertEqual(self.app.vars["max_pending_batches"].get(), "2")
        self.assertEqual(model.open_project(self.project.root).config["lite"]["max_pending_batches"], 2)

    def test_bucket_in_project_field_flags_error_without_launching_cloud_work(self):
        self.app.vars["bucket"].set("swot_hr100m")
        for value in ("gs://swot_hr100m", "swot_hr100m"):
            self.app.vars["cloud_project"].set(value)
            self.assertIn("bucket", self.app.cloud_hint.get())
            self.assertTrue(self.app.project_field.instate(["invalid"]))
            with mock.patch("swotflow_lite.app.threading.Thread") as thread, mock.patch(
                    "swotflow_lite.app.messagebox.showerror") as error:
                self.app.launch("Sync", lambda p: None, cloud=True)
                thread.assert_not_called()
                error.assert_called_once()
            self.assertEqual(self.app.notebook.select(), str(self.app.cloud_page))
        self.assertTrue(self.app.save())  # local-only preparation can save incomplete Cloud details
        self.app.vars["cloud_project"].set("shared-name")
        self.app.vars["bucket"].set("shared-name")
        self.assertIn("Confirm", self.app.cloud_hint.get())
        self.assertFalse(self.app.project_field.instate(["invalid"]))

    def test_opening_engine_project_without_lite_marker_is_rejected(self):
        from swotflow.project.model import save_project
        del self.project.config['lite']; save_project(self.project)
        before = (self.project.root/'project.yaml').read_bytes()
        with self.assertRaisesRegex(ValueError, 'Existing GeeUp projects remain separate'):
            model.open_project(self.project.root)
        self.assertEqual((self.project.root/'project.yaml').read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
