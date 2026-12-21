"""Handle an interrupted automatic run after its publisher has exited."""
from contextlib import contextmanager
from swotflow.earthengine.cloud.reconnect import monitoring_time
from swotflow.project.contention import DatabaseWaitStopped

from swotflow.earthengine.cloud.recovery import release_staging
from swotflow.earthengine.cloud.transport import GoogleReconnectStopped
from swotflow.project.lock import automation_lock, upload_lock


@contextmanager
def on_run_exit(project, automatic, plan, stop, progress):
    """Keep the original processing result and perform independent guarded cleanup."""
    failed = True
    try:
        yield
        failed = (plan.get("pipeline", {}).get("state") in {"attention", "verification_pending", "storage_pause"}
                  or any(b["state"] in {"attention", "paused", "storage_pause", "download_pending", "source_read_pending",
                                        "mosaic_pending", "upload_retry_pending"}
                         for b in plan["batches"]))
    except (GoogleReconnectStopped, DatabaseWaitStopped) as error:
        if not stop.is_set():
            raise
        from swotflow_lite.project import write_json
        detail = (str(error) if isinstance(error, DatabaseWaitStopped) else
                  "Stopped while waiting for Google. Resume continues from the saved project.")
        plan.setdefault("pipeline", {}).update(state="paused", detail=detail)
        write_json(project.root / "00_logs/lite_plan.json", plan)
        progress(detail)
    finally:
        from swotflow_lite.unattended import end_schedules
        if end_schedules(plan):
            from swotflow_lite.project import write_json
            try:
                write_json(project.root / "00_logs/lite_plan.json", plan)
            except OSError as exc:
                progress(f"Could not clear the displayed retry times ({type(exc).__name__}). No retries are active.")
        if (automatic and (failed or stop.is_set()) and project.config["lite"].get("recover_staging", True)
                and project.config.get("cloud_upload", {}).get("delete_after_verification", True)):
            try:
                settle(project, stop, progress)
            except Exception as exc:
                progress(f"Staging recovery deferred ({type(exc).__name__}). Check Cloud and resume the same project.")


def settle(project, stop, progress):
    """Reclaim safe generations and monitor known EE operations, without new uploads."""
    from swotflow_lite import runner
    if not (project.root / "00_logs/cloud_uploads.sqlite3").is_file():
        return
    with automation_lock(project.root), upload_lock(project.root / "00_logs"):
        worker = runner.make_cloud_worker(project)
        try:
            scope = [r for r in worker.rows() if not r.get("manual_import") and not r.get("deleted_at")
                     and r["bucket"] == worker.cloud.bucket and r["object"].startswith(worker.cloud.prefix + "/")]
            if not scope:
                return
            progress("Checking interrupted Cloud staging. Confirmed EE tasks can finish; Stop ends the wait.")
            worker.connect()
            deadline = monitoring_time() + 60 * worker.config.execution.wait_timeout_minutes
            poll = max(1, worker.config.execution.task_poll_seconds)
            while scope:
                worker.reconcile(selected_rows=scope)
                watching = []
                for previous in scope:
                    row = worker.journal.get(previous["asset_id"])
                    if row.get("deleted_at"):
                        continue
                    try:
                        if release_staging(worker, row):
                            progress(f"Released bucket staging; verified local TIFF queued for Resume: {row['asset_id']}")
                        elif row["state"] == "VERIFIED":
                            worker.cleanup(row)
                        elif row["state"] == "INGESTING" and row.get("operation"):
                            watching.append(row)
                        elif row["state"] != "PREPARED":
                            progress(f"Staging retained for review: {row['asset_id']} ({row['state']}).")
                    except Exception as exc:
                        row["cleanup_error"] = f"Interrupted staging recovery deferred ({type(exc).__name__})."
                        worker.save(row)
                        progress(f"{row['asset_id']}: {row['cleanup_error']}")
                remaining = deadline - monitoring_time()
                if not watching:
                    break
                if remaining <= 0 or stop.wait(min(poll, remaining)):
                    progress(f"{len(watching)} EE ingestion(s) may still need staged files. Resume or sync to recheck.")
                    break
                scope = watching
        finally:
            worker.report.write()
