"""Tile-by-tile unattended workflow orchestration for SWOTFlow projects."""

from __future__ import annotations

from swotflow.paths import APP_ROOT, script_command

import csv
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Sequence

import yaml

from swotflow.core.gdal import build_gdal_runtime_env
from swotflow.core.power import keep_system_awake, windows_automation_reboot_warnings
from swotflow.project.checkpoint import checkpoint_text
from swotflow.project.database import read_project_rows
from swotflow.project.lock import automation_lock
from swotflow.project.insights import (
    CleanupCandidate,
    build_update_coverage_tile_rows,
    collect_project_insights,
    delete_cleanup_candidates,
    format_bytes,
    plan_cleanup_candidates,
)
from swotflow.project.updates import record_update_preview
from swotflow.project.updates import preview_rows as update_preview_rows
from swotflow.project.updates import expected_rows as read_update_expected_rows
from swotflow.project.updates import update_campaign_id
from swotflow.processing.download import (
    apply_product_version_filter,
    DEFAULT_CMR_REQUEST_TIMEOUT_SECONDS,
    DownloadConfig,
    DownloadGranule,
    DownloadPreview,
    DownloadResult,
    build_download_query,
    build_download_preview,
    existing_download_path,
    load_config_file as load_download_config_file,
    manifest_has_downloaded,
    normalize_utm_tiles,
    read_download_manifest,
    run_download,
)
from swotflow.core.metadata import parse_swot_l2_hr_raster_metadata
from swotflow.core.sidecars import geotiff_scope_path


PROJECT_ROOT = APP_ROOT
DOWNLOAD_SCRIPT = PROJECT_ROOT / "swotflow/processing/download.py"
DUPLICATE_SCRIPT = PROJECT_ROOT / "swotflow/processing/duplicates.py"
EXTRACT_SCRIPT = PROJECT_ROOT / "swotflow/processing/extract.py"
MOSAIC_SCRIPT = PROJECT_ROOT / "swotflow/processing/mosaic.py"
UPLOAD_SCRIPT = PROJECT_ROOT / "swotflow/earthengine/uploader.py"
AUTOMATION_RUN_COLUMNS = [
    "run_id",
    "tile",
    "stage",
    "status",
    "start_time",
    "end_time",
    "return_code",
    "message",
    "config_path",
    "log_path",
    "deleted_files",
    "deleted_bytes",
    "cleanup_policy",
    "cleanup_rule_version",
    "period_start",
    "period_end",
]
RETRYABLE_DOWNLOAD_FAILURE_MARKERS = (
    "cmr search failed",
    "cmr request failed",
    "read timed out",
    "internal error",
    "temporarily unavailable",
)
RETRYABLE_UPLOAD_STATUSES = {
    "SUBMITTED",
    "SUBMITTED_PENDING_VERIFICATION",
    "UNKNOWN_AFTER_CLICK",
    "ERROR",
    "FAILED",
    "PLANNED_UPLOAD",
}


def is_retryable_download_message(message: str) -> bool:
    """Return True when a download/search message looks like a transient remote failure."""
    text = str(message or "").lower()
    if re.search(r"\b(?:401|403)\b", text) and re.search(r"unauthori[sz]ed|forbidden|http|status code", text):
        return False
    return any(marker in text for marker in RETRYABLE_DOWNLOAD_FAILURE_MARKERS) or source_transfer_error(text)


def source_transfer_error(message: str) -> bool:
    """Recognize remote transfer errors without treating filenames or local I/O errors as HTTP status."""
    text = str(message).lower()
    if any(cause in text for cause in ("nasa sign-in required", "nasa data access still requires sign-in",
                                       "nasa denied access to source data")):
        return True
    return bool(re.search(r"\b(?:http(?: error)?|status(?: code)?)\s*[:=]?\s*(?:404|408|410|429|5\d\d)\b"
                          r"|\b(?:404|408|410|429|5\d\d)\s+(?:client|server) error\b", text)
                or any(s in text for s in ("bad gateway", "gateway timeout", "read timed out",
                                            "connection reset", "connection aborted", "connection timed out",
                                            "connection refused", "connection broken", "read operation timed out",
                                            "temporary failure in name resolution", "name resolution error",
                                            "nameresolutionerror", "getaddrinfo failed",
                                            "connect timeout", "temporarily unavailable",
                                            "incompleteread", "remote end closed connection")))


AUTOMATION_STAGES = [
    "download",
    "duplicates",
    "extract",
    "raw_cleanup",
    "mosaic",
    "extracted_cleanup",
    "upload",
    "ee_sync",
    "mosaic_cleanup",
]


ProgressCallback = Callable[[str, str, str, str], None]


@dataclass
class AutomationConfig:
    """Settings for one unattended automation run."""

    project_root: Path
    base_config: Dict[str, Any]
    utm_tiles: list[str]
    start_date: str
    end_date: str
    include_upload: bool = False
    cleanup_enabled: bool = True
    min_free_space_gb: float = 50.0
    continue_on_tile_failure: bool = True
    deferred_download_retry_passes: int = 1
    prevent_system_sleep: bool = True
    prevent_display_sleep: bool = False
    run_id: str = ""
    run_dir: Optional[Path] = None
    refresh_cmr: bool = False
    process_by_year: bool = False


@dataclass
class AutomationTilePlan:
    """Preflight classification for one requested UTM tile."""

    tile: str
    classification: str
    message: str
    matched_granules: int = 0
    selected_granules: int = 0
    pending_downloads: int = 0
    estimated_mosaic_groups: int = 0
    recorded_mosaic_groups: int = 0
    pending_mosaic_groups: int = 0
    excluded_older_versions: int = 0
    downloaded: int = 0
    extracted: int = 0
    mosaic_sources: int = 0
    submitted: int = 0
    uploaded: int = 0
    missing_upload: int = 0


@dataclass
class AutomationStageResult:
    """One executed or skipped automation stage."""

    run_id: str
    tile: str
    stage: str
    status: str
    start_time: str = ""
    end_time: str = ""
    return_code: int = 0
    message: str = ""
    config_path: str = ""
    log_path: str = ""
    deleted_files: int = 0
    deleted_bytes: int = 0
    period_start: str = ""
    period_end: str = ""
    cleanup_policy: str = ""
    cleanup_rule_version: int = 0
    retry_source_download: bool = False
    nasa_issue: str = ""
    nasa_retry_after: float = 0
    unverified_sources: list[str] = field(default_factory=list)
    unreadable_sources: list[str] = field(default_factory=list)
    failed_mosaic_sources: list[str] = field(default_factory=list)


@dataclass
class AutomationRunState:
    """Complete preflight/run state written to JSON and CSV."""

    run_id: str
    run_dir: Path
    config: AutomationConfig
    tile_plans: list[AutomationTilePlan] = field(default_factory=list)
    stage_results: list[AutomationStageResult] = field(default_factory=list)
    preflight_ok: bool = False
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    stopped: bool = False
    unresolved_upload_count: int = 0
    unresolved_upload_tiles: list[str] = field(default_factory=list)
    year_batches: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str = ""
    deferred_uploads: list[dict[str, Any]] = field(default_factory=list)
    # Only the current controller can consume these. Crash recovery always uses
    # the persisted NASA, extraction, mosaic and EE evidence instead.
    prepared_stages: dict[tuple[Path, str], AutomationStageResult] = field(default_factory=dict, repr=False)
    intermediate_cleanup_deferred: bool = field(default=False, repr=False)

    @property
    def csv_path(self) -> Path:
        return self.run_dir / "automation_run.csv"

    @property
    def json_path(self) -> Path:
        return self.run_dir / "automation_run.json"


def now_text() -> str:
    """Return a seconds-resolution timestamp."""
    return datetime.now().replace(microsecond=0).isoformat()


def run_id_text() -> str:
    """Return a filesystem-safe automation run id."""
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def automation_runs_root(base_config: Mapping[str, Any], project_root: Path) -> Path:
    """Return the folder that stores automation run artifacts."""
    processing = base_config.get("processing", {})
    logs = ""
    if isinstance(processing, Mapping):
        logs = str(processing.get("logs", "") or "")
    return Path(logs or project_root / "00_logs") / "automation_runs"


def ensure_run_state(config: AutomationConfig) -> AutomationRunState:
    """Create run id/folders and return an empty run state."""
    if not config.run_id:
        config.run_id = run_id_text()
    if config.run_dir is None:
        config.run_dir = automation_runs_root(config.base_config, config.project_root) / config.run_id
    config.run_dir.mkdir(parents=True, exist_ok=True)
    return AutomationRunState(
        run_id=config.run_id,
        run_dir=config.run_dir,
        config=config,
    )


def normalize_automation_config(config: AutomationConfig) -> AutomationConfig:
    """Return a validated copy of automation settings."""
    from swotflow.verification.retention import mosaic_cleanup_policy, mosaic_cleanup_enabled
    mosaic_cleanup_policy(config.base_config)
    mosaic_cleanup_enabled(config.base_config, legacy_enabled=config.cleanup_enabled)
    normalized = AutomationConfig(
        project_root=Path(config.project_root),
        base_config=deepcopy(config.base_config),
        utm_tiles=normalize_utm_tiles(config.utm_tiles),
        start_date=str(config.start_date or "").strip(),
        end_date=str(config.end_date or "").strip(),
        include_upload=bool(config.include_upload),
        cleanup_enabled=bool(config.cleanup_enabled),
        min_free_space_gb=float(config.min_free_space_gb),
        continue_on_tile_failure=bool(config.continue_on_tile_failure),
        deferred_download_retry_passes=max(0, int(config.deferred_download_retry_passes)),
        prevent_system_sleep=bool(config.prevent_system_sleep),
        prevent_display_sleep=bool(config.prevent_display_sleep),
        run_id=config.run_id,
        run_dir=Path(config.run_dir) if config.run_dir is not None else None,
        refresh_cmr=config.refresh_cmr,
        process_by_year=bool(config.process_by_year),
    )
    if not normalized.project_root:
        raise ValueError("Automation requires an open project root.")
    if not normalized.utm_tiles:
        raise ValueError("Automation requires at least one UTM tile.")
    if not normalized.start_date or not normalized.end_date:
        raise ValueError("Automation requires a start date and end date.")
    if normalized.process_by_year:
        automation_periods(normalized)
        for section, key in (("download", "max_granules"), ("extract", "limit_files")):
            if normalized.base_config.get(section, {}).get(key) not in (None, ""):
                raise ValueError(f"Yearly Automation requires complete inputs: clear {section}.{key} first.")
        for section in ("processing", "download"):
            normalized.base_config.setdefault(section, {}).update(
                acquisition_start_date=normalized.start_date,
                acquisition_end_date=normalized.end_date,
            )
        normalized.base_config["download"].update(start_date=normalized.start_date,
                                                   end_date=normalized.end_date, utm_tiles=normalized.utm_tiles)
    return normalized


