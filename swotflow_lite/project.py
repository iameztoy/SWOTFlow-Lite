"""Independent Lite projects, durable JSON and conservative storage settings."""
from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
from typing import Any

import yaml
from swotflow.paths import APP_ROOT
from swotflow.project.checkpoint import checkpoint_text
from swotflow.project.model import create_project, load_project, save_project, SWOTFlowProject
from swotflow.processing.download import normalize_utm_tiles, validate_date_text
from swotflow.earthengine.cloud.config import CloudConfig

LITE_DEFAULTS = {"schema_version": 1, "batch_mosaics": 50, "batch_source_gib": 2.0,
                 "max_prepared_gib": 20.0, "min_free_gib": 10.0, "zone_batch_window": "adaptive",
                 "mode": "prepare", "start_after_plan": False, "cleanup_intermediates": True, "cleanup_mosaics": True,
                 "overlap_ee_ingestion": False, "prepare_one_ahead": False, "max_pending_batches": 2,
                 "recover_staging": True, "process_verified_groups": True, "download_during_cleanup": False,
                 "prepare_during_cleanup": False, "adaptive_downloads": False, "retry_groups": False,
                 "unattended_recovery": False}


def cleanup_overlap_enabled(config: dict) -> bool:
    from swotflow_lite.grouping import HEMISPHERE
    lite = config.get("lite", {})
    return bool(lite.get("mode") == "automatic" and lite.get("prepare_one_ahead")
                and lite.get("download_during_cleanup") and lite.get("process_verified_groups", True)
                and lite.get("cleanup_intermediates") and config["mosaic"].get("grouping_mode") == HEMISPHERE)


@contextmanager
def lite_lock(root: Path):
    """Exclude a second Lite controller; the OS releases the lock after a crash."""
    from swotflow.project.lock import _operation_lock
    from swotflow_lite.handoff import assert_writable
    with _operation_lock(root/"00_logs/.lite.lock", "Another Lite operation is using this project."):
        assert_writable(root)
        yield


