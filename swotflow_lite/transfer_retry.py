"""Admit an older interrupted transfer through the current batch's sole Cloud writer."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from swotflow.earthengine.cloud.recovery import deferred_submission, independent_upload, staged_without_submission
from swotflow_lite.grouping import PlannedGroups
from swotflow_lite.overlap import active_batches


def resumable_reservation(row: dict) -> bool:
    """Known automatic reservations that need their original publisher, not polling."""
    if row.get("manual_import") or row.get("operation") or row.get("deleted_at") or not row.get("request_id"):
        return False
    if row["state"] == "STAGED":
        return staged_without_submission(row)
    if row["state"] in {"PREPARED", "TRANSFERRING"}:
        return not row.get("generation") and not row.get("submitted_at")
    return deferred_submission(row)


def due(row: dict, batch_id: str, now: datetime) -> bool:
    """Retry once at the next handoff, then back off 5–60 minutes after further interruptions."""
    if (row.get("local_proof_hold") or row.get("last_retry_batch") == batch_id or row.get("operation")
            or row.get("submitted_at") or not independent_upload(row)):
        return False
    if row["state"] == "LOCAL_RETRY":
        if row.get("release_from") not in {"TRANSFER_RETRY", "STAGED"}:
            return False
    elif row["state"] != "TRANSFER_RETRY":
        return False
    elif row.get("generation") and not (row.get("retry_staged_read") and staged_without_submission(row)):
        return False
    rounds = row.get("interbatch_rounds", 0)
    if not rounds:
        return True
    try:
        when = datetime.fromisoformat(row.get("deferred_at", "").replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return False
    if type(rounds) is not int or rounds < 0 or when.tzinfo is None:
        return False
    minutes = min(60, 5 * 2 ** min(rounds - 1, 4))
    return now >= when + timedelta(minutes=minutes)


def admit_interrupted_transfer(worker) -> None:
    """Try one previously reserved TIFF. Never start a second uploader or wait for room."""
    batch_id = worker.lite_batch_id
    candidates = worker.journal.rows(worker.config.destination_parent, {"TRANSFER_RETRY", "LOCAL_RETRY"})
    now = datetime.now(timezone.utc)
    eligible = [r for r in candidates if due(r, batch_id, now)]
    if not eligible:
        return
    plan = json.loads((worker.config.mosaic_manifest_csv.parent / "lite_plan.json").read_text(encoding="utf-8"))
    earlier = {}
    for batch in plan["batches"]:
        if batch["id"] == batch_id:
            break
        earlier.update(dict.fromkeys(batch["expected"], batch["id"]))
    else:
        return
    pending = worker.rows(pending_only=True)
    if len(pending) >= (worker.config.upload.max_active_ingestions or 2) + 1:
        return
    active = active_batches(plan, pending)
    groups = PlannedGroups(plan)
    cap = worker.cloud.staging_limit_gib * 2**30
    limit = worker.config.lite_max_pending_batches
    for row in sorted(eligible, key=lambda r: (r.get("interbatch_rounds", 0), r.get("deferred_at", ""), r["asset_id"])):
        asset, sources = row["asset_id"], row["receipt"]["sources"]
        owner = earlier.get(next(iter(sources), ""))
        if not owner or any(earlier.get(name) != owner for name in sources) or groups.matches(sources) is not True:
            continue
        exclusive = limit == 1 and not pending
        if not exclusive and len(active | {batch_id, owner}) > limit:
            continue
        if (row["owner"] != worker.owner or row["bucket"] != worker.cloud.bucket
                or asset in worker.ee_operations_by_asset or asset in worker.ee_existing_asset_ids
                or not Path(row["local_file"]).resolve().is_relative_to(worker.config.input_folder.resolve())):
            continue
        extra = row["size"] if row.get("deleted_at") else 0
        if row["size"] > cap or worker.staged_bytes() + extra > cap:
            continue
        if worker.ready_stream is not None and worker.ready_stream.cancelled:
            return
        try:
            resumed = worker.prepare(worker.item(row), retry_batch=batch_id)
        except (ValueError, OSError) as exc:
            worker.logger.warning("Retaining interrupted mosaic %s for review: %s", asset, exc)
            continue
        if resumed["state"] in {"PREPARED", "TRANSFERRING", "STAGED"}:
            worker.exclusive_retry_asset = asset if exclusive else ""
            worker.logger.info("Retrying interrupted transfer from %s during %s: %s", owner, batch_id, asset)
            return
