"""Upgrade, lightweight verification and scheduling contracts. All services are fakes."""
from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest import mock

from swotflow.earthengine.cloud.transport import GoogleTransport
from swotflow.verification.grid import check_grid, expected_grid
from swotflow.verification.pipeline import digest
from swotflow.verification.retention import CONFIRMED_INGESTION, ingestion_cleanup_matches
from swotflow_lite import adaptive, integrity, planner, statistics, statistics_details
from swotflow_lite.download_recovery import batch_attempts
from tests import test_cloud_parallel as parallel, test_lite_portable as portable


GDAL_GRID = dict(bands=2, crs="EPSG:32735", width=10, height=8,
                 transform=[500000, 100, 0, 8500000, 0, -100])
EE_GRID = dict(dimensions=dict(width=10, height=8), crsCode="EPSG:32735",
               affineTransform=dict(scaleX=100, scaleY=-100, translateX=500000, translateY=8500000))


def bands():
    return [dict(id=name, grid=deepcopy(EE_GRID)) for name in ("b1", "b2")]


class GridTests(unittest.TestCase):
    def test_native_authority_and_omitted_zeros(self):
        for crs in ('PROJCS["UTM",AUTHORITY["EPSG","32735"]]',
                    'PROJCRS["UTM",ID["EPSG",32735]]', 'EPSG:32735'):
            check_grid(expected_grid(dict(GDAL_GRID, crs=crs)), dict(bands=bands()))
        for change in (dict(crs="EPSG:4326"), dict(width=0), dict(transform=[0]*5), dict(bands=1)):
            with self.assertRaises(ValueError):
                expected_grid({**GDAL_GRID, **change})

    def test_wrong_grid_in_either_band_requires_review(self):
        for key, value in (("dimensions", dict(width=10, height=9)), ("crsCode", "EPSG:32635"),
                           ("translateX", 500100), ("translateY", 8499999.99),
                           ("shearY", .01), ("scaleX", 99), ("scaleY", float("nan")), ("grid", None)):
            for idx in (0, 1):
                with self.subTest(key=key, band=idx), self.assertRaisesRegex(ValueError, "EE grid"):
                    asset = dict(bands=bands())
                    band = asset["bands"][idx]
                    grid = band["grid"]
                    target = band if key == "grid" else grid if key in grid else grid["affineTransform"]
                    target[key] = value
                    check_grid(expected_grid(GDAL_GRID), asset)


