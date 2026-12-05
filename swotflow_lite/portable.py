"""Offline, single-writer checkpoints for moving a Lite project between computers."""
from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager, ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import tempfile
from typing import Callable
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import yaml

from swotflow.earthengine.cloud.journal import read_rows
from swotflow.project import relocation
from swotflow.project.database import DATABASE_FILE_NAME, DATASET_BY_FILENAME
from swotflow.project.lock import _operation_lock, automation_lock, upload_lock, download_folder_lock
from swotflow.project.model import PROJECT_FOLDERS, config_for_project
from swotflow_lite import __version__
from swotflow_lite.app_update import safe_name
from swotflow_lite.handoff import PARKED, RECEIVED, assert_writable, cloud_destination, settings_lock
from swotflow_lite.project import defaults_path, write_json


MANIFEST = "lite-checkpoint.json"
DATABASES = {DATABASE_FILE_NAME, *("00_logs/" + name for name in (
    "cloud_uploads.sqlite3", "download_verification.sqlite3", "workflow_verification.sqlite3",
    "nasa_catalog_history.sqlite3"))}
DATA = ("01_raw_downloads", "02_extracted_geotiffs", "03_mosaics")
LOG_FILES = set(DATASET_BY_FILENAME) | {"lite_plan.json", "verification_ee_inventory.json",
    "collection_reset.json", "lite_cleanup.csv", "automation_run.json", "automation_run.csv",
    "group_config.yaml", "automation_config.yaml", "config.yaml", "extract.yaml", "mosaic.yaml",
    "download_preview.csv", "extract_errors.csv", "mixed_crid_report.csv", "mixed_crid_mosaics.csv"}
BLOCK = 4 * 1024 * 1024
Progress = Callable[[str], None]


def _included(name: str) -> bool:
    parts = PurePosixPath(name).parts
    if not parts or not safe_name(name):
        return False
    if name in DATABASES or name == "project.yaml":
        return True
    leaf = parts[-1]
    if len(parts) < 2:
        return False
    if parts[0] in DATA:
        return leaf.lower().endswith((".nc", ".nc4", ".tif", ".tiff", ".tfw", ".tifw", ".wld",
                                      ".aux.xml", ".aux", ".msk", ".ovr", ".prj", ".part")) or (
            parts[0] == DATA[0] and leaf.startswith("partial_"))
    if parts[0] == "profiles":
        return len(parts) == 2 and leaf.endswith(".json")
    if parts[0] != "00_logs":
        return False
    if len(parts) == 3 and parts[1] in {"manual_batches", "lite_plan_history"}:
        return leaf.endswith(".json")
    if len(parts) > 2 and parts[1] != "lite_runs":
        return False
    return leaf in LOG_FILES or bool(re.fullmatch(r"swot_duplicate_removal_[0-9_]+\.txt", leaf))


