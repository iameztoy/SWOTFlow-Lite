"""Bounded transfer scheduling, ownership, recovery and accounting regressions."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
import time
import unittest
from unittest import mock

from tests import test_cloud_upload as fixtures
from tests.test_cloud_upload import NAME
from swotflow.earthengine.uploader import UploadItem
from swotflow.verification.pipeline import file_hash
from swotflow.earthengine.cloud.journal import cloud_metrics
from swotflow.earthengine.cloud.transport import GoogleTransport


class CloudParallelTests(unittest.TestCase):
    def test_released_mosaic_waits_for_staging_capacity_then_resumes_once(self):
        from swotflow.earthengine.cloud.recovery import release_staging
        row = self.worker.prepare(self.item)
        self.worker.prepare_transfer(row)
        generation = self.transport.upload(row, self.path, self.worker.secrets)
        row.update(state="STAGED", generation=generation)
        self.worker.save(row)
        self.assertTrue(release_staging(self.worker, row))
        original = self.worker.cloud
        self.worker.cloud = replace(original, staging_limit_gib=1e-12)
        self.assertEqual(self.run_worker(), 1)
        self.assertFalse(self.transport.requests)
        self.worker.cloud = original
        self.config.upload.completion_mode = "wait_for_ee"
        self.assertEqual(self.run_worker(), 0)
        self.assertEqual(len(self.transport.requests), 1)
        self.assertFalse(self.transport.objects)

    def test_transfer_uses_isolated_credentials_and_session_without_initializing_ee(self):
        transport = GoogleTransport.__new__(GoogleTransport)
        transport.config = self.config.cloud
        transport.http = mock.Mock()
        credentials = transport.http.credentials.with_quota_project.return_value
        with mock.patch('google.auth.default', side_effect=AssertionError("unexpected ADC")) as auth, \
             mock.patch('google.auth.transport.requests.AuthorizedSession') as session, \
             mock.patch.object(GoogleTransport, 'upload', autospec=True, return_value='generation') as upload, \
             mock.patch('ee.Initialize') as initialize:
            result = transport.upload_isolated({'asset_id': 'test'}, self.path, self.worker.secrets, None)
        self.assertEqual(result, 'generation')
        auth.assert_not_called()
        transport.http.credentials.with_quota_project.assert_called_once_with(self.config.cloud.project)
        session.assert_called_once_with(credentials)
        isolated = upload.call_args.args[0]
        self.assertIsNot(isolated, transport)
        self.assertIsNot(isolated.http, transport.http)
        session.return_value.__exit__.assert_called_once()
        initialize.assert_not_called()

    def setUp(self):
        fixtures.CloudWorkflowTests.setUp(self)
        self.config.cloud = replace(self.config.cloud, concurrent_uploads=2)
        self.worker.cloud = self.config.cloud
        self.config.execution.task_poll_seconds = .001
        self.config.execution.wait_timeout_minutes = .1
        self.transport.upload_isolated = self.transport.upload
        self.items = [self.item]

    def add_items(self, count):
        for n in range(1, count):
            path = self.path.with_name(NAME.replace('_003_555_', f'_003_{555+n:03}_'))
            path.write_bytes(self.path.read_bytes())
            proof = {**self.proof, 'path': str(path.resolve()), 'sha256': file_hash(path),
                     'sources': {f'source{n}.nc': {'algorithm': 'sha256', 'hash': str(n)}}}
            with self.worker.store.connection(True) as db:
                db.execute('INSERT INTO artifacts(path,stage,utc,payload) VALUES (?,?,?,?)',
                           (str(path.resolve()), 'mosaic', proof['utc'], json.dumps(proof)))
            self.items.append(UploadItem(path, path.stem, self.config.destination_parent+'/'+path.stem))

    def run_worker(self):
        with mock.patch.object(self.worker, 'build_upload_plan', return_value=self.items):
            return self.worker._run()

    def two_batch_plan(self):
        self.add_items(2)
        first, following = self.items
        batches = []
        for batch, item in zip(("first", "following"), self.items):
            source = item.local_file.with_suffix(".nc").name.replace("_MOSA_", "_001F_")
            proof = self.worker.store.artifact(item.local_file)
            proof["sources"] = {source: {"algorithm": "sha256", "hash": "1" * 64}}
            with self.worker.store.connection(True) as db:
                db.execute("INSERT INTO artifacts(path,stage,utc,payload) VALUES (?,?,?,?)",
                           (proof["path"], "mosaic", proof["utc"], json.dumps(proof)))
            batches.append({"id": batch, "tile": "UTM35L", "expected": proof["sources"]})
        plan = self.config.mosaic_manifest_csv.parent / "lite_plan.json"
        plan.write_text(json.dumps({"batches": batches}), encoding="utf-8")
        self.config.lite_project = True
        self.config.upload.fail_fast = False
        self.config.upload.completion_mode = "wait_for_ee"
        self.config.upload.retry_attempts = 1
        self.transport.complete_after = 0
        self.worker.lite_batch_id = "first"
        self.items = [first]
        return first, following

    def interrupt_first_batch(self):
        from swotflow.earthengine.cloud.transport import TransferInterrupted
        first, following = self.two_batch_plan()
        with mock.patch.object(self.transport, "upload_isolated", side_effect=TransferInterrupted()) as send:
            self.assertEqual(self.run_worker(), 2)
        self.assertEqual(send.call_count, 3)
        row = self.worker.journal.get(first.asset_id)
        self.assertEqual(row["state"], "TRANSFER_RETRY")
        self.assertFalse(self.transport.requests)
        self.worker.lite_batch_id = "following"
        self.items = [following]
        proof = self.worker.store.artifact(following.local_file)
        self.worker.prepared_files = {following.local_file: (proof["sha256"], proof["sources"])}
        return first, following, row

    def test_interrupted_staging_read_retries_before_import_without_another_transfer(self):
        from swotflow.earthengine.cloud.transport import TransferInterrupted
        first, _ = self.two_batch_plan()
        read = self.transport.object
        interrupted = []

        def read_staged(row):
            if row["state"] == "STAGED" and not interrupted:
                interrupted.append(row["request_id"])
                raise TransferInterrupted("Read staged object interrupted")
            return read(row)

        with mock.patch.object(self.transport, "object", side_effect=read_staged):
            self.assertEqual(self.run_worker(), 0)
        self.assertEqual(self.transport.requests, interrupted)
        self.assertEqual(self.transport.events.count(("transfer", first.asset_id)), 1)
        self.assertEqual(self.worker.journal.get(first.asset_id)["state"], "VERIFIED")

    def test_repeated_staging_read_failure_parks_generation_for_next_batch(self):
        from swotflow.earthengine.cloud.transport import TransferInterrupted
        first, following = self.two_batch_plan()
        read = self.transport.object

        def read_staged(row):
            if row["state"] == "STAGED":
                raise TransferInterrupted("Read staged object interrupted")
            return read(row)

        with mock.patch.object(self.transport, "object", side_effect=read_staged):
            self.assertEqual(self.run_worker(), 2)
        parked = self.worker.journal.get(first.asset_id)
        self.assertEqual((parked["state"], parked["pre_submit_interruptions"]), ("TRANSFER_RETRY", 3))
        self.assertFalse(self.transport.requests)
        self.assertEqual(self.worker.journal.live_bytes(self.worker.cloud.bucket), parked["size"])
        self.assertEqual(cloud_metrics(self.config.artifacts.report_csv)["Cloud EE ingestions verified"], "0")
        self.worker.lite_batch_id = "following"
        self.items = [following]
        proof = self.worker.store.artifact(following.local_file)
        self.worker.prepared_files = {following.local_file: (proof["sha256"], proof["sources"])}
        self.assertEqual(self.run_worker(), 0)
        done = self.worker.journal.get(first.asset_id)
        self.assertEqual((done["state"], done["request_id"], done["receipt"]),
                         ("VERIFIED", parked["request_id"], parked["receipt"]))
        self.assertEqual(self.transport.events.count(("transfer", first.asset_id)), 1)
        self.assertEqual(len(set(self.transport.requests)), 2)
        self.assertFalse(self.transport.objects)
        self.assertEqual(cloud_metrics(self.config.artifacts.report_csv)["Cloud EE ingestions verified"], "2")

    def test_sdk_lookup_interruption_after_full_transfer_does_not_block_next_batch(self):
        from ee.ee_exception import EEException
        from swotflow_lite.statistics_details import cloud_table
        from swotflow_lite.overlap import deferred_sources, submitted_sources
        from swotflow_lite.grouping import PlannedGroups
        first, following = self.two_batch_plan()
        original = self.transport.asset
        self.transport.ee.data.getAsset.side_effect = EEException("opaque error access_token=PRIVATE")

        def lookup(asset):
            if asset == first.asset_id and self.transport.objects:
                return GoogleTransport.asset(self.transport, asset)
            return original(asset)

        with mock.patch.object(self.transport, "asset", side_effect=lookup):
            self.assertEqual(self.run_worker(), 2)
            parked = self.worker.journal.get(first.asset_id)
            self.assertEqual((parked["state"], parked["pre_submit_interruptions"]), ("TRANSFER_RETRY", 3))
            self.assertNotIn("PRIVATE", json.dumps(parked))
            self.assertTrue(parked["retry_staged_read"])
            self.assertEqual(self.worker.staged_bytes(), parked["size"])
            self.assertFalse(self.transport.requests)
            groups = PlannedGroups(json.loads((self.config.mosaic_manifest_csv.parent / "lite_plan.json").read_text()))
            self.assertEqual(deferred_sources([parked], groups), parked["receipt"]["sources"])
            self.assertFalse(submitted_sources([parked], groups))
            self.worker.lite_batch_id = "following"
            self.items = [following]
            proof = self.worker.store.artifact(following.local_file)
            self.worker.prepared_files = {following.local_file: (proof["sha256"], proof["sources"])}
            self.assertEqual(self.run_worker(), 0)
            self.assertEqual(self.worker.journal.get(following.asset_id)["state"], "VERIFIED")
            self.assertEqual(self.worker.journal.get(first.asset_id)["pre_submit_interruptions"], 4)
            self.assertEqual(len(self.transport.requests), 1)

        # A later catch-up reuses the already staged TIFF without a second transfer.
        self.items = [first]
        self.worker.prepared_files = None
        self.assertEqual(self.run_worker(), 0)
        done = self.worker.journal.get(first.asset_id)
        self.assertEqual((done["state"], done["receipt"]), ("VERIFIED", parked["receipt"]))
        self.assertEqual(self.transport.events.count(("transfer", first.asset_id)), 1)
        self.assertEqual(self.transport.requests.count(parked["request_id"]), 1)
        self.assertEqual(self.worker.staged_bytes(), 0)
        self.assertFalse(self.transport.objects)
        stats = cloud_table([done])[0]
        self.assertEqual((stats["pre_submit_interruptions"], stats["last_failure_stage"]), (4, "EE asset lookup"))
        self.assertEqual(stats["interbatch_rounds"], 1)
        self.assertFalse(stats["error"])
        self.assertEqual(cloud_metrics(self.config.artifacts.report_csv)["Cloud EE ingestions verified"], "2")

    def test_sdk_lookup_uses_response_status_and_never_treats_an_exception_as_absence(self):
        from ee.ee_exception import EEException
        from swotflow.earthengine.cloud.transport import AssetLookupInterrupted
        for status in (404, 408, 429, 502, 503, 401, 403, 400):
            with self.subTest(status=status):
                inner = RuntimeError()
                inner.resp = mock.Mock(status=status)
                wrapped = EEException("request for asset 404")
                wrapped.__cause__ = inner
                self.transport.ee.data.getAsset.side_effect = wrapped
                if status == 404:
                    self.assertIsNone(GoogleTransport.asset(self.transport, "asset"))
                elif status in (401, 403, 400):
                    with self.assertRaises(EEException):
                        GoogleTransport.asset(self.transport, "asset")
                else:
                    with self.assertRaises(AssetLookupInterrupted) as caught:
                        GoogleTransport.asset(self.transport, "asset")
                    self.assertEqual(caught.exception.status, status)
        self.transport.ee.data.getAsset.side_effect = EEException("Permission denied")
        with self.assertRaises(EEException):
            GoogleTransport.asset(self.transport, "asset")
        throttle = EEException("userRateLimitExceeded")
        throttle.resp = mock.Mock(status=403)
        self.transport.ee.data.getAsset.side_effect = throttle
        with self.assertRaises(AssetLookupInterrupted):
            GoogleTransport.asset(self.transport, "asset")
        self.transport.ee.data.getAsset.side_effect = None
        for empty in (None, {}, []):
            self.transport.ee.data.getAsset.return_value = empty
            with self.assertRaises(AssetLookupInterrupted):
                GoogleTransport.asset(self.transport, "asset")

    def test_single_rejected_storage_object_uses_later_handoff_without_tight_retry_loop(self):
        from swotflow.earthengine.cloud.transport import CloudHTTPError
        first, following = self.two_batch_plan()
        with mock.patch.object(self.transport, "upload_isolated", side_effect=CloudHTTPError("Upload mosaic", 400)) as send:
            self.assertEqual(self.run_worker(), 2)
            self.assertEqual(send.call_count, 1)
        row = self.worker.journal.get(first.asset_id)
        self.assertEqual((row["state"], row["last_failure_type"]), ("TRANSFER_RETRY", "HTTP 400"))
        self.assertTrue(first.local_file.exists())
        self.assertFalse(self.transport.requests)
        self.worker.lite_batch_id = "following"
        self.items = [following]
        self.assertEqual(self.run_worker(), 0)
        self.assertEqual(self.transport.requests.count(row["request_id"]), 1)
        self.assertEqual(self.worker.journal.get(first.asset_id)["state"], "VERIFIED")
        self.assertEqual(self.worker.journal.get(following.asset_id)["state"], "VERIFIED")
        self.assertFalse(self.transport.objects)

    def test_empty_submission_receipt_reuses_saved_id_and_records_only_one_operation(self):
        first, _ = self.two_batch_plan()
        submit = self.transport.submit
        def partial(request_id, manifest):
            op = submit(request_id, manifest)
            return None if len(self.transport.requests) == 1 else op
        with mock.patch.object(self.transport, "submit", side_effect=partial):
            self.assertEqual(self.run_worker(), 0)
        row = self.worker.journal.get(first.asset_id)
        self.assertEqual((row["state"], row["last_failure_stage"]), ("VERIFIED", "EE submission"))
        self.assertEqual(self.transport.requests, [row["request_id"]] * 2)
        self.assertEqual(len(self.transport.operations), 1)
        self.assertEqual(self.transport.events.count(("transfer", first.asset_id)), 1)
        self.assertFalse(self.transport.objects)

    def test_old_released_unsubmitted_stage_restages_once_without_confusing_uncertain_rows(self):
        from swotflow.earthengine.cloud.journal import utc
        from swotflow.earthengine.cloud.recovery import release_staging
        from swotflow_lite.transfer_retry import due
        first, following = self.two_batch_plan()
        row = self.worker.prepare(first)
        self.worker.prepare_transfer(row)
        generation = self.transport.upload(row, first.local_file, self.worker.secrets)
        row.update(state="STAGED", generation=generation, staged_at=utc())
        self.worker.save(row)
        self.assertTrue(release_staging(self.worker, row))
        self.assertTrue(due(row, "following", datetime.now(timezone.utc)))
        for uncertain in ({"submitted_at": utc()}, {"operation": "active"}, {"submitted_numeric_orbit_ids": False},
                          {"released_generation": "another-generation"}):
            self.assertFalse(due({**row, **uncertain}, "following", datetime.now(timezone.utc)))
        self.worker.lite_batch_id = "following"
        self.items = [following]
        proof = self.worker.store.artifact(following.local_file)
        self.worker.prepared_files = {following.local_file: (proof["sha256"], proof["sources"])}
        self.assertEqual(self.run_worker(), 0)
        done = self.worker.journal.get(first.asset_id)
        self.assertEqual((done["state"], done["request_id"]), ("VERIFIED", row["request_id"]))
        self.assertEqual(self.transport.events.count(("transfer", first.asset_id)), 2)
        self.assertEqual(self.transport.requests.count(row["request_id"]), 1)
        self.assertFalse(self.transport.objects)

    def test_interrupted_ee_post_recovers_original_operation_while_other_batches_progress(self):
        from swotflow.earthengine.cloud.recovery import deferred_submission, release_staging
        from swotflow.earthengine.cloud.transport import CloudServiceError
        from swotflow_lite.grouping import PlannedGroups
        from swotflow_lite.overlap import deferred_sources, submitted_sources
        first, following = self.two_batch_plan()
        original_submit = self.transport.submit
        first_requests = []
        def lose_response(request_id, manifest):
            operation = original_submit(request_id, manifest)
            if manifest["name"] == first.asset_id:
                first_requests.append(request_id)
                if len(first_requests) <= 4:
                    raise CloudServiceError("EE ingestion request: HTTP 502.", status=502)
            return operation
        with mock.patch.object(self.transport, "submit", side_effect=lose_response):
            self.assertEqual(self.run_worker(), 2)
            pending = self.worker.journal.get(first.asset_id)
            self.assertTrue(deferred_submission(pending))
            self.assertFalse(release_staging(self.worker, pending))
            self.assertEqual(cloud_metrics(self.config.artifacts.report_csv)["Cloud EE ingestions verified"], "0")
            self.assertEqual(len(self.transport.objects), 1)
            plan = json.loads((self.config.mosaic_manifest_csv.parent / "lite_plan.json").read_text())
            self.assertEqual(deferred_sources([pending], PlannedGroups(plan)), plan["batches"][0]["expected"])
            self.assertFalse(submitted_sources([pending]))
            self.worker.lite_batch_id = "following"
            self.items = [following]
            proof = self.worker.store.artifact(following.local_file)
            self.worker.prepared_files = {following.local_file: (proof["sha256"], proof["sources"])}
            self.assertEqual(self.run_worker(), 0)
            self.assertEqual(self.worker.journal.get(following.asset_id)["state"], "VERIFIED")
            self.assertEqual(self.worker.journal.get(first.asset_id)["state"], "SUBMITTING")
            self.assertTrue(first.local_file.exists())
            self.worker.lite_batch_id = "next"
            self.items = []
            self.assertEqual(self.run_worker(), 0)
        done = self.worker.journal.get(first.asset_id)
        self.assertEqual(done["state"], "VERIFIED")
        self.assertEqual(done["receipt"], pending["receipt"])
        self.assertEqual(first_requests, [pending["request_id"]] * 5)
        self.assertEqual(self.transport.events.count(("transfer", first.asset_id)), 1)
        self.assertEqual(len(self.transport.operations), 2)
        self.assertFalse(self.transport.objects)
        self.assertEqual(cloud_metrics(self.config.artifacts.report_csv)["Cloud EE ingestions verified"], "2")

    def test_lost_ee_reply_with_one_batch_slot_parks_next_tiff_until_catch_up(self):
        first, following = self.two_batch_plan()
        original = self.transport.submit
        requests = []
        def lose(request_id, manifest):
            requests.append(request_id)
            original(request_id, manifest)
            raise TimeoutError("interrupted reply")

        with mock.patch.object(self.transport, "submit", side_effect=lose):
            self.assertEqual(self.run_worker(), 2)
            first_id = self.worker.journal.get(first.asset_id)["request_id"]
            self.worker.lite_batch_id = "following"
            proof = self.worker.store.artifact(following.local_file)
            self.worker.prepared_files = {following.local_file: (proof["sha256"], proof["sources"])}
            stream = mock.Mock(cancelled=False)
            stream.read.return_value = (self.worker.prepared_files, True)
            stream.has_batch_slot.side_effect = lambda rows: not rows
            self.worker.ready_stream = stream
            with mock.patch.object(self.worker, "plan_stream_files", return_value=[following]):
                self.assertEqual(self.worker.run(), 2)
        self.assertEqual(requests, [first_id] * 4)
        waiting = self.worker.journal.get(following.asset_id)
        self.assertEqual(waiting["state"], "WAITING_CAP")
        self.assertIn("saved Earth Engine submission", waiting["error"])
        self.assertTrue(following.local_file.is_file())
        self.assertEqual(self.worker.staged_bytes(), first.local_file.stat().st_size)
        self.assertEqual(len(self.transport.objects), 1)
        self.worker.ready_stream = None
        self.items = [following]
        self.assertEqual(self.run_worker(), 0)
        self.assertEqual({row["state"] for row in self.worker.rows()}, {"VERIFIED"})
        self.assertEqual(len(self.transport.operations), 2)
        self.assertEqual(self.transport.requests[-1], waiting["request_id"])
        self.assertEqual(self.transport.events.count(("transfer", first.asset_id)), 1)
        self.assertEqual(self.worker.staged_bytes(), 0)

    def test_uncertain_ee_slot_retains_an_already_staged_sibling_without_resending_bytes(self):
        first, following = self.two_batch_plan()
        self.config.upload.max_active_ingestions = 1
        for item in (first, following):
            row = self.worker.prepare(item)
            self.worker.prepare_transfer(row)
            generation = self.transport.upload(row, item.local_file, self.worker.secrets)
            row.update(generation=generation, state="STAGED", staged_at="saved")
            self.worker.save(row)
        self.items = []
        with mock.patch.object(self.transport, "submit", side_effect=TimeoutError("temporary")):
            self.assertEqual(self.run_worker(), 2)
        parked = self.worker.journal.get(following.asset_id)
        self.assertEqual(parked["state"], "TRANSFER_RETRY")
        self.assertTrue(parked["retry_staged_read"])
        self.assertFalse(parked.get("submitted_at"))
        self.assertEqual(len(self.transport.objects), 2)
        self.worker.lite_batch_id = "following"
        self.items = [following]
        self.assertEqual(self.run_worker(), 0)
        self.assertEqual(self.transport.events.count(("transfer", following.asset_id)), 1)
        self.assertEqual(len(self.transport.requests), 2)
        self.assertEqual(self.worker.staged_bytes(), 0)

    def test_following_batch_recovers_previous_mosaic_under_one_slot_and_accounts_once(self):
        first, following, parked = self.interrupt_first_batch()
        self.config.lite_max_pending_batches = 1
        self.assertEqual(self.run_worker(), 0)
        verified = self.worker.journal.get(first.asset_id)
        self.assertEqual((verified["state"], verified["interbatch_rounds"], verified["last_retry_batch"]),
                         ("VERIFIED", 1, "following"))
        for key in ("request_id", "secret_id", "receipt", "sha256"):
            self.assertEqual(verified[key], parked[key])
        self.assertEqual(set(self.transport.assets), {first.asset_id, following.asset_id})
        self.assertLess(self.transport.events.index(("delete", first.asset_id)),
                        self.transport.events.index(("transfer", following.asset_id)))
        self.assertEqual(len(set(self.transport.requests)), 2)
        self.assertFalse(self.transport.objects)
        metrics = cloud_metrics(self.config.artifacts.report_csv)
        self.assertEqual(metrics["Cloud mosaics retried in later batches"], "1")
        self.assertEqual(metrics["Cloud EE ingestions verified"], "2")
        self.items = []
        self.assertEqual(self.run_worker(), 0)
        self.assertEqual(len(self.transport.requests), 2)

    def test_repeat_interruption_waits_for_another_handoff_without_blocking_healthy_mosaic(self):
        from swotflow.earthengine.cloud.transport import TransferInterrupted
        from swotflow_lite.transfer_retry import due
        first, following, parked = self.interrupt_first_batch()
        def sometimes(row, *args):
            if row["asset_id"] == first.asset_id:
                raise TransferInterrupted()
            return self.transport.upload(row, *args)
        with mock.patch.object(self.transport, "upload_isolated", side_effect=sometimes) as send:
            self.assertEqual(self.run_worker(), 0)
            self.assertEqual(send.call_count, 2)
            self.items = []
            self.assertEqual(self.run_worker(), 0)
            self.assertEqual(send.call_count, 2)
        row = self.worker.journal.get(first.asset_id)
        self.assertEqual((row["state"], row["transfer_interruptions"], row["interbatch_rounds"]),
                         ("TRANSFER_RETRY", 4, 1))
        self.assertEqual(row["request_id"], parked["request_id"])
        self.assertEqual(set(self.transport.assets), {following.asset_id})
        self.assertTrue(first.local_file.exists())
        now = datetime.now(timezone.utc)
        self.assertFalse(due(row, "next", now))
        self.assertTrue(due(row, "next", now + timedelta(minutes=6)))
        for overrides in ({"state": "INGESTING"}, {"operation": "active"}, {"submitted_at": "unknown"},
                          {"manual_import": {"id": "manual"}}, {"generation": "unknown"},
                          {"deferred_at": ""}):
            self.assertFalse(due({**row, **overrides}, "next", now + timedelta(days=1)))

    def test_released_interrupted_transfer_waits_for_bytes_and_keeps_ingestion_identity(self):
        from swotflow.earthengine.cloud.recovery import release_staging
        from swotflow_lite.transfer_retry import admit_interrupted_transfer
        first, following, parked = self.interrupt_first_batch()
        # A transfer can create the object even when the final response was lost.
        self.transport.upload(parked, first.local_file, self.worker.secrets)
        self.assertTrue(release_staging(self.worker, parked))
        original = self.worker.cloud
        self.worker.cloud = replace(original, staging_limit_gib=1e-12)
        admit_interrupted_transfer(self.worker)
        self.assertEqual(self.worker.journal.get(first.asset_id)["state"], "LOCAL_RETRY")
        self.worker.cloud = original
        self.worker.ee_operations_by_asset[first.asset_id] = "unknown operation"
        admit_interrupted_transfer(self.worker)
        self.assertEqual(self.worker.journal.get(first.asset_id)["state"], "LOCAL_RETRY")
        self.worker.ee_operations_by_asset.clear()
        self.assertEqual(self.run_worker(), 0)
        recovered = self.worker.journal.get(first.asset_id)
        self.assertEqual((recovered["state"], recovered["request_id"]), ("VERIFIED", parked["request_id"]))
        self.assertNotEqual(recovered["secret_id"], parked["secret_id"])
        self.assertEqual(set(self.transport.assets), {first.asset_id, following.asset_id})

    def test_eight_transfers_overlap_but_only_main_thread_writes_history(self):
        self.assert_parallel_transfers(8)

    def test_sixteen_transfers_keep_single_writer_and_saved_operations(self):
        self.assert_parallel_transfers(16)

    def assert_parallel_transfers(self, count):
        self.add_items(count)
        self.config.cloud = replace(self.config.cloud, concurrent_uploads=count)
        self.worker.cloud = self.config.cloud
        self.config.upload.max_active_ingestions = count
        self.transport.complete_after = 10000
        barrier = threading.Barrier(count, timeout=10)
        main = threading.get_ident()
        writer_threads = []
        original_save = self.worker.save
        def save(row):
            writer_threads.append(threading.get_ident()); original_save(row)
        def transfer(*args):
            self.assertNotEqual(threading.get_ident(), main)
            barrier.wait()
            return self.transport.upload(*args)
        self.transport.upload_isolated = transfer
        with mock.patch.object(self.worker, 'save', side_effect=save):
            self.assertEqual(self.run_worker(), 0)
        self.assertEqual(set(writer_threads), {main})
        self.assertEqual(len(self.transport.operations), count)
        self.assertTrue(all(r['state']=='INGESTING' for r in self.worker.rows()))
        self.assertEqual(len(self.transport.objects), count)

    def test_ingestion_cap_is_separate_and_verified_copies_are_cleaned(self):
        self.add_items(4)
        self.config.upload.max_active_ingestions = 1
        self.config.upload.completion_mode = 'wait_for_ee'
        self.transport.complete_after = 0
        original_submit = self.transport.submit
        def submit(rid, manifest):
            active = [op for op in self.transport.operations.values() if op['manifest']['name'] not in self.transport.assets]
            self.assertEqual(len(active), 0)
            return original_submit(rid, manifest)
        self.transport.submit = submit
        self.assertEqual(self.run_worker(), 0)
        self.assertFalse(self.transport.objects)
        self.assertTrue(all(r['state']=='VERIFIED' and r['deleted_at'] for r in self.worker.rows()))
        metrics = cloud_metrics(self.config.artifacts.report_csv)
        self.assertEqual(metrics['Cloud staging copies removed'], '4')
        before = list(self.transport.requests)
        self.assertEqual(self.run_worker(), 0)
        self.assertEqual(self.transport.requests, before)

    def test_staging_budget_reserves_bytes_of_inflight_transfers(self):
        self.add_items(2)
        self.config.cloud = replace(self.config.cloud, staging_limit_gib=self.path.stat().st_size/2**30)
        self.worker.cloud = self.config.cloud
        self.config.upload.completion_mode = 'wait_for_ee'
        self.transport.complete_after = 0
        self.assertEqual(self.run_worker(), 0)
        events = [e[0] for e in self.transport.events]
        self.assertLess(events.index('delete'), len(events)-1-events[::-1].index('transfer'))

    def test_deadline_drains_transfer_without_submitting_or_deleting_pending_bytes(self):
        self.config.execution.wait_timeout_minutes = .002
        def slow(*args):
            time.sleep(.2)
            return self.transport.upload(*args)
        self.transport.upload_isolated = slow
        self.assertEqual(self.run_worker(), 1)
        row = self.worker.rows()[0]
        self.assertEqual(row['state'], 'STAGED')
        self.assertTrue(self.transport.objects)
        self.assertFalse(self.transport.requests)
        self.assertTrue(self.path.exists())

    def test_fail_fast_preserves_other_running_transfer_until_it_settles(self):
        self.add_items(2); self.config.upload.fail_fast=True
        barrier=threading.Barrier(2, timeout=3)
        def transfer(row,*args):
            barrier.wait()
            if row['asset_id']==self.item.asset_id:
                raise RuntimeError('network interruption')
            time.sleep(.1)
            return self.transport.upload(row,*args)
        self.transport.upload_isolated=transfer
        self.assertEqual(self.run_worker(),1)
        self.assertEqual(self.worker.journal.get(self.items[1].asset_id)['state'],'STAGED')
        self.assertFalse(self.transport.requests)
        self.assertEqual(len(self.transport.objects),1)

    def test_lost_submission_response_reuses_persisted_request_id(self):
        self.config.upload.retry_attempts=2
        self.transport.complete_after=10000
        self.transport.lost_response=True
        self.assertEqual(self.run_worker(),0)
        self.assertEqual(len(self.transport.requests),2)
        self.assertEqual(len(set(self.transport.requests)),1)
        self.assertEqual(len(self.transport.operations),1)

    def test_exhausted_unknown_submission_does_not_block_staged_files_for_hours(self):
        self.add_items(2); self.config.upload.max_active_ingestions=1
        self.transport.submit=mock.Mock(side_effect=RuntimeError('lost response'))
        started=time.monotonic()
        self.assertEqual(self.run_worker(),1)
        self.assertLess(time.monotonic()-started,3)
        self.assertEqual({r['state'] for r in self.worker.rows()},{'SUBMITTING','STAGED'})
        self.assertEqual(len(self.transport.objects),2)

    def test_no_budget_does_not_start_transfers(self):
        self.config.cloud=replace(self.config.cloud,staging_limit_gib=1e-9)
        self.worker.cloud=self.config.cloud
        self.assertEqual(self.run_worker(),1)
        self.assertFalse(self.transport.objects)
        self.assertFalse(self.transport.requests)

    def test_restart_staged_copy_does_not_retransfer(self):
        row=self.worker.prepare(self.item)
        self.worker.prepare_transfer(row)
        generation=self.transport.upload(row,self.path,self.worker.secrets)
        # Simulate a crash after upload before the main thread records completion.
        self.assertEqual(row['state'],'TRANSFERRING')
        def resume(row,*args):
            return self.transport.check_object(row,self.transport.object(row))
        self.transport.upload_isolated=resume
        self.assertEqual(self.run_worker(),0)
        self.assertEqual(len([e for e in self.transport.events if e[0]=='transfer']),1)
        self.assertEqual(self.worker.rows()[0]['generation'],generation)
