"""Verify bounded overlap, cleanup receipts and same-plan recovery without external services."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest import TestCase, mock, skipIf
import hashlib
import json

from swotflow.processing import automation
from swotflow.project.insights import CleanupCandidate
from swotflow.verification import pipeline as proofs
from swotflow_lite import cleanup_overlap, deferred_cleanup, lookahead, overlap, runner
from tests import test_lite_partial_batch as local, test_pipeline_verification as evidence


class RawChecks(TestCase):
    setUp = evidence.ProofTests.setUp

    def test_exact_input_digest_one_final_read_and_legacy_fallback(self):
        stored = self.proof
        sha = hashlib.sha256(self.raw.read_bytes()).hexdigest()
        self.assertEqual(stored["raw_sha256"], {self.name: sha})
        self.assertNotIn("raw_sha256", self.mosaic_proof)
        config = {"download": {"manifest_csv": str(self.store.logs / "download.csv")}}
        item = CleanupCandidate("raw", self.raw, "completed extraction", "extract", 4)

        def guards():
            return proofs.cleanup_guards(config, [item], immediate_raw=True)

        def record(value):
            with self.store.connection(True) as db:
                db.execute("INSERT INTO artifacts(path,stage,utc,payload) VALUES(?,?,?,?)",
                           (str(self.extract.resolve()), "extract", "test", json.dumps(value)))

        with mock.patch.object(proofs, "file_hashes", wraps=proofs.file_hashes) as reads:
            guard = guards()[0].verification_guard
            self.assertTrue(proofs.check_cleanup_guard(guard))
            self.assertEqual(sum(call.args[0] == self.raw for call in reads.call_args_list), 1)
            self.raw.write_bytes(b"evil")
            self.assertFalse(proofs.check_cleanup_guard(guard))
            self.raw.write_bytes(b"nasa")
            side = Path(str(self.raw) + ".aux")
            side.write_bytes(b"new")
            self.assertFalse(proofs.check_cleanup_guard(guard))
            side.unlink()
            self.extract.write_bytes(b"corrupted")
            self.assertFalse(proofs.check_cleanup_guard(guard))
            self.extract.write_bytes(b"extracted")
            legacy = dict(stored)
            del legacy["raw_sha256"]
            record(legacy)
            self.assertFalse(proofs.check_cleanup_guard(guard))
            reads.reset_mock()
            old = guards()[0].verification_guard
            self.assertTrue(proofs.check_cleanup_guard(old))
            self.assertEqual(sum(call.args[0] == self.raw for call in reads.call_args_list), 2)


class BudgetTests(TestCase):
    def test_disjoint_original_names_cannot_overlap_the_same_output_pass(self):
        from tests.test_lite_grouping import name
        current = {"expected":{name("UTM35L"): {}}}
        upcoming = {"expected":{name("UTM35M"): {}}, "state":"pending"}
        with mock.patch.object(cleanup_overlap.download, "session_authenticated", return_value=True), \
                mock.patch.object(runner, "storage_problem", side_effect=AssertionError("conflicting pass admitted")):
            self.assertIsNone(cleanup_overlap.next_cleanup_download(None, current, upcoming, Path.cwd(), Event(), print))

    def test_order_changes_only_to_fit_whole_groups_and_full_membership_is_retained(self):
        mib = 2 ** 20
        groups = [{"a":{"size":200*mib}, "b":{"size":100*mib}}, {"c":{"size":15*mib}},
                  {"d":{"size":65*mib}, "e":{"size":70*mib}}, {"f":{"size":0}}]
        by_name = {n:group for group in groups for n in group}
        self.assertEqual(cleanup_overlap.prioritize_complete_groups(list("abcdef"), by_name), list("cdeabf"))

    def test_adoption_keeps_one_writer_and_reserve_until_cleanup_finishes(self):
        from tests.test_lite_cleanup_overlap import EarlyTransferLimits
        from types import SimpleNamespace
        job = EarlyTransferLimits().make_job()
        job.cleanup_done = Event()
        job.foreground.set()
        checked = Event()
        def free(path):
            checked.set()
            return SimpleNamespace(free=job.reserve + 99)
        with mock.patch.object(cleanup_overlap, "provider_integrity", return_value=(100,"md5","x")), \
                mock.patch.object(cleanup_overlap.shutil, "disk_usage", side_effect=free), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(job.width, SimpleNamespace(file_name="future.nc"))
            try:
                self.assertTrue(checked.wait(3))
                self.assertFalse(pending.done())
            finally:
                job.cleanup_done.set()
            self.assertEqual(pending.result(3), 50)
            self.assertEqual(job.early_bytes, 0)


@skipIf(local.gdal is None, "Use the configured GDAL Python for the two-batch integration test")
class TwoBatchTests(TestCase):
    setUp = local.PartialBatchTests.setUp
    catalogue = local.PartialBatchTests.catalogue
    write_source = staticmethod(local.PartialBatchTests.write_source)

    def test_verified_next_mosaic_reaches_publisher_while_previous_cleanup_owns_its_files(self):
        from contextlib import ExitStack
        from swotflow_lite.project import write_json
        from swotflow_lite.statistics import snapshot
        from swotflow.processing import download
        from tests.test_download_tool import FakeEarthaccess
        previews, batches, traces, transferred = {}, [], [], []
        self.config["lite"].update(mode="automatic", prepare_one_ahead=True, download_during_cleanup=True,
                                   prepare_during_cleanup=True, cleanup_mosaics=False, recover_staging=False)
        for day in ("2023-09-20", "2023-10-20"):
            self.day = day
            self.names = [n.replace("20230920", day.replace("-", "")) for n in self.names]
            self.bytes = {n:self.orig.read_bytes() for n in self.names}
            self.catalogue()
            previews[day] = self.preview
            self.batch.update(id=day, state="pending", source_bytes=sum(map(len, self.bytes.values())))
            batches.append(self.batch)
        self.config["download"]["end_date"] = self.day
        self.config.update(destination_parent="projects/example/assets/collection")
        self.config["cloud_upload"].update(project="example-project", bucket="fixture-staging")
        plan = {"batches":batches, "scope":{"tiles":self.tiles, "start":batches[0]["start"], "end":self.day},
                "science":runner.science_identity(self.config)}
        plan_path = self.project.root / "00_logs/lite_plan.json"
        write_json(plan_path, plan)
        sent, represented, published = {}, {}, Event()
        finish = deferred_cleanup.finish_batch
        stop = Event()
        def clean(project, batch, stop, progress, *, recovering=False):
            self.assertFalse(recovering)
            traces.append(("cleanup_start", batch["id"]))
            if not published.wait(45):
                raise AssertionError("The next mosaic did not reach the publisher during cleanup.")
            # Simulate closing after the Cloud handoff and before local deletion.
            return False
        def send(project, batch, stream, progress, *, preceding=None):
            if preceding is not None:
                self.assertEqual(preceding.result().status, "success")
            while True:
                files, closed = stream.read()
                for path, (sha, sources) in files.items():
                    self.assertEqual(proofs.file_hash(path), sha)
                    self.assertNotIn(path, sent)
                    sent[path] = sources
                    represented.update(sources)
                    traces.append(("publish",batch["id"]))
                    if batch["id"] == self.day:
                        published.set()
                if closed:
                    break
                stream.wait(.05)
            return automation.AutomationStageResult(batch["id"], batch["tile"], "upload", "success")
        def copy(granules, local_path, **_):
            paths = [Path(local_path) / g.name for g in granules]
            for path in paths:
                transferred.append(path.name)
                path.write_bytes(self.orig.read_bytes())
            return paths
        service = FakeEarthaccess([])
        service.download = copy
        with ExitStack() as stack:
            def replace(obj, name, **kwargs):
                return stack.enter_context(mock.patch.object(obj, name, **kwargs))
            replace(download, "_AUTHENTICATED", new=True)
            replace(download, "import_earthaccess", return_value=service)
            replace(download, "build_download_preview", side_effect=lambda config, **kw:previews[config.start_date])
            replace(runner, "sync_and_cleanup")
            replace(runner, "verified_source_evidence", side_effect=lambda *a, **kw:(dict(represented), {}))
            replace(overlap, "reconcile")
            replace(lookahead, "publish", side_effect=send)
            with mock.patch.object(deferred_cleanup, "finish_batch", side_effect=clean):
                result = runner.run(self.project, stop)
            self.assertTrue(published.is_set(), (traces, result["batches"]))
            first = result["batches"][0]
            self.assertTrue(first["cleanup_pending"])
            self.assertEqual(result["pipeline"]["state"], "attention")
            self.assertEqual(len(sent), 4)
            self.assertCountEqual(transferred, [n for b in batches for n in b["expected"]])
            self.assertEqual({frozenset(s) for s in sent.values()},
                             {frozenset(s) for b in batches for s in local.input_groups(b["expected"]).values()})
            # No external calls, repeated GDAL processing, uploads or duplicate accounting on Resume.
            with mock.patch.object(automation, "execute_download_result", side_effect=AssertionError("download replay")), \
                    mock.patch.object(automation, "execute_command_result", side_effect=AssertionError("GDAL replay")), \
                    mock.patch.object(lookahead, "publish", side_effect=AssertionError("upload replay")), \
                    mock.patch.object(deferred_cleanup, "finish_batch", wraps=finish) as recovery:
                # Even a same-length change made after the verified extraction is protected.
                changed = self.raw / next(iter(first["expected"]))
                original = changed.read_bytes()
                changed.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                retained = runner.run(self.project, stop)
                self.assertTrue(retained["batches"][0]["cleanup_pending"])
                self.assertTrue(changed.is_file())
                self.assertEqual(snapshot(self.project)["metrics"]["Lite batches awaiting local intermediate cleanup"], "1")
                changed.write_bytes(original)
                result = runner.run(self.project, stop)
                self.assertEqual(recovery.call_count, 2)
                self.assertEqual(result["pipeline"]["state"], "complete", result)
                self.assertFalse(any(b.get("cleanup_pending") for b in result["batches"]))
                self.assertFalse(list(self.raw.glob("*.nc")))
                self.assertFalse(list(Path(self.config["extract"]["output_folder"]).glob("*.tif*")))
                total = []
                for b in result["batches"]:
                    state = automation.load_automation_run_state(Path(b["run_dir"]))
                    total.append(sum(r.deleted_files for r in state.stage_results if r.stage == "raw_cleanup"))
                self.assertEqual(total, [3, 3])
                self.assertEqual(snapshot(self.project)["metrics"]["Lite batches awaiting local intermediate cleanup"], "0")