class CloudTests(unittest.TestCase):
    def setUp(self):
        t = self.t = parallel.CloudParallelTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        t.two_batch_plan()
        self.w = t.worker
        proof = self.w.store.artifact(t.path)
        proof["grid"] = deepcopy(GDAL_GRID)
        with self.w.store.connection(True) as db:
            db.execute("UPDATE artifacts SET payload=? WHERE path=? AND stage='mosaic'",
                       (json.dumps(proof), str(t.path.resolve())))
        self.asset = t.transport.asset
        t.transport.asset = self.remote
        self.offset = 0

    def remote(self, name):
        item = self.asset(name)
        if item and item.get("type") == "IMAGE":
            item = dict(item, bands=bands())
            item["bands"][1]["grid"]["affineTransform"]["translateX"] += self.offset
        return item

    def result(self):
        return self.w.journal.get(self.t.item.asset_id)

    def test_private_grid_no_new_ee_properties(self):
        self.assertEqual(self.t.run_worker(), 0)
        row = self.result()
        self.assertTrue(row["grid_checked"])
        self.assertEqual(row["receipt"]["native_grid"], expected_grid(GDAL_GRID))
        self.assertNotIn("native_grid", row["manifest"]["properties"])
        self.assertTrue(row["deleted_at"])
        self.assertEqual(len(self.t.transport.requests), 1)

    def test_local_deletion_rechecks_legacy_grid_and_exact_source_evidence(self):
        proof = self.w.store.artifact(self.t.path)
        name, = proof["sources"]
        row = dict(evidence=CONFIRMED_INGESTION, asset_id=self.t.item.asset_id,
                   local_sha256=proof["sha256"], checksum=proof["sources"][name], bands=bands())
        uploads = {proof["path"]: dict(asset_id=row["asset_id"], final_status="COMPLETED")}
        self.assertTrue(ingestion_cleanup_matches(proof, {name:row}, uploads))
        row["bands"][0]["grid"]["affineTransform"]["translateX"] += 100
        self.assertFalse(ingestion_cleanup_matches(proof, {name:row}, uploads))
        row.pop("bands")
        self.assertFalse(ingestion_cleanup_matches(proof, {name:row}, uploads))
        self.assertTrue(self.t.path.is_file())

    def test_pending_cleanup_summary_scopes_to_the_saved_collection_and_preference(self):
        from swotflow.earthengine.cloud.journal import CloudJournal
        t = self.t
        t.transport.delete_error = True
        self.assertEqual(t.run_worker(), 0)
        root = t.root / "isolated"
        journal = CloudJournal(root / "00_logs/cloud_uploads.sqlite3")
        journal.put(self.result())
        project = SimpleNamespace(root=root,config={"destination_parent":t.config.destination_parent})
        self.assertEqual(len(integrity.remaining_cleanup(project)),1)
        project.config["cloud_upload"] = dict(delete_after_verification=False)
        self.assertEqual(integrity.remaining_cleanup(project),[])
        project.config.update(cloud_upload={},destination_parent="projects/example/assets/other")
        self.assertEqual(integrity.remaining_cleanup(project),[])

    def test_recheck_keeps_manual_original_when_cleanup_is_disabled(self):
        from swotflow_lite.manual_import import _cleanup_manual_source
        self.w.cloud = replace(self.w.cloud,delete_after_verification=False)
        manual = mock.Mock()
        _cleanup_manual_source(self.w, dict(state="VERIFIED",deleted_at="earlier",
                                          manual_import={"generation":"2"}),manual)
        self.assertFalse(manual.mock_calls)

    def test_old_receipt_uses_ledger_and_keeps_original_provenance(self):
        row = self.w.prepare(self.t.item)
        row["receipt"].pop("native_grid")
        original = deepcopy(row["receipt"])
        self.w.save(row)
        self.w.advance(row)
        self.w.reconcile()
        self.assertEqual(self.result()["receipt"], original)
        self.assertTrue(self.result()["grid_checked"])
        self.assertTrue(self.result()["deleted_at"])

    def test_quality_offset_retains_both_copies_and_never_resubmits(self):
        self.offset = 100
        self.assertEqual(self.t.run_worker(), 1)
        self.w.reconcile()
        self.assertEqual(self.result()["state"], "BLOCKED")
        self.assertIn("EE grid", self.result()["error"])
        self.assertTrue(self.t.path.is_file())
        self.assertTrue(self.t.transport.objects)
        self.assertEqual(len(self.t.transport.requests), 1)

    def test_failed_delete_is_visible_and_retry_does_not_repeat_ingestion(self):
        t = self.t
        t.transport.delete_error = True
        self.assertEqual(t.run_worker(), 0)
        row = self.result()
        self.assertEqual(row["state"], "VERIFIED")
        queue = integrity.cleanup_queue([row], True)
        self.assertEqual(queue[0]["bytes"], t.path.stat().st_size)
        self.assertEqual(integrity.cleanup_queue([row], False), [])
        t.transport.delete_error = False
        self.w.retry_verified_cleanup(finish=True)
        self.assertEqual(integrity.cleanup_queue([self.result()], True), [])
        self.assertFalse(t.transport.objects)
        self.assertEqual(len(t.transport.requests), 1)

    def test_grid_changed_after_confirmation_blocks_late_delete(self):
        self.t.transport.delete_error = True
        self.assertEqual(self.t.run_worker(), 0)
        self.offset = 100
        self.t.transport.delete_error = False
        self.w.retry_verified_cleanup(finish=True)
        self.assertTrue(self.t.transport.objects)
        self.assertTrue(self.result()["cleanup_error"])

    def test_shared_usage_includes_foreign_only_once_and_never_lists_by_default(self):
        t = self.t
        row = self.w.prepare(t.item)
        self.w.prepare_transfer(row)
        generation = t.transport.upload(row, t.path, self.w.secrets)
        row.update(state="STAGED", generation=generation)
        self.w.save(row)
        t.transport.object_sizes = mock.Mock(side_effect=lambda: {
            (row["object"], generation):row["size"], ("another-task", "7"):203})
        self.assertEqual(self.w.staged_bytes(), row["size"])
        t.transport.object_sizes.assert_not_called()
        self.w.cloud = replace(self.w.cloud, shared_bucket=True)
        for _ in range(3):
            self.assertEqual(self.w.staged_bytes(), 203 + row["size"])
        t.transport.object_sizes.assert_called_once_with()
        self.assertFalse(t.transport.requests)

    def test_foreign_objects_exhaust_cap_and_no_upload_is_started(self):
        self.w.cloud = replace(self.w.cloud, shared_bucket=True, staging_limit_gib=3)
        self.t.transport.object_sizes = mock.Mock(return_value={("other", "2"):3*2**30})
        self.assertNotEqual(self.t.run_worker(), 0)
        self.assertEqual(self.result()["state"], "WAITING_CAP")
        self.assertFalse(self.t.transport.objects)
        self.assertTrue(self.t.path.exists())
        self.assertFalse(self.t.transport.requests)

    def test_bucket_pages_only_read_metadata_and_refuse_duplicate_generation(self):
        data = GoogleTransport.__new__(GoogleTransport)
        data.config = self.w.cloud
        def page(key, token=""):
            result = mock.Mock(status_code=200)
            result.json.return_value = dict(nextPageToken=token, items=[dict(name=key, generation="1", size="24")])
            return result
        data.request = mock.Mock(side_effect=[page("a","next"),page("b")])
        self.assertEqual(data.object_sizes(), {("a","1"):24, ("b","1"):24})
        self.assertTrue(all(call.args[0]=="GET" for call in data.request.call_args_list))
        data.request.side_effect = [page("a","next"),page("a")]
        with self.assertRaisesRegex(ValueError, "Unstable"):
            data.object_sizes()