def _linked(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _scan(root: Path) -> list[Path]:
    document = relocation.read_document(root)
    if document["config"].get("lite", {}).get("schema_version") != 1:
        raise ValueError("Choose a saved Lite project.")
    relocation.assert_project_location(root / "project.yaml", document)
    if not (root / DATABASE_FILE_NAME).is_file():
        raise ValueError("The project's authoritative history database is missing.")
    files = [root / "project.yaml", root / DATABASE_FILE_NAME]
    for folder in ("00_logs", *DATA, "profiles"):
        start = root / folder
        if not start.exists():
            continue
        if _linked(start):
            raise ValueError(f"Transfer needs a physical project directory: {start}")
        def fail(error: OSError) -> None:
            raise error
        for directory, children, names in os.walk(start, onerror=fail):
            parent = Path(directory)
            if parent == root / "00_logs":
                children[:] = [n for n in children if n in {"manual_batches", "lite_plan_history", "lite_runs"}]
            for child in children:
                if _linked(parent / child):
                    raise ValueError(f"Linked project directory requires review: {parent / child}")
            for name in sorted(names):
                path = parent / name
                if _included(path.relative_to(root).as_posix()):
                    files.append(path)
    for path in files:
        if _linked(path) or not path.is_file():
            raise ValueError(f"Linked or unsupported project file: {path}")
    return sorted(files)


def _check_config(document: dict, root: Path) -> None:
    config = document["config"]
    expected = config_for_project(config, root)
    if not relocation.same_path(config["input_folder"], expected["input_folder"]):
        raise ValueError("The upload input folder is outside the saved project layout.")
    for section, keys in (("processing", ("root", "database", "logs", "raw_downloads", "extracted_geotiffs", "mosaics")),
                          ("download", ("output_folder", "report_csv", "manifest_csv")),
                          ("duplicates", ("input_folder", "log_folder")),
                          ("extract", ("input_folder", "output_folder", "manifest_csv", "errors_csv")),
                          ("mosaic", ("input_folder", "output_folder", "report_csv", "manifest_csv", "mixed_crid_report_csv")),
                          ("artifacts", ("logs_dir", "artifacts_dir", "report_csv", "ee_asset_inventory_csv"))):
        for key in keys:
            if not relocation.same_path(config[section][key], expected[section][key]):
                raise ValueError(f"The project uses an external {section}.{key}. Transfer needs project-owned data folders.")


@contextmanager
def _quiescent(root: Path):
    with ExitStack() as locks:
        locks.enter_context(_operation_lock(root / "00_logs/.lite.lock", "Wait for the current Lite stage to finish."))
        locks.enter_context(settings_lock(root))
        locks.enter_context(automation_lock(root))
        locks.enter_context(upload_lock(root / "00_logs"))
        locks.enter_context(download_folder_lock(root / DATA[0]))
        yield


@dataclass
class Inventory:
    root: Path
    files: list[Path]
    size: int
    database_workspace: int
    groups: Counter
    states: Counter
    pending_hashes: dict[Path, str]
    reserve: int

    def summary(self) -> str:
        return (f"{len(self.files):,} files · approximately {self.size / 2**30:.2f} GiB unpacked.\n"
                f"Raw files and sidecars: {self.groups[DATA[0]]:,}. Extracted: {self.groups[DATA[1]]:,}. "
                f"Mosaics and sidecars: {self.groups[DATA[2]]:,}.\n"
                f"Last recorded in Earth Engine: {self.states['VERIFIED']:,} verified. "
                f"Other upload records: {sum(self.states.values()) - self.states['VERIFIED']:,}.")


def _inventory(root: Path) -> Inventory:
    document = relocation.read_document(root)
    _check_config(document, root)
    files = _scan(root)
    sizes, databases = [], []
    for path in files:
        size = path.stat().st_size
        if path.suffix == ".sqlite3":
            with closing(relocation._readonly_database(path)) as db:
                size = db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0]
            databases.append(size)
        sizes.append(size)
    rows = read_rows(root / "00_logs/cloud_uploads.sqlite3")
    _check_history(root, rows)
    from swotflow.verification.pipeline import VerificationStore, auxiliary_hashes
    store = VerificationStore(root / "00_logs")
    required = {}
    for row in rows:
        if row["state"] == "VERIFIED":
            continue
        path = Path(row["local_file"])
        if not path.is_absolute() or not path.resolve().is_relative_to(root / DATA[2]):
            raise ValueError("Upload history references a mosaic outside this project: " + path.name)
        if row.get("manual_import"):
            plan_path = Path(row["manual_import"]["plan_path"])
            if not plan_path.is_relative_to(root / "00_logs/manual_batches") or not plan_path.is_file():
                raise ValueError(f"Missing project-owned manual batch plan for {path.name}. Restore it before exporting.")
        if path.is_file():
            if path.stat().st_size != row["size"]:
                raise ValueError("Pending TIFF differs from its upload receipt: " + path.name)
            required[path] = row["sha256"]
            proof = store.artifact(path)
            if not proof or proof.get("sha256") != row["sha256"] or proof.get("sources") != row["receipt"].get("sources"):
                raise ValueError("Pending TIFF has no matching source and upload receipts: " + path.name)
            if auxiliary_hashes(path) != proof.get("auxiliary_hashes", {}):
                raise ValueError("Pending TIFF sidecars differ from the saved mosaic receipt: " + path.name)
            required.update((Path(name), sha) for name, sha in proof.get("auxiliary_hashes", {}).items())
        elif not (row.get("generation") or row.get("operation") or row.get("manual_import")):
            raise ValueError("Restore the pending TIFF before exporting: " + path.name)
    return Inventory(root, files, sum(sizes), max(databases, default=0),
                     Counter(p.relative_to(root).parts[0] for p in files), Counter(r["state"] for r in rows),
                     required, int(float(document["config"]["lite"]["min_free_gib"]) * 2**30))


