"""Bounded batches around the unchanged, verified processing engine."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import shutil
from swotflow_lite.progress_data import BatchProgress
import threading
from typing import Callable

import yaml
from swotflow.processing import automation as engine
from swotflow.project.lock import automation_lock
from swotflow.earthengine.cloud.journal import read_rows
from swotflow_lite.planner import science_identity
from swotflow_lite.project import validate, write_json, lite_lock
from swotflow_lite.grouping import HEMISPHERE, configure_batch_execution, project_groups
from swotflow_lite import overlap
from swotflow_lite.download_recovery import pending_source
from swotflow_lite.unattended import RecoveryQueue


def cloud_rows(project: object) -> list[dict]:
    """Read only this project's chosen collection; pending is never completed."""
    return [r for r in read_rows(project.root/"00_logs/cloud_uploads.sqlite3")
            if r["collection"] == project.config["destination_parent"]]


def verified_sources(project: object, groups=None) -> dict[str, dict]:
    """Return source checksums from the last proven EE ingestion observations."""
    return verified_source_evidence(project, groups)[0]


def verified_source_evidence(project: object, groups=None, *, rows=None) -> tuple[dict[str, dict], list[dict]]:
    """Reject duplicate acquisition ownership instead of hiding it in a dictionary."""
    from swotflow.core.metadata import product_identity_key
    identity = groups.acquisition if groups is not None else product_identity_key
    represented: dict[str, dict] = {}
    owners: dict[str, list] = {}
    conflicts = []
    for row in (cloud_rows(project) if rows is None else rows):
        if row["state"] == "VERIFIED":
            sources = row["receipt"]["sources"]
            if groups is not None and groups.matches(sources) is False:
                conflicts.append({"acquisition": "Incomplete or different planned mosaic",
                                  "sources": sorted(sources), "assets": [row["asset_id"]]})
                continue
            for name, checksum in sources.items():
                key = identity(name) or name
                owners.setdefault(key, []).append((name, checksum, row["asset_id"]))
    for key, entries in owners.items():
        if len({(name, asset) for name, _, asset in entries}) != 1:
            conflicts.append({"acquisition": key, "sources": sorted({x[0] for x in entries}),
                              "assets": sorted({x[2] for x in entries})})
        else:
            represented[entries[0][0]] = entries[0][1]
    return represented, conflicts


def completed_local_checkpoint(folder: Path) -> bool:
    """Permit recovery uploads/cleanup without reserving a second local replay."""
    path = folder/"automation_run.json"
    if not path.is_file():
        return False
    state = engine.load_automation_run_state(path)
    mosaics = [r for r in state.stage_results if r.stage == "mosaic"]
    return bool(mosaics and mosaics[-1].status in {"success", "skipped"})


def batch_verified(batch: dict, represented: dict) -> bool:
    """Require every preferred source and its exact NASA checksum."""
    return bool(batch["expected"]) and all(represented.get(k) == v for k, v in batch["expected"].items())


def finished_group_local_stages(folder, batch, project):
    """Recover a locally finished batch whose previous publisher failed at handoff."""
    from swotflow_lite.grouping import batch_tiles
    state = engine.load_automation_run_state(folder / "automation_run.json")
    latest = engine.latest_stage_results_by_key(state)
    if not all((r := latest.get((batch["tile"], stage))) and r.status == "success"
               for stage in ("download", "duplicates", "extract", "mosaic")):
        return False
    if project.config["lite"]["cleanup_intermediates"]:
        return all((r := latest.get((tile, stage))) and r.status == "success"
                   for tile in batch_tiles(batch) for stage in ("raw_cleanup", "extracted_cleanup"))
    return True


