"""Reclaim only recoverable, unneeded generations in automatic Lite projects."""
from pathlib import Path

from swotflow.earthengine.cloud.journal import utc
from swotflow.verification.pipeline import artifact_current


def release_staging(worker, row: dict, *, absent_only: bool = False) -> bool:
    """Persist intent before DELETE, and record a local retry only after absence."""
    state = row["state"]
    if state not in {"STAGED", "TRANSFERRING", "FAILED", "RELEASING_STAGING"}:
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
    if obj is None and state == "TRANSFERRING":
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
