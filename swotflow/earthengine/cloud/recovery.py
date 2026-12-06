"""Reclaim only recoverable, unneeded generations in automatic Lite projects."""
from pathlib import Path

from swotflow.earthengine.cloud.journal import utc
from swotflow.verification.pipeline import artifact_current


def ee_file_failure(error):
    """Only a definitive operation result can establish an isolated ingestion error."""
    if error.get("code") in {4, 10, 13, 14}:
        return "temporary"
    text = str(error.get("message", "")).lower()
    if any(fragment in text for fragment in ("invalid geotiff", "invalid tiff", "corrupt tiff",
            "corrupt geotiff", "unsupported tiff", "unable to decode", "cannot decode",
            "unsupported sample format", "invalid geotransform")):
        return "image"
    return ""


def saved_submission(row):
    """Only these receipts prove the original EE request ID was sent on the wire."""
    return (row["state"] == "SUBMITTING" and not row.get("operation") and not row.get("manual_import")
            and not row.get("deleted_at") and bool(row.get("generation") and row.get("request_id")
                                                    and row.get("submitted_at"))
            and type(row.get("submitted_numeric_orbit_ids")) is bool)


def deferred_submission(row):
    return bool(row.get("submit_deferred")) and saved_submission(row)


def staged_without_submission(row):
    """A recorded bucket generation with no intent to import it into EE."""
    return bool(row.get("generation") and row.get("staged_at") and row.get("request_id")
                and not any(row.get(k) for k in ("submitted_at", "operation", "manual_import"))
                and "submitted_numeric_orbit_ids" not in row)


def independent_upload(row):
    """Read the durable evidence for a file that can wait while other mosaics proceed."""
    if row.get("manual_import"):
        return False
    if deferred_submission(row):
        return True
    if row["state"] == "WAITING_CAP":
        return not any(row.get(k) for k in ("generation", "operation", "submitted_at"))
    if row["state"] == "LOCAL_RETRY" and row.get("capacity_pending"):
        return bool(row.get("deleted_at"))
    if row["state"] == "TRANSFER_RETRY":
        return not row.get("operation") and not row.get("submitted_at") and not row.get("deleted_at")
    if row["state"] == "LOCAL_RETRY" and row.get("release_from") == "TRANSFER_RETRY":
        return bool(row.get("deleted_at")) and not row.get("operation") and not row.get("submitted_at")
    if row["state"] == "LOCAL_RETRY" and row.get("release_from") == "STAGED":
        return (staged_without_submission(row) and bool(row.get("deleted_at"))
                and row.get("released_generation") == row["generation"])
    return (row["state"] in {"FAILED", "LOCAL_RETRY"} and bool(row.get("operation"))
            and row.get("ee_file_failure") in {"temporary", "image"})


def release_staging(worker, row: dict, *, absent_only: bool = False) -> bool:
    """Persist intent before DELETE, and record a local retry only after absence."""
    state = row["state"]
    if state not in {"STAGED", "TRANSFERRING", "TRANSFER_RETRY", "FAILED", "RELEASING_STAGING"}:
        return False
    if not absent_only and not worker.cloud.delete_after_verification:
        return False
    expected_path = f"{worker.cloud.prefix}/{worker.owner}/{row['receipt']['token']}/{row['asset_id'].rsplit('/', 1)[-1]}.tif"
    if (row.get("manual_import") or row["owner"] != worker.owner or row["object"] != expected_path
            or row["collection"] != worker.config.destination_parent or row["bucket"] != worker.cloud.bucket
            or row["asset_id"] in getattr(worker, "_transfers_in_flight", set())
            or worker.journal.other_pending_reference(row)):
        return False
    if worker.transport.asset(row["asset_id"]) is not None:
        return False
    # A missing asset alone cannot establish that EE has finished reading.
    if row.get("operation"):
        operation = worker.transport.operation(row["operation"])
        if not (operation.get("done") and operation.get("error")):
            return False
    elif row.get("submitted_at") or state == "FAILED":
        return False
    proof = worker.store.artifact(Path(row["local_file"]))
    if (not proof or proof.get("stage") != "mosaic" or proof["sha256"] != row["sha256"]
            or proof["sources"] != row["receipt"]["sources"] or not artifact_current(proof)):
        return False
    obj = worker.transport.object(row)
    if absent_only and obj is not None:
        return False
    if obj is None and state in {"TRANSFERRING", "TRANSFER_RETRY"}:
        return False  # The resumable session may still contain useful partial bytes.
    if obj is not None:
        row["generation"] = worker.transport.check_object(row, obj)
    if state != "RELEASING_STAGING":
        row.update(state="RELEASING_STAGING", release_from=state,
                   release_reason="recoverable staged copy" if obj else "staged generation already absent")
        worker.save(row)
    if obj is not None:
        worker.transport.delete(row)  # Rechecks ownership and uses ifGenerationMatch.
    released = utc()
    row.update(state="LOCAL_RETRY", deleted_at=released, last_release_at=released,
               released_generation=row.get("generation", ""), cleanup_error="")
    worker.save(row)
    return True