def storage_problem(project: object, batch: dict) -> str:
    """Apply between-batch headroom and retained-mosaic backpressure.

    The expansion allowance is conservative scheduling guidance, not a hard
    per-file filesystem quota; the engine also checks reserve between stages.
    """
    limits = project.config["lite"]
    retained = sum(p.stat().st_size for p in (project.root/"03_mosaics").rglob("*") if p.is_file())
    if retained >= float(limits["max_prepared_gib"]) * 2**30:
        return (f"Prepared-mosaic storage limit reached: {retained/2**30:.1f} GiB retained; "
                f"configured limit {float(limits['max_prepared_gib']):.1f} GiB; "
                f"{shutil.disk_usage(project.root).free/2**30:.1f} GiB free on disk. "
                "This is a retained-mosaic cap, not a full disk. Raise it in Process and Resume, "
                "or import/verify in EE before guarded cleanup. Keep unuploaded mosaics.")
    if batch["source_bytes"] > float(limits["batch_source_gib"]) * 2**30:
        return "One complete acquisition day exceeds the source-byte batch limit. Increase that limit explicitly; its inputs will not be split."
    free = shutil.disk_usage(project.root).free
    # NetCDF compression varies. Also allocate a raster allowance per original
    # and per mosaic, instead of treating compressed source bytes as TIFF size.
    allowance = max(batch["source_bytes"] * 6,
                    (len(batch["expected"]) + batch["groups"]) * 512 * 2**20)
    required = float(limits["min_free_gib"]) * 2**30 + allowance
    if free < required:
        return f"Insufficient estimated processing headroom: {free/2**30:.1f} GiB free; {required/2**30:.1f} GiB reserve plus allowance required. Free space, reduce batch size and re-plan, or adjust limits."
    return ""


def cloud_config_path(project: object) -> Path:
    """Keep worker settings inside the data project, never in the application."""
    base = deepcopy(project.config)
    base["upload"].update(backend="gcs", scope="all", ee_sync_before_upload=True)
    base["upload"]["completion_mode"] = overlap.completion_mode(project.config)
    base["execution"].update(dry_run=False, require_confirmation=False, resume=True)
    # Cloud sync must include earlier batches and newly completed ingestions.
    for section in ("processing", "download"):
        for key in ("acquisition_start_date", "acquisition_end_date"):
            base.get(section, {}).pop(key, None)
    path = project.root/"00_logs/lite_cloud.yaml"
    path.write_text(yaml.safe_dump(base, sort_keys=False), encoding="utf-8")
    return path


def make_cloud_worker(project: object) -> object:
    """Use the same uploader metadata, provenance and report builder."""
    from swotflow.earthengine.uploader import load_config_file, configure_logging
    from swotflow.earthengine.cloud.worker import CloudUploader
    config = load_config_file(cloud_config_path(project))
    return CloudUploader(config, configure_logging(config, False), assume_yes=True)


def cleanup_verified_mosaics(project, *, keep_batch=None, plan=None):
    """Record actual global sweep counts once, including deletions from older batches."""
    from uuid import uuid4
    from swotflow.project.database import upsert_project_rows
    config = deepcopy(project.config)
    config.setdefault("cleanup", {}).update(mosaics_enabled=True, mosaic_policy="confirmed_ingestion")
    for section in ("processing", "download"):
        for key in ("acquisition_start_date", "acquisition_end_date"):
            config.get(section, {}).pop(key, None)
    started = engine.now_text()
    plan_path = project.root / "00_logs/lite_plan.json"
    protected = [keep_batch] if keep_batch else []
    if plan is None and plan_path.is_file():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    protected.extend(b for b in (plan or {}).get("batches", []) if b.get("local_finish_pending") or b.get("cleanup_pending"))
    windows = [(b["tile"], b["start"].replace("-", ""), b["end"].replace("-", "")) for b in protected]
    def retain(path):
        from swotflow.core.metadata import parse_swot_l2_hr_raster_metadata
        meta = parse_swot_l2_hr_raster_metadata(path)
        if not meta:
            return True
        tile = meta.fields["coordinate_system"]
        day = meta.fields["range_beginning"][:8]
        return any(grid == tile and first <= day <= last for grid, first, last in windows)
    count, size, errors = engine.cleanup_stage(config, "", "mosaic", **({"retain_path": retain} if protected else {}))
    if count or errors:
        event = dict(event_id=uuid4().hex, tile="ALL", batch="", stage="mosaic_cleanup",
                     status="warning" if errors else "success", start_time=started, end_time=engine.now_text(),
                     deleted_files=count, deleted_bytes=size, cleanup_policy="confirmed_ingestion",
                     message=f"Verified project-wide cleanup. {count} files removed. " + "; ".join(errors))
        upsert_project_rows(project.root / "00_logs/lite_cleanup.csv", [event],
                            dataset="lite_cleanup", durable=True)
    return count, size, errors