def _check_history(root: Path, rows: list[dict]) -> None:
    """Detect missing authoritative evidence before packaging or publishing an import."""
    logs = root / "00_logs"
    plan = logs / "lite_plan.json"
    if plan.is_file():
        scans = {s["scan_id"] for s in json.loads(plan.read_text(encoding="utf-8")).get("scans", []) if s.get("scan_id")}
        if scans:
            with closing(relocation._readonly_database(logs / "nasa_catalog_history.sqlite3")) as db:
                complete = {r[0] for r in db.execute("SELECT scan FROM completions WHERE status='complete'")}
            if scans - complete:
                raise ValueError("The saved plan is missing a completed NASA catalogue receipt.")
    if rows and not (logs / "workflow_verification.sqlite3").is_file():
        raise ValueError("Cloud upload records are missing their workflow verification database.")
    if not (logs / "cloud_uploads.sqlite3").is_file():
        with closing(relocation._readonly_database(root / DATABASE_FILE_NAME)) as db:
            if db.execute("SELECT 1 FROM records WHERE dataset='upload_report' LIMIT 1").fetchone():
                raise ValueError("The project has upload history but its Cloud upload journal is missing.")
    workflow = logs / "workflow_verification.sqlite3"
    if workflow.is_file() and not (logs / "download_verification.sqlite3").is_file():
        with closing(relocation._readonly_database(workflow)) as db:
            if db.execute("SELECT 1 FROM artifacts WHERE stage='extract' LIMIT 1").fetchone():
                raise ValueError("Extraction receipts are missing their NASA download verification database.")


def preview(root: Path) -> Inventory:
    root = root.resolve()
    with _quiescent(root):
        assert_writable(root)
        return _inventory(root)


def _copy_bytes(source, target) -> str:
    checksum = hashlib.sha256()
    while chunk := source.read(BLOCK):
        target.write(chunk)
        checksum.update(chunk)
    return checksum.hexdigest()


def _check_space(folder: Path, required: int) -> None:
    if shutil.disk_usage(folder).free < required:
        raise ValueError(f"Choose a drive with at least {required / 2**30:.2f} GiB free for this transfer.")


def _check_private(value) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if item and str(key).casefold() in {"password", "private_key", "client_secret", "refresh_token",
                    "access_token", "authorization", "session_uri", "credentials", "service_account_key"}:
                raise ValueError("A settings or history file contains private credentials. Remove them before exporting.")
            _check_private(item)
    elif isinstance(value, list):
        for item in value:
            _check_private(item)


def _check_document(path: Path) -> None:
    if path.suffix not in {".json", ".yaml", ".yml"}:
        return
    with path.open(encoding="utf-8") as stream:
        value = json.load(stream) if path.suffix == ".json" else yaml.safe_load(stream)
    _check_private(value)
    if path.parent.name == "profiles" and not (isinstance(value, dict) and isinstance(value.get("tiles"), list)):
        raise ValueError(f"{path.name} is not a Lite tile profile. Move it outside profiles before exporting.")


