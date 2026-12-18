"""One local producer and one Cloud publisher, sharing the existing project receipts."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

from swotflow.project.lock import automation_session, upload_lock
from swotflow_lite import overlap, runner
from swotflow_lite.deferred_cleanup import BatchCleanup
from swotflow_lite.handoff import finish_for_export, finishing_batch
from swotflow_lite.grouped_runner import IncompleteMosaics, group_config, verify_group_outputs
from swotflow_lite.grouping import HEMISPHERE, PlannedGroups
from swotflow_lite.partial_batch import hold_mosaic_sources
from swotflow_lite.download_recovery import pending_source
from swotflow_lite.unattended import RecoveryQueue
from swotflow_lite.project import cleanup_overlap_enabled, write_json
from swotflow_lite.streaming import ReadyMosaics
from swotflow.processing.mosaic import parse_config as mosaic_config


def local_config(project, batch, folder):
    if project.config["mosaic"]["grouping_mode"] == HEMISPHERE:
        return group_config(project, batch, folder, False)
    config = runner.engine.build_tile_config_dict(project.config, batch["tile"], folder,
        start_date=batch["start"], end_date=batch["end"], include_upload=False)
    for section in ("download", "processing"):
        config[section].update(acquisition_start_date=batch["start"], acquisition_end_date=batch["end"])
    return config


def files_for_batch(project, batch, folder):
    """Freeze exact local TIFF paths, hashes and source sets at handoff."""
    return verify_group_outputs(local_config(project, batch, folder), batch, project.root)


def publish(project, batch, files, progress, *, preceding=None):
    """The sole Cloud writer uses the existing admission, verification and cleanup rules."""
    started = runner.engine.now_text()
    held = set()
    try:
        if preceding is not None and preceding.result().status == "failed":
            raise ValueError("The previous Cloud handoff needs review. Ready local mosaics are retained.")
        with upload_lock(Path(project.config["artifacts"]["report_csv"]).parent):
            worker = runner.make_cloud_worker(project)
            worker.lite_batch_id = batch["id"]
            if isinstance(files, ReadyMosaics):
                worker.prepared_files = {}
                worker.ready_stream = files
            else:
                worker.prepared_files = files
            code = worker.run()
        message = f"Cloud worker finished for {len(worker.prepared_files)} local mosaics (return code {code})."
        if worker.local_mosaic_errors:
            groups = PlannedGroups({"batches": [batch]})
            for path, reason in worker.local_mosaic_errors.items():
                _, sources = worker.prepared_files[path]
                if groups.matches(sources) is not True:
                    raise ValueError("Unrecognized source membership for a held mosaic: " + path.name)
                held.update(sources)
                message += " " + reason
        if code == 2:
            message += " Held files remain in the recovery queue. Independent batches can continue."
    except Exception as exc:
        code = 1
        message = f"Cloud handoff requires review: {exc}"
    result = runner.engine.AutomationStageResult(batch["id"], batch["tile"], "upload",
        "success" if code == 0 else "warning" if code == 2 else "failed",
        started, runner.engine.now_text(), return_code=code, message=message,
        failed_mosaic_sources=sorted(held) if code == 2 else [])
    progress(f"{batch['tile']} / upload: {message}")
    return result


def retry_deferred_transfers(project, plan, stop, progress):
    """One bounded catch-up after independent work; reuse the exact TIFF and session."""
    groups = runner.project_groups(project, plan)
    from swotflow.earthengine.cloud.recovery import independent_upload
    receipts = [row for row in runner.cloud_rows(project) if independent_upload(row) and row.get("ee_file_failure") != "image"
                and groups.matches(row["receipt"]["sources"]) is True]
    cap = float(project.config.get("cloud_upload", {}).get("staging_limit_gib", 3)) * 2**30
    receipts = [r for r in receipts if r["state"] != "WAITING_CAP" or r["size"] <= cap]
    if not receipts:
        return True
    owners = {name: b["id"] for b in plan["batches"] for name in b["expected"]}
    pending = {}
    for row in receipts:
        source = row["receipt"]["sources"]
        pending.setdefault(owners[next(iter(source))], {})[Path(row["local_file"])] = (row["sha256"], source)
    for batch in plan["batches"]:
        files = pending.get(batch["id"])
        if not files:
            continue
        if stop.is_set():
            return False
        progress(f"{batch['tile']}: retrying {len(files)} retained bucket transfer(s).")
        result = publish(project, batch, files, progress)
        if result.failed_mosaic_sources:
            hold_mosaic_sources(batch, result.failed_mosaic_sources, result.message)
            write_json(project.root / "00_logs/lite_plan.json", plan)
        folder = batch.get("run_dir")
        if folder and (path := Path(folder) / "automation_run.json").is_file():
            checkpoint = runner.engine.load_automation_run_state(path)
            result.run_id = checkpoint.run_id
            runner.engine.append_stage_result(checkpoint, result)
        if result.status == "failed":
            return False
    return True


def run_pipeline(project, plan, stop, progress, meter):
    """Prepare at most one waiting batch. Only the controller mutates the plan."""
    path = project.root / "00_logs/lite_plan.json"
    batches = plan["batches"]
    pipeline = plan.setdefault("pipeline", {})
    watch = {"on_verified": meter.verified} if meter else {}
    active = None
    stream = None
    streaming_job = None
    outcome = "running"
    early = None
    # A ready notification can arrive from a processing thread. The publisher
    # always needs the controller's stop-aware Google connection policy.
    publisher_context = copy_context()

    def record(batch, state, detail):
        if state in {"locally_ready", "cloud_uploading"}:
            batch.pop("unverified_sources", None)
            batch.pop("local_holds", None)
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
        if cleanup.owner is previous:
            cleanup.join()
        checkpoint = runner.engine.load_automation_run_state(Path(previous["run_dir"]) / "automation_run.json")
        result.run_id = checkpoint.run_id
        runner.engine.append_stage_result(checkpoint, result)
        if result.failed_mosaic_sources:
            hold_mosaic_sources(previous, result.failed_mosaic_sources, result.message)
        represented, rows = overlap.refresh(project, plan, **watch)
        if previous.get("local_finish_pending") or stop.is_set():
            return result.status != "failed" or stop.is_set()
        from swotflow_lite.partial_batch import available_groups
        wanted = previous["expected"]
        if previous.get("local_holds"):
            wanted = {name: v for g in available_groups(previous).values() for name, v in g.items()}
        groups = runner.project_groups(project, plan)
        inflight = overlap.submitted_sources(rows, groups)
        deferred = overlap.deferred_sources(rows, groups)
        if result.status == "failed" or not all(represented.get(n) == v or inflight.get(n) == v or deferred.get(n) == v
                                                for n, v in wanted.items()):
            record(previous, "attention", result.message + " Check the Cloud queue and Resume with retained files.")
            return False
        return True

    def before_nasa_wait():
        cleanup.join()
        return settle()

    def before_nasa_idle():
        nonlocal represented, rows
        from swotflow.earthengine.cloud.recovery import independent_upload
        if not any(independent_upload(row) for row in rows):
            return True
        if not retry_deferred_transfers(project, plan, stop, progress):
            return False
        represented, rows = overlap.refresh(project, plan, **watch)
        return True

    def start_next_download():
        nonlocal early
        if cleanup.owner is not None:
            if not cleanup.future.done():
                return
            cleanup.join()
        if early is not None:
            if not early.foreground.is_set() or not early.future.done():
                return
            early.close()
            early = None
        if (retry or number >= len(batches) or stop.is_set() or finishing_batch(stop)
                or not recovery.can_start_early_download() or (active and not active[1].done())):
            return
        upcoming = batches[number]
        if runner.batch_verified(upcoming, represented) or overlap.submitted(upcoming, represented, rows):
            return
        from swotflow_lite.cleanup_overlap import next_cleanup_download
        try:
            early = next_cleanup_download(project, batch, upcoming, path.parent / "lite_runs" / upcoming["id"] / "grouped",
                                          stop, progress)
            return bool(early and stream is not None and project.config["lite"].get("prepare_during_cleanup", False))
        except (ValueError, OSError) as exc:
            progress(f"Early download deferred to the ordinary batch: {exc}")

    def mosaic_ready(filename):
        nonlocal stream, streaming_job
        if stop.is_set():
            return
        if stream is None:
            config = mosaic_config(local_config(project, batch, folder), project.root)
            stream = ReadyMosaics(config, batch, plan, stop, project.config["lite"].get("max_pending_batches", 2),
                                  progress=progress)
            # Persist the outstanding local stages before the first possible Cloud side effect.
            batch["local_finish_pending"] = True
            record(batch, "running", "Mosaicking and uploading complete NASA source groups as they become ready.")
            previous = active[1] if active else None
            streaming_job = (batch, pool.submit(publisher_context.copy().run, publish, project, batch, stream, progress,
                                                preceding=previous))
        from swotflow_lite.adaptive import current
        if pressure := current.get():
            pressure.notify(filename)
        stream.notify(filename)

    with (automation_session(project.root), ThreadPoolExecutor(max_workers=1, thread_name_prefix="lite-cloud") as pool,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="lite-cleanup") as cleanup_pool):
        cleanup = BatchCleanup(project, plan, stop, progress, cleanup_pool)
        cleanup.recover()
        runner.sync_and_cleanup(project, progress)
        pipeline.update(state="running", detail="One batch ahead on local disk.")
        represented, rows = overlap.refresh(project, plan, **watch)
        try:
            recovery = RecoveryQueue(project, plan, stop, progress)
            for number, batch, retry in recovery.attempts(before_nasa_wait, lambda: early is None or early.foreground.is_set(),
                                                          before_idle=before_nasa_idle):
                if cleanup.owner is not None and cleanup.future.done():
                    cleanup.join()
                if stop.is_set() or finishing_batch(stop):
                    break
                if early is not None and early.batch_id != batch["id"]:
                    early.close()
                    early = None
                if retry and active and active[0]["id"] == batch["id"] and not settle():
                    outcome = "attention"
                    break
                if not batch.get("local_finish_pending") and (
                        runner.batch_verified(batch, represented) or overlap.submitted(batch, represented, rows)):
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
                    if problem and batch.get("local_finish_pending"):
                        try:
                            files_for_batch(project, batch, folder)
                        except ValueError:
                            pass  # The incomplete batch still needs room to prepare missing work.
                        else:
                            problem = ""  # Proven complete outputs can resume their outstanding local cleanup.
                    if problem and (active or overlap.active_batches(plan, rows)):
                        if cleanup.owner is not None:
                            cleanup.join()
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
                    ready = (batch["state"] in {"locally_ready", "cloud_uploading", "ee_pending", "upload_retry_pending"}
                             and not batch.get("local_finish_pending"))
                    frozen_files = None
                    defer = False
                    if not ready and grouped and local_done and runner.finished_group_local_stages(folder, batch, project):
                        try:
                            frozen_files = files_for_batch(project, batch, folder)
                            ready = True
                        except ValueError:
                            pass  # Re-enter the standard verified stages to recover missing local outputs.
                    if legacy or not (ready and local_done):
                        record(batch, "running", "Preparing locally from the saved plan.")
                        options = {} if legacy else {"on_mosaic_ready": mosaic_ready}
                        if cleanup_overlap_enabled(project.config):
                            options["on_cleanup"] = start_next_download
                            if early is not None and early.batch_id == batch["id"]:
                                options["early_download"] = early
                        state = runner.execute_batch(project, batch, folder, legacy, stop, progress, **options)
                        if state.stopped:
                            record(batch, "paused", state.stop_reason or "Local stage paused.")
                            outcome = "paused"
                            break
                        deferred = pending_source(state, batch, retry, recovery)
                        if deferred:
                            record(batch, *deferred)
                            from swotflow_lite.partial_batch import available_groups, prepare_siblings
                            if stream is not None:
                                stream.finish(prepare_siblings(project, batch, state, folder, stop, progress))
                            if not settle():
                                outcome = "attention"
                                break
                            if stream is not None:
                                active, streaming_job = streaming_job, None
                                stream = None
                            elif not stop.is_set() and available_groups(batch):
                                # Waiting can confirm earlier ingestions and remove their local copies.
                                # Check complete groups and freeze TIFF paths only after that sweep.
                                if not overlap.wait_for_room(project, plan, stop, progress, current=batch["id"], **watch):
                                    outcome = pipeline["state"]
                                    break
                                independent = prepare_siblings(project, batch, state, folder, stop, progress)
                                if independent and not stop.is_set():
                                    active = (batch, pool.submit(publisher_context.copy().run, publish, project, batch, independent, progress))
                            batch.pop("local_finish_pending", None)
                            record(batch, batch["state"], batch["detail"])
                            continue
                        if state.errors or not state.preflight_ok or any(
                                item.get("status") not in {"complete", "upload_pending"} for item in state.year_batches):
                            raise ValueError("; ".join(state.errors) or "The local stage checkpoint requires review.")
                        defer = getattr(state, "intermediate_cleanup_deferred", False)
                        if legacy:
                            represented, rows = overlap.refresh(project, plan, **watch)
                            if not (runner.batch_verified(batch, represented) or overlap.submitted(batch, represented, rows)):
                                raise ValueError("Earlier automatic run still has unresolved uploads.")
                            continue
                    held = False
                    try:
                        files = frozen_files if frozen_files is not None else files_for_batch(project, batch, folder)
                    except IncompleteMosaics as exc:
                        # The saved local checkpoint can outlive a TIFF. Its other
                        # complete groups still have to pass the normal upload checks.
                        held = True
                        files = exc.local
                        batch.update(unverified_sources=exc.names, local_holds={"mosaic": exc.names})
                        record(batch, "mosaic_pending", str(exc))
                    if stream is not None:
                        if defer:
                            cleanup.start(batch, early)
                        stream.finish(files)
                        batch.pop("local_finish_pending", None)
                        if not held:
                            record(batch, "locally_ready", "Local processing and source checks finished.")
                        if not settle():
                            outcome = "attention"
                            break
                        active, streaming_job = streaming_job, None
                        stream = None
                        if not held:
                            record(batch, "cloud_uploading", "Local checks complete. The Cloud worker is draining ready mosaics.")
                        else:
                            write_json(path, plan)
                        if project.config["lite"]["cleanup_mosaics"]:
                            runner.cleanup_verified_mosaics(project, keep_batch=batch, plan=plan)
                        continue
                    batch.pop("local_finish_pending", None)
                    if not held:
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
                    if held:
                        continue
                    record(batch, "attention", "No local mosaic covers the unresolved Cloud sources.")
                    outcome = "attention"
                    break
                if stop.is_set():
                    break
                if not held:
                    record(batch, "cloud_uploading", "Sending verified local mosaics under the Cloud staging cap.")
                active = (batch, pool.submit(publisher_context.copy().run, publish, project, batch, files, progress))
        finally:
            cleanup.join()
            if early is not None:
                early.close()
            if stream is not None:
                stream.cancel()
                if streaming_job is not None:
                    if not settle():
                        outcome = "attention"
                    active = streaming_job
            if not settle():
                outcome = "attention"
        if finishing_batch(stop):
            return finish_for_export(project, plan, stop, progress, True)
        if stop.is_set() and outcome != "attention":
            outcome = "paused"
        if outcome == "running" and not retry_deferred_transfers(project, plan, stop, progress):
            outcome = "paused" if stop.is_set() else "attention"
        if outcome == "running":
            if overlap.wait_for_room(project, plan, stop, progress, drain=True, **watch):
                runner.sync_and_cleanup(project, progress)
                overlap.refresh(project, plan, **watch)
                outcome = "complete" if batches and all(b["state"] == "ee_verified" and
                          not b.get("cleanup_pending") for b in batches) else "attention"
            else:
                outcome = pipeline["state"]
        pipeline.update(state=outcome, detail="One-batch lookahead. See processing batches and Cloud receipts.")
        write_json(path, plan)
        return plan
