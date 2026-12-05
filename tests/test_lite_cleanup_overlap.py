"""Exercise the ahead-of-cleanup limits without contacting NASA or Earth Engine."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from swotflow_lite.cleanup_overlap import CleanupDownload, next_cleanup_download
from swotflow_lite.project import cleanup_overlap_enabled


class EarlyTransferLimits(unittest.TestCase):
    def make_job(self):
        job = CleanupDownload.__new__(CleanupDownload)
        job.foreground, job.cancelled, job.stop = Event(), Event(), Event()
        job.lock = Lock()
        job.early_names = {}
        job.early_bytes = 0
        job.reserve = 150 * 2**30
        job.config = SimpleNamespace(batch_size=50, output_folder=Path.cwd())
        return job

    def test_disk_reserve_byte_cap_and_count_wait_for_admission(self):
        for size, headroom, previous_count, previous_bytes in (
                (100, 99, 0, 0), (100, 1000, 8, 0), (100, 1000, 1, 256*2**20 - 99)):
            with self.subTest(size=size, headroom=headroom, files=previous_count):
                job = self.make_job()
                job.early_names = {str(i): 1 for i in range(previous_count)}
                job.early_bytes = previous_bytes
                examined = Event()
                def integrity(_):
                    examined.set()
                    return size, "md5", "x"
                def space(_):
                    return SimpleNamespace(free=job.reserve + headroom)
                with patch("swotflow_lite.cleanup_overlap.provider_integrity", side_effect=integrity), \
                        patch("swotflow_lite.cleanup_overlap.shutil.disk_usage", side_effect=space), ThreadPoolExecutor(1) as pool:
                    width = pool.submit(job.width, object())
                    try:
                        self.assertTrue(examined.wait(2))
                        self.assertFalse(width.done())
                    finally:
                        job.foreground.set()
                    self.assertEqual(width.result(2), 50)
                    self.assertEqual(len(job.early_names), previous_count)
        job = self.make_job()
        with patch("swotflow_lite.cleanup_overlap.provider_integrity", return_value=(100,"md5","x")), \
                patch("swotflow_lite.cleanup_overlap.shutil.disk_usage", return_value=SimpleNamespace(free=job.reserve+100)):
            self.assertEqual(job.width(SimpleNamespace(file_name="source.nc")), 1)
            self.assertEqual((len(job.early_names),job.early_bytes), (1,100))
            job.stop.set()
            self.assertEqual(job.width(object()), 50)
            self.assertTrue(job.is_set())

    def test_existing_settings_and_incompatible_modes_never_enable_early_download(self):
        config = {"mosaic":{"grouping_mode":"utm_zone_hemisphere"}, "lite":{"mode":"automatic","prepare_one_ahead":True,
                  "cleanup_intermediates":True}, "cloud_upload":{"staging_limit_gib":3}}
        self.assertFalse(cleanup_overlap_enabled(config))
        config["lite"]["download_during_cleanup"] = True
        self.assertTrue(cleanup_overlap_enabled(config))
        for key in ("prepare_one_ahead","process_verified_groups","cleanup_intermediates"):
            config["lite"][key] = False
            self.assertFalse(cleanup_overlap_enabled(config))
            config["lite"][key] = True
        config["mosaic"]["grouping_mode"] = "utm_zone"
        self.assertFalse(cleanup_overlap_enabled(config))
        self.assertEqual(config["cloud_upload"]["staging_limit_gib"],3)

    def test_no_background_signin_reused_window_or_shared_source(self):
        stop = Event()
        for auth, state, current in ((False,"pending",{}),(True,"running",{}),(True,"pending",{"same":{}})):
            with patch("swotflow_lite.cleanup_overlap.download.session_authenticated", return_value=auth), \
                    patch("swotflow_lite.cleanup_overlap.CleanupDownload") as transfer:
                self.assertIsNone(next_cleanup_download(None, {"expected":current}, {"expected":{"same":{}}, "state":state},
                                                        Path.cwd(), stop, lambda _:None))
                transfer.assert_not_called()

    def test_scoped_plan_protects_changed_downstream_and_other_copy(self):
        import csv
        import hashlib
        import json
        from tempfile import TemporaryDirectory
        from swotflow.processing.automation import cleanup_stage
        from swotflow.project.insights import plan_batch_intermediates
        from swotflow.verification.pipeline import VerificationStore
        from tests.test_lite_grouping import name

        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            custom = base / "custom-raw"
            custom.mkdir()
            filename = name("UTM36P")
            source = custom / filename
            unrelated = base / filename
            downstream = base / "verified.tif"
            for p in (unrelated, source):
                p.write_bytes(b"source")
            downstream.write_bytes(b"original output")
            manifest = base / "extract_rows.csv"
            with manifest.open("w", newline="") as output:
                writer = csv.DictWriter(output, fieldnames=["status", "input_nc"])
                writer.writeheader()
                for p in (source, unrelated):
                    writer.writerow({"status":"written", "input_nc":str(p)})
            cfg = {"processing":{"raw_downloads":str(base / "default-raw")},
                   "download":{"manifest_csv":str(base / "download_manifest.csv"),
                               "output_folder":str(custom), "verified_downloads":True},
                   "extract":{"manifest_csv":str(manifest)}}
            proof = {"path":str(downstream),"stage":"extract","sha256":hashlib.sha256(downstream.read_bytes()).hexdigest(),
                     "size":downstream.stat().st_size,"inputs":{str(source):"recorded"},
                     "sources":{filename:{"algorithm":"md5","hash":hashlib.md5(b"source").hexdigest()}}}
            with VerificationStore(base).connection(True) as db:
                db.execute("INSERT INTO artifacts(path,stage,utc,payload) VALUES(?,?,?,?)",
                           (str(downstream),"extract","fixture",json.dumps(proof)))
            selected = plan_batch_intermediates(cfg, "raw", {filename:"UTM36P"})["UTM36P"]
            self.assertEqual([x.path for x in selected], [source])
            downstream.write_bytes(b"modified output")
            count, size, errors = cleanup_stage(cfg, "UTM36P", "raw", planned=selected)
            self.assertTrue(errors)
            self.assertEqual((count, size), (0, 0))
            self.assertTrue(source.exists())
            downstream.write_bytes(b"original output")
            selected = plan_batch_intermediates(cfg, "raw", {filename:"UTM36P"})["UTM36P"]
            self.assertEqual(cleanup_stage(cfg, "UTM36P", "raw", planned=selected), (1, 6, []))
            self.assertTrue(unrelated.is_file())
