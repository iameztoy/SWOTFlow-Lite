"""Network outage replay with the real Lite scheduler, checkpoints and Statistics."""
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

import requests

from swotflow.catalog.history import CatalogueUnavailable
from swotflow.earthengine.cloud import auth
from swotflow.processing import automation, download
from swotflow_lite import earthdata_session as nasa
from swotflow_lite import lookahead, overlap, planner, project, runner, statistics, unattended
from swotflow_lite.download_recovery import pending_source
from tests import test_lite_partial_batch as fixtures
from tests.test_download_tool import FakeEarthaccess
from tests.test_lite_grouping import name


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.events = []
        self.clock = self.enterContext(mock.patch.object(unattended, "time"))
        self.clock.monotonic.return_value = 0.0
        self.clock.time.side_effect = lambda: 1760000000 + self.clock.monotonic.return_value
        self.waits = []
        self.enterContext(mock.patch.object(unattended, "wait_until", self.advance))

    def advance(self, deadline, stop, poll=None):
        self.waits.append(round(deadline - self.clock.monotonic()))
        if len(self.waits) > 6:
            stop.set()
        else:
            self.clock.monotonic.return_value = deadline
        return not stop.is_set()

    def test_partial_outage_and_late_missing_tiff_finish_all_sources_without_resume(self):
        self.exercise_outage_and_missing_tiff("100")

    def test_partial_outage_and_missing_eleven_source_mosaic_in_same_window(self):
        self.exercise_outage_and_missing_tiff("042")

    def exercise_outage_and_missing_tiff(self, missing_pass):
        """Real GDAL, scheduling, transfer journal and cleanup with simulated services and clock."""
        import subprocess
        from swotflow.core.gdal import DEFAULT_GDAL_PYTHON, build_gdal_runtime_env
        if not Path(DEFAULT_GDAL_PYTHON).is_file() or fixtures.gdal is not None:
            self.skipTest("Run with the app Python and a configured GDAL worker")
        from swotflow.earthengine.cloud import worker
        from tests.test_cloud_upload import FakeTransport, MemorySecrets

        def create_raster(path):
            script = ("from tests.test_lite_partial_batch import PartialBatchTests; "
                      "import sys; PartialBatchTests.write_source(sys.argv[1])")
            subprocess.run([str(DEFAULT_GDAL_PYTHON), "-B", "-c", script, str(path)], check=True,
                           cwd=Path(__file__).resolve().parents[1], env=build_gdal_runtime_env(DEFAULT_GDAL_PYTHON))

        t = fixtures.PartialBatchTests()
        self.addCleanup(t.doCleanups)
        t.write_source = create_raster
        t.setUp()
        t.config["gdal"]["python"] = str(DEFAULT_GDAL_PYTHON)
        t.config["lite"].update(mode="automatic", prepare_one_ahead=True, unattended_recovery=True,
                                retry_groups=True, cleanup_mosaics=True)
        t.config.update(destination_parent="projects/example/assets/collection")
        t.config["cloud_upload"].update(project="example-project", bucket="fixture-staging")
        t.config["upload"].update(fail_fast=False)
        t.config["download"].update(end_date="2023-10-20", batch_size=50)
        delayed = [name(t.tiles[i % 2], scene=f"{i % 8 + 1:03d}F", orbit=f"{100+i//8:03d}") for i in range(56)]
        healthy = [name(t.tiles[i % 2], scene=f"{i+1:03d}F", orbit="042") for i in range(11)]
        following = name(t.tiles[0], day="20231020", orbit="207")
        batches, previews = [], {}
        data = t.orig.read_bytes()
        for t.day, t.names in [("2023-09-20", healthy + delayed), ("2023-10-20", [following])]:
            t.bytes = dict.fromkeys(t.names, data)
            t.catalogue()
            t.batch.update(id=t.day, state="pending", source_bytes=len(t.names)*len(data), detail="")
            batches.append(t.batch)
            previews[t.day] = t.preview
        plan = dict(scope=dict(tiles=t.tiles, start=batches[0]["start"], end=t.day),
                    science=planner.science_identity(t.config), batches=batches)
        project.write_json(t.project.root / "00_logs/lite_plan.json", plan)

        service = FakeEarthaccess([])
        fetched = []
        def fetch(granules, local_path, **kwargs):
            paths = [Path(local_path) / g.name for g in granules]
            for path in paths:
                if path.name in delayed and not self.waits:
                    continue
                path.write_bytes(data)
                fetched.append(path.name)
            if any(not p.exists() for p in paths):
                raise RuntimeError("Simulated. Status code: 502")
            return paths

        service.download = fetch
        cloud = FakeTransport()
        cloud.upload_isolated = cloud.upload
        cloud.complete_after = 1
        cloud.ee.data.listAssets.side_effect = lambda _: {"assets": list(cloud.assets.values())}
        cloud.ee.data.listOperations.return_value = []
        operation = cloud.operation
        def confirm(key):
            result = operation(key)
            if result["done"]:
                asset = cloud.assets[cloud.operations[key]["manifest"]["name"]]
                for band in asset["bands"]:
                    band["grid"] = dict(crsCode="EPSG:32735", dimensions=dict(width=8, height=6),
                                        affineTransform=dict(translateX=500050, scaleX=100,
                                                             translateY=900050, scaleY=-100))
            return result
        cloud.operation = confirm
        make = runner.make_cloud_worker
        def create_worker(project):
            w = make(project)
            w.config.execution.task_poll_seconds = .05
            return w

        # Lose one TIFF either while NASA is unavailable or on the last timed retry.
        lost = []
        prepare = worker.CloudUploader.prepare
        def interrupt(w, item, **kwargs):
            if not lost and f"_{missing_pass}_MOSA_" in item.local_file.name:
                if stream := w.ready_stream:
                    # Do not let a fast publisher remove the file while the
                    # producer is still recording its final group checkpoint.
                    with stream._changed:
                        self.assertTrue(stream._changed.wait_for(lambda: stream._closed, timeout=30))
                lost.append(item.local_file)
                item.local_file.unlink()
            return prepare(w, item, **kwargs)

        def wait(deadline, stop, poll=None):
            self.assertEqual(set(fetched), set(healthy + [following]))
            pending = statistics.snapshot(t.project)["tables"]["download_gaps"]
            expected_holds = [(n, "download_pending") for n in delayed]
            if missing_pass == "042":
                expected_holds.extend((n, "mosaic_pending") for n in healthy)
            self.assertCountEqual([(r["filename"], r["state"]) for r in pending], expected_holds)
            self.assertTrue(any("_207_MOSA_" in key for key in cloud.assets))
            return self.advance(deadline, stop, poll)
        for mod, attr, repl in [
            (download, "import_earthaccess", lambda: service),
            (download, "build_download_preview", lambda config, **kw: previews[config.start_date]),
            (automation, "build_download_preview", lambda config, **kw: previews[config.start_date]),
            (worker, "GoogleTransport", lambda *_: cloud),
            (worker, "SessionSecrets", lambda *_: MemorySecrets()),
            (worker.CloudUploader, "prepare", interrupt),
            (runner, "make_cloud_worker", create_worker),
            (runner, "storage_problem", lambda *_: ""),
            (runner, "sync_and_cleanup", mock.Mock()),
            (unattended, "wait_until", wait),
            (requests.Session, "send", mock.Mock(side_effect=AssertionError("No live network in test"))),
        ]:
            self.enterContext(mock.patch.object(mod, attr, repl))
        result = runner.run(t.project, self.stop, self.events.append)
        self.assertEqual(result["pipeline"]["state"], "complete", self.events[-12:])
        self.assertEqual(self.waits, [60])
        self.assertEqual(len(lost), 1)
        expected = {n: v for b in batches for n, v in b["expected"].items()}
        self.assertEqual(runner.verified_sources(t.project, runner.project_groups(t.project, result)), expected)
        self.assertEqual(len(cloud.requests), 9)
        self.assertEqual(len(cloud.assets), 9)
        self.assertEqual(len(set(fetched)), len(expected))
        self.assertEqual(fetched.count(following), 1)
        self.assertFalse(cloud.objects)
        self.assertFalse(statistics.snapshot(t.project)["tables"]["download_gaps"])
        before = list(fetched)
        runner.run(t.project, self.stop, self.events.append)
        self.assertEqual(fetched, before)
        self.assertEqual(len(cloud.requests), 9)

    def test_long_502_and_proxy_outage_retains_every_source_in_grouped_lookahead(self):
        t = fixtures.PartialBatchTests()
        self.addCleanup(t.doCleanups)
        t.write_source = lambda path: path.write_bytes(b"simulated")
        t.setUp()  # No raster work should ever start in this test.
        t.tiles = ["UTM29N", "UTM29P"]
        t.day = "2023-10-01"
        t.config["download"].update(utm_tiles=t.tiles, start_date=t.day, end_date=t.day, batch_size=50)
        t.config["lite"].update(mode="automatic", prepare_one_ahead=True, unattended_recovery=True)
        t.config["destination_parent"] = "projects/example/assets/test"
        t.names = [name(tile=t.tiles[i % 2], day="20231001", scene=f"{i % 8 + 1:03d}F",
                        orbit=f"{266 + i // 8:03d}", cycle="004") for i in range(296)]
        t.bytes = {n: b"simulated" for n in t.names}
        t.catalogue()
        t.batch.update(tile="UTM29N", state="pending", source_bytes=296 * 9, detail="")
        plan = dict(schema_version=1, scope=dict(tiles=t.tiles, start=t.day, end=t.day),
                    science=planner.science_identity(t.config), batches=[t.batch], scans=[])
        project.write_json(t.project.root / "00_logs/lite_plan.json", plan)
        service = FakeEarthaccess([])
        calls = []

        def fetch(granules, **kwargs):
            calls.append([g.name for g in granules])
            if len(calls) % 2 == 0:
                raise requests.exceptions.ProxyError("Test proxy")
            raise RuntimeError("Simulated. Status code: 502")

        service.download = fetch
        for mod, attr, repl in [
            (runner, "validate", mock.Mock()), (runner, "sync_and_cleanup", mock.Mock()),
            (runner, "storage_problem", lambda *_: ""), (runner, "cloud_rows", lambda *_: []),
            (overlap, "reconcile", mock.Mock()),
            (lookahead, "publish", mock.Mock(side_effect=AssertionError("unexpected publish"))),
            (download, "import_earthaccess", lambda: service),
            (download, "build_download_preview", mock.Mock(return_value=t.preview)),
            (automation, "build_download_preview", mock.Mock(return_value=t.preview)),
            (statistics, "collect_project_insights", mock.Mock(return_value=SimpleNamespace(metrics={}))),
            (requests.Session, "send", mock.Mock(side_effect=AssertionError("No live network in test"))),
        ]:
            self.enterContext(mock.patch.object(mod, attr, repl))
        result = runner.run(t.project, self.stop, self.events.append)
        batch = result["batches"][0]
        self.assertEqual(self.waits, [60, 300, 900, 1800, 3600, 3600, 3600])
        self.assertEqual(list(map(len, calls)), [50, 50] + [1] * 12)
        self.assertEqual(len({c[0] for c in calls[2:]}), 12)
        self.assertEqual(result["pipeline"]["state"], "paused")
        self.assertEqual(batch["state"], "download_pending")
        self.assertNotIn("nasa_retry", batch)
        self.assertEqual(batch["groups"], 37)
        self.assertCountEqual(t.names, batch["unverified_sources"])
        lookahead.publish.assert_not_called()
        stats = statistics.snapshot(t.project)
        self.assertEqual(len(stats["tables"]["download_gaps"]), 296)
        self.assertFalse(stats["complete"])
        self.assertEqual(unattended.retry_probe.get(), 0)

    def test_healthy_window_runs_first_and_existing_timer_does_not_block_resume(self):
        batches = [dict(id=str(n), state="pending", tile="UTM29N", start="2023-10-01",
                        expected={"file": "hash"}) for n in range(2)]
        fake = SimpleNamespace(config={"lite": {"unattended_recovery": True, "mode": "prepare"}})
        plan = {"batches": batches}
        fake.root = Path("never-written")
        self.enterContext(mock.patch.object(unattended, "write_json"))
        queue = unattended.RecoveryQueue(fake, plan, self.stop, self.events.append)
        calls = []
        for number, batch, again in queue.attempts():
            calls.append((number, again))
            if len(calls) == 1:
                batch["state"] = "download_pending"
                queue.schedule(batch, SimpleNamespace(nasa_issue="temporary", nasa_retry_after=0,
                                                       unverified_sources=["file"]))
            else:
                batch["state"] = "locally_ready"
        self.assertEqual(calls, [(1, False), (2, False), (1, True)])
        self.assertEqual(self.waits, [60])
        self.assertNotIn("nasa_retry", batches[0])
        batches[0].update(state="download_pending", nasa_retry={"attempt": 99})
        resumed = unattended.RecoveryQueue(fake, plan, self.stop, self.events.append)
        self.assertEqual(next(resumed.attempts()), (1, batches[0], False))
        self.assertNotIn("nasa_retry", batches[0])
        self.assertEqual(self.waits, [60])

    def test_overdue_retry_has_priority_over_another_prefetch_and_cloud_catches_up_once(self):
        batches = [dict(id=str(n), state="pending", tile="UTM30N", start="2025-07-01",
                        expected={"a": {}, "b": {}}) for n in range(3)]
        fake = SimpleNamespace(root=Path("."), config={"lite": {"unattended_recovery": True, "mode": "prepare"}})
        self.enterContext(mock.patch.object(unattended, "write_json"))
        queue = unattended.RecoveryQueue(fake, {"batches": batches}, self.stop, self.events.append)
        order = []
        attempts = queue.attempts(lambda: order.append("settle") or True,
                                  before_idle=lambda: order.append("cloud") or True)
        failure = SimpleNamespace(nasa_issue="temporary", nasa_retry_after=0, unverified_sources=["a"])
        self.assertEqual(next(attempts), (1, batches[0], False))
        batches[0].update(state="download_pending")
        queue.schedule(batches[0], failure)
        self.assertTrue(queue.can_start_early_download())
        self.assertEqual(next(attempts), (2, batches[1], False))
        self.clock.monotonic.return_value = 60
        self.assertFalse(queue.can_start_early_download())
        self.assertEqual(next(attempts), (1, batches[0], True))
        queue.schedule(batches[0], failure)
        self.assertEqual(next(attempts), (3, batches[2], False))
        self.assertEqual(order, [])
        self.assertEqual(next(attempts), (1, batches[0], True))
        self.assertEqual(order[:2], ["settle", "cloud"])
        queue.schedule(batches[0], failure)
        self.assertEqual(next(attempts), (1, batches[0], True))
        batches[0]["state"] = "ee_verified"
        self.assertEqual(list(attempts), [])
        self.assertEqual(order.count("cloud"), 1)
        self.assertEqual(self.waits, [300, 900])

    def test_persistent_mosaic_hold_after_last_nasa_retry_obeys_opt_in_and_budget(self):
        self.enterContext(mock.patch.object(unattended, "write_json"))
        for enabled in (False, True):
            with self.subTest(retry_groups=enabled):
                batch = dict(id="july", tile="UTM30N", start="2025-07-01", state="pending", expected={"a": {}})
                config = {"lite": {"unattended_recovery": True, "mode": "prepare", "retry_groups": enabled}}
                fake = SimpleNamespace(root=Path("."), config=config)
                queue = unattended.RecoveryQueue(fake, {"batches": [batch]}, self.stop, self.events.append)
                attempts = queue.attempts()
                self.assertFalse(next(attempts)[2])
                batch.update(state="download_pending")
                queue.schedule(batch, SimpleNamespace(nasa_issue="temporary", nasa_retry_after=0,
                                                       unverified_sources=["a"]))
                self.assertTrue(next(attempts)[2])
                batch.update(state="mosaic_pending", unverified_sources=["a"])
                self.assertEqual(list(attempts), [(1, batch, True)] if enabled else [])
                self.assertEqual(batch["state"], "mosaic_pending")

    def test_local_proof_hold_keeps_an_independent_nasa_retry_live(self) -> None:
        from swotflow_lite.partial_batch import hold_mosaic_sources
        batch = dict(id="july", tile="UTM30N", start="2025-07-01", state="pending", expected={"a": {}, "b": {}})
        plan = {"batches": [batch], "pipeline": {}}
        fake = SimpleNamespace(root=Path("."), config={"lite": {"unattended_recovery": True, "mode": "prepare"}})
        self.enterContext(mock.patch.object(unattended, "write_json"))
        queue = unattended.RecoveryQueue(fake, plan, self.stop, self.events.append)
        attempts = queue.attempts()
        self.assertFalse(next(attempts)[2])
        batch.update(state="download_pending", unverified_sources=["a"], local_holds={"download": ["a"]})
        queue.schedule(batch, SimpleNamespace(nasa_issue="temporary", nasa_retry_after=0, unverified_sources=["a"]))
        hold_mosaic_sources(batch, ["b"], "Local mosaic changed")
        self.assertEqual(batch["local_holds"], {"download": ["a"], "mosaic": ["b"]})
        self.assertEqual(batch["unverified_sources"], ["a", "b"])
        self.assertTrue(next(attempts)[2])
        self.assertEqual(self.waits, [60])
        attempts.close()

    def test_catalogue_server_delay_cancel_and_explicit_opt_in(self):
        outage = CatalogueUnavailable("temporary", 721)
        search = mock.Mock(side_effect=[outage, "complete"])
        self.assertEqual(unattended.search_with_recovery(search, "scope", self.events.append, self.stop), "complete")
        self.assertEqual(self.waits, [721])
        with self.assertRaises(CatalogueUnavailable):
            unattended.search_with_recovery(mock.Mock(side_effect=outage), "scope", self.events.append, None)
        self.stop.set()
        with self.assertRaises(InterruptedError):
            unattended.search_with_recovery(mock.Mock(side_effect=outage), "scope", self.events.append, self.stop)

    def test_untrusted_or_denied_connection_requires_action(self):
        for text in ("Tunnel connection failed: 407 Proxy Authentication Required", "403 Forbidden",
                     "TLS error", "certificate verify failed", "blocked by policy"):
            self.assertFalse(nasa.transient_proxy_error(requests.exceptions.ProxyError(text)))
        for text in ("Tunnel connection failed: 502 Bad Gateway", "connection reset", "Test proxy"):
            self.assertTrue(nasa.transient_proxy_error(requests.exceptions.ProxyError(text)))
        receipt = SimpleNamespace(stage="download", status="failed", unverified_sources=["held"],
                                  nasa_issue="action", retry_source_download=True)
        state = SimpleNamespace(stopped=False, preflight_ok=True, stage_results=[receipt])
        batch = {"expected": {"held": "hash"}}
        queue = mock.Mock(enabled=True)
        self.assertIsNone(pending_source(state, batch, False, queue))
        self.assertEqual(batch["unverified_sources"], ["held"])
        receipt.nasa_issue = "review"
        receipt.retry_source_download = False
        receipt.message = "unexpected"
        self.assertEqual(pending_source(state, batch, False, queue)[0], "attention")
        self.assertEqual(pending_source(state, batch, False)[0], "attention")
        receipt.nasa_issue = "action"
        receipt.retry_source_download = True
        self.assertIsNone(pending_source(state, batch, False))
        partial = {"expected": {"held": "hash", "good": "other"}}
        self.assertEqual(pending_source(state, partial, False, queue)[0], "download_pending")
        self.assertEqual(partial["local_holds"], {"download": ["held"]})
        receipt.nasa_issue = "temporary"
        receipt.unverified_sources = ["different"]
        self.assertIsNone(pending_source(state, batch, False, queue))
        queue.schedule.assert_not_called()

    def test_unlocated_decode_failure_never_authorizes_a_partial_group(self):
        from swotflow.processing.extract import source_decode_error
        from swotflow_lite.partial_batch import available_groups
        self.assertTrue(source_decode_error(RuntimeError("netCDF: HDF error")))
        self.assertFalse(source_decode_error(RuntimeError("No space left on device")))
        result = SimpleNamespace(stage="extract", status="failed", return_code=-1073741819, unreadable_sources=[])
        state = SimpleNamespace(stopped=False, preflight_ok=True, stage_results=[result])
        batch = {"expected":{"a":"first","b":"second"}}
        self.assertEqual(pending_source(state, batch, False)[0], "attention")
        self.assertFalse(available_groups(batch))
        for code in (1, 2, -2, -9, -15, 130):
            result.return_code = code
            self.assertIsNone(pending_source(state, batch, False))
        result.return_code = -11
        state.stopped = True
        self.assertIsNone(pending_source(state, batch, False))

    def test_interrupted_catalogue_keeps_prior_gaps_and_blocks_sibling_processing(self):
        from swotflow_lite.partial_batch import available_groups
        receipt = SimpleNamespace(stage="download", status="failed", unverified_sources=[],
                                  nasa_issue="catalogue", retry_source_download=True, message="Outage")
        state = SimpleNamespace(stopped=False, preflight_ok=True, stage_results=[receipt])
        batch = {"expected": {"held": "hash"}, "unverified_sources": ["held"],
                 "local_holds": {"download": ["held"]}}
        queue = mock.Mock(enabled=True)
        self.assertEqual(pending_source(state, batch, True, queue)[0], "download_pending")
        self.assertEqual(batch["local_holds"]["download"], ["held"])
        self.assertEqual(available_groups(batch), {})
        queue.schedule.assert_called_once()

    def test_while_waiting_poll_known_operations_only_until_the_queue_drains(self):
        fake = SimpleNamespace(root=Path("never-written"), config={"lite": {"mode": "automatic",
                               "unattended_recovery": True}})
        plan = {"batches": []}
        queue = unattended.RecoveryQueue(fake, plan, self.stop, self.events.append)
        def wait(deadline, stop, poll):
            for step in (0, 1, 21, 60):
                self.clock.monotonic.return_value = step
                poll()
            return True
        with mock.patch.object(unattended, "write_json"), mock.patch.object(unattended, "wait_until", wait), \
             mock.patch.object(runner, "cloud_rows", side_effect=[[dict(state="INGESTING", operation="known")], []]) as reads, \
             mock.patch.object(overlap, "reconcile") as sync, mock.patch.object(overlap, "refresh"):
            self.assertTrue(queue._wait(60, lambda: True))
            self.assertEqual(reads.call_count, 2)
            sync.assert_called_once()

    def test_nasa_rate_limit_header_survives_without_private_url(self):
        response = mock.Mock(status_code=429, url="https://example.test/data?secret", headers={"Retry-After": "905"})
        with self.assertRaises(nasa.TemporaryDownload) as caught:
            nasa.check_download_response(response, stream=True)
        response.close.assert_called_once()
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(unattended.delay_for(1, caught.exception.retry_after), 905)


    @unittest.skipIf(fixtures.gdal is None, "Run with configured GDAL Python")
    def test_return_of_service_completes_only_held_group_and_resume_is_idle(self):
        from swotflow.verification.pipeline import VerificationStore
        t = fixtures.PartialBatchTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        t.config["lite"].update(mode="prepare", unattended_recovery=True)
        t.catalogue()
        t.batch.update(state="pending", source_bytes=sum(map(len, t.bytes.values())), detail="")
        plan = dict(schema_version=1, scope=dict(tiles=t.tiles, start=t.day, end=t.day),
                    science=planner.science_identity(t.config), batches=[t.batch], scans=[])
        project.write_json(t.project.root / "00_logs/lite_plan.json", plan)
        held, companion, healthy = t.names
        service = FakeEarthaccess([])
        requested, snapshot = [], []
        folder = Path(t.config["processing"]["mosaics"])

        def copy(granules, local_path, **kwargs):
            names = [g.name for g in granules]
            requested.extend(names)
            for n in names:
                if n != held or self.waits:
                    (Path(local_path) / n).write_bytes(t.bytes[n])
            if not self.waits and held in names:
                raise RuntimeError("Simulated. Status code: 502")
            return [Path(local_path) / n for n in names]

        def recover(deadline, stop, poll=None):
            paths = list(folder.glob("*.tif"))
            self.assertEqual(len(paths), 1)
            self.assertIn("_557_MOSA_", paths[0].name)
            snapshot.append((paths[0], paths[0].stat().st_mtime_ns))
            self.assertTrue((t.raw / companion).is_file())
            self.assertFalse((t.raw / healthy).exists())
            rows = statistics.snapshot(t.project)["tables"]["download_gaps"]
            self.assertEqual([r["filename"] for r in rows], [held])
            return self.advance(deadline, stop, poll)

        service.download = copy
        self.enterContext(mock.patch.object(unattended, "wait_until", recover))
        self.enterContext(mock.patch.object(download, "import_earthaccess", return_value=service))
        for module in (automation, download):
            self.enterContext(mock.patch.object(module, "build_download_preview", return_value=t.preview))
        self.enterContext(mock.patch.object(runner, "validate"))
        for _ in range(2):
            result = runner.run(t.project, self.stop, self.events.append)
            self.assertEqual(result["batches"][0]["state"], "locally_ready", self.events[-3:])
            self.assertFalse(statistics.snapshot(t.project)["tables"]["download_gaps"])
        self.assertEqual(self.waits, [60])
        self.assertCountEqual(requested, [held, held, companion, healthy])
        self.assertEqual(snapshot[0][0].stat().st_mtime_ns, snapshot[0][1])
        self.assertEqual(len(list(folder.glob("*.tif"))), 2)
        proofs = VerificationStore(t.project.root / "00_logs").artifacts().values()
        self.assertEqual({frozenset(p["sources"]) for p in proofs if p["stage"] == "mosaic"},
                         {frozenset([healthy]), frozenset([held, companion])})