def export_project(root: Path, archive: Path, progress: Progress = lambda _: None) -> Path:
    """Seal the source before publishing its ZIP. Failures leave the source resumable."""
    root, archive = root.resolve(), archive.resolve()
    if archive.is_relative_to(root) or archive.exists():
        raise ValueError("Choose a new ZIP filename outside the project.")
    with _quiescent(root):
        assert_writable(root)
        inv = _inventory(root)
        reserve = inv.reserve if archive.parent.stat().st_dev == root.stat().st_dev else 0
        _check_space(archive.parent, inv.size + inv.database_workspace + reserve + 1024 * len(inv.files))
        token = uuid4().hex
        manifest = {"format": 1, "id": token, "version": __version__, "root": str(root),
                    "reserve": inv.reserve, "files": {}}
        with tempfile.TemporaryDirectory(dir=archive.parent, prefix=".lite-export-") as work:
            staged = Path(work) / "checkpoint.zip"
            with ZipFile(staged, "x", allowZip64=True) as bundle:
                for index, original in enumerate(inv.files, 1):
                    name = original.relative_to(root).as_posix()
                    if index == 1 or index % 50 == 0 or original.suffix == ".sqlite3":
                        progress(f"Packing {index:,}/{len(inv.files):,} · {original.name}")
                    source = original
                    if name in DATABASES:
                        source = Path(work) / "snapshot.sqlite3"
                        relocation._backup(original, source)
                    _check_document(source)
                    before = source.stat()
                    info = ZipInfo(name)
                    info.compress_type = ZIP_STORED if name.split("/")[0] in DATA else ZIP_DEFLATED
                    with source.open("rb") as reader, bundle.open(info, "w", force_zip64=True) as writer:
                        checksum = _copy_bytes(reader, writer)
                    after = source.stat()
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        raise ValueError("A project file changed during export: " + name)
                    if original in inv.pending_hashes and checksum != inv.pending_hashes[original]:
                        raise ValueError("Pending TIFF failed its saved SHA-256 check: " + name)
                    manifest["files"][name] = [before.st_size, checksum, before.st_mtime_ns]
                    if source != original:
                        source.unlink()
                bundle.writestr(MANIFEST, json.dumps(manifest), compress_type=ZIP_DEFLATED)
            with staged.open("rb+") as output:
                os.fsync(output.fileno())
            # Reserve the chosen name without replacing somebody else's archive.
            with archive.open("xb"):
                pass
            try:
                write_json(root / PARKED, {"id": token, "archive": archive.name})
                os.replace(staged, archive)
            except BaseException:
                (root / PARKED).unlink(missing_ok=True)
                archive.unlink(missing_ok=True)
                raise
    return archive


def cancel_export(root: Path) -> None:
    """Release the sender and record cancellation for this user's local imports."""
    with _quiescent(root.resolve()):
        marker = root / PARKED
        token = json.loads(marker.read_text(encoding="utf-8"))["id"]
        claim = _claim_path(token)
        claim.parent.mkdir(parents=True, exist_ok=True)
        with _operation_lock(claim.with_suffix(".lock"), "This checkpoint is being imported."):
            if claim.is_file() and json.loads(claim.read_text(encoding="utf-8")).get("state") != "cancelled":
                raise ValueError("This checkpoint was already imported on this computer. Use the receiving copy.")
            write_json(claim, {"state": "cancelled"})
            marker.unlink()


def _claim_path(token: str) -> Path:
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
        raise ValueError("Invalid checkpoint identifier.")
    return defaults_path().parent / "transfers" / (token + ".json")