def automation_periods(config: AutomationConfig) -> list[tuple[str, str]]:
    """Return inclusive calendar windows; off preserves the single original scope."""
    if not config.process_by_year:
        return [(config.start_date, config.end_date)]
    start, end = date.fromisoformat(config.start_date), date.fromisoformat(config.end_date)
    if end < start:
        raise ValueError("Automation start date cannot be after its end date.")
    return [(max(start, date(year, 1, 1)).isoformat(),
             min(end, date(year, 12, 31)).isoformat()) for year in range(start.year, end.year + 1)]


def project_manifest_path(config: Mapping[str, Any], section: str, key: str) -> Path:
    """Return a configured project manifest/report path."""
    data = config.get(section, {})
    if not isinstance(data, Mapping):
        return Path("")
    return Path(str(data.get(key, "") or ""))


def tile_run_dir(state: AutomationRunState, tile: str) -> Path:
    """Return the artifact folder for one tile inside an automation run."""
    path = state.run_dir / tile
    path.mkdir(parents=True, exist_ok=True)
    return path


def build_tile_config_dict(
    base_config: Mapping[str, Any],
    tile: str,
    run_dir: Path,
    *,
    start_date: str,
    end_date: str,
    include_upload: bool,
) -> Dict[str, Any]:
    """Return a temporary config scoped to one tile and one automation run."""
    config = deepcopy(dict(base_config))
    tile_dir = run_dir / tile
    tile_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = tile_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    chrome = dict(config.get("chrome", {}))
    user_data_dir = str(chrome.get("user_data_dir", "") or "").strip()
    if user_data_dir:
        profile_path = Path(user_data_dir)
        if not profile_path.is_absolute():
            chrome["user_data_dir"] = str((PROJECT_ROOT / profile_path).resolve())
        config["chrome"] = chrome

    processing = dict(config.get("processing", {}))
    project_logs = Path(str(processing.get("logs", "") or run_dir.parent))
    project_raw = Path(str(processing.get("raw_downloads", "") or ""))
    project_extract = Path(str(processing.get("extracted_geotiffs", "") or ""))
    project_mosaic = Path(str(processing.get("mosaics", "") or ""))

    download = dict(config.get("download", {}))
    download.update(
        {
            "start_date": start_date,
            "end_date": end_date,
            "utm_tiles": [tile],
            "output_folder": str(project_raw),
            "report_csv": str(tile_dir / "download_preview.csv"),
            "manifest_csv": str(download.get("manifest_csv") or project_logs / "download_manifest.csv"),
            "skip_existing": True,
            "skip_manifest_existing": True,
        }
    )
    download.setdefault("search_request_timeout_seconds", DEFAULT_CMR_REQUEST_TIMEOUT_SECONDS)
    config["download"] = download

    duplicates = dict(config.get("duplicates", {}))
    duplicates.update(
        {
            "input_folder": str(project_raw),
            "log_folder": str(logs_dir),
            "utm_tiles": [tile],
        }
    )
    config["duplicates"] = duplicates

    extract = dict(config.get("extract", {}))
    extract.update(
        {
            "input_folder": str(project_raw),
            "output_folder": str(project_extract),
            "target_crs_mode": "original",
            "manifest_csv": str(extract.get("manifest_csv") or project_logs / "extract_manifest.csv"),
            "errors_csv": str(tile_dir / "extract_errors.csv"),
            "skip_existing": True,
            "skip_manifest_existing": True,
            "utm_tiles": [tile],
        }
    )
    config["extract"] = extract

    mosaic = dict(config.get("mosaic", {}))
    mosaic.update(
        {
            "input_folder": str(project_extract),
            "output_folder": str(project_mosaic),
            "grouping_mode": "utm_zone",
            "target_crs_label": "",
            "report_csv": str(tile_dir / "mosaic_report.csv"),
            "manifest_csv": str(mosaic.get("manifest_csv") or project_logs / "mosaic_manifest.csv"),
            "mixed_crid_report_csv": str(tile_dir / "mixed_crid_mosaics.csv"),
            "skip_manifest_existing": True,
            "utm_tiles": [tile],
        }
    )
    config["mosaic"] = mosaic

    upload = dict(config.get("upload", {}))
    upload.update(
        {
            "scope": "selected_utm",
            "utm_tiles": [tile],
            "ee_sync_before_upload": True,
        }
    )
    config["upload"] = upload

    execution = dict(config.get("execution", {}))
    execution.update(
        {
            "dry_run": False,
            "resume": True,
            "require_confirmation": False,
        }
    )
    config["execution"] = execution

    artifacts = dict(config.get("artifacts", {}))
    artifacts.update(
        {
            "logs_dir": str(project_logs),
            "artifacts_dir": str(project_logs / "upload_artifacts"),
            "report_csv": str(artifacts.get("report_csv") or project_logs / "upload_report.csv"),
            "ee_asset_inventory_csv": str(
                artifacts.get("ee_asset_inventory_csv") or project_logs / "ee_asset_inventory.csv"
            ),
        }
    )
    config["artifacts"] = artifacts
    config["input_folder"] = str(project_mosaic)
    config.setdefault("automation", {})
    config["automation"].update({"include_upload": include_upload, "tile": tile})
    return config


def upload_report_path(base_config: Mapping[str, Any]) -> Path:
    """Return the project upload report path from configuration."""
    artifacts = base_config.get("artifacts", {})
    if isinstance(artifacts, Mapping):
        configured = str(artifacts.get("report_csv", "") or "").strip()
        if configured:
            return Path(configured)
    processing = base_config.get("processing", {})
    logs = str(processing.get("logs", "") or "") if isinstance(processing, Mapping) else ""
    return Path(logs) / "upload_report.csv"


def upload_row_tiles(row: Mapping[str, Any]) -> list[str]:
    """Return normalized source tiles recorded for one upload row."""
    value = row.get("source_utm_tiles", "")
    raw_tiles: Any = value
    if isinstance(value, str) and value.strip():
        try:
            raw_tiles = json.loads(value)
        except json.JSONDecodeError:
            raw_tiles = value
    try:
        tiles = normalize_utm_tiles(raw_tiles)
    except ValueError:
        tiles = []
    if tiles:
        return tiles
    metadata = parse_swot_l2_hr_raster_metadata(
        str(row.get("local_file", "") or row.get("asset_id", ""))
    )
    if metadata is None:
        return []
    try:
        return normalize_utm_tiles([metadata.fields.get("coordinate_system", "")])
    except ValueError:
        return []


def retryable_upload_candidates(
    base_config: Mapping[str, Any],
    selected_tiles: Iterable[str],
    *, statuses: Iterable[str] | None = None,
) -> list[Path]:
    """Return scoped unresolved mosaics; the uploader still reconciles before retry."""
    allowed = RETRYABLE_UPLOAD_STATUSES if statuses is None else set(statuses)
    wanted = set(normalize_utm_tiles(list(selected_tiles)))
    from swotflow.core.temporal import acquisition_window, within_acquisition_window
    start, end = acquisition_window(base_config)
    candidates: list[Path] = []
    for row in read_project_rows(upload_report_path(base_config), "upload_report"):
        status = str(row.get("final_status", "") or "").strip().upper()
        if status not in allowed:
            continue
        local_file = Path(str(row.get("local_file", "") or ""))
        if not local_file.is_file() or local_file.suffix.lower() not in {".tif", ".tiff"}:
            continue
        if not within_acquisition_window(local_file, start, end):
            continue
        if wanted and not (wanted & set(upload_row_tiles(row))):
            continue
        candidates.append(local_file)
    return sorted(set(candidates))


def build_upload_repair_config(
    base_config: Mapping[str, Any],
    selected_tiles: Iterable[str],
) -> Dict[str, Any]:
    """Return a global upload-only repair config for unresolved automation mosaics."""
    config = deepcopy(dict(base_config))
    tiles = normalize_utm_tiles(list(selected_tiles))
    processing = config.get("processing", {})
    mosaics = str(processing.get("mosaics", "") or "") if isinstance(processing, Mapping) else ""
    config["input_folder"] = mosaics
    upload = dict(config.get("upload", {}))
    upload.update(
        {
            "scope": "selected_utm",
            "utm_tiles": tiles,
            "ee_sync_before_upload": True,
        }
    )
    config["upload"] = upload
    execution = dict(config.get("execution", {}))
    execution.update({"dry_run": False, "resume": True, "require_confirmation": False})
    config["execution"] = execution
    automation = dict(config.get("automation", {}))
    automation.update({"upload_repair": True, "utm_tiles": tiles})
    config["automation"] = automation
    return config


