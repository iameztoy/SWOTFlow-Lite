"""Checkpoint and concurrency tests. Remote endpoints run in memory."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
from types import SimpleNamespace
import threading
import unittest
from unittest import mock

from swotflow.project.lock import automation_lock, automation_session
from swotflow.earthengine.cloud.reconnect import current_reconnect
from swotflow_lite import lookahead, overlap, runner
from swotflow_lite.grouping import EXACT, HEMISPHERE
from swotflow_lite.project import LITE_DEFAULTS
from tests import test_lite_review as fixtures
from tests import test_cloud_parallel as cloud_fixtures


class SchedulerTests(unittest.TestCase):
    setUp = fixtures.LiteReviewTests.setUp
    batch = fixtures.LiteReviewTests.batch
    save_plan = fixtures.LiteReviewTests.save_plan

    def exercise(self, grouping, interrupt=False, early=False, transfer=False):
        self.config["mosaic"]["grouping_mode"] = grouping
        self.config["lite"].update(mode="automatic", prepare_one_ahead=True, download_during_cleanup=early,
                                   cleanup_intermediates=True)
        batches = [self.batch(day=f"2023-09-{i}", filename=fixtures.name(day=f"202309{i}")) for i in [20, 21, 22]]
        self.save_plan(batches)
        stop, cloud_started, next_prepared = (threading.Event() for _ in range(3))
        if transfer:
            from swotflow_lite.handoff import TransferStop
            stop = TransferStop()
        prepared, published, rows = [], [], []
        first, second, third = [b["id"] for b in batches]

        ahead_started, adopted = [], []
        def start_early(project, current, upcoming, folder, stop_event, progress):
            ahead_started.append((current["id"], upcoming["id"]))
            return SimpleNamespace(batch_id=upcoming["id"], foreground=threading.Event(),
                                   future=SimpleNamespace(done=lambda: True), close=lambda: None)

        def prepare(project, batch, folder, automatic, stop_event, progress, *, on_mosaic_ready=None,
                    on_cleanup=None, early_download=None):
            key = batch["id"]
            if transfer and key == second:
                stop.after_batch.set()
            if early_download:
                self.assertEqual(early_download.batch_id, key)
                adopted.append(key)
                early_download.foreground.set()
            if on_cleanup:
                on_cleanup()
            self.assertFalse(automatic)
            if key == second:
                self.assertTrue(cloud_started.wait(3))
                if interrupt:
                    stop.set()
                next_prepared.set()
            if key == third:
                self.assertIn(first, published)
            prepared.append(key)
            config = runner.engine.AutomationConfig(project.root, project.config, [batch["tile"]],
                batch["start"], batch["end"], run_id=key, run_dir=folder)
            state = runner.engine.ensure_run_state(config)
            state.preflight_ok = True
            runner.engine.append_stage_result(state, runner.engine.AutomationStageResult(key, batch["tile"], "mosaic", "success"))
            return state

        def send(project, batch, files, progress):
            self.assertEqual(current_reconnect().wait, stop.wait)
            key = batch["id"]
            if key == first:
                cloud_started.set()
                self.assertTrue(next_prepared.wait(3))
            self.assertEqual(list(files.values())[0][1], batch["expected"])
            published.append(key)
            rows.append(dict(asset_id=key, collection=self.config["destination_parent"], state="INGESTING",
                             operation="task/" + key, receipt={"sources": batch["expected"]}))
            return runner.engine.AutomationStageResult(key, batch["tile"], "upload", "success")

        def reconcile(project, progress, **kwargs):
            for row in rows:
                row["state"] = "VERIFIED"

        with ExitStack() as stack:
            for module, attribute, replacement in [
                (runner, "validate", mock.Mock()), (runner, "sync_and_cleanup", mock.Mock()),
                (runner, "storage_problem", lambda *_: ""), (runner, "execute_batch", prepare),
                (runner, "cloud_rows", lambda p: rows), (overlap, "reconcile", reconcile),
                (lookahead, "files_for_batch", lambda p, b, d: {d/"prepared.tif": ("fixture", b["expected"])}),
                (lookahead, "publish", send)]:
                stack.enter_context(mock.patch.object(module, attribute, replacement))
            stack.enter_context(mock.patch("swotflow_lite.cleanup_overlap.next_cleanup_download", side_effect=start_early))
            plan = runner.run(self.project, stop)
            if transfer:
                self.assertEqual(prepared, [first, second])
                self.assertEqual(published, [first, second])
                self.assertEqual(plan["pipeline"]["state"], "paused")
                self.assertEqual([b["state"] for b in plan["batches"]], ["ee_verified", "ee_verified", "pending"])
                self.assertNotIn((second, third), ahead_started)
                stop.clear()
                plan = runner.run(self.project, stop)
            if interrupt:
                self.assertEqual(plan["pipeline"]["state"], "paused")
                self.assertEqual(published, [first])
                self.assertEqual(plan["batches"][1]["state"], "locally_ready")
                stop.clear()
                plan = runner.run(self.project, stop)
            self.assertEqual(plan["pipeline"]["state"], "complete")
            self.assertEqual([b["state"] for b in plan["batches"]], ["ee_verified"] * 3)
            runner.run(self.project, stop)
            self.assertEqual(prepared, [first, second, third])
            self.assertEqual(published, prepared)
            if early:
                self.assertIn((first, second), ahead_started)
                self.assertEqual(adopted, [target for _, target in ahead_started])
            else:
                self.assertEqual(ahead_started, [])

    def test_grouped_pipeline_overlaps_real_threads_and_resumes_ready_batch(self):
        self.exercise(HEMISPHERE, interrupt=True)

    def test_busy_plan_file_does_not_repeat_preparation_or_upload_after_resume(self):
        real_replace = os.replace
        saw_lock = []

        def replace(src, dst):
            if Path(dst).name == "lite_plan.json" and not saw_lock:
                batches = json.loads(Path(src).read_text(encoding="utf-8"))["batches"]
                if any(b["state"] == "locally_ready" for b in batches):
                    saw_lock.append(True)
                    error = PermissionError("Checkpoint is open")
                    error.winerror = 5
                    raise error
            return real_replace(src, dst)

        with mock.patch("swotflow.project.checkpoint.os.replace", side_effect=replace):
            self.exercise(HEMISPHERE, interrupt=True)
        self.assertTrue(saw_lock)

    def test_grouped_cleanup_hands_each_early_batch_to_its_own_foreground_once(self):
        self.exercise(HEMISPHERE, early=True)

    def test_exact_tile_pipeline_has_one_local_lookahead(self):
        self.exercise(EXACT)

    def test_export_finishes_only_admitted_batches_with_early_download_enabled(self):
        self.exercise(HEMISPHERE, early=True, transfer=True)

    def test_persistent_file_failure_allows_next_batch_then_resume_uploads_only_the_held_file(self):
        self.exercise_persistent_file_failure(local=False)

    def test_local_proof_hold_keeps_later_batch_moving_and_resume_rechecks_only_held_group(self):
        self.exercise_persistent_file_failure(local=True)

    def test_cloud_reservation_does_not_hide_a_local_rebuild_on_resume(self):
        self.exercise_persistent_file_failure(local=True, reserved=True)

    def test_publisher_reports_first_hold_during_next_window_and_recovers_in_this_run(self):
        self.exercise_persistent_file_failure(local=True, recover=True)

    def test_final_publisher_hold_retried_without_another_window(self):
        self.exercise_persistent_file_failure(local=True, recover=True, last=True)

    def exercise_persistent_file_failure(self, *, local: bool, reserved: bool = False,
                                         recover: bool = False, last: bool = False) -> None:
        from pathlib import Path
        self.config["lite"].update(mode="automatic", prepare_one_ahead=True, recover_staging=False,
                                   retry_groups=recover, unattended_recovery=last)
        first, next_batch = [self.batch(day=f"2023-09-{i}", filename=fixtures.name(day=f"202309{i}")) for i in [20, 21]]
        held_id = (next_batch if last else first)["id"]
        self.save_plan([first, next_batch])
        rows, prepared, sent = {}, [], []
        unavailable = True
        def prepare(project, batch, folder, automatic, stop_event, progress, **kwargs):
            prepared.append(batch["id"])
            state = runner.engine.ensure_run_state(runner.engine.AutomationConfig(project.root, project.config,
                [batch["tile"]], batch["start"], batch["end"], run_id=batch["id"], run_dir=folder))
            state.preflight_ok = True
            runner.engine.append_stage_result(state, runner.engine.AutomationStageResult(state.run_id,batch["tile"],"mosaic","success"))
            return state
        def publish(project, batch, files, progress):
            key = batch["id"]
            sent.append(key)
            path, (_, sources) = next(iter(files.items()))
            parked = key == held_id and unavailable and (not recover or sent.count(key) == 1)
            if parked and reserved:
                rows[key] = dict(asset_id=key, local_file=str(path), sha256="abc", receipt={"sources":sources},
                                 state="TRANSFER_RETRY", local_proof_hold=True)
            if parked and local:
                return runner.engine.AutomationStageResult(key, batch["tile"], "upload", "warning",
                    failed_mosaic_sources=sorted(sources), return_code=2, message="file.tif SHA-256 differs")
            rows[key] = dict(asset_id=key, local_file=str(path), sha256="abc", receipt={"sources":sources},
                             state="TRANSFER_RETRY" if parked else "VERIFIED")
            return runner.engine.AutomationStageResult(key, batch["tile"], "upload", "warning" if parked else "success",
                                                       return_code=2 if parked else 0)
        with ExitStack() as stack:
            for module, attribute, replacement in [
                (runner, "validate", mock.Mock()), (runner, "sync_and_cleanup", mock.Mock()),
                (runner, "storage_problem", lambda *_:""), (runner, "execute_batch", prepare),
                (runner, "cloud_rows", lambda _:list(rows.values())), (overlap, "reconcile", mock.Mock()),
                (lookahead, "files_for_batch", lambda p,b,d:{Path(d)/"file.tif":("abc",b["expected"])}),
                (lookahead, "publish", publish)]:
                stack.enter_context(mock.patch.object(module, attribute, replacement))
            partial = runner.run(self.project, threading.Event())
            if recover:
                self.assertEqual(prepared, [first["id"], next_batch["id"], held_id])
                self.assertEqual(sent, prepared)
                self.assertEqual(partial["pipeline"]["state"], "complete")
                self.assertTrue(all(b["state"] == "ee_verified" and not b.get("local_holds")
                                    for b in partial["batches"]))
                return
            self.assertEqual([b["state"] for b in partial["batches"]],
                             ["mosaic_pending" if local else "upload_retry_pending", "ee_verified"])
            extra_attempt = reserved or not local
            self.assertEqual(sent, [first["id"], next_batch["id"]] + ([first["id"]] if extra_attempt else []))
            if local:
                from swotflow_lite import statistics
                self.assertEqual(partial["batches"][0]["local_holds"]["mosaic"], sorted(first["expected"]))
                with mock.patch.object(statistics, "collect_project_insights", return_value=SimpleNamespace(metrics={})):
                    queue = statistics.snapshot(self.project)["tables"]["recovery"]
                self.assertTrue(any("file.tif SHA-256 differs" in r.get("detail", "") for r in queue))
            self.assertEqual(partial["pipeline"]["pending_batches"], 0)
            self.assertEqual(partial["pipeline"]["state"], "attention")
            unavailable = False
            completed = runner.run(self.project, threading.Event())
            self.assertEqual(completed["pipeline"]["state"], "complete")
            self.assertEqual(sent[-1], first["id"])
            self.assertEqual(len(sent), 4 if extra_attempt else 3)
            self.assertEqual(prepared, [first["id"], next_batch["id"]] + ([first["id"]] if local else []))
            self.assertNotIn("local_holds", completed["batches"][0])

    def test_older_grouped_attention_handoff_resumes_only_unconfirmed_mosaics(self):
        self.config["mosaic"]["grouping_mode"] = HEMISPHERE
        self.config["lite"].update(mode="automatic", prepare_one_ahead=True, recover_staging=False)
        first, second = [self.batch(day=f"2023-09-{i}", filename=fixtures.name(day=f"202309{i}"),
                                    state="attention") for i in [20, 21]]
        extra = fixtures.name().replace("_555_", "_557_")
        first["expected"][extra] = self.checksum
        first["groups"] = 2
        files = {}
        for batch in (first, second):
            folder = self.root / "00_logs" / "lite_runs" / batch["id"] / "grouped"
            batch.update(grouping_mode=HEMISPHERE, run_dir=str(folder), run_mode="automatic")
            state = runner.engine.ensure_run_state(runner.engine.AutomationConfig(self.root, self.config,
                [batch["tile"]], batch["start"], batch["end"], run_id=batch["id"], run_dir=folder))
            for stage in ("download", "duplicates", "extract", "raw_cleanup", "mosaic", "extracted_cleanup", "upload"):
                runner.engine.append_stage_result(state, runner.engine.AutomationStageResult(
                    batch["id"], batch["tile"], stage, "failed" if stage == "upload" else "success"))
            files[batch["id"]] = {folder / (n + ".tif"): ("abc", {n: v}) for n, v in batch["expected"].items()}
        self.save_plan([first, second])
        known = next(iter(first["expected"]))
        def row(name):
            return dict(asset_id=name, collection=self.config["destination_parent"], state="VERIFIED",
                        receipt={"sources": {name: self.checksum}})
        rows = [row(known), dict(row(extra), state="LOCAL_RETRY", release_from="STAGED", generation="1",
                             staged_at="then", deleted_at="later", request_id="saved", released_generation="1")]
        sent = []
        def publish(project, batch, ready, progress):
            for _, sources in ready.values():
                name = next(iter(sources))
                sent.append(name)
                rows[:] = [r for r in rows if r["asset_id"] != name] + [row(name)]
            return runner.engine.AutomationStageResult(batch["id"], batch["tile"], "upload", "success")
        with ExitStack() as stack:
            prepare = stack.enter_context(mock.patch.object(runner, "execute_batch", side_effect=AssertionError("replayed")))
            for module, attribute, replacement in [
                (runner, "validate", mock.Mock()), (runner, "sync_and_cleanup", mock.Mock()),
                (runner, "cloud_rows", lambda _:list(rows)), (overlap, "reconcile", mock.Mock()),
                (lookahead, "files_for_batch", lambda p,b,d:files[b["id"]]), (lookahead, "publish", publish)]:
                stack.enter_context(mock.patch.object(module, attribute, replacement))
            for _ in range(2):
                result = runner.run(self.project, threading.Event())
                self.assertEqual([b["state"] for b in result["batches"]], ["ee_verified"] * 2)
            prepare.assert_not_called()
            self.assertEqual(sent, [extra, next(iter(second["expected"]))])

    def test_native_stage_crash_holds_only_the_unresolved_window_and_keeps_later_work_moving(self):
        self.config["lite"].update(mode="automatic", prepare_one_ahead=True, recover_staging=False)
        batches = [self.batch(day=f"2023-09-{i}", filename=fixtures.name(day=f"202309{i}")) for i in [20, 21, 22]]
        self.save_plan(batches)
        errors = {batches[0]["id"]: ("extract", 0xC0000005), batches[1]["id"]: ("mosaic", -11)}
        rows = []
        def prepare(project, batch, folder, *args, **kwargs):
            stage, code = errors.get(batch["id"], ("mosaic", 0))
            state = runner.engine.ensure_run_state(runner.engine.AutomationConfig(self.root, self.config,
                [batch["tile"]], batch["start"], batch["end"], run_id=batch["id"], run_dir=folder))
            state.preflight_ok = True
            state.errors = ["decode"] if code else []
            runner.engine.append_stage_result(state, runner.engine.AutomationStageResult(
                batch["id"], batch["tile"], stage, "failed" if code else "success", return_code=code))
            return state
        def publish(project, batch, files, progress):
            rows.append(dict(asset_id=batch["id"], collection=self.config["destination_parent"],
                             state="VERIFIED", receipt={"sources":batch["expected"]}))
            return runner.engine.AutomationStageResult(batch["id"], batch["tile"], "upload", "success")
        with ExitStack() as stack:
            for module, attribute, replacement in [
                (runner, "validate", mock.Mock()), (runner, "sync_and_cleanup", mock.Mock()),
                (runner, "storage_problem", lambda *_:""), (runner, "execute_batch", prepare),
                (runner, "cloud_rows", lambda _:list(rows)), (overlap, "reconcile", mock.Mock()),
                (lookahead, "files_for_batch", lambda p,b,d:{d/"m.tif":("abc",b["expected"])}),
                (lookahead, "publish", publish)]:
                stack.enter_context(mock.patch.object(module, attribute, replacement))
            result = runner.run(self.project, threading.Event())
            self.assertEqual([b["state"] for b in result["batches"]], ["attention","attention","ee_verified"])
            self.assertEqual([r["asset_id"] for r in rows], [batches[2]["id"]])
            self.assertIn("extract", result["batches"][0]["detail"])
            self.assertIn("mosaic", result["batches"][1]["detail"])
            errors.clear()
            result = runner.run(self.project, threading.Event())
            self.assertEqual(result["pipeline"]["state"], "complete")
            self.assertCountEqual([r["asset_id"] for r in rows], [b["id"] for b in batches])

    def exercise_download_recovery(self, look_ahead, interrupted_stream=False, stage="download", unattended=False):
        from swotflow_lite import statistics
        self.config["lite"].update(mode="automatic" if look_ahead else "prepare", prepare_one_ahead=look_ahead,
                                   retry_groups=stage != "download", unattended_recovery=unattended)
        batches = [self.batch(day=f"2023-09-{i}", filename=fixtures.name(day=f"202309{i}")) for i in [20, 21, 22]]
        first, healthy, last = (b["id"] for b in batches)
        if interrupted_stream:
            batches[0]["local_finish_pending"] = True
        self.save_plan(batches)
        attempts, published, rows = [], [], []
        def prepare(project, batch, folder, automatic, stop, progress, *, on_mosaic_ready=None):
            key = batch["id"]
            attempts.append(key)
            state = runner.engine.ensure_run_state(runner.engine.AutomationConfig(project.root, project.config,
                [batch["tile"]], batch["start"], batch["end"], run_id=key, run_dir=folder))
            state.preflight_ok = True
            fails = attempts.count(key) <= {first: 2, healthy: 0, last: 1}[key]
            affected = list(batch["expected"]) if fails else []
            result = runner.engine.AutomationStageResult(key, batch["tile"], stage, "failed" if fails else "success",
                message="Temporary failure" if fails else "", retry_source_download=fails and stage=="download",
                nasa_issue="temporary" if unattended and fails else "",
                unverified_sources=affected if stage=="download" else [],
                unreadable_sources=affected if stage=="extract" else [],
                failed_mosaic_sources=affected if stage=="mosaic" else [])
            if fails:
                state.errors = [result.message]
            runner.engine.append_stage_result(state, result)
            return state
        def send(project, batch, files, progress):
            published.append(batch["id"])
            rows.append(dict(asset_id=batch["id"], collection=self.config["destination_parent"], state="VERIFIED",
                             receipt={"sources": batch["expected"]}))
            return runner.engine.AutomationStageResult(batch["id"], batch["tile"], "upload", "success")
        with ExitStack() as stack:
            for module, attribute, replacement in [
                (runner, "validate", mock.Mock()), (runner, "sync_and_cleanup", mock.Mock()),
                (runner, "storage_problem", lambda *_: ""), (runner, "execute_batch", prepare),
                (runner, "cloud_rows", lambda p: rows), (overlap, "reconcile", mock.Mock()),
                (lookahead, "files_for_batch", lambda p, b, d: {d/"prepared.tif": ("fixture", b["expected"])}),
                (lookahead, "publish", send),
                (statistics, "collect_project_insights", mock.Mock(return_value=SimpleNamespace(metrics={})))]:
                stack.enter_context(mock.patch.object(module, attribute, replacement))
            if unattended:
                from swotflow_lite import unattended as timers
                clock = stack.enter_context(mock.patch.object(timers, "time"))
                clock.monotonic.return_value = 0
                clock.time.return_value = 1760000000
                waits = []
                def advance(deadline, stop, poll=None):
                    self.assertLess(len(waits), 4)
                    waits.append(deadline)
                    clock.monotonic.return_value = deadline
                    return True
                stack.enter_context(mock.patch.object(timers, "wait_until", advance))
                plan = runner.run(self.project, threading.Event())
                self.assertEqual(waits, [60, 120, 360])
                self.assertTrue(all(b["state"] == "ee_verified" for b in plan["batches"]))
                self.assertFalse(statistics.snapshot(self.project)["tables"]["download_gaps"])
                runner.run(self.project, threading.Event())  # A further Resume is idle.
                self.assertEqual(attempts, [first, healthy, last, first, last, first])
                self.assertEqual(published, [healthy, last, first])
                return
            plan = runner.run(self.project, threading.Event())
            complete = "ee_verified" if look_ahead else "locally_ready"
            self.assertEqual(attempts, [first, healthy, last, first, last])
            held = {"download":"download_pending","extract":"source_read_pending","mosaic":"mosaic_pending"}
            self.assertEqual([b["state"] for b in plan["batches"]], [held[stage], complete, complete])
            self.assertEqual(published, [healthy, last] if look_ahead else [])
            stats = statistics.snapshot(self.project)
            self.assertEqual([r["filename"] for r in stats["tables"]["download_gaps"]], list(batches[0]["expected"]))
            self.assertFalse(stats["complete"])
            runner.run(self.project, threading.Event())
            runner.run(self.project, threading.Event())
            self.assertEqual(attempts, [first, healthy, last, first, last, first])
            self.assertEqual(published, [healthy, last, first] if look_ahead else [])
            self.assertEqual(statistics.snapshot(self.project)["tables"]["download_gaps"], [])

    def test_lookahead_recovers_after_healthy_batches_and_resumes_only_outstanding(self):
        self.exercise_download_recovery(True)

    def test_timed_recovery_publishes_each_pass_once_without_manual_resume(self):
        self.exercise_download_recovery(True, unattended=True)

    def test_prepare_only_recovers_after_healthy_batches_without_cloud(self):
        self.exercise_download_recovery(False)

    def test_optional_extraction_retry_in_lookahead_preserves_completed_groups(self):
        self.exercise_download_recovery(True, stage="extract")

    def test_optional_mosaic_retry_keeps_prepared_outputs_and_pending_stats(self):
        self.exercise_download_recovery(False, stage="mosaic")

    def test_resuming_an_interrupted_stream_in_prepare_only_mode_keeps_other_windows_moving(self):
        self.exercise_download_recovery(False, interrupted_stream=True)

    def test_read_failure_retains_source_without_redownloading_same_bytes_in_a_loop(self):
        from swotflow_lite.download_recovery import batch_attempts, pending_source
        bad, healthy = self.batch(), self.batch(day="2023-09-21")
        result = runner.engine.AutomationStageResult("r", bad["tile"], "extract", "failed",
            unreadable_sources=list(bad["expected"]))
        state = SimpleNamespace(stopped=False, preflight_ok=True, stage_results=[result])
        attempts = []
        for _, batch, retry in batch_attempts([bad, healthy]):
            attempts.append(batch["id"])
            if batch is bad:
                batch["state"], batch["detail"] = pending_source(state, batch, retry)
        self.assertEqual(attempts, [bad["id"], healthy["id"]])
        self.assertEqual(bad["state"], "source_read_pending")
        self.assertEqual(bad["unverified_sources"], list(bad["expected"]))
        result.stage = "upload"
        self.assertIsNone(pending_source(state, bad, False))

    def test_prior_version_plan_and_default_keep_original_behavior(self):
        self.assertFalse(LITE_DEFAULTS["prepare_one_ahead"])
        self.assertNotIn("prepare_one_ahead", self.config["lite"])
        self.config["lite"]["mode"] = "automatic"
        self.assertFalse(overlap.enabled(self.config))
        before = runner.science_identity(self.config)
        self.config["lite"]["prepare_one_ahead"] = True
        self.assertTrue(overlap.enabled(self.config))
        self.assertEqual(runner.science_identity(self.config), before)
        self.config["lite"]["mode"] = "prepare"
        self.assertFalse(overlap.enabled(self.config))

    def test_v010_exact_partial_checkpoint_finishes_in_its_original_folder(self):
        self.config["lite"].update(mode="automatic", prepare_one_ahead=True)
        batch = self.batch(state="paused")
        folder = self.root / "00_logs/lite_runs" / batch["id"] / "automatic"
        config = runner.engine.AutomationConfig(self.root, self.config, [batch["tile"]],
            batch["start"], batch["end"], include_upload=True, run_id=batch["id"], run_dir=folder)
        state = runner.engine.ensure_run_state(config)
        state.preflight_ok = True
        runner.engine.append_stage_result(state, runner.engine.AutomationStageResult(state.run_id, batch["tile"], "extract", "success"))
        batch["run_dir"] = str(folder)
        self.save_plan([batch])
        rows = []
        def resume(project, current, directory, automatic, stop, progress):
            self.assertTrue(automatic)
            self.assertEqual(directory, folder)
            self.assertEqual(runner.engine.load_automation_run_state(state.json_path).stage_results[0].stage, "extract")
            rows.append(dict(asset_id="one", state="VERIFIED", receipt={"sources":current["expected"]}))
            return state
        with mock.patch.object(runner, "validate"), mock.patch.object(runner, "storage_problem", return_value=""), \
             mock.patch.object(runner, "sync_and_cleanup"), mock.patch.object(overlap, "reconcile"), \
             mock.patch.object(runner, "cloud_rows", side_effect=lambda _: rows), \
             mock.patch.object(runner, "execute_batch", side_effect=resume) as execute, \
             mock.patch.object(lookahead, "publish", side_effect=AssertionError("duplicate upload")):
            plan = runner.run(self.project, threading.Event())
            runner.run(self.project, threading.Event())
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(plan["pipeline"]["state"], "complete")

    def test_four_year_statistics_reads_each_source_tile_once(self):
        from swotflow_lite import statistics_details as details
        from swotflow_lite.grouping import source_tile
        batches = []
        scans = []
        for year in range(2023, 2027):
            sources = {fixtures.name(day=f"{year}0920", scene=f"{i:03d}F").replace("UTM35L", tile): self.checksum
                       for tile in ("UTM35L", "UTM35M") for i in range(500)}
            batches.append(dict(expected=sources, tiles=["UTM35L", "UTM35M"], tile="UTM35S",
                                start=f"{year}-09-20", end=f"{year}-09-20"))
            for tile in ["UTM35L", "UTM35M"]:
                scans.append(dict(tile=tile, start=f"{year}-01-01", end=f"{year}-12-31", preferred_files=500))
        self.config["download"]["utm_tiles"] = ["UTM35L", "UTM35M"]
        plan = dict(scope=details.requested_scope(self.config), science=runner.science_identity(self.config),
                    scans=scans, batches=batches)
        with mock.patch.object(details, "source_tile", wraps=source_tile) as parse:
            tiles, years = details.period_rows(self.project, plan, {}, {})
        self.assertEqual(parse.call_count, 4000)
        self.assertEqual([row["pending"] for row in tiles], [2000, 2000])
        self.assertEqual(len(years), 8)
        self.assertTrue(all(row["catalogue_checked"] for row in years))

    def test_global_cleanup_receipt_is_visible_once_after_resume(self):
        from swotflow_lite.statistics_details import run_history
        with mock.patch.object(runner.engine, "cleanup_stage", side_effect=[(2, 1024, []), (0, 0, [])]):
            runner.cleanup_verified_mosaics(self.project)
            runner.cleanup_verified_mosaics(self.project)
        _, stages = run_history(self.project, {})
        self.assertEqual([(r["stage"], r["tile"], r["deleted_files"], r["deleted_bytes"]) for r in stages],
                         [("mosaic_cleanup", "ALL", 2, 1024)])

    def test_session_keeps_os_lock_against_another_controller_thread(self):
        def other():
            with automation_lock(self.root):
                pass
        with automation_session(self.root), automation_lock(self.root), ThreadPoolExecutor(1) as pool:
            with self.assertRaises(RuntimeError):
                pool.submit(other).result()
        other()


class CloudHandoffTests(unittest.TestCase):
    def setUp(self):
        cloud_fixtures.CloudParallelTests.setUp(self)

    def test_frozen_batch_uses_real_cloud_worker_and_journal(self):
        cloud_fixtures.CloudParallelTests.add_items(self, 2)
        second = self.items[1].local_file
        files = {self.path: (self.proof["sha256"], self.proof["sources"])}
        self.worker.prepared_files = files
        self.assertEqual(self.worker.collect_input_files(), [self.path])
        self.assertTrue(second.is_file())
        self.transport.complete_after = 0
        # The transfer engine uses real metadata, SHA, durable journal and cleanup.
        # The fixture has no catalogue inventory, so supply just its selected upload item.
        with mock.patch.object(runner, "make_cloud_worker", return_value=self.worker), \
             mock.patch.object(self.worker, "build_upload_plan", return_value=[self.item]):
            project = SimpleNamespace(config={"artifacts":{"report_csv":self.config.artifacts.report_csv}})
            args = (project, {"id":"a", "tile":"UTM35L"}, files, lambda _: None)
            self.assertEqual(lookahead.publish(*args).return_code, 0)
            self.assertEqual(lookahead.publish(*args).return_code, 0)
        self.assertEqual(len(self.transport.requests), 1)
        self.assertEqual(self.transport.objects, {})
        self.assertEqual(set(self.transport.assets), {self.item.asset_id})
        row, = self.worker.rows()
        self.assertEqual((row["state"], row["receipt"]["sources"]), ("VERIFIED", self.proof["sources"]))
        self.assertTrue(row["deleted_at"])

    def test_changed_handoff_never_starts_a_transfer(self):
        self.worker.prepared_files = {self.path: ("changed", self.proof["sources"])}
        with self.assertRaisesRegex(ValueError, "changed after"):
            self.worker.prepare(self.item)
        self.assertFalse(self.transport.events)
