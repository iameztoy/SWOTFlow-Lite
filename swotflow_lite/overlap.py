"""Bounded overlap with remote EE work; never run two local project writers."""
from __future__ import annotations

import time

from swotflow.project.lock import automation_lock, upload_lock
from swotflow.earthengine.cloud.reconnect import monitoring_time
from swotflow_lite.project import write_json

ACTIVE = {"PREPARED", "TRANSFERRING", "STAGED", "SUBMITTING", "INGESTING"}


def enabled(config: dict) -> bool:
    """Older projects and manual preparation keep their existing behavior."""
    lite = config.get("lite", {})
    return lite.get("mode") == "automatic" and (
        lite.get("overlap_ee_ingestion", False) or lite.get("prepare_one_ahead", False))


def completion_mode(config: dict) -> str:
    return "submit_and_continue" if enabled(config) else "wait_for_ee"


def submitted(batch: dict, represented: dict, rows: list[dict]) -> bool:
    """Skip replay only when every exact source is verified or has a saved EE task."""
    from swotflow_lite.grouping import PlannedGroups
    relevant = [row for row in rows if row["state"] == "INGESTING" and
                not batch["expected"].keys().isdisjoint(row["receipt"]["sources"])]
    if not relevant:
        return covered_by_task(batch, represented, {})
    return covered_by_task(batch, represented, submitted_sources(relevant, PlannedGroups({"batches": [batch]})))


def submitted_sources(rows: list[dict], groups=None) -> dict:
    """Index active collection receipts once when reconciling an entire plan."""
    return {name: checksum for row in rows if row["state"] == "INGESTING" and row.get("operation")
            and (groups is None or groups.matches(row["receipt"]["sources"]) is not False)
            for name, checksum in row["receipt"]["sources"].items()}


def deferred_sources(rows, groups):
    """Only matching groups with a known, isolated failure can release the publisher."""
    from swotflow.earthengine.cloud.recovery import independent_upload
    return {name: checksum for row in rows
            if independent_upload(row)
            and groups.matches(row["receipt"]["sources"]) is True
            for name, checksum in row["receipt"]["sources"].items()}


def covered_by_task(batch: dict, represented: dict, inflight: dict) -> bool:
    return bool(batch["expected"]) and all(represented.get(k) == v or inflight.get(k) == v
                                           for k, v in batch["expected"].items())


def active_batches(plan: dict, rows: list[dict]) -> set[str]:
    """Count unfinished batches from durable operations, including uncertain outcomes."""
    sources = {name for row in rows if row["state"] in ACTIVE for name in row["receipt"]["sources"]}
    return {b["id"] for b in plan["batches"] if not sources.isdisjoint(b["expected"])} if sources else set()


def observed_batch_checkpoint(batch: dict, verified: bool, represented: dict, inflight: dict,
                              active: set[str], deferred=None) -> tuple[str, str] | None:
    """Project the latest source and task evidence onto a saved EE checkpoint."""
    if batch.get("local_finish_pending"):
        return None  # The producer still owns the local stage checkpoint.
    if verified:
        return "ee_verified", "All preferred sources have matching confirmed EE provenance."
    if covered_by_task(batch, represented, inflight):
        return "ee_pending", "Saved EE tasks cover the outstanding sources. Verification is pending."
    # An unsubmitted reservation does not repair the local file. Preserve the
    # affected inputs and any NASA timer so Resume can re-enter local processing.
    if batch.get("local_holds", {}).get("mosaic") and batch["state"] in {
            "mosaic_pending", "download_pending", "source_read_pending"}:
        return None
    if deferred and all(represented.get(n) == v or inflight.get(n) == v or deferred.get(n) == v
                        for n, v in batch["expected"].items()):
        return "upload_retry_pending", "Cloud receipts identify files waiting for transfer, capacity or ingestion recovery."
    if batch["state"] == "ee_verified" or (batch["state"] == "ee_pending" and batch["id"] not in active):
        return "attention", "Full EE coverage is unconfirmed. Review this batch's Cloud receipts before retrying."
    return None


def checked_pipeline_state(saved: str, batches: list[dict]) -> str:
    """A previously finished pipeline needs current coverage for every batch."""
    if saved not in {"complete", "verification_pending"}:
        return saved
    if any(b.get("cleanup_pending") for b in batches):
        return "attention"
    states = {b["state"] for b in batches}
    if states == {"ee_verified"}:
        return "complete"
    if "attention" in states or not states:
        return "attention"
    if states <= {"ee_verified", "ee_pending"}:
        return "verification_pending"
    return "attention" if saved == "complete" else saved


def reconcile(project: object, progress, *, context: dict | None = None) -> None:
    """Poll recorded tasks and reuse guarded cleanup, without a full inventory scan.

    Called only between local stages/batches under the project operation lock.
    A fresh report owner per waiting period avoids overwriting changes made by
    an upload subprocess. Reuse it only while no local stage can write history.
    """
    from swotflow_lite import runner
    context = {} if context is None else context
    with automation_lock(project.root), upload_lock(project.root / "00_logs"):
        if "worker" not in context:
            context["worker"] = runner.make_cloud_worker(project)
        worker = context["worker"]
        try:
            worker.reconcile()
        finally:
            worker.report.write()
        verified = frozenset((r['asset_id'], r['receipt'].get('token',''))
                             for r in worker.rows() if r['state']=='VERIFIED')
        if project.config["lite"]["cleanup_mosaics"] and context.get('cleaned') != verified:
            count, size, errors = runner.cleanup_verified_mosaics(project, plan=context.get("plan"))
            if count:
                context["space_reclaimed"] = True
            if count or errors:
                progress(f"Overlap cleanup: {count} verified files; {size/2**30:.3f} GiB; {len(errors)} retained errors.")
            if not errors:
                context['cleaned'] = verified