def write_json(path: Path, payload: Any) -> None:
    """Atomically replace a checkpoint; partial writes cannot hide prior progress."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint_text(path) as stream:
        if path.name == "lite_plan.json":
            # The full selection can span hundreds of thousands of files.
            # Keep deterministic key ordering and one atomic checkpoint.
            stream.write(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        else:
            json.dump(payload, stream, indent=2, sort_keys=True)


def defaults_path() -> Path:
    """Return the Lite-only, nonsecret personal settings location."""
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()/".config") / "SWOTFlowLite" / "defaults.json"


def create(root: Path, name: str) -> SWOTFlowProject:
    """Create an independent project with native grids and fresh history."""
    from swotflow_lite.update_boot import installation_root, update_store
    install = installation_root()
    if os.name != "nt":
        # macOS aliases /var and /private/var. Save the same physical root that
        # the relocation guard checks when opening this project again.
        root = root.resolve()
    if any(root.resolve().is_relative_to(path.resolve())
           for path in (APP_ROOT, install, update_store(install))):
        raise ValueError("Choose a data folder outside the application checkout.")
    base = yaml.safe_load((APP_ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    staging_default = base["cloud_upload"]["staging_limit_gib"]
    personal = json.loads(defaults_path().read_text(encoding="utf-8")) if defaults_path().exists() else {}
    base.update({k: deepcopy(v) for k, v in personal.items() if k in {"cloud_upload", "destination_parent", "gdal"}})
    if os.name != "nt" and "gdal" not in personal:
        from swotflow.core.gdal import DEFAULT_GDAL_PYTHON
        base.setdefault("gdal", {})["python"] = str(install / DEFAULT_GDAL_PYTHON)
    base.setdefault("upload", {}).update(backend="gcs", completion_mode="wait_for_ee", max_active_ingestions=2,
        pyramiding_policy={"default": "SAMPLE", "per_band": {}})
    base.setdefault("execution", {}).update(dry_run=False, require_confirmation=False)
    project = create_project(root, name, base)
    project.config["lite"] = deepcopy(LITE_DEFAULTS)
    project.config["mosaic"]["compression"] = "zstd"
    project.config["upload"].update(base["upload"])
    cloud = project.config.setdefault("cloud_upload", {})
    cloud["auth_mode"] = "browser"
    cloud.setdefault("concurrent_uploads", 2)
    cloud.setdefault("staging_limit_gib", staging_default)
    project.config["automation"].update(include_upload=False, process_by_year=True)
    save_project(project)
    return project


def open_project(root: Path) -> SWOTFlowProject:
    """Open Lite projects only; never silently migrate a working GeeUp project."""
    from swotflow_lite.handoff import PARKED, settings_lock
    from swotflow.project.relocation import RelocationRequired
    root = Path(root)
    if root.name == "project.yaml":
        root = root.parent
    if not (root / "project.yaml").is_file():
        raise ValueError("Select an existing Lite project.yaml.")
    try:
        with settings_lock(root):
            project = load_project(root, read_only=(root / PARKED).exists())
    except RelocationRequired as exc:
        raise ValueError("This project needs relocation. Use Project → Export for another computer on the "
                         "original and Import project checkpoint on the receiving computer.") from exc
    if project.config.get("lite", {}).get("schema_version") != 1:
        raise ValueError("Choose a SWOTFlow Lite project. Existing GeeUp projects remain separate; create a new Lite project.")
    # Resolve historical credential choices in memory; opening never rewrites project history.
    project.config.setdefault("cloud_upload", {})["auth_mode"] = "browser"
    return project


def validate(config: dict, *, cloud: bool = False) -> None:
    """Validate scope and storage controls before allocating work."""
    download = config["download"]
    first = validate_date_text(download.get("start_date", ""), "Start date")
    last = validate_date_text(download.get("end_date", ""), "End date")
    if first > last or not normalize_utm_tiles(download.get("utm_tiles", [])):
        raise ValueError("Select UTM tiles and an increasing date range.")
    validate_options(config)
    if not Path(config["gdal"]["python"]).is_file():
        raise ValueError("Select the Python executable in your GDAL environment.")
    if cloud:
        CloudConfig.from_dict(config["cloud_upload"]).validate()
        if not config.get("destination_parent", "").startswith("projects/"):
            raise ValueError("Enter the full Earth Engine ImageCollection ID.")


def validate_options(config: dict) -> None:
    """Validate reusable processing options without touching any local or remote paths."""
    settings = config["lite"]
    for key in ("adaptive_downloads", "retry_groups", "unattended_recovery"):
        if type(settings.get(key, False)) is not bool:
            raise ValueError(f"{key} must be enabled or disabled.")
    if type(settings.get("overlap_ee_ingestion", False)) is not bool:
        raise ValueError("Prepare next batch must be enabled or disabled.")
    if type(settings.get("prepare_one_ahead", False)) is not bool:
        raise ValueError("Local batch lookahead must be enabled or disabled.")
    if type(settings.get("download_during_cleanup", False)) is not bool:
        raise ValueError("Downloading during cleanup must be enabled or disabled.")
    if type(settings.get("prepare_during_cleanup", False)) is not bool:
        raise ValueError("Preparing mosaics during cleanup must be enabled or disabled.")
    if type(settings.get("process_verified_groups", True)) is not bool:
        raise ValueError("Processing verified groups during NASA downloads must be enabled or disabled.")
    if type(settings.get("recover_staging", True)) is not bool:
        raise ValueError("Interrupted staging cleanup must be enabled or disabled.")
    pending = settings.get("max_pending_batches", 2)
    if type(pending) is not int or not 1 <= pending <= 8:
        raise ValueError("Maximum unfinished ingestion batches must be between 1 and 8.")
    for section, key in (("download", "threads"), ("download", "batch_size"), ("extract", "workers"), ("mosaic", "workers")):
        value = config.get(section, {}).get(key, 1)
        if type(value) is not int or value < 1:
            raise ValueError(f"{section}.{key} must be a positive integer.")
    if type(settings["batch_mosaics"]) is not int or not 1 <= settings["batch_mosaics"] <= 500:
        raise ValueError("Batch target must be between 1 and 500 complete mosaics.")
    for key in ("batch_source_gib", "max_prepared_gib", "min_free_gib"):
        if not math.isfinite(float(settings[key])) or float(settings[key]) <= 0:
            raise ValueError(key + " must be a positive, finite GiB value.")
    from swotflow.processing.encoding import normalize_compression
    normalize_compression(config["mosaic"].get("compression"))
    from swotflow_lite.grouping import WINDOWS
    if settings.get("zone_batch_window", "adaptive") not in WINDOWS.values():
        raise ValueError("Select a supported zone processing window.")
    if settings["mode"] not in {"prepare", "automatic"}:
        raise ValueError("Select Prepare locally or Fully automatic.")
    if config["extract"].get("target_crs_mode") != "original" or config["mosaic"].get("grouping_mode") not in {"utm_zone", "utm_zone_hemisphere"}:
        raise ValueError("Lite supports original 100 m grids: exact tiles or UTM zone/hemisphere groups.")