def write_tile_config(config: Mapping[str, Any], path: Path) -> Path:
    """Write a temporary YAML config for one tile stage run."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        yaml.safe_dump(dict(config), handle, sort_keys=False, allow_unicode=False)
    return path


def download_config_for_tile(
    base_config: Mapping[str, Any],
    tile: str,
    run_dir: Path,
    *,
    start_date: str,
    end_date: str,
    include_upload: bool,
) -> DownloadConfig:
    """Build a DownloadConfig through the normal YAML parser."""
    temp_config = write_tile_config(
        build_tile_config_dict(
            base_config,
            tile,
            run_dir,
            start_date=start_date,
            end_date=end_date,
            include_upload=include_upload,
        ),
        run_dir / tile / "preflight_config.yaml",
    )
    return load_download_config_file(temp_config)


def tile_counts_from_insights(config: Mapping[str, Any]) -> Dict[str, tuple[int, int, int, int, int, int]]:
    """Return per-tile pipeline counts from ProjectInsights."""
    insights = collect_project_insights(config)
    return {
        str(tile): (
            int(downloaded),
            int(extracted),
            int(mosaic_sources),
            int(submitted),
            int(uploaded),
            int(missing_upload),
        )
        for (
            tile,
            downloaded,
            extracted,
            mosaic_sources,
            submitted,
            uploaded,
            missing_upload,
        ) in insights.upload_qa_tile_rows
    }


COMPLETED_MOSAIC_STATUSES = {
    "MOSAIC_CREATED",
    "MOSAIC_CREATED_WITH_EXCLUSIONS",
    "COPIED_SINGLETON",
    "SKIPPED_EXISTS",
    "SKIPPED_MANIFEST",
}


def estimate_mosaic_output_names(granules: Iterable[Any]) -> set[str]:
    """Estimate original-UTM mosaic output names from selected SWOT granule filenames."""
    grouped: Dict[tuple[str, str, str, str, str], list[Dict[str, str]]] = {}
    for granule in granules:
        file_name = str(getattr(granule, "file_name", "") or "")
        metadata = parse_swot_l2_hr_raster_metadata(file_name)
        if metadata is None:
            continue
        fields = metadata.fields
        key = (
            fields["descriptor"],
            fields["cycle_id"],
            fields["pass_id"],
            fields["range_beginning"][:8],
            fields["coordinate_system"],
        )
        grouped.setdefault(key, []).append(fields)

    output_names: set[str] = set()
    for key, field_rows in grouped.items():
        descriptor, cycle_id, pass_id, _start_date, _coordinate_system = key
        range_beginning = min(row["range_beginning"] for row in field_rows)
        range_ending = max(row["range_ending"] for row in field_rows)
        crids = {row["crid"] for row in field_rows}
        crid = next(iter(crids)) if len(crids) == 1 else "MIXD"
        output_names.add(
            "SWOT_L2_HR_Raster_"
            f"{descriptor}_"
            f"{cycle_id}_"
            f"{pass_id}_"
            "MOSA_"
            f"{range_beginning}_"
            f"{range_ending}_"
            f"{crid}_"
            "01.tif"
        )
    return output_names


def completed_mosaic_output_names(config: Mapping[str, Any]) -> set[str]:
    """Return completed/known mosaic output names from the cumulative mosaic manifest."""
    manifest_path = project_manifest_path(config, "mosaic", "manifest_csv")
    if not str(manifest_path) or str(manifest_path) == ".":
        return set()
    output_names: set[str] = set()
    try:
        rows = read_project_rows(manifest_path, "mosaic_manifest")
    except (OSError, ValueError, sqlite3.Error):
        return set()
    for row in rows:
        status = str(row.get("status", "") or "").upper()
        if status not in COMPLETED_MOSAIC_STATUSES:
            continue
        name = Path(str(row.get("output_file", "") or "")).name
        if name:
            # Catalogue previews know the acquisition group before any pixel count exists.
            stem = Path(name).stem
            parsed = parse_swot_l2_hr_raster_metadata(name)
            output_names.add(stem.partition("_PV")[0] + ".tif" if parsed and parsed.fields.get("processing_min") else name)
    return output_names


def cached_update_preview(download_config: DownloadConfig) -> DownloadPreview | None:
    """Return a preview from stored update expected rows for this exact campaign/tile."""
    campaign_id = update_campaign_id(download_config)
    tiles = set(download_config.utm_tiles)
    granules: list[DownloadGranule] = []
    for row in read_update_expected_rows(download_config):
        if str(row.get("campaign_id", "") or "") != campaign_id:
            continue
        file_name = str(row.get("file_name", "") or "").strip()
        if not file_name:
            continue
        tile = str(row.get("utm_tile", "") or "").strip().upper()
        if tiles and tile not in tiles:
            continue
        size_mb = None
        size_text = str(row.get("size_mb", "") or "").strip()
        if size_text:
            try:
                size_mb = float(size_text)
            except ValueError:
                size_mb = None
        granules.append(
            DownloadGranule(
                identity=str(row.get("granule_id", "") or file_name),
                file_name=file_name,
                utm_tile=tile,
                start_time=str(row.get("start_time", "") or ""),
                end_time=str(row.get("end_time", "") or ""),
                size_mb=size_mb,
                selected_for_download=True,
                duplicate_filter_status="selected_cached",
            )
        )
    if not granules:
        return None
    apply_product_version_filter(granules, download_config.product_version_filter)
    return DownloadPreview(
        query=build_download_query(download_config),
        granules=sorted(granules, key=lambda granule: granule.file_name.lower()),
    )


def classify_tile(
    *,
    pending_downloads: int,
    downloaded: int,
    extracted: int,
    mosaic_sources: int,
    uploaded: int,
    missing_upload: int,
) -> tuple[str, str]:
    """Return a coarse automation classification and message for one tile."""
    if pending_downloads > 0 and not any((downloaded, extracted, mosaic_sources, uploaded)):
        return "new", f"{pending_downloads} new selected granule(s) need download."
    if pending_downloads > 0:
        return "needs update", f"{pending_downloads} selected granule(s) are new for this date range."
    if uploaded > 0 and missing_upload == 0:
        return "already complete", "No new downloads found and uploaded/verified records already exist."
    if any((downloaded, extracted, mosaic_sources, uploaded, missing_upload)):
        return "partial/resumable", "No new downloads found, but project records are partial or need verification."
    return "new", "No previous project records were found for this tile."


def preflight_automation(
    config: AutomationConfig,
    preview_builder: Callable[..., Any] = build_download_preview,
    progress_callback: ProgressCallback | None = None,
) -> AutomationRunState:
    """Validate an automation request and classify each selected tile."""
    with automation_lock(Path(config.project_root)):
        return _preflight_automation(config, preview_builder, progress_callback)


def reconcile_preflight_completion(
    state: AutomationRunState,
    expected: Sequence[Mapping[str, str]],
    manifest: Mapping[str, Mapping[str, str]],
) -> None:
    """Require date-window source proof, not lifetime tile totals, for skipping."""
    if not expected:
        return
    config = dict(state.config.base_config)
    config["download"] = {**config.get("download", {}), "start_date": state.config.start_date,
                          "end_date": state.config.end_date, "utm_tiles": state.config.utm_tiles}
    rows = build_update_coverage_tile_rows(
        config=config, download_preview_rows=expected, download_rows=list(manifest.values()),
        extract_rows=read_project_rows(project_manifest_path(config, "extract", "manifest_csv"), "extract_manifest"),
        mosaic_rows=read_project_rows(project_manifest_path(config, "mosaic", "manifest_csv"), "mosaic_manifest"),
        upload_rows=read_project_rows(upload_report_path(config), "upload_report"),
    )
    by_tile = {row[0]: row for row in rows}
    for plan in state.tile_plans:
        row = by_tile.get(plan.tile)
        if row is None or not row[1] or plan.classification in {"blocked", "cmr retry later"}:
            continue
        total, downloaded, extracted, mosaicked, uploaded = row[1:6]
        complete = min(downloaded, extracted, mosaicked) >= total
        if state.config.include_upload:
            complete = complete and uploaded >= total
        # Cached expectations may name an excluded lower version whose higher
        # version already has project proof. Never clear a genuinely new match.
        if not config.get("download", {}).get("verified_downloads", False):
            plan.pending_downloads = min(plan.pending_downloads, max(0, total - downloaded))
        else:
            complete = complete and plan.pending_downloads == 0
        if complete:
            plan.classification = "already complete"
            plan.message = f"All {total} expected observations have completed-stage proof for these dates."
        elif plan.classification == "already complete" or (plan.classification == "needs update" and plan.pending_downloads == 0):
            plan.classification = "partial/resumable"
            plan.message = (f"This window: {total} expected observations; {extracted} extracted, "
                            f"{mosaicked} mosaic sources, {uploaded} uploaded/verified. Remaining stages need work.")


def _preflight_automation(
    config: AutomationConfig,
    preview_builder: Callable[..., Any],
    progress_callback: ProgressCallback | None,
) -> AutomationRunState:
    """Run preflight while the caller owns the project operation lock."""
    normalized = normalize_automation_config(config)
    from swotflow.verification.download import assert_project_not_reset
    assert_project_not_reset(Path(normalized.project_root) / "00_logs")
    state = ensure_run_state(normalized)
    state.started_at = now_text()
    base_config = normalized.base_config

    gdal_python = Path(str(base_config.get("gdal", {}).get("python", ""))) if isinstance(base_config.get("gdal", {}), Mapping) else Path("")
    if not str(gdal_python) or not gdal_python.exists():
        state.errors.append(f"Configured GDAL Python does not exist: {gdal_python}")

    state.warnings.extend(windows_automation_reboot_warnings())
    if normalized.process_by_year:
        state.warnings.append(
            "Calendar-year mode finishes each tile year by year before moving to the next tile. "
            "One tile/year can still exceed available storage. Raw/extracted cleanup "
            "keeps its proof checks; the selected mosaic policy controls when confirmed outputs can be deleted."
        )
        if not normalized.cleanup_enabled:
            state.warnings.append("Downloaded/extracted cleanup is disabled: intermediate files will accumulate across years.")

    try:
        usage = shutil.disk_usage(normalized.project_root)
        free_gb = usage.free / (1024 ** 3)
        if free_gb < normalized.min_free_space_gb:
            state.warnings.append(
                f"Free disk space is {free_gb:.1f} GB, below the configured {normalized.min_free_space_gb:.1f} GB threshold."
            )
    except OSError as exc:
        state.warnings.append(f"Could not check free disk space: {exc}")

    if normalized.include_upload:
        state.warnings.append(
            "Upload is enabled. Browser-based Earth Engine upload still requires a dedicated untouched Chrome/session."
        )
        if progress_callback is not None:
            progress_callback(
                "ALL",
                "ee_sync",
                "running",
                "Synchronizing the target Earth Engine collection before preflight classification...",
            )
        return_code, message, log_path = sync_ee_assets_for_preflight(
            base_config,
            state.run_dir,
            progress_callback=progress_callback,
        )
        if return_code != 0:
            state.errors.append(
                f"Earth Engine asset sync failed before automation preflight: {message} Log: {log_path}"
            )
            state.preflight_ok = False
            state.finished_at = now_text()
            write_run_state(state)
            return state
        if progress_callback is not None:
            progress_callback("ALL", "ee_sync", "success", message)

    counts_by_tile = tile_counts_from_insights(base_config)
    manifest = read_download_manifest(project_manifest_path(base_config, "download", "manifest_csv"))
    recorded_mosaic_names = completed_mosaic_output_names(base_config)
    request_expected: list[dict[str, Any]] = []

    for tile in normalized.utm_tiles:
        try:
            if progress_callback is not None:
                progress_callback(
                    tile,
                    "preflight",
                    "running",
                    f"Checking cached preview/CMR and classifying {tile}...",
                )
            download_config = download_config_for_tile(
                base_config,
                tile,
                state.run_dir,
                start_date=normalized.start_date,
                end_date=normalized.end_date,
                include_upload=normalized.include_upload,
            )
            preview = None if (normalized.refresh_cmr or download_config.verified_downloads) else cached_update_preview(download_config)
            preview_source = "cached_update_expected"
            if preview is None:
                preview = preview_builder(download_config)
                preview_source = f"automation_preflight:{state.run_id}"
                record_update_preview(
                    download_config,
                    preview,
                    source=preview_source,
                    campaign_tiles=normalized.utm_tiles,
                )
            request_expected.extend(update_preview_rows(preview))
            pending = 0
            for granule in preview.selected_granules:
                if not download_config.verified_downloads and manifest_has_downloaded(manifest, granule):
                    continue
                if existing_download_path(download_config, granule) is not None:
                    continue
                pending += 1
            estimated_mosaic_names = estimate_mosaic_output_names(preview.selected_granules)
            recorded_mosaics = len(estimated_mosaic_names & recorded_mosaic_names)
            pending_mosaics = max(0, len(estimated_mosaic_names) - recorded_mosaics)
            downloaded, extracted, mosaic_sources, submitted, uploaded, missing_upload = counts_by_tile.get(
                tile,
                (0, 0, 0, 0, 0, 0),
            )
            classification, message = classify_tile(
                pending_downloads=pending,
                downloaded=downloaded,
                extracted=extracted,
                mosaic_sources=mosaic_sources,
                uploaded=uploaded,
                missing_upload=missing_upload,
            )
            if preview_source == "cached_update_expected":
                message = f"{message} Used cached expected granules for this date window."
            state.tile_plans.append(
                AutomationTilePlan(
                    tile=tile,
                    classification=classification,
                    message=message,
                    matched_granules=len(preview.granules),
                    selected_granules=len(preview.selected_granules),
                    pending_downloads=pending,
                    estimated_mosaic_groups=len(estimated_mosaic_names),
                    recorded_mosaic_groups=recorded_mosaics,
                    pending_mosaic_groups=pending_mosaics,
                    excluded_older_versions=sum(
                        getattr(granule, "duplicate_filter_status", "") != "excluded_acquisition_window"
                        for granule in preview.excluded_granules
                    ),
                    downloaded=downloaded,
                    extracted=extracted,
                    mosaic_sources=mosaic_sources,
                    submitted=submitted,
                    uploaded=uploaded,
                    missing_upload=missing_upload,
                )
            )
            if progress_callback is not None:
                progress_callback(tile, "preflight", "success", f"{tile}: {classification}. {message}")
        except Exception as exc:
            error_message = str(exc)
            if is_retryable_download_message(error_message):
                state.warnings.append(
                    f"{tile}: CMR search timed out or failed during preflight. "
                    "Automation will try again during the download stage."
                )
                state.tile_plans.append(
                    AutomationTilePlan(
                        tile=tile,
                        classification="cmr retry later",
                        message="CMR search unavailable during preflight; download stage will retry.",
                    )
                )
                if progress_callback is not None:
                    progress_callback(
                        tile,
                        "preflight",
                        "warning",
                        "CMR search unavailable during preflight; download stage will retry.",
                    )
                continue
            state.errors.append(f"{tile}: preflight failed: {error_message}")
            state.tile_plans.append(
                AutomationTilePlan(
                    tile=tile,
                    classification="blocked",
                    message=error_message,
                )
            )

    if progress_callback is not None:
        progress_callback("ALL", "preflight", "running", "Checking source lineage for the requested date window...")
    try:
        reconcile_preflight_completion(state, request_expected, manifest)
    except Exception as exc:
        state.errors.append(f"Could not verify date-window completion: {exc}")
    state.preflight_ok = not state.errors
    state.finished_at = now_text()
    write_run_state(state)
    return state


def stage_command(stage: str, config_path: Path, gdal_python: Path) -> tuple[list[str], Optional[dict[str, str]]]:
    """Return command/env for one automation stage."""
    if stage == "download":
        return script_command(sys.executable, DOWNLOAD_SCRIPT, "--config", str(config_path)), None
    if stage == "duplicates":
        return script_command(sys.executable, DUPLICATE_SCRIPT, "--config", str(config_path)), None
    if stage == "extract":
        return script_command(str(gdal_python), EXTRACT_SCRIPT, "--config", str(config_path)), build_gdal_runtime_env(gdal_python)
    if stage == "mosaic":
        return script_command(str(gdal_python), MOSAIC_SCRIPT, "--config", str(config_path)), build_gdal_runtime_env(gdal_python)
    if stage == "upload":
        return script_command(sys.executable, UPLOAD_SCRIPT, "--config", str(config_path)), None
    if stage == "ee_sync":
        return script_command(sys.executable, UPLOAD_SCRIPT, "--config", str(config_path), "--sync-only"), None
    raise ValueError(f"Unsupported automation stage: {stage}")


def run_subprocess_stage(
    command: Sequence[str],
    log_path: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
    progress_callback: ProgressCallback | None = None,
    tile: str = "",
    stage: str = "",
) -> tuple[int, str]:
    """Run one stage command, streaming output into a log file."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    merged_env = os.environ.copy()
    if env:
        merged_env.update(dict(env))
    output_tail: list[str] = []
    from swotflow.earthengine.cloud.reconnect import child_reconnect_environment
    with child_reconnect_environment(stage) as retry_environment, log_path.open("w", encoding="utf-8", newline="") as log_handle:
        try:
            process = subprocess.Popen(
                list(command),
                cwd=str(PROJECT_ROOT),
                env=merged_env | retry_environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            # A missing/inaccessible worker is a failed stage, with a durable
            # result and the same continue/stop policy as a nonzero worker exit.
            message = f"Could not start stage process: {exc}"
            log_handle.write(message + "\n")
            return 127, message
        with process:
            assert process.stdout is not None
            for line in process.stdout:
                log_handle.write(line)
                log_handle.flush()
                message = line.rstrip()
                output_tail.append(message)
                output_tail = output_tail[-20:]
                if progress_callback is not None and message:
                    display_message = message
                    if message.startswith("GEEUP_PROGRESS\t"):
                        parts = message.split("\t", 4)
                        if len(parts) == 5:
                            current, total = parts[2:4]
                            if current.isdigit() and total.isdigit() and int(total) > 0:
                                display_message = f"[{current}/{total}] {parts[4]}"
                            else:
                                display_message = parts[4]
                    progress_callback(tile, stage, "running", display_message)
        return_code = process.returncode
    return return_code, "\n".join(output_tail)


def sync_ee_assets_for_preflight(
    base_config: Mapping[str, Any],
    run_dir: Path,
    *,
    progress_callback: ProgressCallback | None = None,
) -> tuple[int, str, Path]:
    """Synchronize EE inventory once before an upload-enabled automation preflight."""
    sync_config = deepcopy(dict(base_config))
    upload = dict(sync_config.get("upload", {}))
    upload["ee_sync_before_upload"] = True
    sync_config["upload"] = upload
    execution = dict(sync_config.get("execution", {}))
    execution.update({"dry_run": False, "require_confirmation": False})
    sync_config["execution"] = execution

    config_path = write_tile_config(sync_config, run_dir / "preflight_ee_sync_config.yaml")
    log_path = run_dir / "preflight_ee_sync.log"
    command = script_command(sys.executable, UPLOAD_SCRIPT, "--config", str(config_path), "--sync-only")
    return_code, tail = run_subprocess_stage(
        command,
        log_path,
        progress_callback=progress_callback,
        tile="ALL",
        stage="ee_sync",
    )
    message = summarize_subprocess_result("Earth Engine asset sync", return_code, tail, log_path)
    return return_code, message, log_path


def meaningful_stage_line(tail: str) -> str:
    """Return the most useful non-progress line from a subprocess output tail."""
    lines = [line.strip() for line in tail.splitlines() if line.strip()]
    non_progress = [line for line in lines if not line.startswith("GEEUP_PROGRESS")]
    if non_progress:
        return non_progress[-1]
    return lines[-1] if lines else ""


def summarize_subprocess_result(stage: str, return_code: int, tail: str, log_path: Path) -> str:
    """Return a GUI-friendly subprocess stage message."""
    if return_code == 0:
        return tail[-800:] if tail else f"{stage} completed."
    detail = meaningful_stage_line(tail)
    if detail:
        return f"{stage} failed with return code {return_code}: {detail}. Log: {log_path}"
    return f"{stage} failed with return code {return_code}. Log: {log_path}"


def summarize_download_result(result: DownloadResult) -> tuple[str, str, int]:
    """Return status/message/return-code for an in-process download result."""
    matched = len(result.preview.granules)
    selected = len(result.preview.selected_granules)
    excluded = result.preview.excluded_granules
    outside = sum(g.duplicate_filter_status == "excluded_acquisition_window" for g in excluded)
    downloaded = len(result.downloaded_files)
    skipped_local = len(result.skipped_existing)
    failures = len(result.failures)
    missing = len(result.missing_granules)
    report = f" Report: {result.report_csv}" if result.report_csv else ""
    counts = (
        f"matched {matched}, selected {selected}, excluded {len(excluded)} "
        f"(older versions {len(excluded) - outside}, outside window {outside}), "
        f"downloaded {downloaded}, skipped local {skipped_local}, "
        f"{result.reuse_summary}, accounted for {result.selected_complete_count}/{selected} selected, "
        f"missing {missing}, failures {failures}."
    )
    if result.stopped:
        return "stopped", f"Download stopped. {counts}{report}", 130
    if result.failures or result.missing_granules:
        first_failure = ""
        if result.failures:
            granule, error = result.failures[0]
            first_failure = f" First failure: {granule.file_name}: {error}"
        return "failed", f"Download incomplete. {counts}{first_failure}{report}", 1
    return "success", f"Download complete. {counts}{report}", 0


def execute_download_result(
    state: AutomationRunState,
    tile: str,
    tile_config_path: Path,
    *,
    progress_callback: ProgressCallback | None = None,
    stop_event: Any = None,
    early_download=None,
) -> AutomationStageResult:
    """Run the download stage in-process so GUI Earthdata auth is reused."""
    started = now_text()
    log_path = tile_config_path.parent / "download.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with log_path.open("w", encoding="utf-8", newline="") as log_handle:
            log_handle.write(f"Automation download stage started: {started}\n")
            log_handle.write(f"Config: {tile_config_path}\n")
            download_config = load_download_config_file(tile_config_path)

            def report_progress(current: int, total: int, message: str) -> None:
                progress_message = str(message).replace("\r", " ").replace("\n", " ")
                log_handle.write(f"GEEUP_PROGRESS\tdownload\t{current}\t{total}\t{progress_message}\n")
                log_handle.flush()
                if progress_callback is not None:
                    progress_callback(tile, "download", "running", f"[{current}/{total}] {progress_message}" if total > 0 else progress_message)

            if (state.config.base_config.get("automation", {}).get("lite_stream_groups")
                    or getattr(early_download, "cleanup_done", None) is not None):
                from swotflow_lite.group_pipeline import download_and_prepare
                result = download_and_prepare(state, tile, tile_config_path, download_config,
                                              report_progress, progress_callback, stop_event, run_download,
                                              **({"early": early_download} if early_download is not None else {}))
            elif early_download is not None and early_download.matches(state.config.base_config, download_config):
                try:
                    result = early_download.adopt(report_progress).result()
                finally:
                    early_download.close()
            else:
                if early_download is not None:
                    early_download.close()
                result = run_download(download_config, progress_callback=report_progress, stop_event=stop_event)
            status, message, return_code = summarize_download_result(result)
            issue = getattr(result, "nasa_issue", "")
            if issue == "action":
                message += " A sign-in, permission, trust or local file error requires attention. Check the failed rows."
            elif issue == "review":
                message += " Some failures require individual review. Check the failed rows."
            if early_download is not None and early_download.handoff:
                started = early_download.started
                message += " " + early_download.handoff
            log_handle.write(f"{message}\n")
            return AutomationStageResult(
                run_id=state.run_id,
                tile=tile,
                stage="download",
                status=status,
                start_time=started,
                end_time=now_text(),
                return_code=return_code,
                message=message,
                config_path=str(tile_config_path),
                log_path=str(log_path),
                unverified_sources=[g.file_name for g in result.missing_granules],
                nasa_issue=issue,
                nasa_retry_after=getattr(result, "nasa_retry_after", 0),
                retry_source_download=(status == "failed" and bool(result.missing_granules)
                                       and all(source_transfer_error(error) for _, error in result.failures)),
            )
    except Exception as exc:
        with log_path.open("a", encoding="utf-8", newline="") as log_handle:
            log_handle.write(f"ERROR: {exc}\n")
            log_handle.write(traceback.format_exc())
        from swotflow.catalog.history import CatalogueUnavailable
        retryable = isinstance(exc, CatalogueUnavailable) or is_retryable_download_message(str(exc))
        if retryable:
            message = (
                "CMR search failed or timed out. This is usually temporary; "
                f"automation can continue with later tiles and retry this tile. Log: {log_path}"
            )
        else:
            message = f"Download failed: {exc}. Log: {log_path}"
        return AutomationStageResult(
            run_id=state.run_id,
            tile=tile,
            stage="download",
            status="failed",
            start_time=started,
            end_time=now_text(),
            return_code=1,
            message=message,
            config_path=str(tile_config_path),
            log_path=str(log_path),
            retry_source_download=retryable,
            nasa_issue="catalogue" if isinstance(exc, CatalogueUnavailable) else "",
            nasa_retry_after=getattr(exc, "retry_after", 0) if isinstance(exc, CatalogueUnavailable) else 0,
        )


def path_mentions_tile(path: Path, tile: str) -> bool:
    """Return True when a path name appears to belong to one UTM tile."""
    return tile.upper() in path.name.upper()


def cleanup_stage(
    config: Mapping[str, Any],
    tile: str,
    stage: str,
    *,
    retain_path: Callable[[Path], bool] | None = None,
    planned: list[CleanupCandidate] | None = None,
) -> tuple[int, int, list[str]]:
    """Delete safe cleanup candidates for one automation cleanup stage.

    Raw and extracted cleanup stay tile-scoped because later stages may still
    need neighboring files. Mosaic cleanup is intentionally global: a later
    Earth Engine sync can verify assets from earlier tiles after their own
    cleanup stage has passed, so each upload-enabled cleanup sweep removes all
    currently verified mosaics.
    """
    from swotflow.core.temporal import acquisition_window, within_acquisition_window
    window_start, window_end = acquisition_window(config)
    def in_scope(candidate: CleanupCandidate) -> bool:
        if candidate.stage != stage:
            return False
        scope_path = Path((getattr(candidate, "verification_guard", None) or {}).get("sidecar_parent", candidate.path))
        scope_path = geotiff_scope_path(scope_path)
        if retain_path is not None and retain_path(scope_path):
            return False
        if not within_acquisition_window(scope_path, window_start, window_end):
            return False
        if config.get("automation", {}).get("yearly_batch", False):
            scoped_tiles = config.get("download", {}).get("utm_tiles", [])
            if scoped_tiles and not any(path_mentions_tile(candidate.path, scoped_tile) for scoped_tile in scoped_tiles):
                return False
        if stage != "mosaic" and not path_mentions_tile(candidate.path, tile):
            return False
        return True
    # Scope before checksum reads; unrelated years/stages must not be rehashed.
    if planned is None:
        planned = plan_cleanup_candidates(config, include_partial_downloads=False, candidate_filter=in_scope)
    return delete_cleanup_candidates([c for c in planned if in_scope(c)])


def append_stage_result(state: AutomationRunState, result: AutomationStageResult) -> None:
    """Append one stage result and persist run state."""
    state.stage_results.append(result)
    write_run_state(state)


def write_run_state(state: AutomationRunState) -> None:
    """Write automation JSON and CSV state files."""
    state.run_dir.mkdir(parents=True, exist_ok=True)
    serializable = {
        "run_id": state.run_id,
        "run_dir": str(state.run_dir),
        "config": {
            **asdict(state.config),
            "project_root": str(state.config.project_root),
            "run_dir": str(state.config.run_dir or ""),
        },
        "tile_plans": [asdict(plan) for plan in state.tile_plans],
        "stage_results": [asdict(result) for result in state.stage_results],
        "preflight_ok": state.preflight_ok,
        "warnings": state.warnings,
        "errors": state.errors,
        "started_at": state.started_at,
        "finished_at": state.finished_at,
        "stopped": state.stopped,
        "unresolved_upload_count": state.unresolved_upload_count,
        "unresolved_upload_tiles": state.unresolved_upload_tiles,
        "year_batches": state.year_batches,
        "stop_reason": state.stop_reason,
        "deferred_uploads": state.deferred_uploads,
    }
    with checkpoint_text(state.json_path) as handle:
        json.dump(serializable, handle, indent=2, default=str)
    # The CSV is a view of the same durable JSON snapshot.
    with checkpoint_text(state.csv_path, newline="", durable=False) as handle:
        writer = csv.DictWriter(handle, fieldnames=AUTOMATION_RUN_COLUMNS)
        writer.writeheader()
        for row in serializable["stage_results"]:
            writer.writerow({column: row.get(column, "") for column in AUTOMATION_RUN_COLUMNS})


def _automation_config_from_mapping(data: Mapping[str, Any]) -> AutomationConfig:
    """Rebuild an AutomationConfig from a persisted JSON mapping."""
    run_dir_text = str(data.get("run_dir", "") or "").strip()
    return AutomationConfig(
        project_root=Path(str(data.get("project_root", "") or "")),
        base_config=deepcopy(dict(data.get("base_config", {}) or {})),
        utm_tiles=list(data.get("utm_tiles", []) or []),
        start_date=str(data.get("start_date", "") or ""),
        end_date=str(data.get("end_date", "") or ""),
        include_upload=bool(data.get("include_upload", False)),
        cleanup_enabled=bool(data.get("cleanup_enabled", True)),
        min_free_space_gb=float(50.0 if data.get("min_free_space_gb") is None else data["min_free_space_gb"]),
        continue_on_tile_failure=bool(data.get("continue_on_tile_failure", True)),
        deferred_download_retry_passes=max(
            0,
            int(data.get("deferred_download_retry_passes", 1) or 0),
        ),
        prevent_system_sleep=bool(data.get("prevent_system_sleep", True)),
        prevent_display_sleep=bool(data.get("prevent_display_sleep", False)),
        run_id=str(data.get("run_id", "") or ""),
        run_dir=Path(run_dir_text) if run_dir_text else None,
        refresh_cmr=bool(data.get("refresh_cmr", False)),
        process_by_year=bool(data.get("process_by_year", False)),
    )


def _coerce_int(value: Any, default: int = 0) -> int:
    """Return an int from persisted JSON/CSV-like values."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _tile_plan_from_mapping(data: Mapping[str, Any]) -> AutomationTilePlan:
    """Rebuild an AutomationTilePlan from persisted JSON."""
    return AutomationTilePlan(
        tile=str(data.get("tile", "") or ""),
        classification=str(data.get("classification", "") or ""),
        message=str(data.get("message", "") or ""),
        matched_granules=_coerce_int(data.get("matched_granules")),
        selected_granules=_coerce_int(data.get("selected_granules")),
        pending_downloads=_coerce_int(data.get("pending_downloads")),
        estimated_mosaic_groups=_coerce_int(data.get("estimated_mosaic_groups")),
        recorded_mosaic_groups=_coerce_int(data.get("recorded_mosaic_groups")),
        pending_mosaic_groups=_coerce_int(data.get("pending_mosaic_groups")),
        excluded_older_versions=_coerce_int(data.get("excluded_older_versions")),
        downloaded=_coerce_int(data.get("downloaded")),
        extracted=_coerce_int(data.get("extracted")),
        mosaic_sources=_coerce_int(data.get("mosaic_sources")),
        submitted=_coerce_int(data.get("submitted")),
        uploaded=_coerce_int(data.get("uploaded")),
        missing_upload=_coerce_int(data.get("missing_upload")),
    )


def _stage_result_from_mapping(data: Mapping[str, Any]) -> AutomationStageResult:
    """Rebuild an AutomationStageResult from persisted JSON."""
    return AutomationStageResult(
        run_id=str(data.get("run_id", "") or ""),
        tile=str(data.get("tile", "") or ""),
        stage=str(data.get("stage", "") or ""),
        status=str(data.get("status", "") or ""),
        start_time=str(data.get("start_time", "") or ""),
        end_time=str(data.get("end_time", "") or ""),
        return_code=_coerce_int(data.get("return_code")),
        message=str(data.get("message", "") or ""),
        config_path=str(data.get("config_path", "") or ""),
        log_path=str(data.get("log_path", "") or ""),
        deleted_files=_coerce_int(data.get("deleted_files")),
        deleted_bytes=_coerce_int(data.get("deleted_bytes")),
        cleanup_policy=str(data.get("cleanup_policy", "") or ""),
        cleanup_rule_version=_coerce_int(data.get("cleanup_rule_version")),
        retry_source_download=data.get("retry_source_download") is True,
        nasa_issue=str(data.get("nasa_issue", "") or ""),
        nasa_retry_after=float(data.get("nasa_retry_after", 0) or 0),
        unverified_sources=list(data.get("unverified_sources") or []),
        unreadable_sources=list(data.get("unreadable_sources") or []),
        failed_mosaic_sources=list(data.get("failed_mosaic_sources") or []),
        period_start=str(data.get("period_start", "") or ""),
        period_end=str(data.get("period_end", "") or ""),
    )


def load_automation_run_state(path: str | Path) -> AutomationRunState:
    """Load one persisted automation run from an automation_run.json file or run directory."""
    input_path = Path(path)
    json_path = input_path / "automation_run.json" if input_path.is_dir() else input_path
    with json_path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    config = _automation_config_from_mapping(data.get("config", {}) or {})
    run_dir = Path(str(data.get("run_dir", "") or "")) if data.get("run_dir") else json_path.parent
    if config.run_dir is None:
        config.run_dir = run_dir
    if not config.run_id:
        config.run_id = str(data.get("run_id", "") or run_dir.name)
    state = AutomationRunState(
        run_id=str(data.get("run_id", "") or config.run_id or run_dir.name),
        run_dir=run_dir,
        config=config,
        tile_plans=[_tile_plan_from_mapping(row) for row in data.get("tile_plans", []) or []],
        stage_results=[_stage_result_from_mapping(row) for row in data.get("stage_results", []) or []],
        preflight_ok=bool(data.get("preflight_ok", False)),
        warnings=[str(value) for value in data.get("warnings", []) or []],
        errors=[str(value) for value in data.get("errors", []) or []],
        started_at=str(data.get("started_at", "") or ""),
        finished_at=str(data.get("finished_at", "") or ""),
        stopped=bool(data.get("stopped", False)),
        unresolved_upload_count=_coerce_int(data.get("unresolved_upload_count")),
        unresolved_upload_tiles=[
            str(value) for value in data.get("unresolved_upload_tiles", []) or []
        ],
        year_batches=[dict(row) for row in data.get("year_batches", []) or []],
        stop_reason=str(data.get("stop_reason", "") or ""),
        deferred_uploads=[dict(row) for row in data.get("deferred_uploads", []) or []],
    )
    # v0.8.7 reported an ordinary stop as a failed year gate. Retain its
    # original row and append a display/current-state correction, once.
    if state.stopped:
        latest_gates = {(r.tile, r.period_start, r.period_end): r for r in state.stage_results
                        if r.stage == "year_gate"}
        for result in latest_gates.values():
            if result.status == "failed" and " is stopped; this tile's later years remain pending." in result.message:
                state.stage_results.append(AutomationStageResult(
                    **{**asdict(result), "status": "paused", "return_code": 0,
                       "message": "Saved run paused after its current step. Resume to continue the pending stages. "
                                  "The older version did not record the initiating action."}))
                state.errors = [error for error in state.errors if error != result.message]
    return state


def latest_automation_run_dir(base_config: Mapping[str, Any], project_root: str | Path) -> Optional[Path]:
    """Return the newest automation run directory for a project, if one exists."""
    root = automation_runs_root(base_config, Path(project_root))
    if not root.exists():
        return None
    candidates = [path for path in root.iterdir() if (path / "automation_run.json").exists()
                  and not (path / "archived.json").exists()]
    if not candidates:
        return None
    return max(candidates, key=lambda path: (path.stat().st_mtime, path.name))


def load_latest_automation_run_state(
    base_config: Mapping[str, Any],
    project_root: str | Path,
) -> Optional[AutomationRunState]:
    """Load the newest persisted automation run for a project."""
    run_dir = latest_automation_run_dir(base_config, project_root)
    if run_dir is None:
        return None
    return load_automation_run_state(run_dir)


def completed_stage_keys(state: AutomationRunState) -> set[tuple[str, str]]:
    """Return tile/stage pairs that can be skipped when resuming the same run."""
    complete_statuses = {"success", "skipped"}
    return {
        (result.tile, result.stage)
        for result in latest_stage_results_by_key(state).values()
        if result.status.lower() in complete_statuses and not cleanup_due_on_resume(state, result)
    }


def cleanup_due_on_resume(state: AutomationRunState, result: AutomationStageResult) -> bool:
    """Retry disabled/interrupted cleanup or a changed mosaic policy/rule."""
    from swotflow.verification.retention import (
        mosaic_cleanup_policy, mosaic_cleanup_enabled, CONFIRMED_INGESTION,
        INGESTION_CLEANUP_RULE_VERSION)
    enabled = (mosaic_cleanup_enabled(state.config.base_config, legacy_enabled=state.config.cleanup_enabled)
               if result.stage == "mosaic_cleanup" else state.config.cleanup_enabled)
    policy_changed = (result.stage == "mosaic_cleanup" and
                      (result.cleanup_policy or "full_pixels") != mosaic_cleanup_policy(state.config.base_config))
    rule_changed = (result.stage == "mosaic_cleanup" and result.status == "success"
                    and mosaic_cleanup_policy(state.config.base_config) == CONFIRMED_INGESTION
                    and result.cleanup_rule_version < INGESTION_CLEANUP_RULE_VERSION)
    return (enabled and result.stage.endswith("_cleanup")
            and (policy_changed or rule_changed or result.status in {"warning", "failed"}
                 or (result.status == "skipped" and "Cleanup disabled" in result.message)))


def catch_up_completed_cleanup(
    state: AutomationRunState, *, progress_callback: ProgressCallback | None = None,
    stop_event: Any = None, tiles: Sequence[str] | None = None,
) -> bool:
    """Clean completed windows without rerunning download, science or upload.

    Every deletion still uses current downstream checks. Return False on a stop
    request; untouched disabled-stage receipts remain eligible on the next resume.
    """
    latest = latest_stage_results_by_key(state)
    for tile in tiles if tiles is not None else state.config.utm_tiles:
        config = build_tile_config_dict(state.config.base_config, tile, state.run_dir,
                                       start_date=state.config.start_date, end_date=state.config.end_date,
                                       include_upload=state.config.include_upload)
        for stage in ("raw_cleanup", "extracted_cleanup", "mosaic_cleanup"):
            result = latest.get((tile, stage))
            if result is None or not cleanup_due_on_resume(state, result):
                continue
            if stop_event is not None and stop_event.is_set():
                return False
            if progress_callback:
                progress_callback(tile, stage, "running", "Checking eligible files from this completed window.")
            result = execute_cleanup_result(state, config, tile, stage)
            append_stage_result(state, result)
            if progress_callback:
                progress_callback(tile, stage, result.status, result.message)
    return True


def latest_stage_results_by_key(state: AutomationRunState) -> dict[tuple[str, str], AutomationStageResult]:
    """Return the latest recorded result for each tile/stage pair."""
    latest: dict[tuple[str, str], AutomationStageResult] = {}
    for result in state.stage_results:
        latest[(result.tile, result.stage)] = result
    return latest


def stage_skipped_result(
    state: AutomationRunState,
    tile: str,
    stage: str,
    message: str,
) -> AutomationStageResult:
    """Return a skipped stage result."""
    timestamp = now_text()
    return AutomationStageResult(
        run_id=state.run_id,
        tile=tile,
        stage=stage,
        status="skipped",
        start_time=timestamp,
        end_time=timestamp,
        message=message,
    )


def is_retryable_download_failure(result: AutomationStageResult | None) -> bool:
    """Return True for transient remote download/search failures that should not stop the queue."""
    if result is None or result.stage != "download" or result.status.lower() != "failed":
        return False
    return is_retryable_download_message(result.message)


def execute_cleanup_result(
    state: AutomationRunState,
    tile_config: Mapping[str, Any],
    tile: str,
    stage: str,
    *, planned: list[CleanupCandidate] | None = None,
) -> AutomationStageResult:
    """Run one cleanup stage and return its result."""
    cleanup_stage_name = {
        "raw_cleanup": "raw",
        "extracted_cleanup": "extracted",
        "mosaic_cleanup": "mosaic",
    }[stage]
    started = now_text()
    deleted, bytes_deleted, errors = cleanup_stage(tile_config, tile, cleanup_stage_name,
                                                  **({"planned": planned} if planned is not None else {}))
    status = "success" if not errors else "warning"
    scope = "global verified mosaic sweep" if stage == "mosaic_cleanup" else f"{tile} {cleanup_stage_name}"
    from swotflow.verification.retention import (
        mosaic_cleanup_policy, CONFIRMED_INGESTION, INGESTION_CLEANUP_RULE_VERSION)
    policy = mosaic_cleanup_policy(tile_config) if stage == "mosaic_cleanup" else ""
    rule_version = INGESTION_CLEANUP_RULE_VERSION if policy == CONFIRMED_INGESTION else 0
    message = f"{scope}: deleted {deleted} file(s), {format_bytes(bytes_deleted)}."
    if policy:
        message += f" Mosaic cleanup policy: {policy}."
    if errors:
        message = f"{message} {len(errors)} cleanup error(s): {'; '.join(errors[:3])}"
    return AutomationStageResult(
        run_id=state.run_id,
        tile=tile,
        stage=stage,
        status=status,
        start_time=started,
        end_time=now_text(),
        message=message,
        deleted_files=deleted,
        deleted_bytes=bytes_deleted,
        cleanup_policy=policy,
        cleanup_rule_version=rule_version,
    )


def execute_final_verified_mosaic_cleanup_if_needed(
    state: AutomationRunState,
    normalized: AutomationConfig,
) -> AutomationStageResult | None:
    """Run one final global mosaic cleanup sweep for delayed EE verification."""
    from swotflow.verification.retention import mosaic_cleanup_enabled
    if (not normalized.include_upload or state.stopped or
            not mosaic_cleanup_enabled(normalized.base_config, legacy_enabled=normalized.cleanup_enabled)):
        return None
    if not any(candidate.stage == "mosaic" for candidate in plan_cleanup_candidates(
        normalized.base_config, include_partial_downloads=False,
    )):
        return None
    return execute_cleanup_result(state, normalized.base_config, "ALL", "mosaic_cleanup")


def unreadable_extraction_inputs(config_path: Path, tail: str) -> list[str]:
    """Require the current worker's error count and a source-specific diagnosis for every row."""
    count = re.search(r"^Error rows: ([1-9]\d*)\s*\Z", tail, re.MULTILINE)
    if not count:
        return []
    try:
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        with Path(config["extract"]["errors_csv"]).open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if len(rows) == int(count[1]) and all(row["error"].startswith("SourceReadError:") for row in rows):
            return [Path(row["input_nc"]).name for row in rows]
    except (OSError, KeyError, TypeError, csv.Error, yaml.YAMLError):
        pass
    return []


def failed_mosaic_inputs(config_path: Path, tail: str) -> list[str]:
    """Identify local group failures only from the report produced by this invocation."""
    import ast
    from collections import Counter
    from swotflow.verification.pipeline import product_name
    summary = re.search(r"^Status counts: (\{[^\n]*\})\s*\Z", tail, re.MULTILINE)
    if not summary:
        return []
    try:
        counts = ast.literal_eval(summary[1])
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        with Path(config["mosaic"]["report_csv"]).open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if Counter(r["status"] for r in rows) != counts:
            return []
        names = set()
        for row in rows:
            status = row["status"]
            if status in {"ERROR", "SKIPPED_INCOMPATIBLE", "STALE_EXISTS"}:
                paths = json.loads(row["input_files"])
                if not paths or not row["output_file"] or not isinstance(paths, list):
                    return []
                names.update(product_name(p) for p in paths)
            elif status.startswith("ERROR") or status == "INVALID_FILENAME":
                return []  # Storage or provenance failure needs a separate diagnosis.
        return sorted(names)
    except (OSError, KeyError, TypeError, SyntaxError, ValueError, csv.Error, yaml.YAMLError):
        return []


def execute_command_result(
    state: AutomationRunState,
    tile: str,
    stage: str,
    tile_config_path: Path,
    gdal_python: Path,
    progress_callback: ProgressCallback | None = None,
) -> AutomationStageResult:
    """Run one command stage and return its result."""
    completed = state.prepared_stages.pop((tile_config_path, stage), None)
    if completed is not None:
        return completed
    started = now_text()
    command, env = stage_command(stage, tile_config_path, gdal_python)
    log_path = tile_config_path.parent / f"{stage}.log"
    return_code, tail = run_subprocess_stage(
        command,
        log_path,
        env=env,
        progress_callback=progress_callback,
        tile=tile,
        stage=stage,
    )
    if return_code == 0:
        status = "success"
    elif stage == "upload" and return_code == 2:
        status = "warning"
    else:
        status = "failed"
    message = summarize_subprocess_result(stage, return_code, tail, log_path)
    if status == "warning":
        message = (
            "Upload finished with one or more retryable file-level errors or unconfirmed submissions. "
            "Automation will continue to EE sync and preserve unverified mosaics for a later retry. "
            f"{message}"
        )
    return AutomationStageResult(
        run_id=state.run_id,
        tile=tile,
        stage=stage,
        status=status,
        start_time=started,
        end_time=now_text(),
        return_code=return_code,
        message=message,
        config_path=str(tile_config_path),
        log_path=str(log_path),
        unreadable_sources=unreadable_extraction_inputs(tile_config_path, tail) if stage == "extract" and return_code == 2 else [],
        failed_mosaic_sources=failed_mosaic_inputs(tile_config_path, tail) if stage == "mosaic" and return_code == 2 else [],
    )


def execute_deferred_upload_repair_if_needed(
    state: AutomationRunState,
    normalized: AutomationConfig,
    gdal_python: Path,
    progress_callback: ProgressCallback | None = None,
    stop_event: Any = None,
) -> list[AutomationStageResult]:
    """Run up to two checkpointed recovery rounds after normal uploads."""
    from swotflow.processing.upload_recovery import recover_uploads
    return recover_uploads(state, normalized, gdal_python, progress_callback, stop_event)


def validate_resume_settings(config: AutomationConfig, state: AutomationRunState) -> None:
    """Reject science/source changes before overwriting a saved workflow checkpoint."""
    from swotflow.processing.automation_years import settings_identity
    # UI/CLI callers may mutate state.config itself. The retained JSON remains
    # the authority until this request has passed validation.
    saved = load_automation_run_state(state.json_path).config if state.json_path.is_file() else state.config
    def scope(value: AutomationConfig) -> tuple:
        return (value.project_root, value.start_date, value.end_date, sorted(value.utm_tiles),
                value.include_upload, value.process_by_year)
    if scope(saved) != scope(config) or settings_identity(saved) != settings_identity(config):
        kind = "annual" if saved.process_by_year else "workflow"
        raise ValueError(f"Saved {kind} scope or scientific settings differ from this request. "
                         "Restore the saved settings, or use a separate project for a different scientific product.")


def run_automation(
    config: AutomationConfig,
    *,
    preflight_state: AutomationRunState | None = None,
    progress_callback: ProgressCallback | None = None,
    stop_event: Any = None,
) -> AutomationRunState:
    """Run the tile-by-tile automation workflow."""
    normalized = normalize_automation_config(config)
    from swotflow.verification.download import assert_project_not_reset
    assert_project_not_reset(Path(normalized.project_root) / "00_logs")
    with automation_lock(normalized.project_root), keep_system_awake(
        enabled=normalized.prevent_system_sleep,
        keep_display_awake=normalized.prevent_display_sleep,
    ):
        if preflight_state is not None:
            validate_resume_settings(normalized, preflight_state)
        return _run_automation_normalized(
            normalized,
            preflight_state=preflight_state,
            progress_callback=progress_callback,
            stop_event=stop_event,
        )


def _run_automation_normalized(
    normalized: AutomationConfig,
    *,
    preflight_state: AutomationRunState | None = None,
    progress_callback: ProgressCallback | None = None,
    stop_event: Any = None,
) -> AutomationRunState:
    """Run automation with a normalized config while the caller owns power policy."""
    if (normalized.base_config.get("automation", {}).get("lite_expected_sources_sha256")
            and preflight_state is not None and not preflight_state.preflight_ok and not preflight_state.stage_results):
        preflight_state = None  # The previous preflight failed before executing any stage.
    if normalized.process_by_year:
        from swotflow.processing.automation_years import run_yearly_automation
        return run_yearly_automation(normalized, preflight_state=preflight_state,
                                     progress_callback=progress_callback, stop_event=stop_event)
    state = preflight_state if preflight_state is not None else _preflight_automation(normalized, build_download_preview, progress_callback)
    if not state.preflight_ok:
        return state
    state.config = normalized
    state.started_at = now_text()
    state.finished_at = ""
    state.stopped = False
    state.stop_reason = ""
    # Resume recomputes current run errors; previous failures remain in the
    # append-only stage history even after fresh reconciliation succeeds.
    state.errors = []
    if normalized.cleanup_enabled:
        state.warnings = [w for w in state.warnings if "Cleanup is disabled: files will accumulate" not in w]
    write_run_state(state)

    gdal_python = Path(str(normalized.base_config.get("gdal", {}).get("python", "")))
    plan_by_tile = {plan.tile: plan for plan in state.tile_plans}
    resume_completed = completed_stage_keys(state)
    latest_results = latest_stage_results_by_key(state)
    verified_mode = bool(normalized.base_config.get("download", {}).get("verified_downloads", False))
    frozen_selection = normalized.base_config.get("automation", {}).get("lite_expected_sources_sha256")

    def check_lite_selection(selection) -> None:
        if frozen_selection:
            from swotflow.verification.pipeline import digest
            if selection is None or digest(selection[1]) != frozen_selection:
                raise ValueError("NASA inputs differ from the saved Lite batch. Review the catalogue plan before mosaicking or uploading.")

    def stages_for_current_run() -> list[str]:
        stages = ["download", "duplicates", "extract", "raw_cleanup", "mosaic", "extracted_cleanup"]
        if normalized.include_upload:
            stages.extend(["upload", "ee_sync", "mosaic_cleanup"])
        return stages

    def run_active_tile(tile: str) -> bool:
        """Run every needed stage for one non-complete tile. Return True on failure."""
        tile_config = build_tile_config_dict(
            normalized.base_config,
            tile,
            state.run_dir,
            start_date=normalized.start_date,
            end_date=normalized.end_date,
            include_upload=normalized.include_upload,
        )
        tile_dir_path = tile_run_dir(state, tile)
        tile_config_path = tile_dir_path / "automation_config.yaml"
        verified_completed: set[str] = set()
        if verified_mode and tile_config_path.is_file():
            from swotflow.verification.resume import verified_resume_stages
            try:
                saved = yaml.safe_load(tile_config_path.read_text(encoding="utf-8")) or {}
                verified_completed, scan_id = verified_resume_stages(
                    tile_config, saved, {s for t, s in resume_completed if t == tile}, normalized.project_root)
                if scan_id:
                    tile_config.setdefault("mosaic", {})["selection_scan_id"] = scan_id
            except (OSError, ValueError, sqlite3.Error, yaml.YAMLError) as exc:
                if progress_callback is not None:
                    progress_callback(tile, "resume", "warning", f"Revalidating upstream stages: {exc}")
        if frozen_selection and "download" in verified_completed:
            from swotflow.verification.pipeline import catalogue_selection
            check_lite_selection(catalogue_selection(project_manifest_path(tile_config, "download", "manifest_csv").parent,
                                                     tile_config["download"], tile_config["mosaic"]["selection_scan_id"]))
        write_tile_config(tile_config, tile_config_path)
        tile_failed = False
        for stage in stages_for_current_run():
            if stop_event is not None and stop_event.is_set():
                state.stopped = True
                break
            if ((tile, stage) in resume_completed and not verified_mode) or stage in verified_completed:
                if progress_callback is not None:
                    progress_callback(
                        tile,
                        stage,
                        "skipped",
                        ("Resuming saved NASA selection: current local outputs and source checksums verified; no re-download."
                         if verified_mode else "Stage already completed in this automation run; skipping during resume."),
                    )
                continue
            if progress_callback is not None:
                progress_callback(tile, stage, "running", f"Starting {stage}")
            if normalized.base_config.get("automation", {}).get("yearly_batch", False):
                from swotflow.processing.automation_years import storage_reserve_failure
                blocked = storage_reserve_failure(state, tile_config, tile, stage)
                if blocked is not None:
                    append_stage_result(state, blocked)
                    latest_results[(tile, stage)] = blocked
                    state.stopped = True
                    if progress_callback is not None:
                        progress_callback(tile, stage, blocked.status, blocked.message)
                    return True
            if stage.endswith("_cleanup"):
                from swotflow.verification.retention import mosaic_cleanup_enabled
                enabled = (mosaic_cleanup_enabled(tile_config, legacy_enabled=normalized.cleanup_enabled)
                           if stage == "mosaic_cleanup" else normalized.cleanup_enabled)
                if enabled:
                    result = execute_cleanup_result(state, tile_config, tile, stage)
                else:
                    result = stage_skipped_result(state, tile, stage, "Cleanup disabled for this automation run.")
            elif stage == "download":
                result = execute_download_result(
                    state,
                    tile,
                    tile_config_path,
                    progress_callback=progress_callback,
                    stop_event=stop_event,
                )
            else:
                result = execute_command_result(
                    state,
                    tile,
                    stage,
                    tile_config_path,
                    gdal_python,
                    progress_callback=progress_callback,
                )
            append_stage_result(state, result)
            latest_results[(tile, stage)] = result
            if verified_mode and stage == "download" and result.status == "success":
                from swotflow.verification.pipeline import catalogue_selection
                selection = catalogue_selection(project_manifest_path(tile_config, "download", "manifest_csv").parent,
                                                tile_config.get("download", {}))
                check_lite_selection(selection)
                if selection is not None:
                    tile_config.setdefault("mosaic", {})["selection_scan_id"] = selection[0]
                    write_tile_config(tile_config, tile_config_path)
            if progress_callback is not None:
                progress_callback(tile, stage, result.status, result.message)
            if result.status == "failed":
                tile_failed = True
                break
        return tile_failed

    deferred_retry_tiles: list[str] = []
    stop_after_failure = False
    for tile in normalized.utm_tiles:
        plan = plan_by_tile.get(tile)
        if stop_event is not None and stop_event.is_set():
            state.stopped = True
            break
        if not verified_mode and plan is not None and plan.classification == "already complete" and plan.pending_downloads == 0:
            if not catch_up_completed_cleanup(state, progress_callback=progress_callback, stop_event=stop_event, tiles=[tile]):
                state.stopped = True
                break
            resume_completed = completed_stage_keys(state)
            for stage in stages_for_current_run():
                if stage in {"upload", "ee_sync", "mosaic_cleanup"} and not normalized.include_upload:
                    continue
                if (tile, stage) in resume_completed:
                    if progress_callback is not None:
                        progress_callback(
                            tile,
                            stage,
                            "skipped",
                            "Stage already recorded as complete in this automation run.",
                        )
                    continue
                result = stage_skipped_result(
                    state,
                    tile,
                    stage,
                    (
                        "Tile already complete for this requested date range; "
                        "cleanup is not rerun during resume."
                    ),
                )
                append_stage_result(state, result)
                latest_results[(tile, stage)] = result
                if progress_callback is not None:
                    progress_callback(tile, stage, result.status, result.message)
            continue

        tile_failed = run_active_tile(tile)
        if state.stopped:
            break
        retryable_download = is_retryable_download_failure(latest_results.get((tile, "download")))
        if tile_failed and retryable_download:
            deferred_retry_tiles.append(tile)
        if tile_failed and not normalized.continue_on_tile_failure and not retryable_download:
            stop_after_failure = True
            break

    for retry_pass in range(1, normalized.deferred_download_retry_passes + 1):
        if state.stopped or stop_after_failure or not deferred_retry_tiles:
            break
        retry_tiles = list(dict.fromkeys(deferred_retry_tiles))
        deferred_retry_tiles = []
        for tile in retry_tiles:
            if stop_event is not None and stop_event.is_set():
                state.stopped = True
                break
            latest_download = latest_results.get((tile, "download"))
            if not is_retryable_download_failure(latest_download):
                continue
            if progress_callback is not None:
                progress_callback(
                    tile,
                    "download",
                    "running",
                    (
                        "Retrying deferred CMR/download search failure "
                        f"(pass {retry_pass}/{normalized.deferred_download_retry_passes})"
                    ),
                )
            tile_failed = run_active_tile(tile)
            if state.stopped:
                break
            retryable_download = is_retryable_download_failure(latest_results.get((tile, "download")))
            if tile_failed and retryable_download:
                deferred_retry_tiles.append(tile)
            if tile_failed and not normalized.continue_on_tile_failure and not retryable_download:
                stop_after_failure = True
                break

    if frozen_selection:
        # A failed input stage must never enter the annual engine's upload repair path.
        for stage in ("download", "extract"):
            result = latest_results.get((normalized.utm_tiles[0], stage))
            if result and result.status == "failed":
                state.errors.append(result.message)
                state.finished_at = now_text()
                write_run_state(state)
                return state
    execute_deferred_upload_repair_if_needed(
        state, normalized, gdal_python, progress_callback=progress_callback, stop_event=stop_event)

    final_cleanup = execute_final_verified_mosaic_cleanup_if_needed(state, normalized)
    if final_cleanup is not None:
        append_stage_result(state, final_cleanup)
        if progress_callback is not None:
            progress_callback(
                final_cleanup.tile,
                final_cleanup.stage,
                final_cleanup.status,
                final_cleanup.message,
            )

    if normalized.include_upload:
        unresolved = retryable_upload_candidates(
            normalized.base_config,
            normalized.utm_tiles,
        )
        unresolved_tiles: set[str] = set()
        for path in unresolved:
            metadata = parse_swot_l2_hr_raster_metadata(path)
            if metadata is None:
                continue
            try:
                unresolved_tiles.update(
                    normalize_utm_tiles([metadata.fields.get("coordinate_system", "")])
                )
            except ValueError:
                continue
        state.unresolved_upload_count = len(unresolved)
        state.unresolved_upload_tiles = sorted(unresolved_tiles)

    if verified_mode and not state.stopped:
        reconcile_verified_run(state)
    if state.stopped and stop_event is not None and stop_event.is_set():
        state.stop_reason = getattr(stop_event, "stop_reason", "Stop signal received; initiating action was not recorded.")
    state.finished_at = now_text()
    write_run_state(state)
    return state


def reconcile_verified_run(state: AutomationRunState) -> None:
    """Finish verified runs with explicit per-scope accounting, never lifetime counts."""
    from swotflow.catalog.history import CatalogHistory
    from swotflow.verification.pipeline import VerificationStore, load_inventory, pending_local_inputs, project_report, save_report
    config = state.config.base_config
    store = VerificationStore(project_manifest_path(config, "download", "manifest_csv").parent)
    ledger = CatalogHistory(store.logs / "nasa_catalog_history.sqlite3")
    inventory = load_inventory(store, str(config.get("destination_parent", "")))
    from swotflow.core.temporal import acquisition_scope
    ownership = acquisition_scope(config)
    state.deferred_uploads = []
    for tile in state.config.utm_tiles:
        started = now_text()
        try:
            scans = [r for r in ledger.scans() if r["status"] == "complete" and
                     (scope := json.loads(r["scope"])).get("start") == state.config.start_date and
                     scope.get("end") == state.config.end_date and scope.get("tiles") == [tile] and
                     all(scope.get(key, "") == ownership.get(key, "")
                         for key in ("acquisition_start_date", "acquisition_end_date"))]
            if not scans:
                raise ValueError("No complete retained NASA search for this exact tile/date scope")
            if not state.config.include_upload:
                # Keep local-only runs explicit. They cannot certify an EE dataset.
                missing = pending_local_inputs(store, ledger.snapshot(scans[0]["id"]))
                if missing:
                    raise ValueError(f"{len(missing)} preferred inputs lack mosaic receipts; first: {missing[0]}")
                message = "Local input receipts accounted for; EE upload and pixel verification remain pending."
                status = "warning"
            else:
                if not inventory:
                    raise ValueError("No complete current EE metadata snapshot; sync before reconciliation")
                from swotflow.processing.reconciliation_catalogue import refresh_stale_catalogue
                scan, refreshed = refresh_stale_catalogue(
                    config, Path(state.config.project_root), tile,
                    state.config.start_date, state.config.end_date, scans[0], ledger)
                report = project_report(Path(state.config.project_root), store, scan["id"], inventory)
                report["catalogue_refresh"] = {
                    "performed": refreshed, "mode": "metadata_only",
                    "previous_scan_id": scans[0]["id"], "scan_id": scan["id"],
                }
                from swotflow.processing.upload_recovery import retained_upload_exceptions
                deferred = retained_upload_exceptions(report, store, config)
                report["deferred_uploads"] = deferred
                path = save_report(store, report)
                if not report["input_accounting_complete"] and not deferred:
                    raise ValueError(f"Exact-input accounting is incomplete; inspect {path}")
                if deferred:
                    state.deferred_uploads.extend(deferred)
                    status = "warning"
                    message = (f"{len(deferred)} upload(s) retained awaiting verification or recovery; exact preferred inputs "
                               f"are represented by verified EE revisions or unchanged local mosaics. "
                               f"EE completeness is NOT achieved. Later years may continue. {path}")
                else:
                    status = "success" if report["pixel_verification_complete"] else "warning"
                    message = (("NASA catalogue metadata automatically refreshed. " if refreshed else "")
                               + f"Recorded input accounting complete. Full pixel checks {'passed' if status == 'success' else 'remain pending'}. {path}")
            if status == "warning":
                state.warnings.append(f"{tile}: {message}")
            result = AutomationStageResult(state.run_id, tile, "reconciliation", status, started, now_text(), message=message)
        except Exception as exc:
            message = str(exc)
            state.errors.append(f"{tile}: reconciliation incomplete: {message}")
            result = AutomationStageResult(state.run_id, tile, "reconciliation", "failed", started, now_text(), return_code=2, message=message)
        if ownership:
            result.period_start = state.config.start_date
            result.period_end = state.config.end_date
        append_stage_result(state, result)
    state.unresolved_upload_count = max(state.unresolved_upload_count, len(state.deferred_uploads))
    write_run_state(state)