class ControlsTests(unittest.TestCase):
    def test_windows_automatic_run_holds_sleep_guard_between_stages_and_releases_on_error(self):
        from swotflow.core import power
        from tests.test_lite_review import LiteReviewTests
        fixture = LiteReviewTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.config["lite"].update(mode="automatic", prepare_one_ahead=True, recover_staging=False)
        fixture.save_plan([fixture.batch()])
        flags = power.ES_CONTINUOUS
        active = flags | power.ES_SYSTEM_REQUIRED
        def set_flags(value):
            nonlocal flags
            previous, flags = flags, value
            return previous
        kernel = SimpleNamespace(SetThreadExecutionState=set_flags)
        def process(*args):
            self.assertEqual(flags, active)
            with power.keep_system_awake():
                self.assertEqual(flags, active)
            self.assertEqual(flags, active)
            raise RuntimeError("interrupted during sync")
        with mock.patch.object(power.platform, "system", return_value="Windows"), \
                mock.patch.object(power.ctypes, "windll", SimpleNamespace(kernel32=kernel), create=True), \
                mock.patch.object(runner, "validate"), mock.patch.object(lookahead, "run_pipeline", process), \
                self.assertRaisesRegex(RuntimeError, "during sync"):
            runner.run(fixture.project, threading.Event())
        self.assertEqual(flags, power.ES_CONTINUOUS)

    def test_stop_and_checkpoint_interrupt_an_hour_wait_without_polling(self):
        from swotflow_lite.handoff import TransferStop
        stop = TransferStop()
        poll = mock.Mock()
        stop.after_batch.set()
        self.assertFalse(unattended.wait_until(0, stop, poll))
        stop.after_batch.clear()
        stop.set()
        self.assertFalse(unattended.wait_until(0, stop, poll))
        poll.assert_not_called()

    def test_cancelled_sign_in_checks_only_for_saved_file(self):
        with mock.patch.object(auth, "_credential_path") as path:
            path.return_value.is_file.return_value = True
            self.assertIn("Check Cloud access", auth.sign_in_guidance("example-project"))
            path.return_value.is_file.return_value = False
            self.assertIn("Sign in with Google again", auth.sign_in_guidance("example-project"))
            path.return_value.read_bytes.assert_not_called()
            path.return_value.unlink.assert_not_called()
