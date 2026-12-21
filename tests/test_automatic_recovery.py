"""Real SQLite locks, recorded request identities and offline Google failures."""
from contextlib import closing
import json
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

import requests

from swotflow.earthengine.cloud import reconnect, transport
from swotflow.project import contention
from swotflow.verification import writer
from swotflow_lite import lookahead
from tests import test_cloud_parallel as parallel


class AutomaticRecoveryTests(unittest.TestCase):
    add_items = parallel.CloudParallelTests.add_items
    two_batch_plan = parallel.CloudParallelTests.two_batch_plan
    run_worker = parallel.CloudParallelTests.run_worker

    def setUp(self):
        parallel.CloudParallelTests.setUp(self)
        self.messages = []
        self.stop = mock.Mock(spec=threading.Event)
        self.stop.is_set.return_value = False
        self.stop.wait.return_value = False
        self.enterContext(reconnect.automatic_reconnect(self.stop, self.messages.append, extended=True))
        self.enterContext(mock.patch.object(contention, "BUSY_SECONDS", .005))
        self.controller = reconnect.current_reconnect()

    def hold(self, path):
        db = self.enterContext(closing(sqlite3.connect(path)))
        db.execute("BEGIN IMMEDIATE")
        return db

    def test_journal_locked_immediately_after_ee_accepts_no_duplicate_or_early_delete(self):
        first, _ = self.two_batch_plan()
        submit = self.transport.submit
        def accept(request_id, manifest):
            result = submit(request_id, manifest)
            lock = self.hold(self.worker.journal.path)
            def release(delay):
                self.assertEqual(self.worker.journal.get(first.asset_id)["state"], "SUBMITTING")
                self.assertTrue(self.path.exists())
                self.assertTrue(self.transport.objects)
                lock.rollback()
                return False
            self.stop.wait.side_effect = release
            return result
        with mock.patch.object(self.transport, "submit", side_effect=accept):
            self.assertEqual(self.run_worker(), 0)
        row = self.worker.journal.get(first.asset_id)
        self.assertEqual(row["state"], "VERIFIED")
        self.assertEqual(self.transport.requests, [row["request_id"]])
        self.assertEqual(self.transport.events.count(("transfer", first.asset_id)), 1)
        self.assertEqual(self.transport.events.count(("delete", first.asset_id)), 1)
        self.assertIn("cloud_uploads.sqlite3", self.messages[0])
        self.assertIn("writer admission", self.messages[0])

    def test_verification_and_project_db_waits_resume_without_repeating_the_work(self):
        first, _ = self.two_batch_plan()
        for path in (self.worker.report.database.path, self.worker.store.path):
            lock = self.hold(path)
            delays = []
            def release(seconds):
                delays.append(seconds)
                if len(delays) == 3:
                    lock.rollback()
                return False
            self.stop.wait.side_effect = release
            if path == self.worker.store.path:
                self.worker.store.record_ingestion(dict(asset_id=first.asset_id, phase="prepared"))
                with self.worker.store.connection() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM ingestions").fetchone()[0], 1)
            else:
                self.worker.report.database.upsert_rows("upload_report", [{"asset_id": first.asset_id}])
                self.assertEqual(self.worker.report.database.dataset_count("upload_report"), 1)
            self.assertEqual(delays, [1, 2, 5])
            self.assertIn(path.name, self.messages[-1])

    def test_stop_during_busy_journal_preserves_previously_saved_intent(self):
        self.two_batch_plan()
        row = self.worker.prepare(self.item)
        lock = self.hold(self.worker.journal.path)
        self.stop.wait.return_value = True
        with self.assertRaises(contention.DatabaseWaitStopped):
            self.worker.journal.put({**row, "state": "STAGED"})
        lock.rollback()
        self.assertEqual(self.worker.journal.get(self.item.asset_id)["state"], "PREPARED")
        self.assertFalse(self.transport.requests)
        self.assertFalse(self.transport.objects)

    def test_stop_while_queued_for_verification_writer(self):
        self.stop.wait.return_value = True
        with writer.verification_writer(self.worker.store.path):
            with self.assertRaises(contention.DatabaseWaitStopped):
                with writer.verification_writer(self.worker.store.path):
                    self.fail("Another writer still owns the file lock")
        self.stop.wait.assert_called_once_with(0)

    def test_fatal_database_error_after_submission_cannot_trigger_cloud_retry(self):
        first, _ = self.two_batch_plan()
        put = self.worker.journal.put
        def persist(row):
            if row["state"] == "INGESTING":
                raise sqlite3.OperationalError("disk is full")
            return put(row)
        with mock.patch.object(self.worker.journal, "put", side_effect=persist):
            with self.assertRaisesRegex(sqlite3.OperationalError, "disk is full"):
                self.run_worker()
        row = self.worker.journal.get(first.asset_id)
        self.assertEqual(row["state"], "SUBMITTING")
        self.assertEqual(self.transport.requests, [row["request_id"]])
        self.assertTrue(self.transport.objects)
        self.assertTrue(self.path.exists())

    def test_no_retry_for_full_disk_permission_missing_table_or_integrity_error(self):
        for code in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_FULL, sqlite3.SQLITE_CORRUPT):
            exc = sqlite3.OperationalError("database is locked")
            exc.sqlite_errorcode = code
            self.assertFalse(contention.busy(exc))
        with self.worker.journal.connection() as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("SELECT * FROM missing_table")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO settings VALUES ('owner', 'other')")
        self.stop.wait.assert_not_called()

    def test_commit_busy_retries_same_transaction_only(self):
        path = self.root / "rollback.sqlite3"
        with closing(contention.connect(path)) as writer, closing(sqlite3.connect(path)) as reader:
            writer.execute("CREATE TABLE receipts (entry TEXT)")
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM receipts").fetchall()
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO receipts VALUES ('once')")
            self.stop.wait.side_effect = lambda _: reader.rollback()
            writer.commit()
            self.assertEqual(reader.execute("SELECT * FROM receipts").fetchall(), [("once",)])
            self.assertIn("commit", self.messages[0])

    def test_inventory_recovers_same_page_preserves_metadata_and_server_delay(self):
        delay = requests.HTTPError("sensitive URL")
        delay.response = requests.Response()
        delay.response.status_code = 429
        delay.response.headers["Retry-After"] = "90"
        listing = self.transport.ee.data.listAssets
        listing.side_effect = [{"assets": [{"id": "a"}], "nextPageToken": "two"}, delay,
                               requests.Timeout(), {"assets": [{"id": "b"}]}]
        self.assertEqual(self.worker._read_inventory_pages(self.transport.ee), [{"id": "a"}, {"id": "b"}])
        self.assertEqual(self.stop.wait.call_args_list, [mock.call(90), mock.call(300)])
        self.assertNotIn("sensitive URL", str(self.messages))
        self.assertEqual([call.args[0].get("pageToken") for call in listing.call_args_list], [None, "two", "two", "two"])

    def test_ee_history_recovers_after_hourly_retries_and_stop_escapes(self):
        listing = self.transport.ee.data.listOperations
        listing.side_effect = [transport.CloudServiceError("outage", status=503)] * 6 + [[]]
        self.assertEqual(self.worker.list_earth_engine_operations(self.transport.ee, strict=True), {})
        self.assertEqual([call.args[0] for call in self.stop.wait.call_args_list], [60, 300, 900, 1800, 3600, 3600])
        self.stop.wait.return_value = True
        listing.side_effect = requests.ReadTimeout()
        with self.assertRaises(transport.GoogleReconnectStopped):
            self.worker.list_earth_engine_operations(self.transport.ee)

    def test_service_wait_does_not_consume_monitoring_budget(self):
        with mock.patch.object(reconnect.time, "monotonic", side_effect=[10, 11, 3611, 3614]):
            before = reconnect.monitoring_time()
            self.controller.pause(3600)
            self.assertEqual(reconnect.monitoring_time() - before, 4)

    def test_overlapping_database_and_google_waits_freeze_the_same_deadline(self):
        def nested(seconds):
            self.assertEqual(reconnect.monitoring_time(), 11)
            if seconds == 60:
                self.controller.pause(1)
            return False
        self.stop.wait.side_effect = nested
        with mock.patch.object(reconnect.time, "monotonic", side_effect=[10, 11, 71, 74]):
            before = reconnect.monitoring_time()
            self.controller.pause(60)
            self.assertEqual(reconnect.monitoring_time() - before, 4)

    def test_poll_outage_uses_same_operation_and_preserves_bytes(self):
        first, _ = self.two_batch_plan()
        operation = self.transport.operation
        def later(key):
            self.assertEqual(self.transport.requests, [key])
            self.assertTrue(self.transport.objects)
            if not self.stop.wait.called:
                raise requests.ConnectTimeout()
            return operation(key)
        with mock.patch.object(self.transport, "operation", side_effect=later):
            self.assertEqual(self.run_worker(), 0)
        self.assertEqual(self.worker.journal.get(first.asset_id)["state"], "VERIFIED")
        self.stop.wait.assert_called_once_with(60)
        self.assertEqual(len(self.transport.requests), 1)
        self.assertFalse(self.transport.objects)

    def test_single_delayed_task_does_not_suspend_healthy_operations(self):
        self.worker._unreachable = {"a"}
        self.assertFalse(self.worker.wait_if_offline([
            dict(state="INGESTING", asset_id=name, operation=name) for name in ("a", "b")]))
        self.stop.wait.assert_not_called()

    def test_denial_and_bad_metadata_are_never_retried_as_network_errors(self):
        for error in [transport.CloudServiceError("denied", status=403), requests.exceptions.SSLError(),
                      requests.exceptions.ProxyError("407"), transport.AssetLookupInterrupted(None),
                      transport.GoogleReconnectStopped(), ValueError("metadata differs")]:
            with self.assertRaises(type(error)):
                transport.service_read("test", mock.Mock(side_effect=error))
        with reconnect.automatic_reconnect(None, self.messages.append):
            with self.assertRaises(requests.ConnectTimeout):
                transport.service_read("manual", mock.Mock(side_effect=requests.ConnectTimeout()))
        self.stop.wait.assert_not_called()

    def test_final_catch_up_after_lost_reply_keeps_original_request_and_other_batches(self):
        first, _ = self.two_batch_plan()
        submit = self.transport.submit
        def lose(request, manifest):
            result = submit(request, manifest)
            if not self.stop.wait.called:
                raise transport.CloudServiceError("temporary", status=503)
            return result
        plan = json.loads((self.config.mosaic_manifest_csv.parent / "lite_plan.json").read_text())
        project = SimpleNamespace(config={"lite": {}, "cloud_upload": {}}, root=self.root)
        def retry(*args):
            return self.run_worker() in (0, 2)
        with mock.patch.object(self.transport, "submit", side_effect=lose), \
             mock.patch.object(lookahead.runner, "cloud_rows", side_effect=lambda _: self.worker.rows()), \
             mock.patch.object(lookahead, "_retry_batch", side_effect=retry):
            self.assertEqual(self.run_worker(), 2)
            row = self.worker.journal.get(first.asset_id)
            self.assertTrue(row["network_retry"])
            self.assertTrue(lookahead.retry_deferred_transfers(project, plan, self.stop, self.messages.append))
        self.stop.wait.assert_called_once_with(60)
        self.assertEqual(set(self.transport.requests), {row["request_id"]})
        self.assertEqual(self.worker.journal.get(first.asset_id)["state"], "VERIFIED")
        self.assertEqual(self.transport.events.count(("transfer", first.asset_id)), 1)
        self.assertFalse(self.transport.objects)

    def test_returning_bucket_frees_capacity_for_other_batch_during_final_pass(self):
        first, following = self.two_batch_plan()
        upload = self.transport.upload_isolated
        def unavailable(*args):
            if not self.stop.wait.called:
                raise transport.CloudHTTPError("Transfer mosaic", 503)
            return upload(*args)
        plan = json.loads((self.config.mosaic_manifest_csv.parent / "lite_plan.json").read_text())
        project = SimpleNamespace(config={"lite": {}, "cloud_upload": {}}, root=self.root)
        def retry(_project, _plan, batch, files, progress):
            if batch["id"] == "following" and not self.stop.wait.called:
                return True  # Its only staging slot remains reserved by the first receipt.
            self.worker.lite_batch_id = batch["id"]
            self.items = [item for item in (first, following) if item.local_file in files]
            return self.run_worker() in (0, 2)
        with mock.patch.object(self.transport, "upload_isolated", side_effect=unavailable), \
             mock.patch.object(lookahead.runner, "cloud_rows", side_effect=lambda _: self.worker.rows()), \
             mock.patch.object(lookahead, "_retry_batch", side_effect=retry):
            self.assertEqual(self.run_worker(), 2)
            self.worker.prepare(following, wait_for_capacity=True)
            self.assertTrue(lookahead.retry_deferred_transfers(project, plan, self.stop, self.messages.append))
        self.stop.wait.assert_called_once_with(60)
        for item in (first, following):
            self.assertEqual(self.worker.journal.get(item.asset_id)["state"], "VERIFIED")
            self.assertEqual(self.transport.events.count(("transfer", item.asset_id)), 1)
        self.assertFalse(self.transport.objects)
