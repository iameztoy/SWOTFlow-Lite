"""Verified downloads must detect missing catalogue inputs and corrupt transfers."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import swotflow.verification.download as integrity
import swotflow.catalog.history as history
import swotflow.processing.download as d
from tests.test_download_tool import FakeGranule, FakePagedEarthaccess, FakeEarthaccess, granule_name


class VerifiedDownloadTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = d.DownloadConfig(output_folder=self.root / "raw", start_date="2026-01-01", end_date="2026-01-31",
            utm_tiles=["UTM30R"], manifest_csv=self.root / "00_logs/download_manifest.csv",
            report_csv=self.root / "00_logs/download_preview.csv", verified_downloads=True)

    def granule(self, counter: str = "01", concept: str = "G1", data: bytes = b"downloaded", **kwargs) -> FakeGranule:
        g = FakeGranule(granule_name(counter=counter, **kwargs), concept_id=concept, size_mb=None)
        g["umm"]["DataGranule"] = {"ArchiveAndDistributionInformation": [{"Name": g.name,
            "SizeInBytes": len(data), "Checksum": {"Algorithm": "MD5", "Value": hashlib.md5(data).hexdigest()}}]}
        return g

    def test_both_catalogues_are_queried_but_alias_downloads_once(self) -> None:
        g = self.granule()
        fake = FakePagedEarthaccess([g])
        result = d.run_download(self.config, fake)
        snap = history.CatalogHistory(history.history_path(self.config.manifest_csv)).snapshot(result.preview.history_scan_id)
        self.assertEqual(snap["scope"]["collections"], ["SWOT_L2_HR_Raster_100m_D", "SWOT_L2_HR_Raster_D"])
        self.assertEqual(len(snap["candidates"]), 2)
        self.assertEqual(fake.downloaded, [g.name])
        self.assertTrue(result.all_complete)

    def test_parent_only_source_is_downloaded_and_lower_version_retained(self) -> None:
        old, new = self.granule(), self.granule("02", "G2")
        fake = FakePagedEarthaccess([])
        queries = [FakePagedEarthaccess([old]).granule_query(), FakePagedEarthaccess([new]).granule_query()]
        with mock.patch.object(fake, "granule_query", side_effect=queries):
            result = d.run_download(self.config, fake)
        self.assertEqual(fake.downloaded, [new.name])
        self.assertEqual(len(result.preview.excluded_granules), 1)

    def test_partial_summary_counts_selected_sources_separately_from_exclusions(self) -> None:
        from swotflow.processing.automation import summarize_download_result

        chosen = [self.granule("02", f"G{i}", scene=f"{i:03d}F") for i in range(1, 472)]
        older = [self.granule("01", f"old{i}", scene=f"{i:03d}F") for i in (1, 2)]
        endpoint = FakePagedEarthaccess(chosen + older)
        self.config.output_folder.mkdir()
        for g in chosen[:19]:
            (self.config.output_folder / g.name).write_bytes(b"downloaded")
        reusable = {g.name for g in chosen[19:415]}
        with mock.patch("swotflow.verification.pipeline.reusable_download_groups", return_value=reusable), \
             mock.patch.object(endpoint, "download", side_effect=RuntimeError("NASA download returned HTTP 502.")):
            result = d.run_download(replace(self.config, batch_size=50), endpoint)
        status, message, code = summarize_download_result(result)
        self.assertEqual((status, code), ("failed", 1))
        self.assertIn("matched 473, selected 471, excluded 2 (older versions 2, outside window 0)", message)
        self.assertIn("downloaded 0, skipped local 19, verified EE sources 396", message)
        self.assertIn("accounted for 415/471 selected, missing 56, failures 56", message)
        self.assertIn("HTTP 502", message)
        self.assertEqual({g.file_name for g in result.missing_granules}, {g.name for g in chosen[415:]})

    def test_incomplete_and_limited_searches_cannot_start_download(self) -> None:
        fake = FakeEarthaccess([self.granule()])
        with self.assertRaisesRegex(ValueError, "accounting"):
            d.run_download(self.config, fake)
        self.assertEqual(fake.downloaded, [])
        with self.assertRaisesRegex(ValueError, "complete catalogue"):
            d.run_download(replace(self.config, max_granules=1), fake)

    def test_partial_502_and_same_size_bad_bytes_retry_only_unverified_file(self) -> None:
        from swotflow.processing import automation as engine
        first, second = self.granule(), self.granule(scene="002F", concept="G2")
        endpoint = FakePagedEarthaccess([first, second])
        config = self.config
        state = engine.ensure_run_state(engine.AutomationConfig(
            self.root, {}, ["UTM30R"], config.start_date, config.end_date, run_id="retry", run_dir=self.root/"run"))
        path = self.root / "cfg.yaml"
        def partial(files, local_path, **_):
            folder = Path(local_path)
            (folder / first.name).write_bytes(b"downloaded")
            (folder / second.name).write_bytes(b"wrongbytes")
            raise RuntimeError("Status code: 502")
        def execute():
            return engine.execute_download_result(state, "UTM30R", path)
        with mock.patch.object(engine, "load_download_config_file", return_value=config), \
             mock.patch.object(d, "import_earthaccess", return_value=endpoint):
            with mock.patch.object(endpoint, "download", side_effect=partial):
                failed = execute()
            self.assertTrue(failed.retry_source_download, failed.message)
            self.assertEqual(failed.unverified_sources, [second.name])
            engine.append_stage_result(state, failed)
            self.assertEqual(engine.load_automation_run_state(state.json_path).stage_results[-1], failed)
            fixed = execute()
        self.assertEqual(fixed.status, "success", fixed.message)
        self.assertEqual(endpoint.download_batches, [[second.name]])
        self.assertEqual((config.output_folder / second.name).read_bytes(), b"downloaded")
        self.assertTrue((config.output_folder / (second.name + ".incomplete")).exists())

    def test_catalogue_dns_outage_holds_the_window_and_recovers_without_partial_mosaics(self):
        import requests
        from swotflow.processing import automation as engine
        from swotflow_lite.download_recovery import batch_attempts, pending_source
        from swotflow_lite.partial_batch import available_groups
        from tests.test_download_tool import FakeGranuleQuery

        one = self.granule()
        endpoint = FakePagedEarthaccess([one])
        first, second = endpoint.granule_query(), endpoint.granule_query()
        state = engine.ensure_run_state(engine.AutomationConfig(
            self.root, {}, ["UTM30R"], self.config.start_date, self.config.end_date,
            run_id="network", run_dir=self.root / "run"))
        state.preflight_ok = True
        batch = {"expected": {one.name: "saved"}, "state": "planned"}
        healthy = {"state": "planned"}
        path = self.root / "cfg.yaml"
        with mock.patch.object(engine, "load_download_config_file", return_value=self.config), \
             mock.patch.object(d, "import_earthaccess", return_value=endpoint), \
             mock.patch.object(FakeGranuleQuery, "cloud_hosted", side_effect=AssertionError("unbounded provider lookup")), \
             mock.patch.object(history.time, "sleep"):
            visits = iter(batch_attempts([batch, healthy]))
            self.assertEqual(next(visits), (1, batch, False))
            with mock.patch.object(endpoint, "granule_query", side_effect=[first, second]), \
                 mock.patch.object(second.session, "get", side_effect=requests.ConnectionError("getaddrinfo failed")) as get:
                failed = engine.execute_download_result(state, "UTM30R", path)
            self.assertEqual(get.call_count, 3)
            self.assertTrue(failed.retry_source_download)
            self.assertEqual(endpoint.downloaded, [])
            engine.append_stage_result(state, failed)
            state = engine.load_automation_run_state(state.json_path)
            batch["state"], batch["detail"] = pending_source(state, batch, False)
            self.assertEqual(batch["state"], "download_pending")
            self.assertEqual(available_groups(batch), {})
            self.assertIn("whole window", batch["detail"])
            self.assertEqual(next(visits), (2, healthy, False))
            self.assertEqual(next(visits), (1, batch, True))
            fixed = engine.execute_download_result(state, "UTM30R", path)
        self.assertEqual(fixed.status, "success", fixed.message)
        self.assertEqual(endpoint.downloaded, [one.name])
        ledger = history.CatalogHistory(history.history_path(self.config.manifest_csv))
        self.assertCountEqual([row["status"] for row in ledger.scans()], ["failed", "complete"])
        self.assertTrue(engine.is_retryable_download_message("NameResolutionError: [Errno 11001] getaddrinfo failed"))

    def test_rejected_nasa_login_is_not_cached(self):
        from types import SimpleNamespace
        endpoint = mock.Mock()
        endpoint.login.side_effect = [SimpleNamespace(authenticated=False), SimpleNamespace(authenticated=True)]
        with mock.patch.object(d, "_AUTHENTICATED", False):
            with self.assertRaisesRegex(RuntimeError, "sign-in did not succeed"):
                d.ensure_authenticated(endpoint)
            self.assertFalse(d.session_authenticated())
            d.ensure_authenticated(endpoint)
            d.ensure_authenticated(endpoint)
            self.assertTrue(d.session_authenticated())
            self.assertEqual(endpoint.login.call_count, 2)

    def test_same_size_corruption_fails_and_retry_quarantines_file(self) -> None:
        g = self.granule(data=b"abcdefghij")
        fake = FakePagedEarthaccess([g])  # writes ten bytes, but wrong content
        result = d.run_download(self.config, fake)
        self.assertFalse(result.all_complete)
        self.assertEqual(result.downloaded_files, [])
        result = d.run_download(self.config, fake)
        self.assertFalse(result.all_complete)
        self.assertTrue((self.config.output_folder / (g.name + ".incomplete")).exists())

    def test_manifest_success_does_not_skip_missing_raw(self) -> None:
        g = self.granule()
        fake = FakePagedEarthaccess([g])
        d.run_download(self.config, fake)
        (self.config.output_folder / g.name).unlink()
        result = d.run_download(self.config, fake)
        self.assertEqual(fake.downloaded, [g.name, g.name])
        self.assertEqual(result.skipped_manifest, [])

    def test_receipts_never_skip_rechecking_changed_file(self) -> None:
        g = d.normalize_granule(self.granule())
        path = self.root / g.file_name
        path.write_bytes(b"downloaded")
        logs = self.root / "logs"
        self.assertTrue(integrity.verified_file(path, g, logs))
        self.assertTrue(integrity.verified_file(path, g, logs))
        path.write_bytes(b"wrongbytes")
        self.assertFalse(integrity.verified_file(path, g, logs))

    def test_reused_config_rechecks_raw_file_on_each_run(self) -> None:
        import os
        g = self.granule()
        fake = FakePagedEarthaccess([g])
        d.run_download(self.config, fake)
        path = self.config.output_folder / g.name
        stat = path.stat()
        path.write_bytes(b"wrongbytes")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        result = d.run_download(self.config, fake)
        self.assertTrue(result.all_complete)
        self.assertEqual(fake.downloaded, [g.name, g.name])
        self.assertEqual(path.read_bytes(), b"downloaded")

    def test_missing_checksum_stops_before_login(self) -> None:
        g = self.granule()
        del g["umm"]["DataGranule"]
        fake = FakePagedEarthaccess([g])
        with self.assertRaisesRegex(ValueError, "verification metadata"):
            d.run_download(self.config, fake)
        self.assertEqual(fake.login_calls, 0)

    def test_conflicting_alias_checksums_stop_before_transfer(self) -> None:
        fake = FakePagedEarthaccess([])
        queries = [FakePagedEarthaccess([self.granule()]).granule_query(),
                   FakePagedEarthaccess([self.granule(concept="G2", data=b"different!")]).granule_query()]
        with mock.patch.object(fake, "granule_query", side_effect=queries):
            with self.assertRaisesRegex(ValueError, "aliases disagree"):
                d.run_download(self.config, fake)
        self.assertEqual(fake.downloaded, [])

    def test_reset_project_blocks_download_before_search(self) -> None:
        self.config.manifest_csv.parent.mkdir(parents=True)
        (self.config.manifest_csv.parent / "collection_reset.json").write_text("{}", encoding="utf-8")
        with mock.patch.object(d, "build_download_preview") as search:
            with self.assertRaisesRegex(ValueError, "marked for reset"):
                d.run_download(self.config)
        search.assert_not_called()

    def test_nested_run_logs_cannot_bypass_project_reset(self) -> None:
        (self.root / "project.yaml").write_text("{}", encoding="utf-8")
        self.config.manifest_csv.parent.mkdir(parents=True)
        (self.config.manifest_csv.parent / "collection_reset.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "marked for reset"):
            integrity.assert_project_not_reset(self.root / "00_logs" / "runs" / "old-run")
