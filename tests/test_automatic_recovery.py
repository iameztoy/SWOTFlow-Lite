"""Real SQLite locks, recorded request identities and offline Google failures."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import sys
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

    def simulate_wait(self, times, *, then=None, initial=0):
        """Advance only the contention clock. SQLite and the project files are real."""
        clock = self.enterContext(mock.patch.object(contention, "monotonic", return_value=initial))
        ticks = iter(times)
        def advance(_seconds):
            tick = next(ticks, None)
            if tick is None:
                if then is None:
                    self.fail("Unexpected extra wait")
                return then()
            clock.return_value = tick
            return False
        self.stop.wait.side_effect = advance

    def test_long_lock_after_ee_accepts_only_restarts_journal_access(self):
        first, _ = self.two_batch_plan()
        submit = self.transport.submit
        def accept(request_id, manifest):
            receipt = submit(request_id, manifest)
            lock = self.hold(self.worker.journal.path)
            def release():
                self.assertEqual(self.worker.journal.get(first.asset_id)["state"], "SUBMITTING")
                self.assertEqual(self.transport.requests, [request_id])
                self.assertTrue(self.transport.objects)
                self.assertTrue(self.path.exists())
                lock.rollback()
            self.simulate_wait([300, 1800, 1830], then=release)
            return receipt
        with mock.patch.object(self.transport, "submit", side_effect=accept):
            self.assertEqual(self.run_worker(), 0)
        row = self.worker.journal.get(first.asset_id)
        self.assertEqual(row["state"], "VERIFIED")
        self.assertEqual(self.transport.requests, [row["request_id"]])
        for operation in ("transfer", "submit", "delete"):
            self.assertEqual(self.transport.events.count((operation, first.asset_id)), 1)
        self.assertTrue(any("Database stalled" in m and "cloud_uploads.sqlite3" in m for m in self.messages))
        self.assertIn("Database available", self.messages[-1])

    def test_renew_only_after_continuous_lock_and_restore_connection_settings(self):
        path = self.worker.report.database.path
        with closing(contention.connect(path)) as db:
            db.row_factory = sqlite3.Row
            for sql in ("PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL",
                        "PRAGMA synchronous=FULL", "PRAGMA foreign_keys=ON"):
                db.execute(sql).fetchall()
            lock = self.hold(path)
            self.simulate_wait([299, 300, 1799, 1800, 1830], then=lock.rollback)
            with mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opening:
                db.execute("BEGIN IMMEDIATE")
            self.assertEqual(opening.call_count, 3)  # 300, 1800, 1830
            self.assertTrue(all(call.args[0].endswith("?mode=rw") for call in opening.call_args_list))
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT 12 AS value").fetchone()["value"], 12)
            db.rollback()
        self.assertNotIn("Reopening", self.messages[1])
        self.assertIn("Reopening", self.messages[2])
        self.assertNotIn("stalled", self.messages[3])
        self.assertIn("stalled", self.messages[4])
        self.assertIn("Database available", self.messages[-1])

    def test_read_only_handle_stays_read_only_after_renewal(self):
        path = self.root / "held-read.sqlite3"
        with closing(sqlite3.connect(path)) as owner, closing(contention.connect(path, readonly=True)) as reader:
            owner.execute("CREATE TABLE entries (id INTEGER)")
            owner.execute("BEGIN EXCLUSIVE")
            self.simulate_wait([300, 1800], then=owner.rollback)
            self.assertEqual(reader.execute("SELECT * FROM entries").fetchall(), [])
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                reader.execute("INSERT INTO entries VALUES (1)")

    def test_long_busy_commit_keeps_exact_transaction_and_preserves_stop(self):
        for stop in (False, True):
            with self.subTest(stop=stop):
                path = self.root / f"commit-{stop}.sqlite3"
                with closing(sqlite3.connect(path)) as reader:
                    reader.execute("CREATE TABLE entries (id INTEGER)")
                    reader.execute("BEGIN")
                    reader.execute("SELECT * FROM entries").fetchall()
                    with closing(contention.connect(path)) as writer_db:
                        writer_db.execute("BEGIN IMMEDIATE")
                        writer_db.execute("INSERT INTO entries VALUES (1)")
                        self.simulate_wait([300, 1800], then=(lambda: True) if stop else reader.rollback)
                        with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("replaced a live commit")):
                            if stop:
                                with self.assertRaises(contention.DatabaseWaitStopped):
                                    writer_db.commit()
                                self.assertTrue(writer_db.in_transaction)
                            else:
                                writer_db.commit()
                    reader.rollback()
                    self.assertEqual(reader.execute("SELECT * FROM entries").fetchall(), [] if stop else [(1,)])
        self.assertTrue(any("Database stalled" in m and "commit" in m for m in self.messages))

    def test_stop_after_releasing_waiting_handle_keeps_saved_receipt(self):
        self.two_batch_plan()
        row = self.worker.prepare(self.item)
        lock = self.hold(self.worker.journal.path)
        self.simulate_wait([300, 1800], then=lambda: True)
        with self.assertRaises(contention.DatabaseWaitStopped):
            self.worker.journal.put({**row, "state": "STAGED"})
        lock.rollback()
        self.assertEqual(self.worker.journal.get(self.item.asset_id)["state"], "PREPARED")
        self.assertFalse(self.transport.requests)
        self.assertFalse(self.transport.objects)

    def test_healthy_work_never_starts_database_monitor_even_if_idle_for_hours(self):
        with mock.patch.object(contention, "monotonic", side_effect=AssertionError("unnecessary timer")):
            first, _ = self.two_batch_plan()
            self.assertEqual(self.run_worker(), 0)
            self.assertEqual(self.worker.journal.get(first.asset_id)["state"], "VERIFIED")
        self.stop.wait.assert_not_called()
        self.assertFalse(self.messages)

    def test_verification_gate_reopens_only_waiting_handle_and_never_steals_lock(self):
        path = self.worker.store.path
        with mock.patch.object(writer, "WRITER_NOTICE_SECONDS", 0):
            with writer.verification_writer(path):
                lockfile = path.parent / ".verification-writer.lock"
                identity = lockfile.stat()
                start = writer.time.monotonic()
                self.simulate_wait([start + 305, start + 1805], then=lambda: True, initial=start + 1)
                with self.assertRaises(contention.DatabaseWaitStopped):
                    with writer.verification_writer(path):
                        self.fail("Second owner entered the gate")
                self.assertEqual(identity.st_ino, lockfile.stat().st_ino)
            with writer.verification_writer(path):
                self.assertTrue(lockfile.exists())
        self.assertTrue(any("Database stalled" in m and "verification writer" in m for m in self.messages))

    def test_idle_time_between_lock_incidents_does_not_count_and_open_reads_are_preserved(self):
        path = self.root / "reads.sqlite3"
        with closing(sqlite3.connect(path)) as owner, closing(contention.connect(path)) as db:
            owner.execute("PRAGMA journal_mode=WAL")
            owner.execute("CREATE TABLE entries (id INTEGER)")
            owner.executemany("INSERT INTO entries VALUES (?)", [(1,), (2,)])
            owner.commit()
            cursor = db.execute("SELECT id FROM entries ORDER BY id")
            self.assertEqual(cursor.fetchone()[0], 1)
            owner.execute("BEGIN IMMEDIATE")
            self.simulate_wait([300, 1800], then=owner.rollback)
            with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("discarded live cursor")):
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(cursor.fetchall(), [(2,)])
                db.rollback()
            self.messages.clear()
            owner.execute("BEGIN IMMEDIATE")
            self.simulate_wait([], initial=36000, then=owner.rollback)
            db.execute("BEGIN IMMEDIATE")
            self.assertFalse(any("stalled" in m or "Reopening" in m for m in self.messages))

    def test_changed_database_is_never_recreated_or_written_after_wait(self):
        path = self.root / "identity.sqlite3"
        with closing(sqlite3.connect(path)) as owner, closing(contention.connect(path)) as db:
            owner.execute("CREATE TABLE entries (id INTEGER)")
            owner.execute("BEGIN IMMEDIATE")
            def replace():
                owner.rollback()
                owner.close()
                path.rename(path.with_suffix(".original"))
                with closing(sqlite3.connect(path)) as other:
                    other.execute("CREATE TABLE replacement (id INTEGER)")
            self.simulate_wait([300], then=replace)
            with self.assertRaisesRegex(sqlite3.OperationalError, "changed"):
                db.execute("BEGIN IMMEDIATE")
        with closing(sqlite3.connect(path)) as other:
            self.assertEqual(other.execute("SELECT name FROM sqlite_master").fetchall(), [("replacement",)])

    def test_background_download_wait_is_cancelled_without_granting_google_retries(self):
        path = self.worker.journal.path
        cancelled = threading.Event()
        def acquire():
            self.assertIsNone(reconnect.current_reconnect())
            with closing(contention.connect(path)) as db:
                db.execute("BEGIN IMMEDIATE")
        lock = self.hold(path)
        self.stop.wait.side_effect = lambda _: cancelled.set()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaises(contention.DatabaseWaitStopped):
                pool.submit(reconnect.database_task(acquire, cancelled)).result(timeout=5)
            self.assertIsNone(pool.submit(reconnect.database_reconnect).result(timeout=5))
        lock.rollback()
        self.assertIn("Database busy", self.messages[0])

    def test_gdal_children_get_database_stop_only_during_automatic_processing(self):
        from swotflow.processing.automation import run_subprocess_stage
        child = ("from swotflow.earthengine.cloud.reconnect import current_reconnect, database_reconnect; "
                 "assert current_reconnect() is None; r=database_reconnect(); "
                 "print('stopped' if r and r.wait(1) else 'active' if r else 'ordinary', flush=True)")
        for stage, stopped, expected in (("extract", False, "active"), ("mosaic", True, "stopped")):
            self.stop.wait.return_value = stopped
            result = run_subprocess_stage([sys.executable, "-B", "-c", child], self.root / "child.log", stage=stage)
            self.assertEqual(result, (0, expected))
        with reconnect.automatic_reconnect(None, self.messages.append):
            with reconnect.child_reconnect_environment("mosaic") as environment:
                self.assertEqual(environment, {})
            with closing(contention.connect(self.worker.journal.path)) as db:
                self.assertIsInstance(db, sqlite3.Connection)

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
