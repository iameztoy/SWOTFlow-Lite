"""Copy user choices into a fresh Lite project without transferring work or credentials."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import json
import math
from pathlib import Path, PureWindowsPath
import re
import sqlite3

from swotflow.earthengine.cloud.config import CloudConfig
from swotflow.processing.download import normalize_utm_tiles, validate_date_text
from swotflow.processing.encoding import COMPRESSION_LABEL_BY_VALUE
from swotflow.project.lock import automation_lock
from swotflow.project.model import PROJECT_FOLDERS, config_for_project, load_project, save_project
from swotflow_lite import __version__, project as model
from swotflow_lite.handoff import settings_lock
from swotflow_lite.overlap import completion_mode
from swotflow_lite.portable import _destination_ok, _linked

FORMAT = "SWOTFlow project settings"
MAX_BYTES = 256 * 1024
# Only explicit controls are portable. Never serialize project.yaml, session
# state, manual manifests, credentials, worker config or future fields by default.
FIELDS = {
    "download": {"utm_tiles": list, "start_date": str, "end_date": str, "threads": int, "batch_size": int},
    "extract": {"workers": int},
    "mosaic": {"grouping_mode": str, "compression": str, "workers": int},
    "gdal": {"python": str},
    "upload": {"max_active_ingestions": int},
    "cloud_upload": {"project": str, "bucket": str, "prefix": str, "staging_limit_gib": float,
                     "concurrent_uploads": int, "shared_bucket": bool, "numeric_orbit_ids": bool,
                     "delete_after_verification": bool},
    "lite": {
        "batch_mosaics": int, "batch_source_gib": float, "max_prepared_gib": float, "min_free_gib": float,
        "zone_batch_window": str, "mode": str, "start_after_plan": bool, "cleanup_intermediates": bool,
        "cleanup_mosaics": bool, "overlap_ee_ingestion": bool, "prepare_one_ahead": bool,
        "max_pending_batches": int, "recover_staging": bool, "process_verified_groups": bool,
        "download_during_cleanup": bool, "prepare_during_cleanup": bool, "adaptive_downloads": bool,
        "retry_groups": bool, "unattended_recovery": bool,
    },
}


def _text(value):
    return type(value) is str and len(value) <= 4096 and all(ch.isprintable() for ch in value)


def _values(data, types):
    if not isinstance(data, dict) or data.keys() != types.keys():
        raise ValueError("Unexpected or missing settings. Export a new settings file from SWOTFlow.")
    for key, kind in types.items():
        value = data[key]
        valid = type(value) is kind
        if kind is float:
            valid = type(value) in (float, int) and 0 < value <= 1e15 and math.isfinite(value)
        if kind is str:
            valid = _text(value)
        if not valid:
            raise ValueError(f"Invalid value in the settings file for {key}.")


def validate(document):
    _values(document, {"format": str, "schema": int, "version": str, "source_folder": str,
                       "project_folders": dict, "settings": dict})
    if document["format"] != FORMAT or document["schema"] != 1:
        raise ValueError("Choose a supported SWOTFlow settings JSON file.")
    if document["project_folders"] != PROJECT_FOLDERS:
        raise ValueError("Only the standard project-relative data folders can be imported.")
    data = document["settings"]
    if data.keys() != FIELDS.keys() | {"destination_parent"}:
        raise ValueError("This file is missing settings or contains unsupported sections.")
    for section, fields in FIELDS.items():
        _values(data[section], fields)
    download = data["download"]
    tiles = download["utm_tiles"]
    if not all(_text(tile) for tile in tiles) or normalize_utm_tiles(tiles) != tiles:
        raise ValueError("Check the UTM tiles in the settings file.")
    first, last = download["start_date"], download["end_date"]
    dates = [validate_date_text(value, "date") for value in (first, last) if value]
    if len(dates) == 2 and dates[0] > dates[1]:
        raise ValueError("The first acquisition date is after the last date.")
    if data["mosaic"]["compression"] not in COMPRESSION_LABEL_BY_VALUE:
        raise ValueError("Unknown compression setting.")
    model.validate_options({**data, "extract": {"target_crs_mode": "original", **data["extract"]}})
    if data["upload"]["max_active_ingestions"] < 0:
        raise ValueError("Maximum active EE ingestions cannot be negative.")
    # Prepare-only projects can have blank Cloud fields. Validate any provided
    # values using the same rules as the Cloud tab without contacting Google.
    cloud = dict(data["cloud_upload"])
    for key, default in (("project", "unconfigured-project"), ("bucket", "unconfigured-bucket"),
                         ("prefix", "unconfigured-prefix")):
        cloud[key] = cloud[key] or default
    CloudConfig.from_dict(cloud).validate()
    destination = data["destination_parent"]
    if not _text(destination) or (destination and not re.fullmatch(
            r"projects/[A-Za-z0-9._-]+/assets/[\w.-]+(?:/[\w.-]+)*", destination)):
        raise ValueError("Check the Earth Engine ImageCollection ID in Cloud.")
    python = data["gdal"]["python"]
    if python and (python.startswith(("\\\\", "//")) or "://" in python or
                   not re.fullmatch(r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?", PureWindowsPath(python).name, re.I)):
        raise ValueError("Use a trusted local GDAL Python path or leave it blank.")
    return document


def snapshot(project, config):
    values = {"destination_parent": config.get("destination_parent", "")}
    for section, fields in FIELDS.items():
        source = config[section]
        if section == "lite":
            source = {**model.LITE_DEFAULTS, **source}
        values[section] = {key: deepcopy(source[key]) for key in fields if key in source}
    values["cloud_upload"].setdefault("shared_bucket", False)
    return validate(dict(format=FORMAT, schema=1, version=__version__, source_folder=str(project.root),
                         project_folders=dict(PROJECT_FOLDERS), settings=values))


def read(path: Path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate setting in the file.")
        return obj

    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Choose a small settings JSON file, not a transfer archive.")
    try:
        document = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Choose a settings JSON created with Export settings.") from None
    return validate(document)


def export(path: Path, document):
    validate(document)
    if path.suffix.lower() != ".json" or path.is_symlink():
        raise ValueError("Save the settings as a separate JSON file.")
    if path.exists():
        try:
            read(path)
        except ValueError:
            raise ValueError("Choose a new file. Existing project records cannot be replaced with settings.") from None
    model.write_json(path, document)


def _unused(project):
    """Exclude plans, held transfers, real inputs, stages and any recorded work."""
    root = project.root
    if project.download_history or project.config.get("lite", {}).get("schema_version") != 1:
        return False
    allowed = {"project.yaml", "swotflow.sqlite3", "swotflow.sqlite3-wal", "swotflow.sqlite3-shm",
               "00_logs/lite_statistics.json", "00_logs/.lite-settings.lock", "00_logs/.lite.lock",
               "00_logs/.automation.lock"}
    for folder in (root, *(root / name for name in PROJECT_FOLDERS.values())):
        if not folder.is_dir() or _linked(folder):
            return False
        for entry in folder.iterdir():
            rel = entry.relative_to(root).as_posix()
            if _linked(entry) or (rel not in PROJECT_FOLDERS.values() and rel not in allowed):
                return False
    with closing(sqlite3.connect((root / "swotflow.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        # A first Statistics refresh initializes each empty CSV dataset once.
        # Only those revisions can be present in a new, unused project.
        meta = dict(db.execute("SELECT key, value FROM metadata"))
        empty_initializations = sum(key.startswith("dataset_initialized:") and value.startswith("csv:")
                                    for key, value in meta.items())
        return (meta.get("revision") == str(empty_initializations)
                and db.execute("SELECT 1 FROM records LIMIT 1").fetchone() is None)


def can_use_open_project(project, document):
    if project is None or project.root == Path(document["source_folder"]):
        return False
    try:
        return _unused(project)
    except (OSError, sqlite3.Error):
        return False


def import_settings(document, destination: Path, *, current=None, gdal=None):
    """Create new folders or reuse an open, unused target. Never alter the source."""
    validate(document)
    if destination.exists() and _linked(destination):
        raise ValueError("Choose a project folder directly instead of a link.")
    root = destination.resolve()
    if root == Path(document["source_folder"]):
        raise ValueError("Choose a different project folder for these settings.")
    settings = deepcopy(document["settings"])
    if gdal is not None:
        settings["gdal"]["python"] = gdal
        validate({**document, "settings": settings})
    if current is None or current.root.resolve() != root:
        _destination_ok(root)
        current = model.create(root, root.name)
    if not can_use_open_project(current, document):
        raise ValueError("Choose a new, empty folder. This project may already contain work.")
    with model.lite_lock(root), settings_lock(root), automation_lock(root):
        target = load_project(root, read_only=True)
        if target.config != current.config or not _unused(target):
            raise ValueError("The target project changed. Reopen it and check before importing.")
        config = config_for_project(target.config, root)
        config["destination_parent"] = settings.pop("destination_parent")
        for section, values in settings.items():
            config[section].update(values)
        config["upload"].update(backend="gcs", completion_mode=completion_mode(config))
        config["cloud_upload"]["auth_mode"] = "browser"
        config["cleanup"].update(mosaics_enabled=config["lite"]["cleanup_mosaics"],
                                 mosaic_policy="confirmed_ingestion")
        target.config = config
        save_project(target, atomic=True)
    return target