def sync_and_cleanup(project: object, progress: Callable[[str], None] = lambda _: None) -> None:
    """Refresh existing EE evidence, then use the established local cleanup guard."""
    from swotflow.earthengine.uploader import main
    with automation_lock(project.root):
        from swotflow_lite.manual_import import sync_manual_batches
        plans = sorted(p for p in (project.root/"00_logs/manual_batches").glob("*.json") if not p.name.endswith(".status.json"))
        if plans:
            worker = make_cloud_worker(project)
            try:
                sync_manual_batches(worker, plans)
            finally:
                worker.report.write()
        result = main(["--config", str(cloud_config_path(project)), "--sync-only", "--yes"])
        if result:
            raise RuntimeError("EE sync did not complete; retained files remain protected.")
        if project.config["lite"]["cleanup_mosaics"]:
            count, size, errors = cleanup_verified_mosaics(project)
            progress(f"Verified local cleanup: {count} files; {size/2**30:.3f} GiB. {len(errors)} retained cleanup errors.")
            if errors:
                progress("; ".join(errors[:3]))


def execute_batch(project, batch, folder, automatic, stop, progress, *, on_mosaic_ready=None,
                  early_download=None, on_cleanup=None):
    """Use the same local checkpoints and science for all scheduling modes."""
    config = project.config
    mode = "automatic" if automatic else "prepare"
    base = deepcopy(config)
    for section in ("processing", "download"):
        base.setdefault(section, {}).update(acquisition_start_date=batch["start"], acquisition_end_date=batch["end"])
    base["download"].update(start_date=batch["start"], end_date=batch["end"], utm_tiles=[batch["tile"]])
    base["cleanup"].update(mosaics_enabled=config["lite"]["cleanup_mosaics"], mosaic_policy="confirmed_ingestion")
    base["upload"].update(backend="gcs", completion_mode=overlap.completion_mode(config))
    # A prepared-only run can later upload using a separate orchestration
    # checkpoint. Scientific receipts prevent downloading/processing again.
    automation = engine.AutomationConfig(project.root, base, [batch["tile"]], batch["start"], batch["end"],
        include_upload=automatic, cleanup_enabled=config["lite"]["cleanup_intermediates"],
        min_free_space_gb=config["lite"]["min_free_gib"], continue_on_tile_failure=True,
        run_id=batch["id"]+"_"+mode, run_dir=folder, refresh_cmr=True, process_by_year=True)
    state_path = folder/"automation_run.json"
    from swotflow.processing.mosaic import MOSAIC_READY_PREFIX

    def stage_progress(tile, stage, status, message):
        if (status == "running" and stage.rsplit("/", 1)[-1] == "mosaic"
                and MOSAIC_READY_PREFIX in message and "\n" not in message):
            if on_mosaic_ready is not None:
                on_mosaic_ready(message.partition(MOSAIC_READY_PREFIX)[2])
        else:
            progress(f"{tile} / {stage}: {message}")

    if config['mosaic'].get('grouping_mode') == HEMISPHERE:
        from swotflow_lite.grouped_runner import run_group_batch
        return run_group_batch(project,batch,folder,automatic,stop,progress,stage_progress=stage_progress,
                               **({"early_download": early_download} if early_download else {}),
                               **({"on_cleanup": on_cleanup} if on_cleanup else {}))
    configure_batch_execution(base, batch, folder)
    automation.deferred_download_retry_passes = 0  # Lite schedules the retry after other batches.
    previous = engine.load_automation_run_state(state_path) if state_path.exists() else None
    return engine.run_automation(automation, preflight_state=previous, stop_event=stop,
        progress_callback=stage_progress)


