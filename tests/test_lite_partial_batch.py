"""Use real source checks, GDAL, stage checkpoints and cleanup with an offline NASA fixture."""
import hashlib
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from swotflow.catalog.history import CatalogHistory, product_record
from swotflow.processing import automation, download, mosaic
from swotflow.verification.pipeline import digest, expected_checksum, VerificationStore
from swotflow_lite import lookahead, partial_batch, project as model, runner
from swotflow_lite.download_recovery import pending_source
from swotflow_lite.grouping import EXACT, HEMISPHERE, input_groups
from tests.test_download_tool import FakeEarthaccess, FakeGranule
from tests.test_lite_grouping import name

try:
    from osgeo import gdal, osr
except ImportError:
    gdal = None


@unittest.skipIf(gdal is None, "Run with configured GDAL Python")
class PartialBatchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch("swotflow_lite.earthdata_session.session.acquire",
            side_effect=lambda **_: SimpleNamespace(get=download.import_earthaccess().download)))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with mock.patch.object(model, "defaults_path", return_value=root/"unused"):
            self.project = model.create(root/"project", "test")
        self.config = self.project.config
        self.config["gdal"]["python"] = sys.executable
        self.tiles = ["UTM35L", "UTM35M"]
        self.day = "2023-09-20"
        self.config["download"].update(start_date=self.day, end_date=self.day, utm_tiles=self.tiles)
        self.config["mosaic"].update(workers=1, grouping_mode=HEMISPHERE)
        self.config["extract"]["workers"] = 1
        self.config["lite"].update(cleanup_intermediates=True, min_free_gib=.001)
        self.folder = self.project.root/"00_logs"/"case"
        self.raw = Path(self.config["processing"]["raw_downloads"])
        self.names = [name("UTM35L", orbit="555"), name("UTM35M", orbit="555"),
                      name("UTM35L", orbit="557")]
        self.orig = root/"source.nc"
        self.write_source(self.orig)
        self.bytes = {n:self.orig.read_bytes() for n in self.names}

    @staticmethod
    def write_source(path, resolution=100):
        gdal.UseExceptions()
        crs = osr.SpatialReference()
        crs.ImportFromEPSG(32735)
        dataset = gdal.GetDriverByName("MEM").Create("", 8, 6, 2, gdal.GDT_Float32)
        dataset.SetProjection(crs.ExportToWkt())
        dataset.SetGeoTransform((500050,resolution,0,900050,0,-resolution))
        for i, var in enumerate(("wse", "wse_qual"), 1):
            band = dataset.GetRasterBand(i)
            band.SetMetadataItem("NETCDF_VARNAME", var)
            band.SetNoDataValue(-9999 if i == 1 else 255)
            band.Fill(15 if i == 1 else 1)
        nc = gdal.GetDriverByName("netCDF").CreateCopy(str(path), dataset, options=["FORMAT=NC4"])
        nc = dataset = band = None
        nc = gdal.OpenEx(str(path), gdal.OF_MULTIDIM_RASTER | gdal.OF_UPDATE)
        group = nc.GetRootGroup()
        for i, var in enumerate(("wse", "wse_qual"), 1):
            array = group.OpenMDArray(var + str(i))
            array.Rename(var)
            array = None
        group = nc = None

    def catalogue(self):
        ledger = CatalogHistory(self.project.root/"00_logs"/"nasa_catalog_history.sqlite3")
        scan = ledger.begin({"start":self.day, "end":self.day, "tiles":self.tiles,
            "acquisition_start_date":self.day, "acquisition_end_date":self.day})
        granules, candidates = [], []
        for i, filename in enumerate(self.names):
            body = self.bytes[filename]
            granule = FakeGranule(filename, concept_id=str(i))
            granule["umm"]["TemporalExtent"]["RangeDateTime"] = {
                "BeginningDateTime": f"{self.day}T18:26:43Z", "EndingDateTime": f"{self.day}T18:29:04Z"}
            granule["umm"]["DataGranule"] = {"ArchiveAndDistributionInformation":[{"Name":filename,
                "SizeInBytes":len(body), "Checksum":{"Algorithm":"MD5", "Value":hashlib.md5(body).hexdigest()}}]}
            candidates.append(product_record(granule, "fixture"))
            granules.append(download.normalize_granule(granule))
        ledger.page(scan, "fixture", 1, {}, {"hits":len(granules)}, candidates)
        ledger.finish(scan, granules, "complete")
        self.preview = download.DownloadPreview(download.DownloadQuery("fixture", (self.day,self.day), []), granules, scan)
        grouping = self.config["mosaic"]["grouping_mode"]
        self.batch = dict(id="case", tile="UTM35S" if grouping == HEMISPHERE else self.tiles[0],
            tiles=self.tiles, grouping_mode=grouping,
            start=self.day, end=self.day, expected={c["filename"]:expected_checksum(c) for c in candidates})
        self.batch["groups"] = len(input_groups(self.batch["expected"], grouping))

    def run_overlapping_fixture(self, *, interrupt=False):
        self.catalogue()
        self.config["lite"].update(mode="automatic", prepare_one_ahead=True)
        stop, first_mosaic = threading.Event(), threading.Event()
        service = FakeEarthaccess([])
        transfers, notifications = [], []
        first_group = set(next(iter(input_groups(self.batch["expected"], self.batch["grouping_mode"]).values())))
        logs = self.project.root / "00_logs"
        def copy(granules, local_path, **kwargs):
            names = [g.name for g in granules]
            transfers.append(names)
            for n in names:
                if n not in first_group and not first_mosaic.wait(45):
                    raise RuntimeError("The first group did not finish while the same NASA call was still downloading.")
                (Path(local_path) / n).write_bytes(self.bytes[n])
            return [str(Path(local_path) / n) for n in names]
        def mosaic_ready(filename):
            path = Path(self.config["processing"]["mosaics"]) / filename
            proof = VerificationStore(logs).artifact(path)
            self.assertTrue(path.is_file())
            notifications.append(frozenset(proof["sources"]))
            if not first_mosaic.is_set():
                self.assertEqual(notifications[-1], first_group)
                self.assertFalse(any((self.raw / n).exists() for n in set(self.names) - first_group))
                if interrupt:
                    stop.set()
                first_mosaic.set()
        service.download = copy
        with mock.patch.object(download, "import_earthaccess", return_value=service), \
                mock.patch.object(download, "ensure_authenticated"), \
                mock.patch.object(automation, "build_download_preview", return_value=self.preview), \
                mock.patch.object(download, "build_download_preview", return_value=self.preview):
            def execute():
                return runner.execute_batch(self.project, self.batch, self.folder, False, stop,
                                            lambda _: None, on_mosaic_ready=mosaic_ready)
            state = execute()
            self.assertTrue(first_mosaic.is_set(), state.errors)
            self.assertEqual(set(transfers[0]), set(self.names))
            if interrupt:
                self.assertTrue(state.stopped)
                self.assertEqual(len(notifications), 1)
                stop.clear()
                state = execute()
            self.assertFalse(state.errors, state.errors)
            self.assertFalse(state.stopped)
            self.assertEqual(sorted(n for wave in transfers for n in wave), sorted(self.names))
            proofs = [p for p in VerificationStore(logs).artifacts().values() if p["stage"]=="mosaic"]
            self.assertEqual({frozenset(p["sources"]) for p in proofs},
                             {frozenset(g) for g in input_groups(self.batch["expected"], self.config["mosaic"]["grouping_mode"]).values()})
            saved = {p["path"]: Path(p["path"]).stat().st_mtime_ns for p in proofs}
            self.assertFalse(list(self.raw.glob("*.nc")))
            self.assertFalse(list(Path(self.config["processing"]["extracted_geotiffs"]).glob("*.tif")))
            with mock.patch.object(automation, "execute_download_result", side_effect=AssertionError("Resume downloaded again")):
                self.assertFalse(execute().errors)
            self.assertEqual(saved, {p: Path(p).stat().st_mtime_ns for p in saved})

    def test_single_group_window_adopts_download_without_a_second_nasa_scan(self):
        from swotflow_lite.cleanup_overlap import next_cleanup_download
        self.names = self.names[:2]
        self.catalogue()
        self.assertEqual(self.batch["groups"], 1)
        self.batch.update(state="pending", source_bytes=sum(len(self.bytes[n]) for n in self.names))
        stop = threading.Event()
        transfers = []
        service = FakeEarthaccess([])
        def copy(granules, local_path, **kwargs):
            paths = [Path(local_path) / g.name for g in granules]
            for p in paths:
                p.write_bytes(self.bytes[p.name])
                transfers.append(p.name)
            return paths
        service.download = copy
        with mock.patch.object(download, "import_earthaccess", return_value=service), \
                mock.patch.object(download, "_AUTHENTICATED", True), \
                mock.patch.object(download, "build_download_preview", return_value=self.preview) as preview:
            early = next_cleanup_download(self.project, {"expected": {}}, self.batch, self.folder, stop, lambda _: None)
            self.assertIsNotNone(early)
            self.addCleanup(early.close)
            self.assertFalse(early.future.result(15).stopped)
            state = runner.execute_batch(self.project, self.batch, self.folder, False, stop, lambda _: None,
                                         early_download=early)
            preview.assert_called_once()
            self.assertEqual(state.errors, [])
            self.assertEqual(sorted(transfers), sorted(self.names))
            download_row = next(r for r in state.stage_results if r.stage == "download")
            self.assertIn("2 new source file(s)", download_row.message)
            self.assertEqual(len(list(Path(self.config["processing"]["mosaics"]).glob("*.tif"))), 1)

    def test_interrupted_early_download_reuses_verified_original_on_resume(self):
        from swotflow_lite.cleanup_overlap import next_cleanup_download
        self.catalogue()
        self.config["lite"].update(mode="automatic", prepare_one_ahead=True, download_during_cleanup=True)
        self.batch.update(state="pending", source_bytes=sum(len(b) for b in self.bytes.values()))
        stop = threading.Event()
        transfers = []
        service = FakeEarthaccess([])
        def copy(granules, local_path, **kwargs):
            paths = [Path(local_path) / g.name for g in granules]
            for p in paths:
                p.write_bytes(self.bytes[p.name])
                transfers.append(p.name)
            if len(transfers) == 1:
                stop.set()
            return paths
        service.download = copy
        with mock.patch.object(download, "import_earthaccess", return_value=service), \
                mock.patch.object(download, "_AUTHENTICATED", True), \
                mock.patch.object(download, "build_download_preview", return_value=self.preview):
            early = next_cleanup_download(self.project, {"expected": {}}, self.batch, self.folder, stop, lambda _: None)
            self.assertIsNotNone(early)
            try:
                self.assertTrue(early.future.result(15).stopped)
            finally:
                early.close()
            self.assertEqual(len(transfers),1)
            self.assertTrue((self.raw / transfers[0]).exists())
            self.assertFalse((self.folder / "automation_run.json").exists())
            stop.clear()
            state = runner.execute_batch(self.project, self.batch, self.folder, False, stop, lambda _:None)
            self.assertEqual(state.errors, [])
            self.assertEqual(sorted(transfers), sorted(self.names))
            proofs = VerificationStore(self.project.root / "00_logs").artifacts().values()
            self.assertEqual({frozenset(p["sources"]) for p in proofs if p["stage"] == "mosaic"},
                             set(map(frozenset, input_groups(self.batch["expected"]).values())))

    def test_next_batch_adopts_one_download_and_resumes_after_verified_cleanup(self):
        from swotflow_lite.cleanup_overlap import next_cleanup_download
        from swotflow.project import insights
        self.catalogue()
        self.config["lite"].update(mode="automatic", prepare_one_ahead=True, download_during_cleanup=True)
        self.batch.update(state="pending", source_bytes=sum(len(b) for b in self.bytes.values()))
        stop, began = threading.Event(), threading.Event()
        transfers = []
        service = FakeEarthaccess([])

        def fetch(granules, local_path, **kwargs):
            names = [g.name for g in granules]
            transfers.append(names)
            if len(transfers) == 1:
                began.set()
                if not adopted.wait(15):
                    raise AssertionError("Foreground never adopted the early transfer")
            paths = [Path(local_path) / n for n in names]
            for p in paths:
                p.write_bytes(self.bytes[p.name])
            return paths

        service.download = fetch
        adopted = threading.Event()
        with mock.patch.object(download, "import_earthaccess", return_value=service), \
                mock.patch.object(download, "_AUTHENTICATED", True), \
                mock.patch.object(download, "build_download_preview", return_value=self.preview) as preview:
            early = next_cleanup_download(self.project, {"expected": {}}, self.batch, self.folder, stop, lambda _: None)
            self.assertIsNotNone(early)
            self.addCleanup(early.close)
            self.assertTrue(began.wait(10))
            self.assertEqual(len(transfers[0]), 1)
            original_adopt = early.adopt
            def foreground(progress):
                future = original_adopt(progress)
                adopted.set()
                return future
            completed = []
            with mock.patch.object(early, "adopt", side_effect=foreground) as handoff, \
                    mock.patch.object(insights, "read_csv_rows", wraps=insights.read_csv_rows) as reads:
                state = runner.execute_batch(self.project, self.batch, self.folder, False, stop, lambda _: None,
                                             early_download=early, on_cleanup=lambda: completed.append(True))
            self.assertEqual(state.errors, [])
            self.assertFalse(state.stopped)
            handoff.assert_called_once()
            preview.assert_called_once()
            self.assertEqual(completed, [True])
            self.assertEqual(sorted(n for wave in transfers for n in wave), sorted(self.names))
            for section in ("extract", "mosaic"):
                path = Path(self.config[section]["manifest_csv"])
                self.assertEqual(sum(call.args[0] == path for call in reads.call_args_list), 1)
            receipts = [r for r in state.stage_results if r.stage in {"raw_cleanup", "extracted_cleanup"}]
            self.assertEqual(sum(r.deleted_files for r in receipts if r.stage == "raw_cleanup"), len(self.names))
            proofs = VerificationStore(self.project.root / "00_logs").artifacts().values()
            self.assertEqual({frozenset(p["sources"]) for p in proofs if p["stage"] == "mosaic"},
                             set(map(frozenset, input_groups(self.batch["expected"]).values())))
            with mock.patch.object(automation, "execute_download_result", side_effect=AssertionError("duplicate")):
                resumed = runner.execute_batch(self.project, self.batch, self.folder, False, stop, lambda _: None)
            self.assertEqual(resumed.errors, [])
            self.assertFalse(list(self.raw.glob("*.nc")))

    def test_complete_group_mosaics_while_later_nasa_transfer_is_blocked(self):
        self.run_overlapping_fixture()

    def test_group_admission_pins_every_checksum_and_honors_the_off_switch(self):
        from swotflow_lite.grouped_runner import group_config
        from swotflow_lite.group_pipeline import VerifiedGroups
        self.catalogue()
        config = group_config(self.project, self.batch, self.folder, False)
        groups = VerifiedGroups(config, self.project.root)
        ordered = groups.select(self.preview)
        self.assertEqual(set(ordered), set(self.batch["expected"]))
        groups.verified(ordered[:1])
        self.assertTrue(groups.ready.empty())
        self.config["lite"]["process_verified_groups"] = False
        self.assertFalse(group_config(self.project, self.batch, self.folder, False)["automation"]["lite_stream_groups"])
        self.batch["expected"][ordered[0]] = {**self.batch["expected"][ordered[0]], "hash": "0"*32}
        changed = VerifiedGroups(group_config(self.project, self.batch, self.folder, False), self.project.root)
        with self.assertRaisesRegex(ValueError, "differ from the saved"):
            changed.select(self.preview)
        self.assertTrue(changed.ready.empty())

    def test_interruption_after_first_verified_group_preserves_resume_and_cleanup(self):
        self.run_overlapping_fixture(interrupt=True)

    def test_exact_tile_year_callback_streams_complete_groups(self):
        self.tiles = ["UTM35L"]
        self.config["download"]["utm_tiles"] = self.tiles
        self.config["mosaic"]["grouping_mode"] = EXACT
        self.names[1] = name("UTM35L", scene="002F", orbit="555")
        self.bytes = {n:self.orig.read_bytes() for n in self.names}
        self.run_overlapping_fixture()

    def exercise(self, failure, *, corrupt_download=False):
        held, companion, healthy = self.names
        if failure == "source_read_pending":
            self.bytes[held] = b"unreadable but exactly matches the provider checksum"
        if failure == "mosaic_pending":
            other_grid = self.orig.with_name("other_grid.nc")
            self.write_source(other_grid, 200)
            self.bytes[held] = other_grid.read_bytes()
        self.catalogue()
        service = FakeEarthaccess([])
        requested = []
        offline = failure == "download_pending"
        def copy(granules, local_path, **kwargs):
            files = []
            for record in granules:
                requested.append(record.name)
                if record.name == held and offline:
                    if corrupt_download:
                        (Path(local_path)/record.name).write_bytes(b"x" * len(self.bytes[record.name]))
                    continue
                p = Path(local_path)/record.name
                p.write_bytes(self.bytes[record.name])
                files.append(str(p))
            if offline and not corrupt_download and held in [g.name for g in granules]:
                raise ConnectionError("HTTP 502")
            return files
        service.download = copy
        stop = threading.Event()
        with mock.patch.object(download, "import_earthaccess", return_value=service), \
                mock.patch.object(download, "ensure_authenticated"), \
                mock.patch.object(automation, "build_download_preview", return_value=self.preview), \
                mock.patch.object(download, "build_download_preview", return_value=self.preview):
            state = runner.execute_batch(self.project, self.batch, self.folder, False, stop, lambda _:None)
            self.assertTrue(state.errors)
            pending = pending_source(state, self.batch, False)
            self.assertIsNotNone(pending, (state.errors, [(r.stage, r.status, r.message) for r in state.stage_results]))
            kind, _ = pending
            self.assertEqual(kind, failure)
            expected_holds = {held, companion} if failure == "mosaic_pending" else {held}
            self.assertEqual(set(self.batch["unverified_sources"]), expected_holds)
            self.assertEqual(set(requested), set(self.names))
            local = partial_batch.prepare_siblings(self.project, self.batch, state, self.folder, stop, lambda _:None)
            self.assertEqual(len(local), 1)
            path, (_, sources) = next(iter(local.items()))
            self.assertEqual(set(sources), {healthy})
            self.assertTrue(path.is_file())
            if failure == "mosaic_pending":
                # Both originals were verified and extracted before their grids proved incompatible.
                self.assertTrue(any(Path(self.config["processing"]["extracted_geotiffs"]).rglob("*_555_*.tif")))
            else:
                self.assertTrue((self.raw/companion).is_file())
            self.assertFalse((self.raw/healthy).exists())
            self.assertFalse(list(path.parent.glob("*_555_MOSA_*.tif")))
            from swotflow_lite import statistics
            from swotflow_lite.planner import science_identity
            self.batch.update(state=kind, groups=2)
            model.write_json(self.project.root/"00_logs/lite_plan.json", {"batches":[self.batch], "scans":[],
                "scope":{"tiles":self.tiles, "start":self.day, "end":self.day}, "science":science_identity(self.config)})
            report = statistics.snapshot(self.project)
            self.assertEqual({(r["filename"], r["state"]) for r in report["tables"]["download_gaps"]},
                             {(n, kind) for n in expected_holds})
            self.assertEqual(report["batches"][0]["verified"], 0)
            settings = lookahead.local_config(self.project, self.batch, self.folder)
            settings["automation"].update(lite_expected_sources_sha256=digest(self.batch["expected"]),
                                         lite_recovery_inputs=[companion])
            with self.assertRaisesRegex(ValueError, "entire planned"):
                mosaic.parse_config(settings, self.project.root)
            if failure == "source_read_pending":
                self.assertTrue((self.raw/held).is_file())
            if failure != "download_pending":
                return
            offline = False
            requested.clear()
            before = path.stat().st_mtime_ns
            retry = runner.execute_batch(self.project, self.batch, self.folder, False, stop, lambda _:None)
            self.assertFalse(retry.errors, retry.errors)
            download_row = next(r for r in reversed(retry.stage_results) if r.stage == "download")
            self.assertIn("verified EE sources 0, sources in verified local mosaics 1", download_row.message)
            self.assertEqual(requested, [held])
            self.assertEqual(path.stat().st_mtime_ns, before)
            proofs = [r for r in VerificationStore(self.project.root/"00_logs").artifacts().values() if r["stage"]=="mosaic"]
            self.assertEqual({frozenset(r["sources"]) for r in proofs}, {frozenset([healthy]), frozenset([companion, held])})

    def test_missing_nasa_file_holds_only_its_pass_and_catchup_fetches_only_that_file(self):
        self.exercise("download_pending")

    def test_right_size_wrong_checksum_cannot_enter_any_mosaic_before_recovery(self):
        self.exercise("download_pending", corrupt_download=True)

    def test_checksum_valid_but_unreadable_input_holds_only_its_pass(self):
        self.exercise("source_read_pending")

    def test_incompatible_source_grids_hold_their_pass_and_preserve_extracted_inputs(self):
        self.exercise("mosaic_pending")

    def test_tile_by_tile_missing_original_keeps_independent_pass_and_resumes(self):
        self.tiles = ["UTM35L"]
        self.config["download"]["utm_tiles"] = self.tiles
        self.config["mosaic"]["grouping_mode"] = EXACT
        self.names[1] = name("UTM35L", scene="002F", orbit="555")
        self.bytes = {n:self.orig.read_bytes() for n in self.names}
        self.exercise("download_pending")
