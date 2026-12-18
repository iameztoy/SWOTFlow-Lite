"""Use real Lite checkpoints, metadata and byte reservations with in-memory GCS/EE."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from swotflow.processing.mosaic import MosaicConfig
from swotflow.verification.pipeline import file_hash, settings_key
from swotflow_lite import grouping, lookahead, overlap, runner
from swotflow_lite.project import write_json
from swotflow_lite.streaming import ReadyMosaics
from tests import test_cloud_parallel as cloud
from tests.test_lite_grouping import name


class StreamingTests(unittest.TestCase):
    def setUp(self):
        cloud.CloudParallelTests.setUp(self)
        self.config.lite_project = True
        logs = self.worker.store.logs
        self.mosaic = MosaicConfig(self.path.parent, self.path.parent, grouping_mode=grouping.HEMISPHERE,
                                   require_all_inputs=True, manifest_csv=logs / "mosaic_manifest.csv")
        self.batch = dict(id="month", tile="UTM35S", tiles=["UTM35L", "UTM35M"], expected={},
                          start="2023-09-01", end="2023-09-30", grouping_mode=grouping.HEMISPHERE,
                          groups=2, state="running", local_finish_pending=True)
        self.files = []
        for orbit in ("555", "556"):
            path = self.path.with_name(self.path.name.replace("UTM35L", "UTM35S")
                                       .replace("_555_", f"_{orbit}_").replace(".tif", "_n2.tif")).resolve()
            path.write_bytes(b"fixture bytes")
            sources, inputs = {}, {}
            for tile, counter in (("UTM35L", "01"), ("UTM35M", "02")):
                original = name(tile, orbit=orbit).replace("_01.nc", f"_{counter}.nc")
                source = {original: {"algorithm": "md5", "hash": "1" * 32, "size": 20}}
                extracted = (self.root / Path(original).with_suffix(".tif")).resolve()
                inputs[str(extracted)] = "a" * 64
                self.store_proof(dict(stage="extract", path=str(extracted), sha256="a"*64, sources=source, inputs={}))
                sources.update(source)
            proof = dict(self.proof, path=str(path), sha256=file_hash(path), size=path.stat().st_size,
                         settings=settings_key("mosaic", self.mosaic), inputs=inputs, sources=sources,
                         valid_source_count=2)
            self.store_proof(proof)
            self.files.append((path, (proof["sha256"], sources)))
            self.batch["expected"].update(sources)
        self.plan = {"batches":[self.batch]}
        write_json(logs / "lite_plan.json", self.plan)
        self.stop = threading.Event()
        self.stream = ReadyMosaics(self.mosaic, self.batch, self.plan, self.stop, 1)
        self.worker.prepared_files, self.worker.ready_stream = {}, self.stream

    def store_proof(self, proof):
        with self.worker.store.connection(True) as db:
            db.execute("INSERT INTO artifacts(path,stage,utc,payload) VALUES (?,?,?,?)",
                       (proof["path"], proof["stage"], "", json.dumps(proof)))

    def test_one_interrupted_group_does_not_block_others_and_resumes_once(self):
        from swotflow.earthengine.cloud.transport import CloudHTTPError
        from swotflow.earthengine.cloud.journal import cloud_metrics
        self.config.upload.retry_attempts = 1  # Existing projects keep this stored value.
        self.config.upload.retry_wait_seconds = 0
        self.config.upload.completion_mode = "wait_for_ee"
        self.transport.complete_after = 1
        first, second = self.files
        failed_requests = []
        def sometimes_fails(row, path, *args):
            if path == first[0] and len(failed_requests) < 3:
                failed_requests.append((row["request_id"], row["secret_id"], row["object"]))
                raise CloudHTTPError("Upload mosaic", 503)
            return self.transport.upload(row, path, *args)
        self.transport.upload_isolated = sometimes_fails
        self.stream.finish(dict(self.files))
        self.assertEqual(self.worker.run(), 2)
        states = {Path(r["local_file"]):r["state"] for r in self.worker.rows()}
        self.assertEqual(states, {first[0]:"TRANSFER_RETRY", second[0]:"VERIFIED"})
        self.assertEqual(len(failed_requests), 3)
        self.assertEqual(len(set(failed_requests)), 1)
        self.assertTrue(first[0].is_file())
        self.assertFalse(self.transport.objects)
        self.assertEqual(self.worker.journal.live_bytes(self.worker.cloud.bucket), first[0].stat().st_size)
        self.assertEqual(cloud_metrics(self.worker.journal.path.parent/"upload_report.csv")["Cloud interrupted transfers awaiting retry"], "1")
        # A completely unrelated handoff is allowed while the first TIFF is parked.
        self.worker.ready_stream = ReadyMosaics(self.mosaic, self.batch, self.plan, self.stop, 1)
        self.worker.prepared_files = {}
        self.worker.ready_stream.finish({second[0]:second[1]})
        self.assertEqual(self.worker.run(), 0)
        self.assertEqual(len(self.transport.requests), 1)
        self.worker.ready_stream = ReadyMosaics(self.mosaic, self.batch, self.plan, self.stop, 1)
        self.worker.prepared_files = {}
        self.worker.ready_stream.finish(dict(self.files))
        self.assertEqual(self.worker.run(), 0)
        self.assertEqual(set(self.transport.requests), set(self.transport.operations))
        self.assertEqual(len(self.transport.requests), 2)
        self.assertIn(failed_requests[0][0], self.transport.requests)
        self.assertEqual(self.worker.journal.live_bytes(self.worker.cloud.bucket), 0)

    def test_permission_error_is_not_a_parked_transfer(self):
        from swotflow.earthengine.cloud.transport import CloudHTTPError
        path, evidence = self.files[0]
        self.config.upload.retry_attempts = 1
        self.transport.upload_isolated = mock.Mock(side_effect=CloudHTTPError("Upload", 403))
        self.stream.finish({path:evidence})
        self.assertEqual(self.worker.run(), 1)
        self.assertEqual(self.transport.upload_isolated.call_count, 1)
        self.assertFalse(self.transport.requests)
        self.assertEqual(self.worker.rows()[0]["state"], "TRANSFERRING")

    def test_one_transfer_worker_recovers_on_second_attempt_with_saved_id(self):
        from swotflow.earthengine.cloud.transport import TransferInterrupted
        self.worker.cloud = replace(self.worker.cloud, concurrent_uploads=1)
        self.config.upload.retry_attempts = 1
        self.config.upload.retry_wait_seconds = 0
        self.config.upload.completion_mode = "wait_for_ee"
        self.transport.complete_after = 1
        self.worker.ready_stream = None
        self.worker.prepared_files = dict(self.files)
        ids = []
        def transient(row, *args):
            ids.append(row["request_id"])
            if len(ids) == 1:
                raise TransferInterrupted("connection interrupted")
            return self.transport.upload(row, *args)
        self.transport.upload_isolated = transient
        self.assertEqual(self.worker.run(), 0)
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(len(self.transport.requests), 2)
        self.assertFalse(self.transport.objects)

    def test_oversized_tiff_waits_locally_and_smaller_group_ingests_under_cap(self):
        first, second = self.files
        path, (_, sources) = first
        proof = self.worker.store.artifact(path)
        path.write_bytes(b"large fixture" * 10)
        proof.update(sha256=file_hash(path),size=path.stat().st_size)
        self.store_proof(proof)
        files = {path:(proof["sha256"], sources), second[0]:second[1]}
        self.config.upload.completion_mode = "wait_for_ee"
        self.transport.complete_after = 1
        self.worker.cloud = replace(self.worker.cloud, staging_limit_gib=second[0].stat().st_size/2**30)
        self.stream.finish(files)
        self.assertEqual(self.worker.run(), 2)
        rows = {Path(r["local_file"]):r for r in self.worker.rows()}
        self.assertEqual(rows[path]["state"], "WAITING_CAP")
        self.assertFalse(rows[path].get("generation") or rows[path].get("deleted_at"))
        self.assertEqual(rows[second[0]]["state"], "VERIFIED")
        self.assertEqual(self.worker.journal.live_bytes(self.worker.cloud.bucket), 0)
        self.assertEqual(len(self.transport.requests), 1)
        self.worker.cloud = replace(self.worker.cloud, staging_limit_gib=path.stat().st_size/2**30)
        self.worker.prepared_files = {}
        self.worker.ready_stream = ReadyMosaics(self.mosaic, self.batch, self.plan, self.stop, 1)
        self.worker.ready_stream.finish(files)
        self.assertEqual(self.worker.run(), 0)
        self.assertEqual(len(self.transport.requests), 2)
        self.assertFalse(self.transport.objects)

    def test_terminal_bad_tiff_releases_only_its_staging_and_other_group_finishes(self):
        self.config.upload.completion_mode = "wait_for_ee"
        self.transport.complete_after = 1
        poll = self.transport.operation
        def terminal(operation):
            if "_555_" in self.transport.operations[operation]["manifest"]["name"]:
                return {"done":True, "error":{"code":3, "message":"Invalid GeoTIFF in staged input"}}
            return poll(operation)
        self.transport.operation = terminal
        self.stream.finish(dict(self.files))
        self.assertEqual(self.worker.run(), 2)
        self.assertEqual(sorted(r["state"] for r in self.worker.rows()), ["LOCAL_RETRY", "VERIFIED"])
        self.assertFalse(self.transport.objects)
        self.assertTrue(all(path.is_file() for path, _ in self.files))
        self.assertEqual(len(self.transport.requests), 2)

    def test_submits_before_next_mosaic_and_reuses_confirmed_files_on_resume(self):
        first, second = [p for p, _ in self.files]
        self.worker.cloud = replace(self.worker.cloud, staging_limit_gib=first.stat().st_size/2**30)
        self.config.upload.completion_mode = "wait_for_ee"
        started = threading.Event()
        def submit(rid, manifest):
            operation = real_submit(rid, manifest)
            started.set()
            return operation
        real_submit = self.transport.submit
        self.transport.submit = submit
        peak = []
        original_save = self.worker.save
        def save(row):
            original_save(row)
            peak.append(self.worker.journal.live_bytes(self.worker.cloud.bucket))
        with mock.patch.object(self.worker, "save", side_effect=save), ThreadPoolExecutor(1) as pool:
            self.stream.notify(first.name)
            future = pool.submit(self.worker.run)
            try:
                self.assertTrue(started.wait(5))
                self.assertFalse(future.done())
                self.assertEqual(len(self.transport.requests), 1)
                self.assertFalse(overlap.submitted(self.batch, {}, self.worker.rows()))
                self.stream.notify(first.name)
                self.stream.notify(second.name)
            finally:
                self.stream.finish(dict(self.files))
            self.assertEqual(future.result(timeout=8), 0)
        self.assertEqual(max(peak), first.stat().st_size)
        self.assertEqual(self.transport.objects, {})
        self.assertEqual(len(self.transport.operations), 2)
        self.assertTrue(all(p.exists() for p, _ in self.files))
        self.assertEqual(self.worker.sync_earth_engine_inventory.call_count, 2)
        for row in self.worker.rows():
            props = row["manifest"]["properties"]
            self.assertEqual((props["swot_processing_min"], props["swot_processing_max"]), ("PGD0_01", "PGD0_02"))
            self.assertEqual(props["swot_valid_source_count"], 2)
            self.assertEqual(json.loads(props["swot_source_utm_tiles"]), ["UTM35L", "UTM35M"])
            self.assertEqual(row["state"], "VERIFIED")
            self.assertTrue(row["deleted_at"])
        stream = ReadyMosaics(self.mosaic, self.batch, self.plan, self.stop, 1)
        self.worker.ready_stream = stream
        stream.finish(dict(self.files))
        from swotflow_lite import adaptive
        pressure = adaptive.Pressure({"cloud_upload": {}, "upload": {},
                                      "download": {"threads": 4, "batch_size": 4}}, lambda _: None)
        for path, _ in self.files:
            pressure.notify(path.name)
        token = adaptive.current.set(pressure)
        try:
            self.assertEqual(self.worker.run(), 0)
        finally:
            adaptive.current.reset(token)
        self.assertFalse(pressure.backlog)
        self.assertEqual(len(self.transport.requests), 2)

    def test_resume_released_schema_failure_and_pending_legacy_task_with_shared_statistics(self):
        from swotflow.earthengine.cloud.journal import cloud_metrics
        from swotflow.earthengine.cloud.recovery import release_staging
        items = self.worker.plan_stream_files(dict(self.files))
        old = [self.worker.prepare(item) for item in items]
        self.transport.complete_after = 100
        for row in old:
            self.worker.advance(row)
            row.pop("submitted_numeric_orbit_ids")
            self.worker.save(row)
        failed, active = old
        self.transport.operations[failed["operation"]]["failure"] = True
        self.worker.reconcile()
        saved = self.worker.journal.get(failed["asset_id"])
        self.assertEqual(saved["state"], "FAILED")
        self.assertTrue(release_staging(self.worker, saved))
        self.config.cloud = self.worker.cloud = replace(self.worker.cloud, numeric_orbit_ids=True)
        self.config.upload.completion_mode = "wait_for_ee"
        self.transport.complete_after = 1
        self.stream.finish(dict(self.files))
        self.assertEqual(self.worker.run(), 0)
        done = self.worker.journal.get(failed["asset_id"])
        self.assertEqual(done["state"], "VERIFIED")
        self.assertEqual(done["receipt"], failed["receipt"])
        self.assertEqual(done["sha256"], failed["sha256"])
        self.assertNotEqual(done["request_id"], failed["request_id"])
        meta = self.transport.assets[failed["asset_id"]]["properties"]
        self.assertEqual(meta, {**failed["manifest"]["properties"], "swot_cycle_id":3,
                                "swot_pass_id":int(failed["manifest"]["properties"]["swot_pass_id"])})
        self.assertEqual(self.transport.assets[active["asset_id"]]["properties"], active["manifest"]["properties"])
        metrics = cloud_metrics(self.worker.journal.path.parent / "upload_report.csv")
        self.assertEqual(metrics["Cloud EE ingestions verified"], "2")
        self.assertFalse(self.transport.objects)
        self.worker.ready_stream = ReadyMosaics(self.mosaic, self.batch, self.plan, self.stop, 1)
        self.worker.ready_stream.finish(dict(self.files))
        self.assertEqual(self.worker.run(), 0)
        self.assertEqual(len(self.transport.requests), 3)
        self.assertEqual(len(self.transport.assets), 2)

    def test_rejects_partial_or_changed_group_before_transfer(self):
        path, _ = self.files[0]
        proof = self.worker.store.artifact(path)
        proof["sources"].pop(next(iter(proof["sources"])))
        self.store_proof(proof)
        self.stream.notify(path.name)
        with self.assertRaisesRegex(ValueError, "source list"):
            self.worker.run()
        self.assertEqual(self.transport.events, [])

    def test_serial_transfer_finishes_smaller_group_and_keeps_oversize_mosaic_local(self):
        first, second = [p for p, _ in self.files]
        first.write_bytes(b"X" * 100)
        proof = self.worker.store.artifact(first)
        proof.update(sha256=file_hash(first), size=100)
        self.store_proof(proof)
        self.worker.cloud = replace(self.worker.cloud, concurrent_uploads=1,
                                    staging_limit_gib=second.stat().st_size/2**30)
        self.config.upload.completion_mode = "wait_for_ee"
        self.stream.notify(first.name)
        self.stream.notify(second.name)
        self.stream.finish({})
        self.assertEqual(self.worker.run(), 2)
        rows = self.worker.rows()
        self.assertEqual({r["local_file"]: r["state"] for r in rows}, {str(second):"VERIFIED", str(first):"WAITING_CAP"})
        self.assertEqual(self.worker.journal.live_bytes(self.worker.cloud.bucket), 0)
        self.assertEqual(len(self.transport.requests), 1)
        self.assertFalse(self.transport.objects)
        self.assertTrue(first.is_file())

    def test_changed_bytes_and_proof_after_first_handoff_are_rejected(self):
        path, expected = self.files[0]
        self.stream.notify(path.name)
        self.assertEqual(self.stream.read(), ({path: expected}, False))
        self.stream.finish({path: ("changed", expected[1])})
        with self.assertRaisesRegex(ValueError, "changed between"):
            self.stream.read()

    def test_unverified_frozen_path_stays_blocked_with_a_specific_diagnostic(self) -> None:
        """A missing file without confirmed EE evidence must never disappear from the plan."""
        path, evidence = self.files[0]
        self.worker.ready_stream = None
        self.worker.prepared_files = {path: evidence}
        original = path.read_bytes()
        for content, reason in ((None, "unavailable"), (b"x", "size differs"),
                                (b"x" * len(original), "SHA-256 differs"), (original, path.with_suffix(".tfw").name)):
            with self.subTest(reason=reason):
                if content is None:
                    path.unlink()
                else:
                    path.write_bytes(content)
                if content == original:
                    path.with_suffix(".tfw").write_bytes(b"unexpected georeferencing")
                with self.assertLogs(self.worker.logger, "ERROR") as log, self.assertRaises(ValueError) as error:
                    self.worker.run()
                self.assertIn(reason, str(error.exception))
                self.assertIn(path.name, log.output[-1])
                self.assertIn(reason, log.output[-1])
                self.assertFalse(self.transport.events)
                self.assertFalse(self.worker.rows())

    def test_prepared_cloud_upload_checks_both_digests_in_one_receipt_read(self) -> None:
        from swotflow.earthengine.cloud.transport import file_checksums
        from swotflow.verification import pipeline
        path, evidence = self.files[0]
        self.worker.ready_stream = None
        self.worker.prepared_files = {path: evidence}
        self.config.upload.completion_mode = "wait_for_ee"
        with mock.patch.object(pipeline, "file_hashes", wraps=pipeline.file_hashes) as reads:
            self.assertEqual(self.worker.run(), 0)
        calls = [c.args[1:] for c in reads.call_args_list if c.args[0] == path]
        self.assertEqual(calls, [("sha256",), ("sha256", "md5"), ("sha256",)])
        row, = self.worker.rows()
        self.assertEqual((row["sha256"], row["md5"]), file_checksums(path))
        self.assertEqual(row["state"], "VERIFIED")

    def test_one_missing_file_after_planning_does_not_stop_its_sibling(self) -> None:
        (path, (_, sources)), (_, (_, good)) = self.files
        self.worker.ready_stream = None
        self.config.upload.completion_mode = "wait_for_ee"
        self.enterContext(mock.patch.object(runner, "make_cloud_worker", return_value=self.worker))
        project = SimpleNamespace(config={"artifacts": {"report_csv": self.config.artifacts.report_csv}})
        build = self.worker.build_upload_plan

        def lose_tiff():
            items = build()
            path.unlink()
            return items

        with mock.patch.object(self.worker, "build_upload_plan", side_effect=lose_tiff):
            result = lookahead.publish(project, self.batch, dict(self.files), lambda _: None)
        self.assertEqual(result.status, "warning", result.message)
        self.assertEqual(set(result.failed_mosaic_sources), sources.keys())
        self.assertIn(path.name, result.message)
        self.assertEqual(self.worker.rows()[0]["receipt"]["sources"], good)
        self.assertEqual(len(self.transport.requests), 1)

    def test_changed_reserved_tiff_waits_without_holding_other_transfers(self) -> None:
        (path, _), (other, _) = self.files
        self.worker.lite_batch_id = self.batch["id"]
        self.config.upload.completion_mode = "wait_for_ee"
        data = path.read_bytes()
        self.worker.cloud = replace(self.worker.cloud, staging_limit_gib=len(data)/2**30)
        transfer = self.worker.prepare_transfer

        def change_before_transfer(row):
            if Path(row["local_file"]) == path:
                path.write_bytes(b"x" * len(data))
            transfer(row)

        self.stream.finish(dict(self.files))
        with mock.patch.object(self.worker, "prepare_transfer", side_effect=change_before_transfer):
            self.assertEqual(self.worker.run(), 2)
        rows = {Path(r["local_file"]): r for r in self.worker.rows()}
        self.assertEqual(rows[path]["state"], "WAITING_CAP")
        self.assertEqual(self.worker.journal.live_bytes(self.worker.cloud.bucket), 0)
        self.assertIn(path, self.worker.local_mosaic_errors)
        self.assertTrue(rows[path]["local_proof_hold"])
        self.assertEqual(rows[other]["state"], "VERIFIED")
        self.assertEqual(len(self.transport.requests), 1)
        path.write_bytes(data)
        self.worker.ready_stream = None
        self.worker.prepared_files = dict(self.files[:1])
        self.assertEqual(self.worker.run(), 0)
        self.assertEqual(len(self.transport.requests), 2)
        self.assertEqual(self.transport.requests[-1], rows[path]["request_id"])
        self.assertTrue(all(r["state"] == "VERIFIED" for r in self.worker.rows()))

    def test_file_lost_at_transfer_open_keeps_its_reservation_and_request(self) -> None:
        (path, _), (other, _) = self.files
        self.worker.lite_batch_id = self.batch["id"]
        self.config.upload.completion_mode = "wait_for_ee"
        data = path.read_bytes()
        upload = self.transport.upload_isolated

        def lose_tiff(row, target, *args):
            if target == path:
                target.unlink()
                target.read_bytes()
            return upload(row, target, *args)

        self.stream.finish(dict(self.files))
        with mock.patch.object(self.transport, "upload_isolated", side_effect=lose_tiff):
            self.assertEqual(self.worker.run(), 2)
        rows = {Path(r["local_file"]): r for r in self.worker.rows()}
        self.assertEqual(rows[path]["state"], "TRANSFER_RETRY")
        self.assertEqual(rows[other]["state"], "VERIFIED")
        self.assertEqual(self.worker.journal.live_bytes(self.worker.cloud.bucket), len(data))
        self.assertEqual(len(self.transport.requests), 1)
        path.write_bytes(data)
        self.worker.ready_stream = None
        self.worker.prepared_files = dict(self.files[:1])
        self.assertEqual(self.worker.run(), 0)
        self.assertEqual(self.transport.requests[-1], rows[path]["request_id"])
        self.assertEqual(self.worker.journal.live_bytes(self.worker.cloud.bucket), 0)

    def test_changed_early_notification_defers_to_final_group_validation(self) -> None:
        from swotflow_lite import grouped_runner
        (path, (_, sources)), (other, _) = self.files
        path.with_suffix(".tfw").write_bytes(b"unexpected shift")
        self.stream.notify(path.name)
        self.stream.notify(other.name)
        wave, closed = self.stream.read()
        self.assertFalse(closed)
        self.assertEqual(set(wave), {other})
        with mock.patch.object(grouped_runner, "mosaic_config", return_value=self.mosaic), \
                self.assertRaises(grouped_runner.IncompleteMosaics) as held:
            grouped_runner.verify_group_outputs({}, self.batch, self.root)
        self.assertEqual(set(held.exception.names), sources.keys())
        self.assertIn("sidecar", str(held.exception))
        self.assertEqual(held.exception.local, wave)

    def test_missing_extraction_receipt_defers_only_its_group(self) -> None:
        from swotflow_lite import grouped_runner
        (path, (_, sources)), (other, _) = self.files
        missing = next(iter(self.worker.store.artifact(path)["inputs"]))
        with self.worker.store.connection(True) as db:
            db.execute("DELETE FROM artifacts WHERE path=?", (missing,))
        self.stream.notify(path.name)
        self.stream.notify(other.name)
        self.assertEqual(set(self.stream.read()[0]), {other})
        with mock.patch.object(grouped_runner, "mosaic_config", return_value=self.mosaic), \
                self.assertRaises(grouped_runner.IncompleteMosaics) as held:
            grouped_runner.verify_group_outputs({}, self.batch, self.root)
        self.assertEqual(set(held.exception.names), sources.keys())
        self.assertIn("extraction receipt", str(held.exception))

    def test_rechecks_unfinished_batch_limit_and_stop_before_first_transfer(self):
        previous = dict(self.batch, id="older", expected={"old": {}})
        self.plan["batches"].insert(0, previous)
        row = dict(state="INGESTING", receipt={"sources":{"old": {}}})
        self.assertFalse(self.stream.has_batch_slot([row]))
        self.assertTrue(self.stream.has_batch_slot([]))
        self.stream.notify(self.files[0][0].name)
        self.stop.set()
        self.assertEqual(self.worker.run(), 0)
        self.assertFalse(self.transport.events)

    def test_controller_resumes_local_cleanup_even_if_every_ingestion_already_finished(self):
        self.exercise_controller(interrupt=True)

    def test_controller_finishes_streamed_batch_and_second_resume_is_idle(self):
        self.exercise_controller(interrupt=False)

    def test_partial_download_cleanup_does_not_send_a_removed_verified_tiff(self) -> None:
        self.exercise_partial_download(changed=False)

    def test_partial_download_and_changed_local_tiff_keep_both_holds(self) -> None:
        self.exercise_partial_download(changed=True)

    def automatic_project(self):
        logs = self.worker.store.logs
        return SimpleNamespace(root=self.root, config={
            "destination_parent": self.config.destination_parent,
            "processing": {"mosaics": str(self.path.parent), "raw_downloads": str(self.root / "raw")},
            "download": {"verified_downloads": True, "manifest_csv": str(logs / "download_manifest.csv")},
            "extract": {"manifest_csv": str(logs / "extract_manifest.csv")},
            "mosaic": {"grouping_mode": grouping.HEMISPHERE, "manifest_csv": str(self.mosaic.manifest_csv)},
            "lite": {"mode": "automatic", "cleanup_mosaics": True, "cleanup_intermediates": False},
            "artifacts": {"report_csv": str(self.config.artifacts.report_csv),
                          "ee_asset_inventory_csv": str(self.config.artifacts.ee_asset_inventory_csv)}})

    def test_storage_recovery_keeps_changed_tiff_and_verifies_sibling_under_original_id(self):
        project = self.automatic_project()
        project.config["lite"]["batch_source_gib"] = 2
        self.store_proof(dict(self.proof, inputs={}))
        self.batch.pop("local_finish_pending")
        self.batch.update(state="upload_retry_pending", source_bytes=80)
        write_json(self.worker.store.logs / "lite_plan.json", self.plan)
        self.transport.complete_after = 1
        self.transport.ee.data.listAssets.side_effect = lambda _: {"assets": list(self.transport.assets.values())}
        self.transport.ee.data.listOperations.return_value = []
        del self.worker.sync_earth_engine_inventory
        self.config.upload.fail_fast = False
        self.config.upload.completion_mode = "wait_for_ee"
        self.worker.lite_batch_id = self.batch["id"]
        self.stream.finish(dict(self.files))
        with mock.patch.object(self.worker, "staged_bytes", return_value=99 * 2**30):
            self.assertEqual(self.worker.run(), 2)
        saved = {Path(r["local_file"]): r for r in self.worker.rows()}
        self.assertEqual(len(saved), 2)
        self.assertEqual({r["state"] for r in saved.values()}, {"WAITING_CAP"})
        first, second = self.files
        first[0].write_bytes(b"damaged")
        self.worker.ready_stream = None
        self.enterContext(mock.patch.object(runner, "make_cloud_worker", return_value=self.worker))
        self.enterContext(mock.patch.object(runner, "cloud_rows", side_effect=lambda _: self.worker.rows()))
        # This uploader fixture stores TIFFs in inputs/ instead of 03_mosaics/.
        self.enterContext(mock.patch.object(runner, "storage_problem",
            side_effect=lambda *_: "cap" if second[0].is_file() else ""))
        events = []
        problem = lookahead.recover_storage(project, self.plan, self.batch, "cap", self.stop,
                                            events.append, set(), {})
        self.assertEqual(problem, "", events)
        self.assertEqual(self.transport.requests, [saved[second[0]]["request_id"]])
        self.assertEqual(first[0].read_bytes(), b"damaged")
        self.assertFalse(second[0].exists())
        self.assertEqual(self.batch["local_holds"]["mosaic"], sorted(first[1][1]))
        self.assertEqual(runner.verified_sources(project), second[1][1])
        self.assertFalse(self.transport.objects)

    def exercise_partial_download(self, *, changed: bool) -> None:
        """One pass has reached EE, one is local, and a third is waiting for NASA."""
        logs = self.worker.store.logs
        project = self.automatic_project()
        self.store_proof(dict(self.proof, inputs={}))
        first, second = self.files
        missing = name("UTM35L", orbit="557")
        self.batch.pop("local_finish_pending")
        self.batch.update(state="pending", groups=3, source_bytes=100)
        self.batch["expected"][missing] = {"algorithm": "md5", "hash": "3" * 32, "size": 20}
        self.mosaic.expected_sources = self.batch["expected"]
        write_json(logs / "lite_plan.json", self.plan)
        self.transport.complete_after = 1
        self.transport.ee.data.listAssets.side_effect = lambda _: {"assets": list(self.transport.assets.values())}
        self.transport.ee.data.listOperations.return_value = []
        del self.worker.sync_earth_engine_inventory  # Use the real inventory and revision checks.
        self.config.upload.completion_mode = "wait_for_ee"
        self.stream.finish(dict([first]))
        self.assertEqual(self.worker.run(), 0)
        self.worker.ready_stream = None
        if changed:
            second[0].write_bytes(b"corrupted")

        def partial(project, batch, folder, *args, **kwargs):
            state = runner.engine.ensure_run_state(runner.engine.AutomationConfig(project.root, project.config,
                [batch["tile"]], batch["start"], batch["end"], run_id=batch["id"], run_dir=folder))
            state.preflight_ok = True
            config_path = runner.engine.write_tile_config(project.config, folder / "group_config.yaml")
            runner.engine.append_stage_result(state, runner.engine.AutomationStageResult(
                batch["id"], batch["tile"], "download", "failed", message="HTTP 502",
                config_path=str(config_path), retry_source_download=True, nasa_issue="temporary",
                unverified_sources=[missing]))
            return state

        # Leave the confirmed copy for the actual between-batch cleanup sweep.
        self.enterContext(mock.patch.object(runner, "sync_and_cleanup"))
        self.enterContext(mock.patch.object(runner, "storage_problem", return_value=""))
        self.enterContext(mock.patch.object(runner, "execute_batch", side_effect=partial))
        self.enterContext(mock.patch.object(runner, "make_cloud_worker", return_value=self.worker))
        self.enterContext(mock.patch.object(runner, "cloud_rows", side_effect=lambda _: self.worker.rows()))
        self.enterContext(mock.patch("swotflow_lite.partial_batch.parse_config", return_value=self.mosaic))
        events = []
        result = lookahead.run_pipeline(project, self.plan, self.stop, events.append, None)
        self.assertEqual(result["batches"][0]["state"], "download_pending", events)
        if changed:
            self.assertEqual(result["batches"][0]["local_holds"],
                             {"download": [missing], "mosaic": sorted(second[1][1])})
            self.assertIn(second[0].name, result["batches"][0]["detail"])
            self.assertEqual(runner.verified_sources(project), first[1][1])
            self.assertEqual(len(self.transport.requests), 1)
        else:
            self.assertEqual(result["batches"][0]["unverified_sources"], [missing])
            self.assertEqual(runner.verified_sources(project), first[1][1] | second[1][1])
            self.assertEqual(len(self.transport.requests), 2)
        self.assertFalse(first[0].exists())
        self.assertTrue(any("Overlap cleanup: 1 verified files" in event for event in events), events)

    def exercise_controller(self, *, interrupt):
        project = SimpleNamespace(root=self.root, config={
            "destination_parent": self.config.destination_parent, "download": {
                "utm_tiles": ["UTM35L", "UTM35M"], "start_date": "2023-09-01", "end_date": "2023-09-30"},
            "extract":{}, "upload":{}, "mosaic":{"grouping_mode":grouping.HEMISPHERE}, "lite":{"mode":"automatic", "prepare_one_ahead":True,
                "cleanup_mosaics":True, "recover_staging":False}, "artifacts":{"report_csv":str(self.config.artifacts.report_csv)}})
        self.batch.pop("local_finish_pending")
        self.batch.update(source_bytes=80, state="pending")
        self.plan.update(science=runner.science_identity(project.config), scope={"tiles":["UTM35L","UTM35M"],
                         "start":"2023-09-01","end":"2023-09-30"})
        plan_path = self.root / "00_logs/lite_plan.json"
        write_json(plan_path, self.plan)
        ingested = threading.Event()
        calls = []
        real_delete = self.transport.delete
        def deleted(row):
            real_delete(row)
            if len(self.transport.assets) == 2 and not self.transport.objects:
                ingested.set()
        self.transport.delete = deleted
        def local(project, batch, folder, automatic, stop, progress, *, on_mosaic_ready):
            calls.append(batch["id"])
            config = runner.engine.AutomationConfig(project.root, project.config, ["UTM35S"],
                         batch["start"], batch["end"], run_id=batch["id"], run_dir=folder)
            state = runner.engine.ensure_run_state(config)
            state.preflight_ok = True
            runner.engine.append_stage_result(state, runner.engine.AutomationStageResult(state.run_id,
                                                                   "UTM35S", "mosaic", "success"))
            if len(calls) == 1:
                for path, _ in self.files:
                    on_mosaic_ready(path.name)
                self.assertTrue(ingested.wait(8), "EE should finish while local preparation is still open")
                self.assertTrue(json.loads(plan_path.read_text())["batches"][0]["local_finish_pending"])
                if interrupt:
                    stop.set()
                    state.stopped, state.stop_reason = True, "Stop after mosaic"
            if not state.stopped:
                runner.engine.append_stage_result(state, runner.engine.AutomationStageResult(state.run_id,
                                                                 "UTM35S", "extracted_cleanup", "success"))
            return state
        with ExitStack() as stack:
            def cleanup(config, tile, stage, *, retain_path):
                path = self.files[0][0]
                self.assertTrue(retain_path(path))
                self.assertFalse(retain_path(path.with_name(path.name.replace("20230920", "20230820"))))
                return 0, 0, []
            stack.enter_context(mock.patch.object(runner.engine, "cleanup_stage", side_effect=cleanup))
            for module, attribute, replacement in (
                    (runner, "validate", mock.Mock()), (runner, "sync_and_cleanup", mock.Mock()),
                    (runner, "storage_problem", lambda *_: ""), (runner, "execute_batch", local),
                    (runner, "make_cloud_worker", lambda _: self.worker), (runner, "cloud_rows", lambda _:self.worker.rows()),
                    (overlap, "reconcile", lambda *a, **k:self.worker.reconcile()),
                    (lookahead, "local_config", lambda *a:{}), (lookahead, "mosaic_config", lambda *a:self.mosaic),
                    (lookahead, "files_for_batch", lambda *a:dict(self.files))):
                stack.enter_context(mock.patch.object(module, attribute, replacement))
            messages = []
            plan = runner.run(project, self.stop, messages.append)
            self.assertEqual(runner.verified_sources(project), self.batch["expected"])
            if interrupt:
                self.assertEqual(plan["pipeline"]["state"], "paused")
                self.assertEqual(plan["batches"][0]["state"], "paused")
                self.assertTrue(all(path.is_file() for path, _ in self.files))
                self.stop.clear()
                plan = runner.run(project, self.stop)
            self.assertEqual(plan["pipeline"]["state"], "complete", messages)
            self.assertNotIn("local_finish_pending", plan["batches"][0])
            runner.run(project, self.stop)
        self.assertEqual(len(calls), 2 if interrupt else 1)
        self.assertEqual(len(self.transport.requests), 2)
        self.assertFalse(self.transport.objects)