def finish_independent_groups(project, batch, state, folder, stop, progress, automatic):
    from swotflow_lite.partial_batch import hold_mosaic_sources, prepare_siblings
    files = prepare_siblings(project, batch, state, folder, stop, progress)
    if automatic and files and not stop.is_set():
        from swotflow_lite.lookahead import publish
        result = publish(project, batch, files, progress)
        result.run_id = state.run_id
        engine.append_stage_result(state, result)
        if result.failed_mosaic_sources:
            hold_mosaic_sources(batch, result.failed_mosaic_sources, result.message)
        if result.status == "failed":
            batch.update(state="attention", detail=result.message)


def run(project: object, stop: threading.Event, progress: Callable[[str], None] = lambda _: None, *, on_progress=None) -> dict:
    """Resume batches while preserving the existing per-stage durable checkpoints."""
    config = project.config
    validate(config, cloud=config["lite"]["mode"] == "automatic")
    path = project.root/"00_logs/lite_plan.json"
    if not path.exists():
        raise ValueError("Run Catalogue / plan first.")
    plan = json.loads(path.read_text(encoding="utf-8"))
    current_scope = {"tiles": list(config["download"]["utm_tiles"]),
                     "start": config["download"]["start_date"], "end": config["download"]["end_date"]}
    if plan["science"] != science_identity(config) or plan["scope"] != current_scope:
        raise ValueError("Scope/scientific settings changed. Refresh the plan before Resume.")
    automatic = config["lite"]["mode"] == "automatic"
    groups = project_groups(project, plan)
    overlapping = overlap.enabled(config)
    meter = BatchProgress(plan["batches"], automatic, on_progress) if on_progress else None
    watch = {"on_verified": meter.verified} if meter else {}
    if meter:
        meter.display("Checking saved work and EE receipts" if automatic else "Checking saved work")
    # A project-wide Lite lock prevents a second controller changing batch state.
    from swotflow_lite.staging_recovery import on_run_exit
    from swotflow_lite.handoff import cloud_operation, finish_for_export, finishing_batch
    operation = cloud_operation(project, progress) if automatic else lite_lock(project.root)
    from swotflow.earthengine.cloud.reconnect import automatic_reconnect
    with (engine.keep_system_awake(enabled=automatic, keep_display_awake=False),
          automatic_reconnect(stop if automatic else None, progress,
                              extended=config['lite'].get('unattended_recovery', False)), operation,
          on_run_exit(project, automatic, plan, stop, progress)):
        if automatic and config["lite"].get("prepare_one_ahead", False):
            from swotflow_lite.lookahead import run_pipeline
            from swotflow_lite.adaptive import schedule
            with schedule(config, progress):
                return run_pipeline(project, plan, stop, progress, meter)
        if any(b.get("cleanup_pending") for b in plan["batches"]):
            from swotflow_lite.deferred_cleanup import BatchCleanup
            with automation_lock(project.root):
                BatchCleanup(project, plan, stop, progress, None).recover()
        if automatic:
            sync_and_cleanup(project, progress)

        def catch_up_cloud():
            from swotflow_lite.lookahead import retry_deferred_transfers
            recovered = retry_deferred_transfers(project, plan, stop, progress)
            overlap.refresh(project, plan, **watch)
            return recovered

        recovery = RecoveryQueue(project, plan, stop, progress)
        storage_attempts = set()
        checked_storage = automatic and plan.get("pipeline", {}).get("state") == "storage_pause"
        for batch_number, batch, retry in recovery.attempts(before_idle=catch_up_cloud if automatic else None):
            if finishing_batch(stop):
                break
            if stop.is_set():
                progress("Stopped between batches; Resume preserves completed stages.")
                break
            represented = verified_sources(project, groups)
            if batch.get("local_finish_pending"):
                # The last streamed group can reach EE before extracted cleanup.
                # Finish the original prepare-only checkpoint even after a mode change.
                folder = path.parent / "lite_runs" / batch["id"] / (
                    "grouped" if config["mosaic"]["grouping_mode"] == HEMISPHERE else "prepare")
                state = execute_batch(project, batch, folder, False, stop, progress)
                deferred = pending_source(state, batch, retry, recovery)
                if deferred:
                    batch.update(state=deferred[0], detail=deferred[1])
                    write_json(path, plan)
                    progress(f"{batch['tile']} {batch['start']} / {deferred[0]}: {deferred[1]}")
                    try:
                        finish_independent_groups(project, batch, state, folder, stop, progress, automatic)
                    except (ValueError, OSError) as exc:
                        batch.update(state="attention", detail=str(exc))
                        write_json(path, plan)
                        break
                    batch.pop("local_finish_pending")
                    write_json(path, plan)
                    continue
                if state.stopped or state.errors or not state.preflight_ok or any(
                        b.get("status") not in {"complete", "upload_pending"} for b in state.year_batches):
                    batch.update(state="paused" if state.stopped else "attention",
                                 detail=state.stop_reason or "; ".join(state.errors) or "Local checkpoint needs review.")
                    write_json(path, plan)
                    break
                from swotflow_lite.lookahead import files_for_batch
                files_for_batch(project, batch, folder)
                batch.pop("local_finish_pending")
                batch.update(state="locally_ready", detail="Local processing and cleanup checkpoint completed.")
                write_json(path, plan)
                if automatic and config["lite"]["cleanup_mosaics"]:
                    cleanup_verified_mosaics(project)
            if meter and batch_number == 1:
                meter.verified({b["id"] for b in plan["batches"] if batch_verified(b, represented)
                                or (not automatic and b["state"] == "locally_ready")})
            if batch_verified(batch, represented):
                batch.pop("unverified_sources", None)
                batch.pop("local_holds", None)
                batch.update(state="ee_verified", detail="All preferred sources have matching confirmed EE provenance.")
                write_json(path, plan)
                if meter:
                    meter.complete(batch)
                continue
            if overlapping:
                if not overlap.wait_for_room(project, plan, stop, progress, current=batch["id"], **watch):
                    break
                represented, rows = overlap.refresh(project, plan, **watch)
                if batch_verified(batch, represented) or overlap.submitted(batch, represented, rows):
                    continue
            if batch["state"] == "locally_ready" and not automatic:
                continue
            mode = "automatic" if automatic else "prepare"
            folder = project.root/"00_logs/lite_runs"/batch["id"]/mode
            if config['mosaic'].get('grouping_mode') == HEMISPHERE:
                # Switching manual/automatic transfer must retain the same local
                # prefix, including proof for already-cleaned originals/extracts.
                folder = project.root/'00_logs/lite_runs'/batch['id']/'grouped'
            recovery_ready = batch["state"] == "locally_ready" or completed_local_checkpoint(folder)
            problem = "" if recovery_ready else storage_problem(project, batch)
            if problem and automatic:
                from swotflow_lite.lookahead import recover_storage
                checked_storage = True
                problem = recover_storage(project, plan, batch, problem, stop, progress, storage_attempts, watch)
                if problem is None:
                    if not stop.is_set() and not finishing_batch(stop):
                        return plan
                    break
                if batch["state"] in {"ee_verified", "ee_pending"}:
                    represented, rows = overlap.refresh(project, plan, **watch)
                    if batch_verified(batch, represented) or overlap.submitted(batch, represented, rows):
                        continue
            if problem:
                batch.update(state="storage_pause", detail=problem)
                if automatic:
                    plan.setdefault("pipeline", {}).update(state="storage_pause", detail=problem)
                write_json(path, plan)
                progress(problem)
                if automatic and not finishing_batch(stop):
                    return plan
                break
            state_path = folder/"automation_run.json"
            if meter:
                meter.starting(batch, batch_number, batch["state"] == "pending" and not state_path.exists() and not batch.get("run_dir"))
            batch.update(state="running", run_dir=str(folder), run_mode=mode, detail="")
            write_json(path, plan)
            progress(f"Batch {batch_number}/{len(plan['batches'])}: {batch['tile']} "
                     f"{batch['start']} to {batch['end']}: {len(batch['expected'])} originals, about {batch['groups']} mosaics")
            try:
                state = execute_batch(project, batch, folder, automatic, stop, progress)
                if state.stopped:
                    batch.update(state="paused", detail=state.stop_reason or "Stopped after current stage")
                elif deferred := pending_source(state, batch, retry, recovery):
                    batch.update(state=deferred[0], detail=deferred[1])
                    write_json(path, plan)
                    progress(f"{batch['tile']} {batch['start']} / {deferred[0]}: {deferred[1]}")
                    finish_independent_groups(project, batch, state, folder, stop, progress, automatic)
                elif state.errors or not state.preflight_ok or any(b.get("status") not in {"complete", "upload_pending"} for b in state.year_batches):
                    batch.update(state="attention", detail="; ".join(state.errors) or "A stage requires review; records and files retained.")
                elif automatic:
                    rows = cloud_rows(project)
                    represented = verified_source_evidence(project, groups, rows=rows)[0]
                    outcome = overlap.observed_batch_checkpoint(batch, batch_verified(batch, represented), represented,
                            overlap.submitted_sources(rows, groups), overlap.active_batches(plan, rows),
                            overlap.deferred_sources(rows, groups))
                    state_name, detail = outcome or ("attention", "Outstanding sources have no complete Cloud handoff.")
                    batch.update(state=state_name, detail=detail)
                else:
                    batch.update(state="locally_ready", detail="Processing finished; manual bucket upload / EE ingestion still required.")
            except Exception as exc:
                batch.update(state="attention", detail=str(exc))
                progress(f"Batch retained for review: {exc}")
            if batch["state"] in {"ee_verified", "ee_pending", "locally_ready"}:
                batch.pop("unverified_sources", None)
                batch.pop("local_holds", None)
            write_json(path, plan)
            if meter and (batch["state"] == "ee_verified" or (not automatic and batch["state"] == "locally_ready")):
                meter.complete(batch)
            if batch["state"] in {"paused", "storage_pause"}:
                break
        else:
            if automatic and not stop.is_set() and not finishing_batch(stop):
                if not catch_up_cloud():
                    plan.setdefault("pipeline", {}).update(state="paused" if stop.is_set() else "attention",
                        detail="Cloud catch-up is unfinished. The pending TIFFs and receipts are retained.")
                    write_json(path, plan)
                    return plan
            if overlapping and not stop.is_set() and not finishing_batch(stop):
                if overlap.wait_for_room(project, plan, stop, progress, drain=True, **watch):
                    sync_and_cleanup(project, progress)
                    overlap.refresh(project, plan, **watch)
                    complete = bool(plan["batches"]) and all(b["state"] == "ee_verified" and
                               not b.get("cleanup_pending") for b in plan["batches"])
                    plan["pipeline"].update(state="complete" if complete else "attention",
                        detail="All planned sources verified in EE." if complete else "Some batches require review; no pending or failed files were discarded.")
                    write_json(path, plan)
        if finishing_batch(stop):
            return finish_for_export(project, plan, stop, progress, automatic)
        if (recovery.enabled or checked_storage) and not overlapping:
            if automatic:
                complete = bool(plan["batches"]) and all(b["state"] == "ee_verified" and
                           not b.get("cleanup_pending") for b in plan["batches"])
                plan.setdefault("pipeline", {}).update(state="complete" if complete else "attention",
                    detail="All planned sources verified in EE." if complete else "Review incomplete batches in Statistics.")
                write_json(path, plan)
            elif plan.get("pipeline", {}).get("state") == "running":
                # Local preparation alone does not certify Earth Engine coverage.
                plan["pipeline"].update(state="ready", detail="Local run ended. Check batch status in Statistics.")
                write_json(path, plan)
        if (overlapping or recovery.enabled or checked_storage) and stop.is_set():
            plan.setdefault("pipeline", {}).update(state="paused", detail="Stopped after current stage; saved EE tasks may continue remotely.")
            write_json(path, plan)
    return plan
