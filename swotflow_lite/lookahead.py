"""One local producer and one Cloud publisher, sharing the existing project receipts."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from swotflow.project.lock import automation_session, upload_lock
from swotflow_lite import overlap, runner
from swotflow_lite.grouped_runner import group_config, verify_group_outputs
from swotflow_lite.grouping import HEMISPHERE
from swotflow_lite.download_recovery import batch_attempts, pending_source
from swotflow_lite.project import write_json


def files_for_batch(project, batch, folder):
    """Freeze exact local TIFF paths, hashes and source sets at handoff."""
    if project.config["mosaic"]["grouping_mode"] == HEMISPHERE:
        config = group_config(project, batch, folder, False)
    else:
        config = runner.engine.build_tile_config_dict(project.config, batch["tile"], folder,
            start_date=batch["start"], end_date=batch["end"], include_upload=False)
    files = verify_group_outputs(config, batch, project.root)
    memberships = {frozenset(sources) for _, sources in files.values()}
    if len(memberships) != len(files):
        raise ValueError("Multiple local mosaics claim the same planned sources. Review the files before upload.")
    return files


def publish(project, batch, files, progress):
    """The sole Cloud writer uses the existing admission, verification and cleanup rules."""
    started = runner.engine.now_text()
    try:
        with upload_lock(Path(project.config["artifacts"]["report_csv"]).parent):
            worker = runner.make_cloud_worker(project)
            worker.prepared_files = files
            code = worker.run()
        message = f"Cloud worker finished for {len(files)} local mosaics (return code {code})."
    except Exception as exc:
        code = 1
        message = f"Cloud handoff requires review: {exc}"
    result = runner.engine.AutomationStageResult(batch["id"], batch["tile"], "upload",
        "success" if code == 0 else "failed", started, runner.engine.now_text(), return_code=code, message=message)
    progress(f"{batch['tile']} / upload: {message}")
    return result


def run_pipeline(project, plan, stop, progress, meter):
    """Prepare at most one waiting batch. Only the controller mutates the plan."""
    path = project.root / "00_logs/lite_plan.json"
    batches = plan["batches"]
    pipeline = plan.setdefault("pipeline", {})
    watch = {"on_verified": meter.verified} if meter else {}
    active = None
    outcome = "running"

    def record(batch, state, detail):
        if state in {"locally_ready", "cloud_uploading"}:
            batch.pop("unverified_sources", None)
        if state in {"running", "locally_ready", "cloud_uploading"}:
            pipeline.update(state="running", detail="One batch ahead on local disk.")
        batch.update(state=state, detail=detail)
        write_json(path, plan)
        progress(f"{batch['tile']} {batch['start']} / {state}: {detail}")

    def settle():
        nonlocal active, represented, rows
        if active is None:
            return True
        previous, future = active
        result = future.result()
        active = None
        checkpoint = runner.engine.load_automation_run_state(Path(previous["run_dir"]) / "automation_run.json")
        result.run_id = checkpoint.run_id
        runner.engine.append_stage_result(checkpoint, result)
        represented, rows = overlap.refresh(project, plan, **watch)
        if result.return_code or not (runner.batch_verified(previous, represented)
                                     or overlap.submitted(previous, represented, rows)):
            record(previous, "attention", result.message + " Check the Cloud queue and Resume with retained files.")
            return False
        return True

    with automation_session(project.root), ThreadPoolExecutor(max_workers=1, thread_name_prefix="lite-cloud") as pool:
        runner.sync_and_cleanup(project, progress)
        pipeline.update(state="running", detail="One batch ahead on local disk.")
        represented, rows = overlap.refresh(project, plan, **watch)
        try:
            for number, batch, retry in batch_attempts(batches):
                if stop.is_set():
                    break
                if runner.batch_verified(batch, represented) or overlap.submitted(batch, represented, rows):
                    continue
                grouped = project.config["mosaic"]["grouping_mode"] == HEMISPHERE
                base = path.parent / "lite_runs" / batch["id"]
                folder = base / ("grouped" if grouped else "prepare")
                # An interrupted exact-tile automatic run has its own yearly checkpoint.
                # Finish it using its original engine/mode before switching to the new route.
                legacy = not grouped and (base / "automatic" / "automation_run.json").is_file()
                if legacy:
                    folder = base / "automatic"
                    if not settle():
                        outcome = "attention"
                        break
                checkpoint = folder / "automation_run.json"
                local_done = runner.completed_local_checkpoint(folder)
                if not local_done:
                    problem = runner.storage_problem(project, batch)
                    if problem and (active or overlap.active_batches(plan, rows)):
                        if not settle():
                            outcome = "attention"
                            break
                        if not overlap.wait_for_room(project, plan, stop, progress, drain=True, **watch):
                            outcome = pipeline["state"]
                            break
                        problem = runner.storage_problem(project, batch)
                    if problem:
                        record(batch, "storage_pause", problem)
                        outcome = "storage_pause"
                        break
                if meter:
                    meter.starting(batch, number, not checkpoint.exists() and not batch.get("run_dir"))
                batch.update(run_dir=str(folder), run_mode="automatic")
                try:
                    # A mosaic checkpoint alone does not establish that local cleanup finished.
                    # Run the local engine through its saved stages unless a full ready handoff exists.
                    if legacy or batch["state"] not in {"locally_ready", "cloud_uploading", "ee_pending"} or not local_done:
                        record(batch, "running", "Preparing locally from the saved plan.")
                        state = runner.execute_batch(project, batch, folder, legacy, stop, progress)
                        if state.stopped:
                            record(batch, "paused", state.stop_reason or "Local stage paused.")
                            outcome = "paused"
                            break
                        deferred = pending_source(state, batch, retry)
                        if deferred:
                            record(batch, *deferred)
                            if active and active[1].done() and not settle():
                                outcome = "attention"
                                break
                            continue
                        if state.errors or not state.preflight_ok or any(
                                item.get("status") not in {"complete", "upload_pending"} for item in state.year_batches):
                            raise ValueError("; ".join(state.errors) or "The local stage checkpoint requires review.")
                        if legacy:
                            represented, rows = overlap.refresh(project, plan, **watch)
                            if not (runner.batch_verified(batch, represented) or overlap.submitted(batch, represented, rows)):
                                raise ValueError("Earlier automatic run still has unresolved uploads.")
                            continue
                    files = files_for_batch(project, batch, folder)
                    record(batch, "locally_ready", "Exact source membership checked. Waiting for the Cloud worker.")
                except Exception as exc:
                    record(batch, "attention", str(exc))
                    outcome = "attention"
                    break
                if not settle():
                    outcome = "attention"
                    break
                if stop.is_set():
                    break
                if not overlap.wait_for_room(project, plan, stop, progress, current=batch["id"], **watch):
                    outcome = pipeline["state"]
                    break
                # A verification sweep can remove only proven copies. Filter the frozen
                # subset after that sweep. Pending and failed files stay eligible for recovery.
                represented, rows = overlap.refresh(project, plan, **watch)
                if runner.batch_verified(batch, represented) or overlap.submitted(batch, represented, rows):
                    continue
                files = {path: evidence for path, evidence in files.items() if not
                         runner.batch_verified({"expected": evidence[1]}, represented)}
                if not files:
                    record(batch, "attention", "No local mosaic covers the unresolved Cloud sources.")
                    outcome = "attention"
                    break
                if stop.is_set():
                    break
                record(batch, "cloud_uploading", "Sending verified local mosaics under the Cloud staging cap.")
                active = (batch, pool.submit(publish, project, batch, files, progress))
        finally:
            if not settle():
                outcome = "attention"
        if stop.is_set() and outcome != "attention":
            outcome = "paused"
        if outcome == "running":
            if overlap.wait_for_room(project, plan, stop, progress, drain=True, **watch):
                runner.sync_and_cleanup(project, progress)
                overlap.refresh(project, plan, **watch)
                outcome = "complete" if batches and all(b["state"] == "ee_verified" for b in batches) else "attention"
            else:
                outcome = pipeline["state"]
        pipeline.update(state=outcome, detail="One-batch lookahead. See processing batches and Cloud receipts.")
        write_json(path, plan)
        return plan
