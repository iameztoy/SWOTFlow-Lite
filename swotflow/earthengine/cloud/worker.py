"""Continuous optional Cloud uploader using the existing planning/report contract."""
import base64
from pathlib import Path
import json
import sqlite3
import time
import uuid
from swotflow.earthengine.uploader import EarthEngineUIUploader, UploadItem, now_iso
from swotflow.earthengine.cloud.config import CloudConfig
from swotflow.earthengine.cloud.journal import CloudJournal, utc
from swotflow.earthengine.cloud.recovery import (
    deferred_submission, ee_file_failure, independent_upload, release_staging, staged_without_submission,
)
from swotflow.earthengine.cloud.manifest import ORBIT_PROPERTIES, build_manifest, submitted_manifest, timestamp
from swotflow.earthengine.cloud.secrets import SessionSecrets
from swotflow.earthengine.cloud.transport import (
    GoogleTransport, CloudHTTPError, CloudServiceError, TransferInterrupted,
    GoogleReconnectStopped, requested_delay, service_read, temporary_google_error, wait_for_service,
)
from swotflow.earthengine.cloud.reconnect import current_reconnect, monitoring_time
from swotflow.project.contention import DatabaseWaitStopped
from swotflow.verification.pipeline import (
    MosaicProofError, VerificationStore, check_mosaic_proof, ingestion_properties, digest, utc_now,
)
from swotflow.consolidation.core import snapshot_asset
from swotflow.verification.grid import expected_grid, check_grid
from swotflow.core.metadata import (
    compact_mosaic_asset_stem, ranged_mosaic_asset_stem, split_mosaic_count,
    validate_ee_asset_path, EE_ASSET_COMPONENT_LIMIT,
)

PENDING = {"PREPARED", "TRANSFERRING", "STAGED", "SUBMITTING", "INGESTING"}


