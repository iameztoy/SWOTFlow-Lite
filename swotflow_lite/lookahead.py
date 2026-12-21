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


def _deferred_batches(project, plan, rows, *, for_space=False):
    """Group only recoverable journal records with exact saved membership."""
    groups = runner.project_groups(project, plan)
    from swotflow.earthengine.cloud.recovery import independent_upload
    from swotflow_lite.transfer_retry import resumable_reservation
    receipts = [row for row in rows if (independent_upload(row) or (for_space and resumable_reservation(row)))
                and row.get("ee_file_failure") != "image"
                and groups.matches(row["receipt"]["sources"]) is True]
    cap = float(project.config.get("cloud_upload", {}).get("staging_limit_gib", 3)) * 2**30
    receipts = [r for r in receipts if r["state"] != "WAITING_CAP" or r["size"] <= cap]
    if for_space:
        receipts = [r for r in receipts if not r.get("local_proof_hold") and 0 < r.get("size", 0) <= cap]
    if not receipts:
        return {}
    owners = {name: b["id"] for b in plan["batches"] for name in b["expected"]}
    pending = {}
    for row in receipts:
        source = row["receipt"]["sources"]
        pending.setdefault(owners[next(iter(source))], []).append(row)
    return pending


def _reserved_files(receipts):
    files = {Path(r["local_file"]): (r["sha256"], r["receipt"]["sources"]) for r in receipts}
    if len(files) != len(receipts):
        raise ValueError("Multiple Cloud receipts claim the same local mosaic. Review ownership before retrying.")
    return files


def _retry_batch(project, plan, batch, files, progress):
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
    return result.status != "failed"


def retry_deferred_transfers(project, plan, stop, progress):
    """Run normal catch-up first. Only the final idle pass can extend network retries."""
    from swotflow.earthengine.cloud.reconnect import current_reconnect
    from swotflow.earthengine.cloud.transport import wait_for_service
    pending = _deferred_batches(project, plan, runner.cloud_rows(project))
    controller = current_reconnect()
    attempt = 0
    while pending:
        for batch in plan["batches"]:
            receipts = pending.get(batch["id"])
            if not receipts:
                continue
            if stop.is_set() or finishing_batch(stop) or not _retry_batch(project, plan, batch, _reserved_files(receipts), progress):
                return False
        if not controller or not controller.extended or any(b.get("nasa_retry") for b in plan["batches"]):
            break
        # A previous publisher may have settled this row, including a lost EE
        # reply. Re-read the journal and recheck whole groups before every pass.
        retried = {r["asset_id"] for group in pending.values() for r in group if r.get("network_retry")}
        latest = runner.cloud_rows(project)
        recovered = any(r["asset_id"] in retried and r["state"] in {"INGESTING", "VERIFIED"} for r in latest)
        held = {name for b in plan["batches"] for name in b.get("local_holds", {}).get("mosaic", [])}
        eligible = [r for r in latest if not r.get("local_proof_hold") and (
            (r.get("network_retry") and r["state"] in {"TRANSFER_RETRY", "SUBMITTING"}) or
            (recovered and (r["state"] == "WAITING_CAP" or r.get("capacity_pending") or r.get("retry_staged_read")))
        ) and held.isdisjoint(r["receipt"]["sources"])]
        pending = _deferred_batches(project, plan, eligible) if eligible else {}
        if not pending or stop.is_set() or finishing_batch(stop):
            break
        # A recovered reservation may have freed a slot for a healthy sibling.
        # Give it one immediate pass, without spinning on a full staging area.
        if recovered:
            attempt = 0
            continue
        attempt += 1
        wait_for_service(controller, "retained Cloud transfers", attempt)
    return True