def refresh(project: object, plan: dict, *, on_verified=None, persist=True) -> tuple[dict, list[dict]]:
    """Persist completion only from the same source evidence used by Statistics."""
    from swotflow_lite import runner
    groups = runner.project_groups(project, plan)
    rows = runner.cloud_rows(project)
    represented, conflicts = runner.verified_source_evidence(project, groups, rows=rows)
    if conflicts:
        raise ValueError("Conflicting source ownership in EE; retain files and review before continuing.")
    confirmed = set() if on_verified else None
    inflight = submitted_sources(rows, groups)
    deferred = deferred_sources(rows, groups)
    active = active_batches(plan, rows)
    for batch in plan["batches"]:
        checkpoint = observed_batch_checkpoint(batch, runner.batch_verified(batch, represented), represented, inflight, active, deferred)
        if checkpoint is None:
            continue
        state, detail = checkpoint
        batch.update(state=state, detail=detail)
        if state in {"ee_verified", "ee_pending"}:
            batch.pop("nasa_retry", None)
            batch.pop("unverified_sources", None)
            batch.pop("local_holds", None)
        if state == "ee_verified" and confirmed is not None:
            confirmed.add(batch["id"])
    pipeline = plan.setdefault("pipeline", {})
    pipeline["pending_batches"] = len(active)
    if "state" in pipeline:
        state = checked_pipeline_state(pipeline["state"], plan["batches"])
        if state != pipeline["state"]:
            detail = ("All planned sources verified in EE." if state == "complete" else
                      "Check the updated EE verification status of the affected batches.")
            pipeline.update(state=state, detail=detail)
    if persist:
        write_json(project.root/"00_logs/lite_plan.json", plan)
    if on_verified:
        on_verified(confirmed)
    return represented, rows


def wait_for_room(project: object, plan: dict, stop, progress, *, current: str = "", drain: bool = False,
                  on_verified=None, storage_batch=None, on_storage_slot=None) -> bool:
    """Wait interruptibly at the bound or at run end; timeout never means completion."""
    execution = project.config.get("execution", {})
    deadline = monitoring_time() + max(1, float(execution.get("wait_timeout_minutes", 720))) * 60
    interval = max(5, float(execution.get("task_poll_seconds", 20)))
    limit = int(project.config["lite"].get("max_pending_batches", 2))
    announced = False
    watch = {"on_verified": on_verified} if on_verified else {}
    context: dict = {"plan": plan}
    while not stop.is_set():
        previously_cleaned = context.get("cleaned")
        reconcile(project, progress, context=context)
        # Each exit/wait branch saves both the evidence and scheduler status atomically.
        _, rows = refresh(project, plan, persist=False, **watch)
        receipts = rows
        if storage_batch is not None:
            # The publisher can resume a saved transfer under its original
            # reservation. Leave the final completion check unchanged.
            from swotflow_lite.transfer_retry import resumable_reservation
            rows = [r for r in rows if r["state"] not in ACTIVE or not resumable_reservation(r)]
        pending = active_batches(plan, rows) - ({current} if current else set())
        operations = [row for row in rows if row["state"] == "INGESTING" and row.get("operation")]
        polling = active_batches(plan, operations) & pending
        room = not pending or (not drain and len(polling) < limit)
        if (storage_batch is not None and polling and len(polling) < limit
                and (context.pop("space_reclaimed", False) or context.get("cleaned") != previously_cleaned
                     or not announced)):
            from swotflow_lite import runner
            room = not runner.storage_problem(project, storage_batch)
            # One slow operation need not occupy an otherwise free upload slot.
            # Offer only the fresh, post-cleanup inventory to the sole publisher.
            if (not room and on_storage_slot and enabled(project.config) and pending == polling
                    and not stop.is_set() and "worker" in context):
                active = sum(r["state"] in {"SUBMITTING", "INGESTING"} for r in receipts)
                if active < int(project.config.get("upload", {}).get("max_active_ingestions") or 2):
                    room = on_storage_slot(receipts, context["worker"])
        if room:
            plan["pipeline"].update(state="ready", detail="")
            write_json(project.root/"00_logs/lite_plan.json", plan)
            return True
        if not polling:
            detail = "Saved Cloud transfers have no EE operation to poll. Resume their recorded uploads."
            plan["pipeline"].update(state="attention", detail=detail)
            write_json(project.root/"00_logs/lite_plan.json", plan)
            progress(detail)
            return False
        detail = f"Waiting for {len(polling)} batches with active EE operations. Prepared files and provenance retained."
        if not announced:
            progress(detail); announced = True
        plan["pipeline"].update(state="waiting_for_ee", detail=detail)
        write_json(project.root/"00_logs/lite_plan.json", plan)
        if "worker" in context and context["worker"].wait_if_offline(operations) is True:
            continue
        if monitoring_time() >= deadline:
            plan["pipeline"].update(state="verification_pending", detail="EE monitoring deadline reached. Resume polls saved operations before any retry.")
            write_json(project.root/"00_logs/lite_plan.json", plan)
            progress(plan["pipeline"]["detail"])
            return False
        stop.wait(min(interval, max(0, deadline-monitoring_time())))
    plan.setdefault("pipeline", {}).update(state="paused", detail="Stopped between stages; recorded EE tasks may continue remotely.")
    write_json(project.root/"00_logs/lite_plan.json", plan)
    return False
