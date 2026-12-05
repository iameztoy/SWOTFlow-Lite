"""Use real source checks, GDAL, stage checkpoints and cleanup with an offline NASA fixture."""
import hashlib
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from swotflow.catalog.history import CatalogHistory, product_record
from swotflow.processing import automation, download, mosaic
from swotflow.verification.pipeline import digest, expected_checksum, VerificationStore
from swotflow_lite import lookahead, partial_batch, project as model, runner
from swotflow_lite.download_recovery import pending_source
from swotflow_lite.grouping import EXACT, HEMISPHERE
from tests.test_download_tool import FakeEarthaccess, FakeGranule
from tests.test_lite_grouping import name

try:
    from osgeo import gdal, osr
except ImportError:
    gdal = None


@unittest.skipIf(gdal is None, "Run with configured GDAL Python")
class PartialBatchTests(unittest.TestCase):
    def setUp(self):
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

    def exercise(self, failure):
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
                    continue
                p = Path(local_path)/record.name
                p.write_bytes(self.bytes[record.name])
                files.append(str(p))
            if offline and held in [g.name for g in granules]:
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
            self.assertEqual(requested, [held])
            self.assertEqual(path.stat().st_mtime_ns, before)
            proofs = [r for r in VerificationStore(self.project.root/"00_logs").artifacts().values() if r["stage"]=="mosaic"]
            self.assertEqual({frozenset(r["sources"]) for r in proofs}, {frozenset([healthy]), frozenset([companion, held])})

    def test_missing_nasa_file_holds_only_its_pass_and_catchup_fetches_only_that_file(self):
        self.exercise("download_pending")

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
