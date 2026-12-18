"""Exercise saved upload receipts at the local disk limit, without any services."""
from copy import deepcopy
from pathlib import Path
import threading
import unittest
from unittest import mock

from swotflow_lite import lookahead, overlap, runner
from swotflow_lite.handoff import TransferStop
from tests import test_lite_review as fixtures


class StorageRecoveryTests(unittest.TestCase):
    setUp = fixtures.LiteReviewTests.setUp
    batch = fixtures.LiteReviewTests.batch
    save_plan = fixtures.LiteReviewTests.save_plan

    def test_batch_ahead_automatically_reopens_after_recovery(self):
        self.exercise(ahead=True)

    def test_ordinary_automatic_processing_automatically_reopens_after_recovery(self):
        self.exercise(ahead=False)

    def test_bad_file_does_not_prevent_recovering_its_sibling_and_starting_next_batch(self):
        self.exercise(ahead=True, held=True)

    def test_ingestion_overlap_recovers_without_lookahead(self):
        self.config["lite"]["overlap_ee_ingestion"] = True
        self.exercise(ahead=False)

    def exercise(self, *, ahead, held=False):
        # Two files fill the retained limit. The older batch has no active EE
        # task to poll. One successful ingestion is enough to resume work.
        self.config["lite"].update(mode="automatic", prepare_one_ahead=ahead, recover_staging=False,
                                   max_prepared_gib=20 / 2**30, min_free_gib=0)
        first = self.batch()
        second_name = fixtures.name().replace("_555_", "_556_")
        first["expected"][second_name] = self.checksum
        first["groups"] = 2
        next_batch = self.batch(day="2023-09-21", filename=fixtures.name(day="20230921"))
        self.save_plan([first, next_batch])
        work, rows, attempts = [], {}, []
        folder = self.root / "03_mosaics"

        def files(project, batch, run_dir):
            return {folder / (name + ".tif"): ("hash", {name: checksum})
                    for name, checksum in batch["expected"].items()}

        def send(project, batch, selection, progress, **kwargs):
            for path, (sha, sources) in selection.items():
                name = next(iter(sources))
                if name in rows:
                    self.assertTrue(path.is_file())
                    self.assertEqual(rows[name]["state"], "WAITING_CAP")
                    attempts.append(name)
                    if held and name == fixtures.name():
                        continue
                    rows[name].update(state="INGESTING", operation="task/" + name)
                else:
                    rows[name] = dict(asset_id=name, local_file=str(path), sha256=sha, size=10,
                                      receipt={"sources": sources}, state="WAITING_CAP" if
                                      batch["id"] == first["id"] else "VERIFIED")
            return runner.engine.AutomationStageResult(batch["id"], batch["tile"], "upload", "warning")

        def prepare(project, batch, run_dir, automatic, stop, progress, **kwargs):
            if batch["id"] == next_batch["id"]:
                self.assertEqual(rows[second_name]["state"], "VERIFIED")
                self.assertFalse(Path(rows[second_name]["local_file"]).exists())
            work.append(batch["id"])
            state = runner.engine.ensure_run_state(runner.engine.AutomationConfig(project.root, project.config,
                [batch["tile"]], batch["start"], batch["end"], run_id=batch["id"], run_dir=run_dir))
            state.preflight_ok = True
            runner.engine.append_stage_result(state, runner.engine.AutomationStageResult(
                batch["id"], batch["tile"], "mosaic", "success"))
            selection = files(project, batch, run_dir)
            for path in selection:
                path.write_bytes(b"0123456789")
            if automatic:
                send(project, batch, selection, progress)
            return state

        def reconcile(project, progress, **kwargs):
            for row in rows.values():
                if row["state"] == "INGESTING":
                    row.update(state="VERIFIED")
                if row["state"] == "VERIFIED":
                    Path(row["local_file"]).unlink(missing_ok=True)

        for module, attribute, replacement in [
                (runner, "validate", mock.Mock()), (runner, "sync_and_cleanup", mock.Mock()),
                (runner, "execute_batch", prepare), (runner, "cloud_rows", lambda p: list(rows.values())),
                (overlap, "reconcile", reconcile), (lookahead, "files_for_batch", files),
                (lookahead, "publish", send)]:
            self.enterContext(mock.patch.object(module, attribute, replacement))
        events = []
        result = runner.run(self.project, threading.Event(), events.append)
        self.assertEqual(work, [first["id"], next_batch["id"]], events)
        self.assertEqual(attempts.count(second_name), 1)
        self.assertEqual(result["batches"][1]["state"], "ee_verified")
        self.assertEqual(result["pipeline"]["state"], "attention" if held else "complete")
        self.assertEqual(Path(rows[fixtures.name()]["local_file"]).exists(), held)
        if not held:
            self.assertEqual(runner.verified_sources(self.project), first["expected"] | next_batch["expected"])

    def pressure_fixture(self):
        self.config["lite"].update(mode="automatic", prepare_one_ahead=True, recover_staging=False)
        first = self.batch(state="upload_retry_pending")
        upcoming = self.batch(day="2023-09-21", filename=fixtures.name(day="20230921"))
        plan = self.save_plan([first, upcoming])
        path = self.root / "03_mosaics" / "first.tif"
        path.write_bytes(b"synthetic")
        rows = [dict(state="WAITING_CAP", asset_id="saved", size=path.stat().st_size,
                     local_file=str(path), sha256="hash", receipt={"sources": first["expected"]})]
        self.enterContext(mock.patch.object(runner, "cloud_rows", side_effect=lambda _:list(rows)))
        self.reconcile = overlap.reconcile
        self.enterContext(mock.patch.object(overlap, "reconcile"))
        self.enterContext(mock.patch.object(runner, "storage_problem", return_value="cap"))
        return plan, first, upcoming, path, rows

    def test_permanent_failure_is_bounded_and_no_cleanup_means_no_extra_upload(self):
        plan, first, upcoming, path, rows = self.pressure_fixture()
        attempted = set()
        def check():
            return lookahead.recover_storage(self.project, plan, upcoming, "cap", threading.Event(),
                                             lambda _:None, attempted, {})
        warning = runner.engine.AutomationStageResult(first["id"], first["tile"], "upload", "warning")
        with mock.patch.object(lookahead, "publish", return_value=warning) as send:
            self.config["lite"]["cleanup_mosaics"] = False
            self.assertEqual(check(), "cap")
            self.config["lite"].update(cleanup_mosaics=True, mode="prepare")
            self.assertEqual(check(), "cap")
            self.config["lite"]["mode"] = "automatic"
            for changes in (dict(size=4 * 2**30), dict(manual_import=True), dict(local_proof_hold=True),
                            dict(operation="existing"), dict(ee_file_failure="image")):
                with mock.patch.dict(rows[0], changes):
                    self.assertEqual(check(), "cap")
            send.assert_not_called()
            self.assertEqual(check(), "cap")
            self.assertEqual(check(), "cap")
            send.assert_called_once()
            self.assertEqual(first["state"], "upload_retry_pending")
            self.assertEqual(path.read_bytes(), b"synthetic")

    def test_stop_and_export_do_not_admit_another_transfer(self):
        plan, _, upcoming, _, _ = self.pressure_fixture()
        stop = TransferStop()
        with mock.patch.object(lookahead, "publish") as send:
            for request in (stop.set, stop.after_batch.set):
                stop.clear()
                overlap.reconcile.side_effect = lambda *a, **k: request()
                result = lookahead.recover_storage(self.project, plan, upcoming, "cap", stop,
                                                  lambda _:None, set(), {})
                self.assertIsNone(result)
            send.assert_not_called()

    def test_original_reservation_goes_first_and_next_selection_uses_new_evidence(self):
        plan, first, upcoming, path, rows = self.pressure_fixture()
        rows.append(dict(rows[0], state="TRANSFERRING", asset_id="reserved", request_id="same",
                         local_file=str(path.with_name("second.tif")), receipt={"sources":upcoming["expected"]}))
        def publish(project, batch, files, progress):
            self.assertEqual(batch["id"], upcoming["id"])
            # The inventory sync during this upload confirms both transfers.
            for row in rows:
                row["state"] = "VERIFIED"
            return runner.engine.AutomationStageResult(batch["id"], batch["tile"], "upload", "success")
        with mock.patch.object(lookahead, "publish", side_effect=publish) as send:
            lookahead.recover_storage(self.project, plan, upcoming, "cap", threading.Event(), lambda _:None, set(), {})
            send.assert_called_once()
        self.assertEqual(first["state"], "ee_verified")
        self.assertEqual(upcoming["state"], "ee_verified")

    def test_finish_only_enough_work_to_continue_and_keep_slow_task_pending(self):
        plan, first, upcoming, _, rows = self.pressure_fixture()
        rows[0].update(state="INGESTING", operation="slow")
        runner.storage_problem.return_value = ""
        overlap.reconcile.side_effect = lambda *a, context, **k: context.update(cleaned=frozenset({"other"}))
        stop = threading.Event()
        with mock.patch.object(stop, "wait", side_effect=AssertionError("unnecessary wait")), \
                mock.patch.object(lookahead, "publish") as send:
            self.assertEqual(lookahead.recover_storage(self.project, plan, upcoming, "cap", stop,
                                                     lambda _:None, set(), {}), "")
            send.assert_not_called()
        self.assertEqual(first["state"], "ee_pending")
        self.assertEqual(plan["pipeline"]["pending_batches"], 1)

    def test_slow_ingestion_leaves_a_slot_for_a_sibling_to_reclaim_space(self):
        self.slow_ingestion()

    def test_no_extra_slot_above_ingestion_limit(self):
        self.slow_ingestion(limit="tasks")

    def test_no_extra_slot_above_batch_limit(self):
        self.slow_ingestion(limit="batches")

    def test_no_extra_slot_when_staging_full(self):
        self.slow_ingestion(limit="staging")

    def slow_ingestion(self, limit=None):
        plan, first, upcoming, path, rows = self.pressure_fixture()
        second = fixtures.name().replace("_555_", "_556_")
        rows[0]["receipt"] = {"sources": dict(first["expected"])}
        first["expected"][second] = self.checksum
        rows.append(dict(rows[0], state="INGESTING", asset_id="slow", operation="slow",
                         local_file=str(path.with_name("slow.tif")), receipt={"sources": {second: self.checksum}}))
        stop = threading.Event()
        self.config["upload"]["max_active_ingestions"] = 1 if limit == "tasks" else 2
        self.config["lite"]["max_pending_batches"] = 1 if limit == "batches" else 2
        self.config["cloud_upload"] = {"staging_limit_gib": 1}

        def publish(project, batch, files, progress):
            self.assertEqual(list(files), [path])
            rows[0].update(state="VERIFIED")
            return runner.engine.AutomationStageResult(first["id"], first["tile"], "upload", "success")

        def cleanup(*args, **kwargs):
            if rows[0]["state"] != "VERIFIED":
                return 0, 0, []
            runner.storage_problem.return_value = ""
            return 1, rows[0]["size"], []

        with mock.patch.object(overlap, "reconcile", self.reconcile), \
                mock.patch.object(runner, "make_cloud_worker") as worker, \
                mock.patch.object(runner, "cleanup_verified_mosaics", side_effect=cleanup), \
                mock.patch.object(stop, "wait", side_effect=lambda _: stop.set()) as wait, \
                mock.patch.object(lookahead, "publish", side_effect=publish) as send:
            worker.return_value.rows.return_value = rows
            worker.return_value.staged_bytes.return_value = 2**30 if limit == "staging" else 10
            result = lookahead.recover_storage(self.project, plan, upcoming, "cap", stop, lambda _:None, set(), {})
            if limit:
                wait.assert_called_once()
                send.assert_not_called()
                self.assertIsNone(result)
            else:
                wait.assert_not_called()
                send.assert_called_once()
                self.assertEqual(result, "")
                self.assertEqual(first["state"], "ee_pending")
            self.assertEqual(plan["pipeline"]["pending_batches"], 1)

    def test_partial_cleanup_error_does_not_hide_reclaimed_space(self):
        plan, _, upcoming, _, rows = self.pressure_fixture()
        rows[0].update(state="INGESTING", operation="slow")
        runner.storage_problem.return_value = ""
        stop = threading.Event()
        # Exercise the actual polling path, including a partial cleanup on a
        # filesystem where another TIFF is locked by a different application.
        with mock.patch.object(overlap, "reconcile", self.reconcile), \
                mock.patch.object(runner, "make_cloud_worker") as worker, \
                mock.patch.object(runner, "cleanup_verified_mosaics", return_value=(2, 100, ["locked"])), \
                mock.patch.object(stop, "wait", side_effect=AssertionError("unnecessary wait")):
            worker.return_value.rows.return_value = rows
            self.assertTrue(overlap.wait_for_room(self.project, plan, stop, lambda _:None,
                                                  drain=True, storage_batch=upcoming))
            runner.storage_problem.assert_called_once_with(self.project, upcoming)

    def test_unsubmitted_checkpoint_requires_a_verified_group_and_skips_unrelated_files(self):
        plan, first, upcoming, path, rows = self.pressure_fixture()
        rows.clear()
        folder = self.root / "00_logs" / "lite_runs" / first["id"] / "prepare"
        first.update(state="locally_ready", run_dir=str(folder))
        path.with_name("unknown.tif").write_bytes(b"no receipt")
        with mock.patch.object(lookahead, "files_for_batch", return_value={path:("hash", first["expected"])}) as proof:
            self.assertIsNone(lookahead._storage_work(self.project, plan, set()))
            proof.assert_not_called()
            state = runner.engine.ensure_run_state(runner.engine.AutomationConfig(self.root, self.config,
                [first["tile"]], first["start"], first["end"], run_id=first["id"], run_dir=folder))
            runner.engine.append_stage_result(state, runner.engine.AutomationStageResult(
                first["id"], first["tile"], "mosaic", "success"))
            self.assertEqual(lookahead._storage_work(self.project, plan, set()), (first, proof.return_value))
            proof.assert_called_once_with(self.project, first, folder)
            first["cleanup_pending"] = True
            self.assertIsNone(lookahead._storage_work(self.project, plan, set()))
            first.pop("cleanup_pending")
            rows.append(dict(state="INGESTING", asset_id="first", operation="task", receipt={"sources": first["expected"]}))
            self.assertIsNone(lookahead._storage_work(self.project, plan, set()))
            self.assertEqual(proof.call_count, 1)

    def test_changed_receipts_and_conflicting_owners_are_detected_with_a_warm_cache(self):
        from swotflow.core import metadata
        plan = dict(planned_at="first", batches=[self.batch()])
        groups = runner.project_groups(self.project, plan)
        entry = dict(asset_id="one", state="VERIFIED", receipt={"sources": deepcopy(plan["batches"][0]["expected"])})
        def check(*rows):
            return runner.verified_source_evidence(self.project, groups, rows=rows)
        with mock.patch.object(metadata, "product_identity_key", wraps=metadata.product_identity_key) as parse:
            for _ in range(3):
                self.assertEqual(check(entry), (entry["receipt"]["sources"], []))
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(check(dict(entry, state="INGESTING")), ({}, []))
            self.assertEqual(check(), ({}, []))
            duplicate = dict(entry, asset_id="two")
            self.assertTrue(check(entry, duplicate)[1])
            changed = deepcopy(entry)
            changed["receipt"]["sources"][fixtures.name()]["hash"] = "changed"
            self.assertTrue(check(changed)[1])
            other = dict(entry, asset_id="other", receipt={"sources": {fixtures.name(processing="PID0"): self.checksum}})
            self.assertTrue(check(entry, other)[1])
            self.assertEqual(check(entry), (entry["receipt"]["sources"], []))
        plan["planned_at"] = "second"
        self.assertIsNot(runner.project_groups(self.project, plan), groups)