class OptionalSchedulingTests(unittest.TestCase):
    def test_controls_off_and_no_impact_on_science_identity(self):
        t = portable.ProjectHandoffTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        config = deepcopy(t.project.config)
        with adaptive.schedule(config, self.fail):
            self.assertIsNone(adaptive.current.get())
        before = planner.science_identity(config)
        config["lite"].update(adaptive_downloads=True, retry_groups=True, process_verified_groups=True,
                              prepare_one_ahead=True, mode="automatic")
        config["cloud_upload"]["shared_bucket"] = True
        self.assertEqual(planner.science_identity(config), before)
        with adaptive.schedule(config, self.fail):
            self.assertIsNotNone(adaptive.current.get())
        self.assertIsNone(adaptive.current.get())

    def test_throttle_recovers_without_changing_group_membership_or_config(self):
        config = dict(cloud_upload=dict(concurrent_uploads=2), upload=dict(max_active_ingestions=8),
                      download=dict(threads=16,batch_size=50))
        messages = []
        p = adaptive.Pressure(config, messages.append)
        groups = {k:{str(k):dict(size=k)} for k in (8, 2, 1, 3)}
        original = deepcopy(groups)
        self.assertEqual(p.prioritize(list(groups), groups), [1,2,8,3])
        self.assertEqual(p.width(None), 50)
        for i in range(4):
            p.notify(f"{i}.tif")
            p.notify(f"{i}.tif")
        self.assertEqual(p.prioritize(list(groups), groups), list(groups))
        p.staged(dict(local_file="0.tif",state="TRANSFERRING"))
        self.assertEqual(p.width(None), 4)
        for i in range(3):
            p.staged(dict(local_file=f"{i}.tif",state="STAGED"))
        self.assertEqual(p.width(None), 50)
        self.assertEqual(len(messages), 2)
        self.assertEqual(groups, original)
        self.assertEqual(config["download"], dict(threads=16,batch_size=50))

    def test_only_known_holds_get_one_extra_attempt_after_other_work(self):
        batches = [dict(state=state, expected={"known.nc":{}}, unverified_sources=[name])
                   for state, name in (("source_read_pending","known.nc"), ("mosaic_pending","known.nc"),
                                       ("mosaic_pending","missing.nc"), ("download_pending","known.nc"),
                                       ("attention","known.nc"), ("ee_verified","known.nc"))]
        self.assertEqual([n for n, _, retry in batch_attempts(batches) if retry], [4])
        self.assertEqual([n for n, _, _ in batch_attempts(batches, True)], [1,2,3,4,5,6,1,2,4])