def _manifest(bundle: ZipFile) -> dict:
    from swotflow_lite.update_boot import version_key
    names = set()
    for info in bundle.infolist():
        name = info.filename
        if ((name != MANIFEST and not _included(name)) or name.casefold() in names
                or stat.S_IFMT(info.external_attr >> 16) not in {0, stat.S_IFREG}):
            raise ValueError(f"Unexpected, duplicate or unsafe entry in checkpoint: {name}")
        names.add(name.casefold())
    if MANIFEST not in names or bundle.getinfo(MANIFEST).file_size > 64 * 1024**2:
        raise ValueError("Missing or oversized Lite checkpoint manifest.")
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate key in checkpoint manifest.")
        return result
    manifest = json.loads(bundle.read(MANIFEST), object_pairs_hook=unique)
    if manifest.get("format") != 1 or version_key(manifest["version"]) > version_key(__version__):
        raise ValueError("Update Lite before importing this checkpoint.")
    _claim_path(manifest["id"])
    if type(manifest.get("reserve")) is not int or manifest["reserve"] < 0:
        raise ValueError("Invalid checkpoint disk reserve.")
    files = manifest["files"]
    if (set(files) != set(bundle.namelist()) - {MANIFEST}
            or not {"project.yaml", DATABASE_FILE_NAME} <= files.keys()):
        raise ValueError("The checkpoint is incomplete.")
    for name, (size, sha, mtime) in files.items():
        if (type(size) is not int or size != bundle.getinfo(name).file_size
                or not re.fullmatch(r"[0-9a-f]{64}", sha) or type(mtime) is not int):
            raise ValueError(f"Invalid checkpoint file record: {name}")
    return manifest


def _remap_cloud(db_path: Path, mapper: relocation.PathMapper) -> None:
    """Keep immutable manifests, receipt tokens, request IDs, generations and event history."""
    with closing(sqlite3.connect(db_path)) as db, db:
        for key, data in db.execute("SELECT asset,payload FROM uploads"):
            row = json.loads(data)
            row["local_file"] = mapper.text(row["local_file"])
            for record, field in (("report", "local_file"), ("manual_import", "plan_path")):
                if row.get(record, {}).get(field):
                    row[record][field] = mapper.text(row[record][field])
            db.execute("UPDATE uploads SET payload=? WHERE asset=?", (json.dumps(row, sort_keys=True), key))


def _runtime(config: dict, gdal: str) -> None:
    if "gdal" in config:
        config["gdal"]["python"] = gdal
    if "cloud_upload" in config:
        config["cloud_upload"]["auth_mode"] = "browser"


def local_gdal() -> str:
    from swotflow.core.gdal import DEFAULT_GDAL_PYTHON
    from swotflow_lite.update_boot import installation_root
    defaults = defaults_path()
    candidates = []
    if defaults.is_file():
        try:
            candidates.append(Path(json.loads(defaults.read_text(encoding="utf-8"))["gdal"]["python"]))
        except (ValueError, KeyError, TypeError):
            pass
    candidates.append(installation_root() / DEFAULT_GDAL_PYTHON)
    return next((str(path.resolve()) for path in candidates if path.is_file()), "")


def _restore_paths(stage: Path, destination: Path, manifest: dict, gdal: str, progress: Progress) -> dict:
    root = manifest["root"]
    project = relocation.read_document(stage)
    if (not relocation.same_path(project["project"]["root"], root)
            or project["config"].get("lite", {}).get("schema_version") != 1):
        raise ValueError("Checkpoint root or Lite project schema does not match the manifest.")
    mapper = relocation.PathMapper([(root, str(destination))])
    for name in manifest["files"]:
        path = stage / name
        if name in DATABASES:
            with closing(relocation._readonly_database(path)) as db:
                relocation._check_database(db, progress)
            if name == DATABASE_FILE_NAME:
                progress("Relocating the project history and checking its record counts…")
                relocation._remap_database(path, mapper, destination, progress)
            elif name == "00_logs/cloud_uploads.sqlite3":
                _remap_cloud(path, mapper)
            elif path.name in {"workflow_verification.sqlite3", "download_verification.sqlite3"}:
                relocation._remap_verification_database(path, mapper)
            continue
        if path.suffix not in {".yaml", ".json", ".csv"} or name.startswith((
                "00_logs/manual_batches/", "00_logs/lite_plan_history/", "profiles/")):
            continue
        tmp = path.with_suffix(".relocating")
        if path.suffix == ".csv":
            relocation._stage_metadata(path, tmp, mapper, destination)
        else:
            with path.open(encoding="utf-8") as handle:
                value = json.load(handle) if path.suffix == ".json" else yaml.safe_load(handle)
            value = mapper.value(value)
            if path.name == "project.yaml":
                value["project"]["root"] = str(destination)
                _runtime(value["config"], gdal)
                _check_config(value, destination)
                project = value
            elif path.suffix == ".yaml":
                _runtime(value, gdal)
            elif path.name == "automation_run.json":
                _runtime(value.get("config", {}).get("base_config", {}), gdal)
            with tmp.open("w", encoding="utf-8") as handle:
                if path.suffix == ".yaml":
                    yaml.safe_dump(value, handle, sort_keys=False)
                else:
                    json.dump(value, handle)
        tmp.replace(path)
    return project


