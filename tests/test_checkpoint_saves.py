import csv
import errno
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from swotflow.processing import automation
from swotflow.project import checkpoint
from swotflow_lite.project import write_json


def windows_lock(code=5):
    error = PermissionError(errno.EACCES, "File in use")
    error.winerror = code
    return error


class CheckpointSaveTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.plan = self.root / "lite_plan.json"
        write_json(self.plan, {"state": "running"})

    @unittest.skipUnless(os.name == "nt", "Windows open-handle sharing")
    def test_real_reader_holds_old_plan_until_replacement_is_allowed(self):
        real_replace = os.replace
        blocked = threading.Event()
        temporaries = set()

        def observe(src, dst):
            temporaries.add(src)
            try:
                return real_replace(src, dst)
            except OSError as exc:
                self.assertIn(exc.winerror, (5, 32, 33))
                blocked.set()
                raise

        with mock.patch.object(checkpoint.os, "replace", side_effect=observe), ThreadPoolExecutor(1) as pool:
            with self.plan.open("rb") as reader:
                future = pool.submit(write_json, self.plan, {"state": "paused", "pending": 1})
                self.assertTrue(blocked.wait(5))
                self.assertEqual(json.load(reader), {"state": "running"})
            future.result(timeout=10)
        self.assertEqual(json.loads(self.plan.read_text()), {"state": "paused", "pending": 1})
        self.assertEqual(len(temporaries), 1)
        self.assertEqual(list(self.root.iterdir()), [self.plan])

    def test_permanent_lock_preserves_old_plan_and_other_io_errors_surface_immediately(self):
        for error, waits in ((windows_lock(32), len(checkpoint._RETRY_DELAYS)),
                             (OSError(errno.ENOSPC, "Disk full"), 0)):
            with self.subTest(error=error), mock.patch.object(checkpoint.os, "replace", side_effect=error), \
                    mock.patch.object(checkpoint.time, "sleep") as sleep, self.assertRaises(OSError) as raised:
                write_json(self.plan, {"state": "complete"})
            self.assertIs(raised.exception, error)
            self.assertEqual(sleep.call_count, waits)
            self.assertEqual(json.loads(self.plan.read_text()), {"state": "running"})
            self.assertEqual(list(self.root.iterdir()), [self.plan])

    def test_retry_cannot_overwrite_a_later_save(self):
        real_replace = os.replace
        retrying, release, next_started = (threading.Event() for _ in range(3))
        order = []

        def publish(src, dst):
            state = json.loads(src.read_text())["state"]
            if state == "first" and not retrying.is_set():
                raise windows_lock(33)
            real_replace(src, dst)
            order.append(state)

        def wait(_):
            retrying.set()
            self.assertTrue(release.wait(5))

        def next_save():
            next_started.set()
            write_json(self.plan, {"state": "second"})

        with mock.patch.object(checkpoint.os, "replace", side_effect=publish), \
                mock.patch.object(checkpoint.time, "sleep", side_effect=wait), ThreadPoolExecutor(2) as pool:
            first = pool.submit(write_json, self.plan, {"state": "first"})
            try:
                self.assertTrue(retrying.wait(5))
                second = pool.submit(next_save)
                self.assertTrue(next_started.wait(5))
            finally:
                release.set()
            first.result(timeout=5)
            second.result(timeout=5)
        self.assertEqual(order, ["first", "second"])
        self.assertEqual(json.loads(self.plan.read_text())["state"], "second")

    def test_stop_and_stage_history_survive_contention_on_json_and_csv(self):
        config = automation.AutomationConfig(self.root, {}, ["UTM32N"], "2023-06-01", "2023-06-30",
                                             run_dir=self.root / "run", run_id="june")
        state = automation.ensure_run_state(config)
        state.stopped = True
        state.stop_reason = "Stop requested after current stage"
        result = automation.AutomationStageResult("june", "UTM32N", "download", "stopped", "start", "end")
        real_replace = os.replace
        blocked = set()

        def first_locked(src, dst):
            if dst not in blocked:
                blocked.add(dst)
                raise windows_lock(5)
            return real_replace(src, dst)

        with mock.patch.object(checkpoint.os, "replace", side_effect=first_locked), \
                mock.patch.object(checkpoint.time, "sleep"):
            automation.append_stage_result(state, result)
        loaded = automation.load_automation_run_state(state.json_path)
        self.assertEqual(blocked, {state.json_path, state.csv_path})
        self.assertTrue(loaded.stopped)
        self.assertEqual(loaded.stop_reason, state.stop_reason)
        self.assertEqual(loaded.stage_results, [result])
        with state.csv_path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([(r["stage"], r["status"]) for r in rows], [("download", "stopped")])