class CloudUploader(EarthEngineUIUploader):
    """Reuse source selection, asset naming, metadata and the established reports.

    No browser methods are called. One resumable transfer overlaps bounded EE
    ingestion. The durable journal is the authority for uncertainty and cleanup.
    """
    def __init__(self, *args, transport=None, secrets=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.cloud = self.config.cloud
        self.cloud.validate()
        if not self.config.verified_workflow or not self.config.mosaic_manifest_csv:
            raise ValueError("Cloud Upload requires verified mosaic/source history. Use the project's verified extraction/mosaic workflow first.")
        self.store = VerificationStore(self.config.mosaic_manifest_csv.parent)
        self.journal = CloudJournal(self.config.artifacts.report_csv.parent / "cloud_uploads.sqlite3")
        self.transport = transport
        self.secrets = secrets or SessionSecrets(self.journal.path.resolve())
        self.owner = self.journal.owner
        self.connection_checked = False
        self._terminal_reviewed = set()
        self._initial_reconcile_done = False
        self._journal_asset_ids = set()
        self._counted_ids = {}
        self._membership = None
        self._inventory_source_owners = {}
        self._cleanup_retries = {}
        self._legacy_grids = None
        self._shared_usage = None
        self.prepared_files = None
        self.ready_stream = None
        self._stream_asset_paths = {}
        self._stream_identities = None
        self.lite_batch_id = self.config.lite_batch_id
        self.exclusive_retry_asset = ""
        self.local_mosaic_errors: dict[Path, str] = {}
        self._unreachable = set()
        self._offline_round = 0
        self._retry_after = 0

    @property
    def continue_transfers(self):
        return self.config.lite_project and not self.config.upload.fail_fast

    def hold_local_mosaic(self, path: Path, reason: str) -> bool:
        """Park only local file failures. An unsent TIFF has no Cloud reservation."""
        if not (self.continue_transfers and self.lite_batch_id) or self.config.execution.dry_run:
            return False
        if self.prepared_files is not None and path not in self.prepared_files:
            return False
        self.local_mosaic_errors[path] = reason
        self.logger.warning("Retaining %s for Resume. %s", path.name, reason)
        from swotflow_lite.adaptive import current
        if pressure := current.get():
            pressure.staged({"local_file": str(path)})
        return True

    def collect_input_files(self):
        if self.prepared_files is None:
            return super().collect_input_files()
        return sorted(self.prepared_files)

    def connect(self):
        if self.transport is None:
            self.transport = GoogleTransport(self.cloud)
        self.ee_client = self.transport.ee
        if not self.connection_checked:
            target = service_read("EE collection", lambda: self.transport.asset(self.config.destination_parent))
            if not target or target.get("type") != "IMAGE_COLLECTION":
                raise ValueError("Cloud Upload destination must be an existing writable EE ImageCollection. Create/select it first.")
            self.connection_checked = True

    def sync_earth_engine_inventory(self, *, strict=False):
        self.connect()
        records = self.list_earth_engine_assets(self.ee_client)
        self.write_asset_inventory(records)
        self.ee_existing_asset_ids = {r.asset_id for r in records if r.asset_type in {"IMAGE", ""}}
        self.ee_inventory_synced = True
        self.ee_operations_by_asset = self.list_earth_engine_operations(self.ee_client, strict=True) if strict else self.list_earth_engine_operations(self.ee_client)
        self._inventory_source_owners.clear()
        for asset_id, asset in getattr(self, "_verified_inventory", {}).items():
            fingerprint = asset.get("properties", {}).get("swotflow_sources_sha256")
            if fingerprint:
                self._inventory_source_owners.setdefault(fingerprint, set()).add(asset_id)
        self.reconcile_unconfirmed_report_rows()
        rows = self.rows()
        self._journal_asset_ids = {row["asset_id"] for row in rows}
        self._counted_ids.clear()
        for asset in (self.ee_existing_asset_ids | self.ee_operations_by_asset.keys()
                      | self.report.rows.keys() | self._journal_asset_ids):
            self.index_counted_name(asset)
        # Recheck the historical inventory using one consistent veto snapshot.
        # New ingestions and deletions still read their individual latest event.
        vetoes = self.store.cloud_receipts() if any(r["state"] == "VERIFIED" for r in rows) else {}
        for row in rows:
            if row["state"] == "VERIFIED":
                asset = getattr(self, "_verified_inventory", {}).get(row["asset_id"])
                try:
                    if asset is None:
                        raise ValueError("Previously verified EE asset is absent from the current inventory. Explicit recovery/replacement review required.")
                    self.validate_asset(row, asset, prior=vetoes.get(row["asset_id"], {}))
                except ValueError as exc:
                    row.update(state="BLOCKED", error=str(exc)); self.save(row)

    def rows(self, pending_only=False):
        return self.journal.rows(self.config.destination_parent, PENDING if pending_only else None)

    def staged_bytes(self):
        """Combine foreign live bytes with local reservations without counting a generation twice."""
        own = self.journal.live_bytes(self.cloud.bucket)
        if not self.cloud.shared_bucket:
            return own
        now = time.monotonic()
        if self._shared_usage is None or now >= self._shared_usage[0]:
            objects = self.transport.object_sizes()
            for row in self.journal.reservations(self.cloud.bucket):
                key = (row["object"], str(row.get("generation")))
                if objects.get(key) == row["size"]:
                    del objects[key]
            self._shared_usage = (now + 30, sum(objects.values()))
        return own + self._shared_usage[1]

    def check_membership(self, asset, sources, path, proof=None):
        if self.config.lite_project:
            if self._membership is None:
                from swotflow_lite.cloud_membership import CloudMembership
                self._membership = CloudMembership(self)
            self._membership.check(asset, sources, path, proof)

    def index_counted_name(self, asset: str) -> None:
        """Retain counted aliases so a changed count cannot start a second ingestion."""
        base, count = split_mosaic_count(asset)
        if count is not None:
            self._counted_ids.setdefault(base, set()).add(asset.rsplit("/", 1)[-1])

    def build_asset_name(self, stem: str) -> str:
        """Use explicit ranges for new mosaics; keep a recorded destination on Resume."""
        ranged = ranged_mosaic_asset_stem(stem)
        if ranged == stem:
            return super().build_asset_name(stem)
        base, count = split_mosaic_count(stem)
        uncounted = self.format_asset_name(ranged_mosaic_asset_stem(base))
        preferred = self.format_asset_name(ranged)
        if count is not None and len(preferred) > EE_ASSET_COMPONENT_LIMIT:
            preferred = uncounted
        legacy = self.format_asset_name(compact_mosaic_asset_stem(stem))
        counted = self._counted_ids.get(f"{self.config.destination_parent}/{uncounted}", set())
        if count is not None and counted - {preferred}:
            raise ValueError(f"A different source count is already recorded for {uncounted}. Review replacement before uploading.")
        known = []
        for name in dict.fromkeys((legacy, uncounted, preferred, *sorted(counted))):
            asset = f"{self.config.destination_parent}/{name}"
            if (asset in self._journal_asset_ids or asset in self.ee_existing_asset_ids
                    or asset in self.ee_operations_by_asset or asset in self.report.rows):
                known.append(name)
        if len(known) > 1:
            raise ValueError(f"Both mosaic names have upload or Earth Engine records. Review before resuming: {known}")
        name = known[0] if known else preferred
        validate_ee_asset_path(name)
        if "/" in name:
            raise ValueError("An asset name must be a single path component.")
        return name

    def item(self, row):
        return UploadItem(local_file=Path(row["local_file"]), asset_name=row["asset_id"].rsplit("/", 1)[-1],
                          asset_id=row["asset_id"], source_utm_tiles=row.get("source_utm_tiles", []),
                          output_grid=row.get("output_grid", ""), product_identity=row.get("product_identity", ""),
                          processing_level=row.get("processing_level", ""), ingestion_revision=row["receipt"])

    def save(self, row):
        if row["state"] in {"INGESTING", "VERIFIED", "BLOCKED", "FAILED"}:
            row.pop("network_retry", None)
        if row["state"] == "BLOCKED":
            # Do not let the shared inventory binder approve a revision rejected
            # by stricter Cloud time/band/metadata checks on a later sync.
            self.store.record_ingestion({**row["receipt"], "phase": "rejected",
                                         "rejected_at": utc(), "reason": row.get("error", "")})
        self.journal.put(row)
        if self.config.lite_project:
            from swotflow_lite.adaptive import current
            if pressure := current.get():
                pressure.staged(row)
        if self._membership is not None:
            self._membership.remember(row)
        self._journal_asset_ids.add(row["asset_id"])
        self.index_counted_name(row["asset_id"])
        status = {"VERIFIED": "EE_VERIFIED_EXISTS", "FAILED": "ERROR", "BLOCKED": "ERROR",
                  "INGESTING": "RUNNING", "SUBMITTING": "SUBMITTED_PENDING_VERIFICATION"}.get(row["state"], "PLANNED_UPLOAD")
        # Preserve the planned metadata even after authorized local cleanup.
        report = dict(row["report"])
        report.update(final_status=status, detected_task_name=row.get("operation", ""),
                      submit_time=row.get("submitted_at", ""), error_message=row.get("error", ""),
                      ee_asset_exists="yes" if row["state"] == "VERIFIED" else "no",
                      ee_verified_at=row.get("verified_at", ""),
                      verification_source="ee.data.getAsset + revision/metadata" if row["state"] == "VERIFIED" else "")
        self.report.upsert(report, durable=True)

    def prepare(self, item, *, wait_for_capacity=False, retry_batch="", capacity_reason=""):
        existing = self.journal.get(item.asset_id)
        proof = self.store.artifact(item.local_file)
        # Existing reservations need a fresh check here. For a new reservation
        # prepare_ingestion validates the TIFF and computes both hashes in one pass.
        if existing or not proof or proof.get("stage") != "mosaic" or Path(proof["path"]) != item.local_file.resolve():
            check_mosaic_proof(item.local_file, proof)
        if item.verified_size is not None and proof["size"] != item.verified_size:
            raise MosaicProofError(f"Mosaic size changed since upload planning: {item.local_file.name}")
        self.check_membership(item.asset_id, proof["sources"], item.local_file, proof)
        frozen = self.prepared_files.get(item.local_file) if self.prepared_files is not None else None
        if retry_batch:
            if not existing or retry_batch != self.lite_batch_id or not independent_upload(existing):
                raise ValueError("This transfer has no matching earlier batch reservation.")
            frozen = (existing["sha256"], existing["receipt"]["sources"])
        if (self.prepared_files is not None or retry_batch) and frozen != (proof["sha256"], proof["sources"]):
            raise ValueError("The mosaic changed after its batch was prepared. Review before uploading.")
        if proof.get("grid", {}).get("bands") != 2:
            raise ValueError("Cloud upload requires the verified two-band WSE/quality mosaic grid.")
        measured = proof.get("valid_source_count")
        counts = (split_mosaic_count(item.local_file.stem)[1], split_mosaic_count(item.asset_name)[1])
        if any(value is not None and value != measured for value in counts):
            raise ValueError("Mosaic filename count differs from the verified source count.")
        if measured is not None and (type(measured) is not int or not 0 <= measured <= len(proof["sources"])):
            raise ValueError("Invalid nonempty source count in the mosaic proof.")
        if existing:
            if existing["sha256"] != proof["sha256"] or existing["receipt"]["sources"] != proof["sources"]:
                raise ValueError("An earlier Cloud upload owns this asset ID with different bytes/sources. Explicit replacement is required.")
            if existing["bucket"] != self.cloud.bucket or not existing["object"].startswith(self.cloud.prefix + "/"):
                raise ValueError("Pending Cloud history uses another bucket/prefix. Restore those settings and reconcile it first.")
            if wait_for_capacity:
                if existing["state"] == "LOCAL_RETRY":
                    existing.update(capacity_pending=True, error=capacity_reason or self.staging_cap_message(item))
                    self.save(existing)
                return existing
            if retry_batch:
                existing.update(last_retry_batch=retry_batch,
                                interbatch_rounds=existing.get("interbatch_rounds", 0) + 1)
            if existing["state"] == "WAITING_CAP":
                if self.staged_bytes() + existing["size"] > self.cloud.staging_limit_gib * 2**30:
                    return existing
                existing.update(state="PREPARED", error="", local_file=str(item.local_file))
                self.save(existing)
            elif existing["state"] == "TRANSFER_RETRY":
                if existing.get("operation") or existing.get("submitted_at") or existing.get("deleted_at"):
                    raise ValueError("Inconsistent deferred transfer receipt. Review before resubmitting.")
                # The original reservation, resumable session and EE request ID still own this TIFF.
                staged = existing.pop("retry_staged_read", False) and staged_without_submission(existing)
                existing.update(state="STAGED" if staged else "TRANSFERRING", error="", local_file=str(item.local_file))
                self.save(existing)
            elif existing["state"] == "LOCAL_RETRY":
                # The earlier generation was released. Re-admit it under today's cap.
                if self.staged_bytes() + existing["size"] > self.cloud.staging_limit_gib * 2**30:
                    return existing
                unsent_transfer = (existing.get("release_from") == "TRANSFER_RETRY"
                                   and not existing.get("submitted_at") and not existing.get("operation"))
                unsent_stage = existing.get("release_from") == "STAGED" and staged_without_submission(existing)
                request_id = existing["request_id"] if unsent_transfer or unsent_stage else uuid.uuid4().hex
                existing.update(state="PREPARED", request_id=request_id, secret_id=uuid.uuid4().hex,
                                operation="", error="", submitted_at="", local_file=str(item.local_file))
                existing.pop("ee_file_failure", None)
                existing.pop("capacity_pending", None)
                existing.pop("retry_staged_read", None)
                for key in ("generation", "deleted_at", "staged_at"):
                    existing.pop(key, None)
                self.save(existing)
            elif existing["state"] == "FAILED":
                # Only a definitive terminal operation failure permits a fresh request ID.
                existing.update(state="STAGED", request_id=uuid.uuid4().hex, operation="", error="", submitted_at="")
                existing.pop("ee_file_failure", None)
                self.save(existing)
            return existing
        grid = expected_grid(proof.get("grid")) if self.config.lite_project else None
        hashes = {}
        receipt = self.store.prepare_ingestion(item.asset_id, proof, upload_hashes=hashes)
        sha = hashes["sha256"]
        md5 = base64.b64encode(bytes.fromhex(hashes["md5"])).decode("ascii")
        if grid:
            # Private receipt only. Do not change published properties or the TIFF.
            receipt["native_grid"] = grid
        item.ingestion_revision = receipt
        row = {"asset_id": item.asset_id, "collection": self.config.destination_parent, "owner": self.owner,
               "local_file": str(item.local_file), "sha256": sha, "md5": md5, "size": proof["size"],
               "receipt": receipt, "bucket": self.cloud.bucket, "object": f"{self.cloud.prefix}/{self.owner}/{receipt['token']}/{item.asset_name}.tif",
               "secret_id": uuid.uuid4().hex, "request_id": uuid.uuid4().hex, "state": "PREPARED",
               "source_utm_tiles": item.source_utm_tiles, "output_grid": item.output_grid,
               "product_identity": item.product_identity, "processing_level": item.processing_level,
               "created_at": utc(), "report": self.make_report_row(item, "", "", "PLANNED_UPLOAD", "")}
        metadata = self.parse_metadata_for_item(item, required=True)
        if proof.get('settings',{}).get('grouping_mode') == 'utm_zone_hemisphere':
            from swotflow.core.metadata import parse_swot_l2_hr_raster_metadata
            parsed_sources=[parse_swot_l2_hr_raster_metadata(name) for name in proof['sources']]
            if not parsed_sources or any(p is None for p in parsed_sources):
                raise ValueError('Grouped Cloud upload requires recognised original source filenames.')
            tiles=sorted({p.fields['coordinate_system'] for p in parsed_sources})
            metadata.properties.update(swot_mosaic_grouping='utm_zone_hemisphere',
                swot_source_utm_tiles=json.dumps(tiles))
        row["manifest"] = build_manifest(self.config, item, metadata, row)
        if measured is not None:
            row["manifest"]["properties"].update(swot_source_count=len(proof["sources"]), swot_valid_source_count=measured)
        if wait_for_capacity:
            row.update(state="WAITING_CAP", error=capacity_reason or self.staging_cap_message(item))
        self.save(row)
        return row

    def local_grid(self, row):
        receipt = row["receipt"]
        if "native_grid" in receipt:
            return receipt["native_grid"]
        if not self.config.lite_project:
            return None
        # v0.19 and earlier already retained the grid in the mosaic ledger.
        # Load just mosaic records once for the inventory, even after local cleanup.
        if self._legacy_grids is None:
            grids = {}
            if self.store.path.exists():
                with self.store.connection() as db:
                    for record in db.execute("SELECT payload FROM artifacts WHERE stage='mosaic' ORDER BY seq"):
                        proof = json.loads(record[0])
                        grids[(proof["sha256"], digest(proof["sources"]))] = proof.get("grid")
            self._legacy_grids = grids
        return expected_grid(self._legacy_grids.get((row["sha256"], digest(receipt["sources"]))))

    def validate_asset(self, row, asset, *, prior=None, deleting=False):
        self.check_membership(row["asset_id"], row["receipt"]["sources"], row["local_file"])
        expected = submitted_manifest(row)
        if asset.get("id", asset.get("name")) != row["asset_id"]:
            raise ValueError("EE returned a different asset identity.")
        if asset.get("type") != "IMAGE" or [b.get("id") for b in asset.get("bands", [])] != ["b1", "b2"]:
            raise ValueError("EE asset is not the expected two-band image.")
        grid = self.local_grid(row)
        if deleting and self.config.lite_project and not grid and any(b.get("grid") for b in asset["bands"]):
            raise ValueError("No matching local grid record. Keep the staging copy for review.")
        check_grid(grid, asset)
        # A manual batch signs the original receipt. Never mutate old receipts.
        if grid:
            row["grid_checked"] = True
        actual = asset.get("properties", {})
        if (any(actual.get(k) != v for k, v in expected["properties"].items()) or
                any(isinstance(actual.get(k), bool) for k in ORBIT_PROPERTIES if k in expected["properties"])):
            raise ValueError("EE asset metadata/revision differs from this submitted mosaic.")
        for field in ("startTime", "endTime"):
            if field in expected and (not asset.get(field) or timestamp(asset[field]) != timestamp(expected[field])):
                raise ValueError("EE acquisition time differs from the ingestion manifest.")
        previous = self.store.latest_asset_event("cloud", row["asset_id"]) if prior is None else prior
        if previous.get("passed") is False and previous.get("asset_fingerprint") == digest(snapshot_asset(asset)):
            raise ValueError("An independent pixel check failed for this EE revision; retain it for review.")

    def reconcile(self, *, selected_rows=None, strict=False):
        """Read current assets/operations, including rows whose local TIFF was cleaned."""
        self.connect()
        self._unreachable.clear()
        self._retry_after = 0
        rows = self.rows(pending_only=self._initial_reconcile_done) if selected_rows is None else selected_rows
        for row in rows:
            if row["asset_id"] in getattr(self, "_transfers_in_flight", set()):
                continue  # Only the owning scheduler may settle an active local transfer.
            if row["state"] == "BLOCKED":
                continue
            if row["state"] == "VERIFIED" and row.get("deleted_at"):
                continue
            if row["state"] in {"VERIFIED", "FAILED"} and row["asset_id"] in self._terminal_reviewed:
                continue
            try:
                if row["state"] == "RELEASING_STAGING":
                    if release_staging(self, row):
                        continue
                asset = self.transport.asset(row["asset_id"])
                if not asset and row.get("operation") and row["state"] in {"SUBMITTING", "INGESTING"}:
                    operation = self.transport.operation(row["operation"])
                    if operation.get("done") and operation.get("error"):
                        row.update(state="FAILED", error="EE ingestion failed: " + str(operation["error"].get("message", "unknown error")),
                                   last_failure_stage="EE ingestion", last_failure_at=utc(),
                                   last_failure_type=f"EE code {operation['error'].get('code', 'unknown')}")
                        if self.continue_transfers:
                            row["ee_file_failure"] = ee_file_failure(operation["error"])
                        self.save(row)
                        self._terminal_reviewed.add(row["asset_id"])
                        if independent_upload(row):
                            release_staging(self, row)
                    elif operation.get("done"):
                        # The asset may become visible between the two API reads.
                        # Only a matching asset can confirm ingestion or release staging.
                        asset = self.transport.asset(row["asset_id"])
                if asset:
                    self.validate_asset(row, asset)
                    observed_at = utc_now()
                    self.store.record_ingestion({**row["receipt"], "phase": "confirmed", "task_id": row.get("operation", ""),
                        "observed_utc": observed_at, "asset_fingerprint": digest(snapshot_asset(asset))})
                    row.update(state="VERIFIED", verified_at=observed_at, error="")
                    self.save(row)
                    self.cleanup(row)
                    self._terminal_reviewed.add(row["asset_id"])
            except (DatabaseWaitStopped, GoogleReconnectStopped, sqlite3.Error):
                raise
            except ValueError as exc:
                row.update(state="BLOCKED", error=str(exc)); self.save(row)
            except Exception as exc:
                # Read failure is not proof of missing data or of task failure.
                if row.get("operation") and row["state"] == "INGESTING" and temporary_google_error(exc):
                    self._unreachable.add(row["asset_id"])
                    self._retry_after = max(self._retry_after, requested_delay(exc))
                if strict:
                    raise RuntimeError("Could not check the saved upload for " + row["asset_id"] +
                                       ". Retry the imported project sync.") from exc
                self.logger.warning("Cloud reconciliation deferred for %s (%s).", row["asset_id"], type(exc).__name__)
        if not self._unreachable:
            self._offline_round = 0
        if selected_rows is None:
            self._initial_reconcile_done = True
            self.retry_verified_cleanup()

    def wait_if_offline(self, rows):
        """Wait only when no other work fits and every pollable task was unreachable."""
        if not self._unreachable:
            return False
        controller = current_reconnect()
        operations = {r["asset_id"] for r in rows if r["state"] == "INGESTING" and r.get("operation")}
        if not controller or not controller.extended or not operations or not operations <= self._unreachable:
            return False
        self._offline_round += 1
        wait_for_service(controller, "EE task verification", self._offline_round, self._retry_after)
        return True

    def retry_verified_cleanup(self, *, finish=False):
        """Retry only this worker's failed staging deletes, with bounded backoff."""
        for asset, (failures, due) in list(self._cleanup_retries.items()):
            if failures >= 3 or (not finish and time.monotonic() < due):
                continue
            row = self.journal.get(asset)
            if row and row["state"] == "VERIFIED" and not row.get("deleted_at"):
                self.cleanup(row)
            else:
                self._cleanup_retries.pop(asset, None)

    def cleanup(self, row):
        if not self.cloud.delete_after_verification or row.get("deleted_at") or row["state"] != "VERIFIED":
            return
        if row["owner"] != self.owner or not row.get("generation"):
            return
        if self.journal.other_pending_reference(row):
            return
        try:
            # Re-read immediately before deletion: a historical successful task is insufficient.
            asset = self.transport.asset(row["asset_id"])
            if not asset:
                raise ValueError("EE asset no longer present; retain staging copy.")
            self.validate_asset(row, asset, deleting=True)
            self.transport.delete(row)
            row.update(deleted_at=utc(), cleanup_error="")
            self.save(row)
            self._cleanup_retries.pop(row["asset_id"], None)
        except (DatabaseWaitStopped, GoogleReconnectStopped, sqlite3.Error):
            raise
        except Exception as exc:
            # Cloud cleanup failure must not turn verified ingestion into a failed upload.
            row["cleanup_error"] = f"Staging cleanup deferred ({type(exc).__name__}); check permissions/retention and retry sync."
            self.save(row)
            failures = self._cleanup_retries.get(row["asset_id"], (0, 0))[0] + 1
            self._cleanup_retries[row["asset_id"]] = (failures, time.monotonic() + 30 * failures)
            self.logger.warning("%s: %s", row["asset_id"], row["cleanup_error"])

    def prepare_transfer(self, row):
        """Validate and persist ownership on the main writer before sending bytes."""
        if row.get("manual_import"):
            raise ValueError("This mosaic belongs to a manual bucket batch. Resume its import; automatic local transfer is disabled for this row.")
        if not Path(row["local_file"]).is_file():
            root = self.config.input_folder
            matches = list(root.rglob(Path(row["local_file"]).name)) if self.config.upload.recursive else [root / Path(row["local_file"]).name]
            candidates = [path for path in matches if path.is_file() and
                          (self.store.artifact(path) or {}).get("sha256") == row["sha256"]]
            if len(candidates) == 1:
                row["local_file"] = str(candidates[0])
                row["report"]["local_file"] = row["local_file"]
                self.save(row)
        proof = self.store.artifact(Path(row["local_file"]))
        try:
            check_mosaic_proof(Path(row["local_file"]), proof)
        except MosaicProofError as exc:
            raise MosaicProofError(f"Retained local mosaic changed or missing. {exc}") from exc
        if proof["sha256"] != row["sha256"]:
            raise ValueError("Retained local mosaic changed; transfer cannot resume.")
        self.check_membership(row["asset_id"], row["receipt"]["sources"], row["local_file"], proof)
        row.pop("local_proof_hold", None)
        row["state"] = "TRANSFERRING"; self.save(row)

    def advance(self, row):
        if row["state"] in {"PREPARED", "TRANSFERRING"}:
            self.prepare_transfer(row)
            last_monitor = time.monotonic()
            def progress(offset):
                nonlocal last_monitor
                now = time.monotonic()
                if now - last_monitor >= self.config.execution.task_poll_seconds:
                    # Keep verifying/deleting earlier ingestions while a large TIFF
                    # is still transferring, without concurrent report writers.
                    self.logger.info("Cloud transfer %.1f%%: %s", 100 * offset / row["size"], row["asset_id"])
                    self.reconcile()
                    last_monitor = now
            generation = self.transport.upload(row, Path(row["local_file"]), self.secrets, progress)
            row.update(generation=generation, state="STAGED", staged_at=utc(), error=""); self.save(row)
        if row["state"] in {"STAGED", "SUBMITTING"}:
            self.check_membership(row["asset_id"], row["receipt"]["sources"], row["local_file"])
            obj = self.transport.object(row)
            if obj is None:
                from swotflow.earthengine.cloud.recovery import release_staging
                if row["state"] == "STAGED" and release_staging(self, row, absent_only=True):
                    self.logger.warning("Staged copy missing. Verified local TIFF queued for Resume: %s", row["asset_id"])
                    return
                if row["state"] == "SUBMITTING":
                    raise RuntimeError("Submission outcome uncertain; retain the saved request and staging history.")
                raise ValueError("Staged object is absent; retain local mosaic and review bucket lifecycle rules.")
            self.transport.check_object(row, obj)
            asset = self.transport.asset(row["asset_id"])
            if asset:
                self.validate_asset(row, asset)
                self.reconcile(); return
            if row["state"] == "SUBMITTING" and "submitted_numeric_orbit_ids" not in row:
                # Older clients could omit requestId on the wire. A missing reply is
                # insufficient evidence to submit the old request a second time.
                raise CloudServiceError("Earlier EE request has an unknown outcome. Check the original task and run "
                                        "Cloud Sync. Its staging copy and local mosaic are retained.")
            # Persist intent and exact request ID BEFORE the remote call. Repeating this ID
            # after a lost response does not create another ingestion operation.
            if row["state"] == "STAGED":
                row["submitted_numeric_orbit_ids"] = self.cloud.numeric_orbit_ids
            manifest = submitted_manifest(row)
            row.update(state="SUBMITTING", submitted_at=row.get("submitted_at") or utc())
            self.save(row)
            self.store.record_ingestion({**row["receipt"], "phase": "attempted", "request_id": row["request_id"]})
            name = self.transport.submit(row["request_id"], manifest)
            if not isinstance(name, str) or not name.strip():
                raise TransferInterrupted("Missing EE operation identifier. Keep the saved request ID for reconciliation.")
            row.pop("submit_deferred", None)
            row.update(state="INGESTING", operation=name, error=""); self.save(row)
            self.store.record_ingestion({**row["receipt"], "phase": "submitted", "task_id": name})

    def sync_existing_assets_to_report(self):
        self.reconcile()
        return super().sync_existing_assets_to_report()

    def plan_stream_files(self, files):
        """Plan newly verified groups against the current inventory, without relisting EE per TIFF."""
        from swotflow.core.metadata import parse_swot_l2_hr_raster_metadata, processing_version_summary
        tiles, prior, paths = {}, {}, []
        if not hasattr(self, "_mosaic_version_lookup"):
            self._mosaic_version_lookup = {}
        for path, evidence in files.items():
            sha, sources = evidence
            asset = f"{self.config.destination_parent}/{self.build_asset_name(path.stem)}"
            if self._stream_asset_paths.setdefault(asset, path) != path:
                raise ValueError(f"Different local mosaics resolve to the same Earth Engine asset ID: {asset}")
            self.check_membership(asset, sources, path)
            existing = self.journal.get(asset)
            if existing:
                if existing["sha256"] != sha or existing["receipt"]["sources"] != sources:
                    raise ValueError(f"Recorded ingestion evidence conflicts with {path.name}.")
                if existing["state"] == "VERIFIED" or (existing["state"] == "INGESTING" and existing.get("operation")):
                    from swotflow_lite.adaptive import current
                    if pressure := current.get():
                        pressure.staged({"local_file": str(path)})
                    continue
            prior[asset] = self.report.rows.get(asset, {}).copy()
            fields = [parse_swot_l2_hr_raster_metadata(name).fields for name in sources]
            tiles[path.name] = sorted({f["coordinate_system"] for f in fields})
            self._mosaic_version_lookup[path.name] = processing_version_summary(fields)
            self.prepared_files[path] = evidence
            paths.append(path)
        if not paths:
            return []
        if self._stream_identities is None:
            self._stream_identities = self.existing_product_identity_index()
        items = self.plan_upload_files(paths, tiles, existing_identity_index=self._stream_identities)
        for item in items:
            if item.product_identity:
                self._stream_identities[item.product_identity] = {"asset_id": item.asset_id,
                    "processing_level": item.processing_level, "source": "ready mosaic"}
        self.check_previous_submissions(items, prior)
        return items

    def check_previous_submissions(self, items, previous_rows):
        for item in items:
            prior = previous_rows.get(item.asset_id, {})
            if not self.journal.get(item.asset_id) and prior.get("submit_time") and prior.get("final_status") in {
                    "UNKNOWN_AFTER_CLICK", "SUBMITTED", "SUBMITTED_PENDING_VERIFICATION", "RUNNING", "READY"}:
                raise ValueError("Unresolved browser upload exists. Reconcile it using Browser before switching backend: " + item.asset_name)

    def _run(self):
        self.local_mosaic_errors.clear()
        self.connect()
        for row in self.rows():
            if row["state"] in PENDING | {"TRANSFER_RETRY", "WAITING_CAP"} and (row["bucket"] != self.cloud.bucket or
                    not row["object"].startswith(self.cloud.prefix + "/")):
                raise ValueError("Unfinished Cloud history uses another bucket/prefix. Restore its settings before Resume.")
        info = self.transport.bucket_info()
        for setting, enabled in (("soft delete", int(info.get("softDeletePolicy", {}).get("retentionDurationSeconds", 0)) > 0),
                                 ("versioning", info.get("versioning", {}).get("enabled", False))):
            if enabled:
                self.logger.warning("Bucket %s is enabled: removed objects can remain billable. See the setup guide.", setting)
        if info.get("lifecycle", {}).get("rule"):
            raise ValueError("Use a dedicated staging bucket without age-based lifecycle deletion; it can remove pending ingestion inputs.")
        if self.config.execution.dry_run:
            items = self.build_upload_plan()
            self.logger.info("Cloud dry run: %s eligible mosaics. No objects uploaded, ingestions submitted or staging copies deleted.", len(items))
            return 0
        if any(r.get("manual_import") and r["state"] != "VERIFIED" for r in self.rows()):
            raise ValueError("A manual bucket batch is still pending. Import/resume that batch before automatic transfers; its records remain unchanged.")
        self.reconcile()
        if self.ready_stream is not None:
            if self.ready_stream.cancelled:
                return 0
            self.sync_earth_engine_inventory()
            items = []
        else:
            previous_rows = {key: dict(value) for key, value in self.report.rows.items()}
            items = self.build_upload_plan()
            self.check_previous_submissions(items, previous_rows)
        if not self.assume_yes and self.config.execution.require_confirmation:
            if input(f"Upload {len(items)} mosaic(s) through paid Cloud Storage? Type yes: ").strip().lower() != "yes":
                return 0
        deadline = monitoring_time() + self.config.execution.wait_timeout_minutes * 60
        if self.cloud.concurrent_uploads > 1 or self.ready_stream is not None or self.continue_transfers:
            from swotflow.earthengine.cloud.parallel import run_parallel
            if self.continue_transfers and self.lite_batch_id:
                from swotflow_lite.transfer_retry import admit_interrupted_transfer
                admit_interrupted_transfer(self)
            remaining = run_parallel(self, items, deadline)
            return self.finish_queue(remaining)
        attempts = {}
        remaining = list(items)
        max_tasks = self.config.upload.max_active_ingestions or 2
        while True:
            if monitoring_time() >= deadline:
                self.logger.warning("Cloud monitoring deadline reached; queue saved for Resume.")
                break
            self.reconcile()
            rows = self.rows(pending_only=True)
            active = sum(r["state"] in {"SUBMITTING", "INGESTING"} for r in rows)
            # Continue saved transfers even if the current yearly scope excludes their local file.
            ready = [r for r in rows if r["state"] in {"PREPARED", "TRANSFERRING", "STAGED", "SUBMITTING"}
                     and attempts.get(r["asset_id"], 0) < self.config.upload.retry_attempts]
            row = next((r for r in ready if r["state"] == "SUBMITTING" or active < max_tasks), None)
            if row is None and remaining and active < max_tasks:
                item = remaining[0]
                old = self.journal.get(item.asset_id)
                size = item.local_file.stat().st_size
                if (old and old["state"] not in {"LOCAL_RETRY", "WAITING_CAP"}) or self.staged_bytes() + size <= self.cloud.staging_limit_gib * 2**30:
                    remaining.pop(0)
                    row = self.prepare(item)
                    if row["state"] in {"VERIFIED", "BLOCKED", "INGESTING"}:
                        continue
                elif not active:
                    self.logger.error(self.staging_cap_message(item))
                    break
            if row:
                remaining = [item for item in remaining if item.asset_id != row["asset_id"]]
                try:
                    self.logger.info("Cloud %s: %s", row["state"].lower(), row["asset_id"])
                    self.advance(row)
                except (DatabaseWaitStopped, GoogleReconnectStopped, sqlite3.Error):
                    raise
                except ValueError as exc:
                    row.update(state="BLOCKED", error=str(exc)); self.save(row)
                    if self.config.upload.fail_fast:
                        break
                except Exception as exc:
                    attempts[row["asset_id"]] = attempts.get(row["asset_id"], 0) + 1
                    row["error"] = (str(exc) if isinstance(exc, (CloudHTTPError, CloudServiceError)) else
                                    f"Cloud attempt interrupted ({type(exc).__name__}); retained for resumable retry.")
                    self.save(row)
                    self.logger.warning("%s: %s", row["asset_id"], row["error"])
                    if self.config.upload.fail_fast:
                        break
                    time.sleep(self.config.upload.retry_wait_seconds)
                continue
            rows = self.rows(pending_only=True)
            unresolved = [r for r in rows if r["state"] in PENDING]
            if not remaining and (not unresolved or
                    (self.config.upload.completion_mode == "submit_and_continue" and all(r["state"] == "INGESTING" for r in unresolved))):
                break
            monitorable = any(r["state"] == "INGESTING" and r.get("operation") for r in rows)
            if not active or (not ready and not monitorable) or monitoring_time() >= deadline:
                self.logger.warning("Cloud queue retained for Resume; pending tasks are not resubmitted or cleaned.")
                break
            if self.wait_if_offline(rows):
                continue
            time.sleep(self.config.execution.task_poll_seconds)
        return self.finish_queue(remaining)

    def staging_cap_message(self, item):
        """Explain a blocked new transfer without changing a user-selected limit."""
        size = item.planned_size
        cap=self.cloud.staging_limit_gib
        if size > cap * 2**30:
            return (f"Mosaic {item.local_file.name} is {size/2**30:.3f} GiB, larger than the "
                    f"{cap:g} GiB staging cap. No new transfer started for this file. "
                    "Retain it and explicitly raise the cap after review, or prepare a losslessly compressed replacement. "
                    "Resume does not recompress existing verified mosaics.")
        return (f"Cloud staging cap {cap:g} GiB reached; the next mosaic needs {size/2**30:.3f} GiB. "
                "Reconcile pending/failed staging copies or review the cap. Files remain available for Resume.")

    def finish_queue(self, remaining):
        """Use the same terminal accounting for serial and concurrent transfers."""
        self.reconcile()
        self.retry_verified_cleanup(finish=True)
        self.sync_earth_engine_inventory()
        rows = self.rows()
        scoped_rows = [r for r in rows if r["state"] != "LOCAL_RETRY" or self.prepared_files is None
                       or Path(r["local_file"]) in self.prepared_files]
        deferred = [r for r in scoped_rows if independent_upload(r)]
        failed = any(r["state"] in {"FAILED", "BLOCKED", "LOCAL_RETRY", "RELEASING_STAGING"} or r.get("error")
                     for r in scoped_rows if not independent_upload(r))
        pending = any(r["state"] in PENDING for r in rows)
        if self.config.lite_project:
            from swotflow_lite.integrity import cleanup_queue, cleanup_message
            held = cleanup_queue(rows, self.cloud.delete_after_verification)
            if held:
                self.logger.warning(cleanup_message(held))
        self.logger.info("Cloud queue: %s verified, %s pending, %s failed/blocked. Local cleanup remains a separate option.",
            sum(r["state"] == "VERIFIED" for r in rows), sum(r["state"] in PENDING for r in rows),
            sum(r["state"] in {"FAILED", "BLOCKED"} for r in rows))
        allowed_pending = all(deferred_submission(r) or
                              (self.config.upload.completion_mode == "submit_and_continue" and r["state"] == "INGESTING")
                              for r in rows if r["state"] in PENDING)
        if failed or remaining or (pending and not allowed_pending):
            return 1
        if self.local_mosaic_errors or any(self.prepared_files is None or Path(r["local_file"]) in self.prepared_files for r in deferred):
            self.logger.warning("Interrupted uploads retained for recovery. Independent mosaics can continue.")
            return 2
        return 0
