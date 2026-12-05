"""Move a paused Lite project through its normal journal, Resume and Statistics APIs."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
from zipfile import ZipFile

from swotflow.catalog.history import CatalogHistory
from swotflow.earthengine.cloud.journal import CloudJournal
from swotflow.processing.download import DownloadGranule
from swotflow.project.database import ProjectDatabase
from swotflow.project.lock import upload_lock
from swotflow.project.model import save_project
from swotflow.verification.download import verified_file
from swotflow.verification.pipeline import (VerificationStore, artifact_current, auxiliary_hashes,
                                           download_proof, download_proofs, file_hash)
from swotflow_lite import handoff, planner, portable, project as model, runner, statistics
from swotflow_lite.overlap import submitted
from swotflow_lite.statistics_details import requested_scope
from tests.test_lite_review import name
from types import SimpleNamespace


class ProjectHandoffTests(unittest.TestCase):
    def setUp(self):
        source_tmp = tempfile.TemporaryDirectory()
        destination_tmp = tempfile.TemporaryDirectory(dir=os.environ.get("SWOT_LITE_TEST_RECEIVING_DRIVE"))
        self.addCleanup(source_tmp.cleanup)
        self.addCleanup(destination_tmp.cleanup)
        base = Path(source_tmp.name).resolve()
        self.root, self.target = base / "home", Path(destination_tmp.name).resolve() / "work data"
        self.archive = base / "handoff.zip"
        for module in (portable, model):
            patcher = mock.patch.object(module, "defaults_path", return_value=base / "user" / "defaults.json")
            patcher.start()
            self.addCleanup(patcher.stop)
        self.project = model.create(self.root, "Transfer example")
        self.config = self.project.config
        self.config["destination_parent"] = "projects/example/assets/collection"
        self.config["lite"]["min_free_gib"] = .01
        self.config["download"].update(start_date="2023-09-01", end_date="2023-09-30", utm_tiles=["UTM35L"])
        self.config["gdal"]["python"] = str(base / "old-runtime")
        save_project(self.project)
        self.logs = self.root / "00_logs"
        self.journal = CloudJournal(self.logs / "cloud_uploads.sqlite3")
        self.db = ProjectDatabase(self.root / "swotflow.sqlite3")
        self.store = VerificationStore(self.logs)
        self.names = [name(day=d) for d in ("20230911", "20230912", "20230913", "20230914")]
        self.source_bytes = b"NASA example"
        self.checksum = {"algorithm": "sha256", "size": len(self.source_bytes),
                         "hash": hashlib.sha256(self.source_bytes).hexdigest()}
        self.raw = self.root / "01_raw_downloads" / self.names[-1]
        self.raw.write_bytes(self.source_bytes)
        granule = DownloadGranule("g4", self.raw.name, "UTM35L",
            source={"umm": {"DataGranule": {"ArchiveAndDistributionInformation": [
                {"Name": self.raw.name, "SizeInBytes": len(self.source_bytes),
                 "Checksum": {"Algorithm": "SHA-256", "Value": self.checksum["hash"]}}]}}})
        self.assertTrue(verified_file(self.raw, granule, self.logs))
        self.extracted = self.root / "02_extracted_geotiffs" / self.raw.with_suffix(".tif").name
        self.extracted.write_bytes(b"extracted test raster")
        self.extracted.with_suffix(".tfw").write_bytes(b"georeferencing")
        self.extract_config = SimpleNamespace(target_crs_mode="original", resampling_alg="near")
        self.store.record_artifact("extract", self.extracted, [self.raw], self.extract_config, "initial", {"bands": 2})
        self.partial = self.raw.with_name("partial_012abc")
        self.partial.write_bytes(b"incomplete")
        self.db.upsert_rows("download_manifest", [{"granule_id": "4", "file_name": self.raw.name,
            "local_path": str(self.raw), "downloaded": "yes", "last_status": "DOWNLOADED"}])
        catalog = CatalogHistory(self.logs / "nasa_catalog_history.sqlite3")
        scan = catalog.begin({"tiles": ["UTM35L"]})
        catalog.finish(scan, [DownloadGranule(str(i), n, "UTM35L", "") for i, n in enumerate(self.names)], "complete")
        self.plan = {"science": planner.science_identity(self.config), "scope": requested_scope(self.config),
                     "scans": [{"scan_id": scan, "tile": "UTM35L", "start": "2023-09-01", "end": "2023-09-30",
                                "preferred_files": len(self.names)}], "batches": []}
        self.paths = []
        self.rows = []
        for i, filename in enumerate(self.names):
            day = f"2023-09-{i+11}"
            batch = {"id": f"b{i}", "tile": "UTM35L", "start": day, "end": day, "groups": 1,
                     "source_bytes": len(self.source_bytes), "expected": {filename: self.checksum},
                     "state": "paused", "detail": ""}
            self.plan["batches"].append(batch)
            if i == 3:
                continue
            path = self.root / "03_mosaics" / filename.replace("001F", "MOSA").replace(".nc", ".tif")
            path.write_bytes(f"raster {i}".encode())
            path.with_suffix(".tfw").write_bytes(b"world")
            proof = {"stage": "mosaic", "path": str(path), "sha256": file_hash(path), "size": path.stat().st_size,
                     "utc": "2023-10-01", "inputs": {}, "sources": batch["expected"], "grid": {"bands": 2},
                     "settings": {"grouping_mode": "utm_zone"}, "auxiliary_hashes": auxiliary_hashes(path)}
            with self.store.connection(True) as db:
                db.execute("INSERT INTO artifacts(path,stage,utc,payload) VALUES (?,?,?,?)",
                           (str(path), "mosaic", proof["utc"], json.dumps(proof)))
            state = ("VERIFIED", "INGESTING", "LOCAL_RETRY")[i]
            row = {"collection": self.config["destination_parent"], "asset_id": f"{self.config['destination_parent']}/m{i}",
                   "local_file": str(path), "sha256": proof["sha256"], "owner": self.journal.owner,
                   "bucket": "testbucket", "object": f"owned/file{i}", "generation": "12" if i < 2 else "",
                   "operation": f"operations/{i}" if i < 2 else "", "request_id": f"request{i}",
                   "receipt": {"token": f"token{i}", "sources": batch["expected"], "auxiliary_hashes": proof["auxiliary_hashes"]},
                   "state": state, "size": path.stat().st_size, "report": {"local_file": str(path)}}
            self.journal.put(row)
            self.paths.append(path)
            self.rows.append(row)
        self.paths[0].unlink()
        self.paths[0].with_suffix(".tfw").unlink()
        model.write_json(self.logs / "lite_plan.json", self.plan)

    def export(self):
        return portable.export_project(self.root, self.archive)

    def receive(self):
        portable.import_project(self.archive, self.target, gdal_python=sys.executable)
        return model.open_project(self.target)

    def test_roundtrip_resume_statistics_file_and_task_identity(self):
        original = statistics.snapshot(self.project)
        self.export()
        with self.assertRaisesRegex(ValueError, "paused for transfer"), model.lite_lock(self.root):
            pass
        imported = self.receive()
        result = statistics.snapshot(imported)
        self.assertEqual(original["batches"], result["batches"])
        self.assertEqual(original["tables"]["update_summaries"], result["tables"]["update_summaries"])
        self.assertEqual(original["tiles"], result["tiles"])
        self.assertEqual([r["verified"] for r in result["batches"]], [1, 0, 0, 0])
        self.assertEqual([r["ee_ingesting_mosaics"] for r in result["batches"]], [0, 1, 0, 0])
        self.assertEqual(imported.config["gdal"]["python"], sys.executable)
        self.assertEqual(planner.science_identity(imported.config), self.plan["science"])
        journal = CloudJournal(self.target / "00_logs/cloud_uploads.sqlite3")
        self.assertEqual(journal.owner, self.journal.owner)
        for previous in self.rows:
            row = journal.get(previous["asset_id"])
            for key in ("state", "operation", "request_id", "generation", "receipt", "object", "sha256"):
                self.assertEqual(row[key], previous[key])
            self.assertEqual(Path(row["local_file"]).parent, self.target / "03_mosaics")
        self.assertTrue(runner.batch_verified(self.plan["batches"][0], runner.verified_sources(imported)))
        self.assertTrue(submitted(self.plan["batches"][1], {}, journal.rows()))
        self.assertFalse(submitted(self.plan["batches"][2], {}, journal.rows()))
        copied = self.target / "03_mosaics" / self.paths[2].name
        proof = VerificationStore(self.target / "00_logs").artifact(copied)
        self.assertTrue(artifact_current(proof))
        copied.with_suffix(".tfw").write_bytes(b"changed")
        self.assertFalse(artifact_current(proof))
        raw = self.target / self.raw.relative_to(self.root)
        extract = self.target / self.extracted.relative_to(self.root)
        logs = self.target / "00_logs"
        self.assertEqual(Path(download_proof(logs, self.raw.name)["state"][0]), raw)
        self.assertEqual(download_proofs(logs)[self.raw.name], download_proof(logs, self.raw.name))
        self.assertTrue(VerificationStore(logs).reusable("extract", extract, [raw], self.extract_config))
        self.assertEqual((self.target / self.partial.relative_to(self.root)).read_bytes(), self.partial.read_bytes())
        migrated = ProjectDatabase(self.target / "swotflow.sqlite3").read_rows("download_manifest")[0]
        self.assertEqual(Path(migrated["local_path"]), self.target / self.raw.relative_to(self.root))
        with self.assertRaisesRegex(ValueError, "already imported"):
            portable.cancel_export(self.root)
        with self.assertRaisesRegex(ValueError, "receiving folder"):
            portable.import_project(self.archive, self.target.with_name("second"))

    def test_locked_or_bad_local_file_cannot_park_source(self):
        with upload_lock(self.logs), self.assertRaises(RuntimeError):
            self.export()
        world = self.paths[2].with_suffix(".tfw")
        world.write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "sidecars"):
            self.export()
        world.write_bytes(b"world")
        self.paths[2].write_bytes(b"bad data")
        with self.assertRaisesRegex(ValueError, "TIFF"):
            self.export()
        self.assertFalse(self.archive.exists())
        self.assertFalse((self.root / handoff.PARKED).exists())
        self.paths[2].unlink()
        with self.assertRaisesRegex(ValueError, "Restore the pending"):
            self.export()

    def test_atomic_export_cancel_and_no_credentials(self):
        (self.root / "downloaded-key.json").write_text('{"private_key":"example"}')
        (self.logs / "console.log").write_text("private diagnostic")
        real = os.replace
        with mock.patch.object(portable.os, "replace") as replace:
            def fail_zip(source, target):
                if Path(target) == self.archive:
                    raise OSError("test interrupted publish")
                return real(source, target)
            replace.side_effect = fail_zip
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.export()
        self.assertFalse(self.archive.exists())
        self.assertFalse((self.root / handoff.PARKED).exists())
        self.export()
        with ZipFile(self.archive) as z:
            self.assertFalse(any("key.json" in n or ".log" in n or n.endswith(("-wal", "-shm")) for n in z.namelist()))
        portable.cancel_export(self.root)
        with model.lite_lock(self.root):
            pass
        with self.assertRaisesRegex(ValueError, "cancelled"):
            self.receive()

    def test_bad_archive_leaves_no_receiving_project(self):
        self.export()
        other = self.archive.with_name("damaged.zip")
        with ZipFile(self.archive) as src, ZipFile(other, "x") as dst:
            for entry in src.namelist():
                data = src.read(entry)
                if entry.endswith(self.raw.name):
                    data = b"x" * len(data)
                dst.writestr(entry, data)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            portable.import_project(other, self.target)
        self.assertFalse(self.target.exists())
        with ZipFile(other, "a") as z:
            z.writestr("../foreign.txt", "foreign")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            portable.import_project(other, self.target)
        self.assertFalse(self.target.exists())

    def test_prepare_only_export_finishes_one_batch_and_preserves_partial_next(self):
        stop = handoff.TransferStop()
        self.config["gdal"]["python"] = sys.executable
        self.config["lite"]["mode"] = "prepare"
        def finish(*args, **kwargs):
            stop.after_batch.set()
            return SimpleNamespace(stopped=False, errors=[], preflight_ok=True, year_batches=[],
                                   stage_results=[])
        with mock.patch.object(runner, "storage_problem", return_value=""), \
                mock.patch.object(runner, "execute_batch", side_effect=finish) as execute:
            result = runner.run(self.project, stop)
        execute.assert_called_once()
        self.assertEqual(result["pipeline"]["state"], "paused")
        self.assertEqual(result["batches"][0]["state"], "ee_verified")
        self.assertEqual(result["batches"][1]["state"], "locally_ready")
        self.assertFalse(result["batches"][2].get("run_dir"))

    def test_missing_nasa_ledger_fails_before_sealing_and_preserves_source(self):
        (self.logs / "nasa_catalog_history.sqlite3").unlink()
        with self.assertRaisesRegex(ValueError, "authoritative database"):
            self.export()
        self.assertFalse((self.root / handoff.PARKED).exists())
        self.assertFalse(self.archive.exists())

    def test_manual_plan_keeps_its_original_digest_and_new_journal_path(self):
        from swotflow_lite import manual_import
        from swotflow.verification.pipeline import digest

        row = self.rows[2]
        path = self.logs / "manual_batches" / "pending.json"
        row["manual_import"] = {"batch_id": "manual-1", "bucket": "testbucket",
                                "object": "manual/" + self.paths[2].name, "filename": self.paths[2].name,
                                "plan_path": str(path)}
        row.update(md5="test", manifest={"name": row["asset_id"]})
        self.journal.put(row)
        files = [manual_import._entry(row)]
        plan = {"schema_version": manual_import.PLAN_VERSION, "owner": self.journal.owner,
                "collection": row["collection"], "bucket": "testbucket", "batch_id": "manual-1",
                "source_prefix": "manual", "files": files, "files_digest": digest(files)}
        model.write_json(path, plan)
        self.export()
        self.receive()
        copied = self.target / path.relative_to(self.root)
        journal = CloudJournal(self.target / "00_logs/cloud_uploads.sqlite3")
        self.assertEqual(copied.read_bytes(), path.read_bytes())
        self.assertEqual(Path(journal.get(row["asset_id"])["manual_import"]["plan_path"]), copied)
        worker = SimpleNamespace(owner=journal.owner, journal=journal, cloud=SimpleNamespace(bucket="testbucket"),
                                 config=SimpleNamespace(destination_parent=row["collection"]))
        self.assertEqual(manual_import._load_plan(worker, copied), plan)

    def test_wal_and_pinned_destination_reconciliation(self):
        with closing(sqlite3.connect(self.journal.path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("INSERT INTO settings VALUES ('handoff-test','committed')")
            writer.commit()
            self.assertTrue(Path(str(self.journal.path) + "-wal").exists())
            self.export()
        imported = self.receive()
        with closing(sqlite3.connect(self.target / "00_logs/cloud_uploads.sqlite3")) as copied:
            self.assertEqual(copied.execute("SELECT value FROM settings WHERE key='handoff-test'").fetchone()[0], "committed")
        saved = deepcopy(imported.config)
        imported.config["cloud_upload"]["bucket"] = "unrelated"
        worker = mock.Mock()
        with mock.patch.object(runner, "make_cloud_worker", return_value=worker):
            with self.assertRaisesRegex(ValueError, "exported bucket"), handoff.cloud_operation(imported):
                self.fail("Cloud submission must not start")
            imported.config = saved
            worker.reconcile.side_effect = OSError("offline")
            with self.assertRaisesRegex(OSError, "offline"), handoff.cloud_operation(imported):
                self.fail("Interrupted reconciliation must keep the gate")
            worker.reconcile.side_effect = None
            with handoff.cloud_operation(imported):
                pass
            with handoff.cloud_operation(imported):
                pass
            self.assertEqual(worker.sync_earth_engine_inventory.call_count, 2)
            worker.reconcile.assert_called_with(strict=True)
            worker.advance.assert_not_called()
            worker.transport.submit.assert_not_called()

    def test_move_with_one_live_task_only_local_retry_submits_and_cleanup_uses_exact_receipt(self):
        from swotflow.earthengine.cloud.worker import CloudUploader
        from swotflow.earthengine.cloud.recovery import release_staging
        from swotflow.earthengine.uploader import UploadItem, load_config_file
        from swotflow.verification.pipeline import revision_matches
        from tests.test_cloud_upload import FakeTransport, MemorySecrets
        import logging

        transport = FakeTransport()
        transport.ee.data.listAssets.side_effect = lambda _: {"assets": list(transport.assets.values())}
        transport.ee.data.listOperations.return_value = []
        def worker(project):
            config = load_config_file(runner.cloud_config_path(project))
            return CloudUploader(config, logging.getLogger("transfer-test"), assume_yes=True,
                                 transport=transport, secrets=MemorySecrets())
        self.config["cloud_upload"].update(project="example-project", bucket="testbucket", prefix="owned",
                                          delete_after_verification=True)
        save_project(self.project)
        with closing(sqlite3.connect(self.journal.path)) as db, db:
            db.execute("DELETE FROM uploads")
            db.execute("DELETE FROM events")
        self.paths[0].write_bytes(b"raster 0")
        self.paths[0].with_suffix(".tfw").write_bytes(b"world")
        sender = worker(self.project)
        queued = []
        for path in self.paths:
            item = UploadItem(path, path.stem, self.config["destination_parent"] + "/" + path.stem)
            queued.append(sender.prepare(item))
        sender.advance(queued[0])
        transport.complete_after = 0
        sender.reconcile()
        self.assertEqual(self.journal.get(queued[0]["asset_id"])["state"], "VERIFIED")
        self.paths[0].unlink()
        self.paths[0].with_suffix(".tfw").unlink()
        transport.complete_after = 999
        sender.advance(queued[1])
        sender.prepare_transfer(queued[2])
        generation = transport.upload(queued[2], self.paths[2], sender.secrets)
        queued[2].update(generation=generation, state="STAGED")
        sender.save(queued[2])
        self.assertTrue(release_staging(sender, queued[2]))
        sender.report.write()
        self.assertEqual(len(transport.requests), 2)
        self.export()
        imported = self.receive()
        transport.complete_after = 0
        receiver = worker(imported)
        with mock.patch.object(runner, "make_cloud_worker", return_value=receiver):
            with mock.patch.object(transport.ee.data, "listOperations", side_effect=OSError("temporarily offline")):
                with self.assertRaisesRegex(RuntimeError, "task history"), handoff.cloud_operation(imported):
                    self.fail("failed sync reached publisher")
            with handoff.cloud_operation(imported):
                self.assertEqual(len(transport.requests), 2)
                self.assertEqual(receiver.journal.get(queued[1]["asset_id"])["state"], "VERIFIED")
                retry = receiver.journal.get(queued[2]["asset_id"])
                self.assertEqual(retry["state"], "LOCAL_RETRY")
                receiver.advance(receiver.prepare(receiver.item(retry)))
                receiver.reconcile()
                receiver.report.write()
        self.assertEqual(len(set(transport.requests)), 3)
        self.assertEqual(len(transport.requests), 3)
        self.assertEqual({row["state"] for row in receiver.rows()}, {"VERIFIED"})
        self.assertFalse(transport.objects)
        for previous in queued[1:]:
            asset = transport.asset(previous["asset_id"])
            path = self.target / "03_mosaics" / Path(previous["local_file"]).name
            self.assertTrue(revision_matches(receiver.store, receiver.store.artifact(path), asset))
        receiver.sync_earth_engine_inventory()
        stats = statistics.snapshot(imported)
        self.assertEqual([r["verified"] for r in stats["batches"]], [1, 1, 1, 0])
        removed, _, errors = runner.cleanup_verified_mosaics(imported)
        self.assertFalse(errors)
        self.assertGreaterEqual(removed, 2)
        self.assertFalse(any((self.target / "03_mosaics").iterdir()))
        self.assertTrue((self.target / self.raw.relative_to(self.root)).is_file())