def _destination_ok(destination: Path) -> None:
    from swotflow.paths import APP_ROOT
    from swotflow_lite.update_boot import installation_root, update_store
    if (any(destination.is_relative_to(base.resolve()) for base in
            (APP_ROOT, installation_root(), update_store(installation_root())))
            or any((parent / "project.yaml").exists() for parent in destination.parents)
            or (destination.exists() and (not destination.is_dir() or any(destination.iterdir())))):
        raise ValueError("Choose a new or empty project folder outside the app and other projects.")


def import_project(archive: Path, destination: Path, *, gdal_python: str | None = None,
                   progress: Progress = lambda _: None) -> Path:
    """Verify in a private sibling directory and install the entire project atomically."""
    destination = destination.resolve()
    _destination_ok(destination)
    gdal = local_gdal() if gdal_python is None else gdal_python
    if gdal and not Path(gdal).is_file():
        raise ValueError("Choose a GDAL Python installed on this computer.")
    with ZipFile(archive) as bundle:
        manifest = _manifest(bundle)
        files = manifest["files"]
        claim = _claim_path(manifest["id"])
        claim.parent.mkdir(parents=True, exist_ok=True)
        with _operation_lock(claim.with_suffix(".lock"), "This checkpoint is already being imported."):
            if claim.is_file():
                saved = json.loads(claim.read_text(encoding="utf-8"))
                if saved.get("state") == "cancelled":
                    raise ValueError("This checkpoint was cancelled. Export a new checkpoint from the active project.")
                previous = Path(saved["folder"])
                if saved.get("state") == "imported" or previous != destination or (previous / RECEIVED).exists():
                    raise ValueError(f"This checkpoint already has a receiving folder: {previous}")
            payload = sum(row[0] for row in files.values())
            _check_space(destination.parent, manifest["reserve"] + payload + 3 * files[DATABASE_FILE_NAME][0] +
                         max(row[0] for n, row in files.items() if n.split("/")[0] not in DATA))
            with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".lite-import-") as work:
                stage = Path(work) / "project"
                for index, (name, (_, expected, mtime)) in enumerate(files.items(), 1):
                    if index == 1 or index % 50 == 0:
                        progress(f"Checking {index:,}/{len(files):,} · {PurePosixPath(name).name}")
                    path = stage / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with bundle.open(name) as source, path.open("xb") as target:
                        actual = _copy_bytes(source, target)
                    if actual != expected:
                        raise ValueError("Checkpoint SHA-256 mismatch: " + name)
                    os.utime(path, ns=(mtime, mtime))
                project = _restore_paths(stage, destination, manifest, gdal, progress)
                _check_history(stage, read_rows(stage / "00_logs/cloud_uploads.sqlite3"))
                for folder in PROJECT_FOLDERS.values():
                    (stage / folder).mkdir(parents=True, exist_ok=True)
                record = {"id": manifest["id"], "needs_sync": True,
                          "destination": cloud_destination(project["config"])}
                write_json(stage / RECEIVED, record)
                _destination_ok(destination)
                write_json(claim, {"state": "importing", "folder": str(destination)})
                was_empty = destination.exists()
                if was_empty:
                    destination.rmdir()
                try:
                    stage.rename(destination)
                except OSError:
                    if was_empty:
                        destination.mkdir(exist_ok=True)
                    raise
                write_json(claim, {"state": "imported", "folder": str(destination)})
    return destination
