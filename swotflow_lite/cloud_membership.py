"""Verify whole planned mosaic membership before a Lite transfer or ingestion."""
import json
from functools import lru_cache
from pathlib import Path

from swotflow.catalog.history import CatalogHistory
from swotflow.core.metadata import product_identity_key
from swotflow.verification.pipeline import digest, expected_checksum, product_name
from swotflow_lite.grouping import EXACT, PlannedGroups, input_groups, source_group_key


@lru_cache(maxsize=16384)
def acquisition(name):
    return product_identity_key(name) or name


class CloudMembership:
    def __init__(self, worker):
        self.worker = worker
        self.logs = worker.config.mosaic_manifest_csv.parent
        plan = self.logs / "lite_plan.json"
        self.planned = PlannedGroups(json.loads(plan.read_text(encoding="utf-8"))) if plan.exists() else None
        self.scans = {}
        self.owners = {}
        for row in worker.journal.rows(worker.config.destination_parent):
            self.remember(row)

    def remember(self, row):
        for name in row["receipt"]["sources"]:
            self.owners.setdefault(acquisition(name), set()).add(row["asset_id"])

    def check(self, asset, sources, path, proof=None):
        if not sources:
            raise ValueError("Missing source membership for " + asset)
        matches = self.planned.matches(sources) if self.planned is not None else None
        if matches is None:
            # Old date scopes can be outside an update's plan. Their original
            # completed NASA scan and local receipt survive authorized cleanup.
            if proof is None:
                proof = self.worker.store.artifact(Path(path)) or {}
            scan = proof.get("selection_scan_id")
            if not scan or sources != proof.get("sources"):
                raise ValueError("Missing the completed NASA selection for " + asset)
            mode = proof.get("settings", {}).get("grouping_mode", EXACT)
            cache_key = (scan, mode)
            if cache_key not in self.scans:
                snapshot = CatalogHistory(self.logs / "nasa_catalog_history.sqlite3").snapshot(scan)
                if snapshot["status"] != "complete":
                    raise ValueError("Incomplete NASA selection for " + asset)
                candidates = {product_name(c["filename"]): c for c in snapshot["candidates"]}
                selected = {product_name(s["filename"]) for s in snapshot["selections"] if s["selected"]}
                expected = {name: expected_checksum(candidates[name]) for name in selected}
                self.scans[cache_key] = input_groups(expected, mode)
            key = source_group_key(next(iter(sources)), mode)
            matches = self.scans[cache_key].get(key) == sources
        if not matches:
            raise ValueError("Incomplete or changed NASA source group for " + asset + ". Retain the TIFF and review its inputs.")
        for name in sources:
            if self.owners.get(acquisition(name), set()) - {asset}:
                raise ValueError("Another Cloud asset already owns this NASA original: " + name)
        if self.worker._inventory_source_owners.get(digest(sources), set()) - {asset}:
            raise ValueError("Another Earth Engine image already contains this complete source list: " + asset)
