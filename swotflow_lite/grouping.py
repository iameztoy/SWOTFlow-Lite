"""Native grouping contracts shared by planning, execution and Statistics."""
from __future__ import annotations

from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from swotflow.core.metadata import parse_swot_l2_hr_raster_metadata
from swotflow.processing.mosaic import utm_zone_hemisphere_token, MosaicConfig, expected_mosaic_groups, group_key

EXACT = "utm_zone"
HEMISPHERE = "utm_zone_hemisphere"
WINDOWS = {
    "Adaptive (existing size limits)": "adaptive",
    "Half-month (1–15 / 16–end)": "half_month",
    "Calendar month": "month",
    "Calendar half-year (Jan–Jun / Jul–Dec)": "half_year",
    "Calendar year": "year",
}
LABELS = {
    "Tile by tile (default)": EXACT,
    "Original projection / group UTM latitude bands by hemisphere": HEMISPHERE,
}


def source_tile(filename: str) -> str:
    """Return the original latitude-band tile, never an output-grid guess."""
    parsed = parse_swot_l2_hr_raster_metadata(filename)
    if not parsed:
        raise ValueError("Unrecognised SWOT source filename: " + filename)
    return parsed.fields["coordinate_system"]


def scope_groups(config: dict) -> dict[str, list[str]]:
    """Partition selected tiles; keep each zone together in first-selection order."""
    grouped = config["mosaic"].get("grouping_mode", EXACT) == HEMISPHERE
    result: dict[str, list[str]] = OrderedDict()
    for tile in config["download"]["utm_tiles"]:
        token = utm_zone_hemisphere_token(tile) if grouped else tile
        if tile not in result.setdefault(token, []):
            result[token].append(tile)
    if grouped:
        # Finish both selected hemispheres of a zone before a different zone.
        # Preserve the first selected zone/hemisphere order, not alphabetical order.
        zones = list(dict.fromkeys(token[:-1] for token in result))
        result = OrderedDict((token, result[token]) for zone in zones
                             for token in result if token[:-1] == zone)
    return result


def batch_tiles(batch: dict) -> list[str]:
    """Read new multi-band batches and existing exact-tile checkpoints."""
    return batch.get("tiles", [batch["tile"]])


def tile_inputs(batch: dict, tile: str) -> dict:
    """Attribute a shared mosaic's expected sources to their actual input tile."""
    if tile not in batch_tiles(batch):
        return {}
    if "tiles" not in batch:
        return batch["expected"]
    return {name: proof for name, proof in batch["expected"].items() if source_tile(name) == tile}


def input_groups(expected: dict, mode: str = HEMISPHERE) -> dict:
    """Partition exact original checksums using the actual mosaic engine's key."""
    config = MosaicConfig(Path('.'), Path('.'), grouping_mode=mode)
    return expected_mosaic_groups(expected, config)


def configure_batch_execution(config: dict, batch: dict, folder: Path) -> None:
    """Pin the selected originals and pass scheduling options to local workers."""
    from swotflow.verification.pipeline import digest
    from swotflow_lite.unattended import retry_probe
    settings = config.setdefault("automation", {})
    settings["lite_retry_probe"] = retry_probe.get()
    fingerprint = digest(batch["expected"])
    settings["lite_expected_sources_sha256"] = fingerprint
    settings["lite_batch_id"] = batch["id"]
    settings["lite_stream_groups"] = (config.get("lite", {}).get("process_verified_groups", True)
                                      and batch.get("groups", 0) > 1)
    prior_work = any((folder.parent / mode / "automation_run.json").is_file()
                     for mode in (folder.name, "prepare", "automatic"))
    if (settings["lite_stream_groups"] and prior_work) or batch.get("local_holds") or batch.get("unverified_sources"):
        settings["lite_reuse_complete_mosaics"] = fingerprint


def protect_started_groups(old: dict, batches: list[dict]) -> None:
    """Refuse implicit replacement when an added band changes an existing mosaic."""
    protected = {}
    for batch in old.get("batches", []):
        if batch.get("state", "pending") != "pending" or batch.get("run_dir"):
            protected.update(input_groups(batch["expected"]))
    wanted = input_groups({n:p for batch in batches for n,p in batch["expected"].items()})
    for key in protected.keys() & wanted.keys():
        if protected[key] != wanted[key]:
            raise ValueError(f"Already-started mosaic membership changed: {key.coordinate_system}, {key.start_date}, pass {key.pass_id}. "
                             "Keep its original source scope or use a separate project/collection for a reviewed replacement. "
                             "Existing mosaics and plan were not replaced.")


@lru_cache(maxsize=16384)
def source_group_key(name, mode):
    parsed = parse_swot_l2_hr_raster_metadata(name)
    if not parsed:
        raise ValueError("Unrecognised original: " + name)
    return group_key(parsed, MosaicConfig(Path("."), Path("."), grouping_mode=mode))


class PlannedGroups:
    """Index whole mosaic memberships once per saved catalogue decision."""

    def __init__(self, plan):
        self.by_key = {}
        self.by_name = {}
        self._acquisitions: dict[str, str] = {}
        self.mode = EXACT
        self.scope = plan.get("scope", {})
        self.tiles = set(self.scope.get("tiles", []))
        for batch in plan.get("batches", []):
            self.mode = batch.get("grouping_mode", EXACT)
            for key, sources in input_groups(batch["expected"], self.mode).items():
                complete = self.by_key.setdefault(key, {})
                complete.update(sources)
                for name in sources:
                    self.by_name[name] = complete

    def acquisition(self, name: str) -> str:
        """Reuse only the filename parser's result for this catalogue's originals.

        An exact filename includes the product version. Different versions must
        still be parsed separately and checked for conflicting ownership. Never
        cache receipt contents, asset status or a verification decision here.
        """
        if name in self._acquisitions:
            return self._acquisitions[name]
        from swotflow.core.metadata import product_identity_key
        key = product_identity_key(name) or name
        if name in self.by_name:
            self._acquisitions[name] = key
        return key

    def matches(self, sources):
        """Return None outside the current plan, including historical date updates."""
        if not sources:
            return False
        first = next(iter(sources))
        expected = self.by_name.get(first)
        if expected is None:
            key = source_group_key(first, self.mode)
            expected = self.by_key.get(key)
            if expected is None:
                if (self.scope.get("start", "9999").replace("-", "") <= key.start_date <=
                        self.scope.get("end", "").replace("-", "")
                        and source_tile(first) in self.tiles):
                    return False
                return False if any(name in self.by_name for name in sources) else None
        return expected == sources


def project_groups(project, plan):
    """Execution checkpoints change frequently; the catalogue decision stays fixed."""
    generation = plan.get("planned_at")
    previous = getattr(project, "_lite_catalogue_groups", None)
    if generation and previous and previous[0] == generation:
        return previous[1]
    groups = PlannedGroups(plan)
    if generation:
        project._lite_catalogue_groups = (generation, groups)
    return groups