class AuditTests(unittest.TestCase):
    def test_integrity_tracks_empty_verified_pending_missing_and_duplicate(self):
        expected = {"a.nc":{"hash":"one"}, "b.nc":{"hash":"two"}}
        from collections import namedtuple
        key = namedtuple("Key","start_date coordinate_system cycle_id pass_id")("20230920","UTM35S","03","555")
        groups = SimpleNamespace(by_name=expected, by_key={key: expected})
        def audit(status="current", copies=1, observed=None):
            data = dict(scope_matches=True, complete=True, conflicts=[], warnings=[], definitions={},
                        tables=dict(batches=[],download_gaps=[]))
            row = dict(state="VERIFIED", asset_id="a", receipt=dict(sources=expected),
                       manifest=dict(properties=dict(swot_valid_source_count=0)))
            seen = dict(status=status, asset_source_digests={"a":digest(expected if observed is None else observed)})
            integrity.add_integrity(data, groups, [row]*copies, seen, True)
            return data["integrity"]
        self.assertEqual(audit()["Confirmed empty mosaics"], 1)
        self.assertEqual(audit()["Preferred files confirmed in matching EE groups"], 2)
        self.assertEqual(audit(observed={"a.nc":expected["a.nc"]})["Confirmed EE mosaics"], 0)
        self.assertEqual(audit(copies=2)["Duplicate mosaic groups"], 1)
        self.assertEqual(audit(status="stale")["Project integrity"], "Sync EE")
        self.assertEqual(audit(copies=0)["Preferred files awaiting confirmation"], 2)

    def test_manual_cleanup_reports_each_generation_without_marking_ee_pending(self):
        row = dict(asset_id="a", state="VERIFIED", size=75, generation="1",
                   manual_import=dict(generation="2",cleanup_error="retained"))
        self.assertEqual(len(integrity.cleanup_queue([row], True)),2)
        row["deleted_at"]="now"
        pending, = integrity.cleanup_queue([row], True)
        self.assertEqual(pending["detail"],"retained")
        row["manual_import"]["deleted_at"]="now"
        self.assertEqual(integrity.cleanup_queue([row],True),[])

    def test_collection_comparison_is_read_only_and_ignores_missing_digests(self):
        first, second = "projects/example/assets/a","projects/example/assets/b"
        props = {"swotflow_sources_sha256":"a"*64, "swotflow_sha256":"b"*64}
        client = mock.Mock()
        client.asset.return_value = {"type":"IMAGE_COLLECTION"}
        client.ee.data.listAssets.side_effect = [
            {"nextPageToken":"a", "assets":[dict(id=first+"/one",properties=props)]},
            {"assets":[dict(id=first+"/two")]}, {"assets":[dict(id=second+"/three",properties=props)]}]
        rows, summary = integrity.compare_collections(client, first, second)
        self.assertEqual(len(rows),1)
        self.assertIn("TIFF digest",rows[0]["match"])
        self.assertIn("Excluded 1",summary)
        self.assertEqual(client.ee.data.listAssets.call_count,3)
        self.assertEqual(set(c[0] for c in client.mock_calls), {"asset","ee.data.listAssets"})

    def test_import_history_survives_old_drive_and_cache_tracks_changes(self):
        t = portable.ProjectHandoffTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        logs = t.logs
        archived = deepcopy(t.plan)
        archived["batches"] = archived["batches"][:1]
        stage = logs/"lite_runs"/"old"/"grouped"
        stage.mkdir(parents=True)
        archived["batches"][0].update(run_dir=str(stage), id="old")
        source = stage/"automation_run.json"
        source.write_text(json.dumps(dict(stage_results=[dict(stage="mosaic",status="success")])))
        history = logs/"lite_plan_history"
        history.mkdir(exist_ok=True)
        (history/"old.json").write_text(json.dumps(archived))
        before = statistics.snapshot(t.project)
        with mock.patch("swotflow_lite.portable.__version__","0.19.2"):
            t.export()
        imported = t.receive()
        after = statistics.snapshot(imported)
        for key in ("batches","tiles","integrity"):
            self.assertEqual(before[key],after[key])
        copy = t.target/source.relative_to(t.root)
        plan = json.loads((t.target/"00_logs/lite_plan.json").read_text())
        # Reproduce a previously imported archive with an obsolete absolute path.
        (t.target/"00_logs/lite_plan_history/old.json").write_text(json.dumps(archived))
        def stages():
            return [r["status"] for r in statistics_details.run_history(imported, plan)[1] if r["batch"]=="old"]
        self.assertEqual(stages(),["success"])
        copy.write_text(json.dumps(dict(stage_results=[dict(stage="mosaic",status="skipped on Resume")])))
        self.assertEqual(stages(),["skipped on Resume"])
        self.assertIn("success",source.read_text())