def _storage_work(project, plan, attempted, *, rows=None, worker=None):
    """Give existing reservations first use of staging, then saved local checkpoints."""
    if rows is None:
        rows = runner.cloud_rows(project)
    pending = _deferred_batches(project, plan, rows, for_space=True)
    batches = [b for b in plan["batches"] if not b.get("local_finish_pending") and not b.get("cleanup_pending")]
    cap = float(project.config.get("cloud_upload", {}).get("staging_limit_gib", 3)) * 2**30
    available = None
    if worker is not None:
        active = overlap.active_batches(plan, rows)
        if len(active) >= int(project.config["lite"].get("max_pending_batches", 2)):
            batches = [b for b in batches if b["id"] in active]

    def fits(size):
        nonlocal available
        if available is None:
            available = cap if worker is None else cap - worker.staged_bytes()
        return size <= available

    # A transfer holding a reservation can release the very bytes a WAITING_CAP
    # file needs. Keep plan order within each priority.
    for reserved in (True, False):
        for batch in batches:
            receipts = [r for r in pending.get(batch["id"], ()) if Path(r["local_file"]) not in attempted
                        and (r["state"] not in {"WAITING_CAP", "LOCAL_RETRY"}) == reserved
                        and (reserved or fits(r["size"]))]
            if receipts:
                files = _reserved_files(receipts)
                # With a live ingestion, fill one spare slot and recheck room.
                if worker is not None:
                    path = next(iter(files))
                    return batch, {path: files[path]}
                return batch, files

    # A stop can leave a completed preparation checkpoint before the first
    # Cloud reservation. Only the normal full group verifier can admit it.
    ready = [b for b in batches if b["state"] in {"locally_ready", "cloud_uploading"} and b.get("run_dir")]
    if not ready:
        return None
    claimed = {name for row in rows for name in row["receipt"]["sources"]}
    for batch in ready:
        if claimed.issuperset(batch["expected"]):
            continue
        folder = Path(batch["run_dir"])
        if not runner.completed_local_checkpoint(folder):
            continue
        try:
            local = files_for_batch(project, batch, folder)
        except IncompleteMosaics as exc:
            hold_mosaic_sources(batch, exc.names, str(exc))
            write_json(project.root / "00_logs/lite_plan.json", plan)
            local = exc.local
        files = {}
        for path, evidence in local.items():
            if path in attempted or not claimed.isdisjoint(evidence[1]):
                continue
            try:
                size = path.stat().st_size
            except OSError as exc:
                hold_mosaic_sources(batch, list(evidence[1]), f"{path.name} unavailable ({type(exc).__name__}).")
                write_json(project.root / "00_logs/lite_plan.json", plan)
                continue
            if fits(size):
                files[path] = evidence
                if worker is not None:
                    break
        if files:
            return batch, files
    return None


def recover_storage(project, plan, upcoming, problem, stop, progress, attempted, watch):
    """Try to make room before a storage pause. Call only with both writers idle.

    An empty string permits preparation. A remaining reason preserves the pause.
    None means a stop, monitoring deadline or Cloud failure owns the outcome.
    """
    limits = project.config["lite"]
    if (limits["mode"] != "automatic" or
            upcoming["source_bytes"] > float(limits["batch_source_gib"]) * 2**30):
        return problem
    if stop.is_set() or finishing_batch(stop):
        return None
    if not limits["cleanup_mosaics"] or not (runner.cloud_rows(project) or any(
            b["state"] in {"locally_ready", "cloud_uploading"} for b in plan["batches"])):
        return problem
    progress("Local storage limit: checking saved Earth Engine tasks and verified cleanup before preparing more data.")

    def use_slot(rows, worker):
        nonlocal work
        work = _storage_work(project, plan, attempted, rows=rows, worker=worker)
        return work is not None

    while True:
        work = None
        if not overlap.wait_for_room(project, plan, stop, progress, drain=True, storage_batch=upcoming,
                                     on_storage_slot=use_slot, **watch):
            return None
        if stop.is_set() or finishing_batch(stop):
            return None
        problem = runner.storage_problem(project, upcoming)
        if not problem:
            progress("Enough local space is available. Continuing the saved plan.")
            return ""
        # Re-read after each cleanup. A previous sweep or inventory sync can
        # invalidate the list of paths. Never publish from a directory listing.
        work = work or _storage_work(project, plan, attempted)
        if not work:
            return problem
        if stop.is_set() or finishing_batch(stop):
            return None
        batch, files = work
        # One extra opportunity per path in this run. Failed siblings stay
        # in their ordinary recovery queues and cannot create a busy loop.
        attempted.update(files)
        if not _retry_batch(project, plan, batch, files, progress):
            plan["pipeline"].update(state="attention", detail="Storage recovery needs Cloud review. Files retained.")
            write_json(project.root / "00_logs/lite_plan.json", plan)
            return None


def run_pipeline(project, plan, stop, progress, meter):
    """Prepare at most one waiting batch. Only the controller mutates the plan."""
    path = project.root / "00_logs/lite_plan.json"
    batches = plan["batches"]
    pipeline = plan.setdefault("pipeline", {})
    watch = {"on_verified": meter.verified} if meter else {}
    storage_attempts = set()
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
                    if problem:
                        cleanup.join()
                        if not settle():
                            outcome = "attention"
                            break
                        problem = recover_storage(project, plan, batch, problem, stop, progress, storage_attempts, watch)
                        if problem is None:
                            outcome = "paused" if stop.is_set() or finishing_batch(stop) else pipeline["state"]
                            break
                        represented, rows = overlap.refresh(project, plan, **watch)
                        if not batch.get("local_finish_pending") and (
                                runner.batch_verified(batch, represented) or overlap.submitted(batch, represented, rows)):
                            continue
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
