"""Bounded GCS transfers with one writer for EE, reports and project history."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from copy import deepcopy
from pathlib import Path
from queue import SimpleQueue, Empty
import sqlite3
import time

from swotflow.earthengine.cloud.journal import utc
from swotflow.earthengine.cloud.reconnect import monitoring_time
from swotflow.project.contention import DatabaseWaitStopped
from swotflow.verification.pipeline import MosaicProofError
from swotflow.earthengine.cloud.recovery import deferred_submission, saved_submission, staged_without_submission
from swotflow.earthengine.cloud.transport import (
    AssetLookupInterrupted, CloudHTTPError, CloudServiceError, transient_transfer_error,
    GoogleReconnectStopped, temporary_google_error,
)


def run_parallel(worker, items, deadline):
    """Drain active transfers on deadline/fail-fast; retain all unsettled work.

    Only byte transfer and protected per-file session files run in threads.
    Queue mutation, byte reservations, ingestion submission and deletion stay
    on the owning thread. Every prepared row reserves its full object size.
    """
    remaining = list(items)
    futures = {}
    events = SimpleQueue()
    attempts = {}
    retry_limits = {}
    retry_after = {}
    worker._transfers_in_flight = set()
    limit = worker.cloud.concurrent_uploads
    max_tasks = worker.config.upload.max_active_ingestions or 2
    retries = worker.config.upload.retry_attempts
    poll = max(0.05, worker.config.execution.task_poll_seconds)
    next_poll = 0.0
    halted = False
    stream = worker.ready_stream
    closed = stream is None
    stream_error = None

    def eligible(row, phase):
        key = (row["asset_id"], phase)
        return attempts.get(key, 0) < retry_limits.get(key, retries) and time.monotonic() >= retry_after.get(key, 0)

    def fits(item, free_bytes):
        if item.planned_size <= free_bytes:
            return True
        if item.asset_id in worker._journal_asset_ids:
            row = worker.journal.get(item.asset_id)
            return row is not None and row["state"] not in {"LOCAL_RETRY", "WAITING_CAP"} and not row.get("deleted_at")
        return False

    def failure(row, phase, exc):
        nonlocal halted
        if isinstance(exc, (DatabaseWaitStopped, GoogleReconnectStopped, sqlite3.Error)):
            raise exc
        row.pop("network_retry", None)
        if temporary_google_error(exc):
            row["network_retry"] = True
        key = (row["asset_id"], phase)
        stage = ("EE asset lookup" if isinstance(exc, AssetLookupInterrupted) else
                 "Cloud transfer" if phase == "transfer" else
                 "EE submission" if row["state"] == "SUBMITTING" else "Staging verification")
        status = getattr(exc, "status", None)
        row.update(last_failure_stage=stage, last_failure_at=utc(),
                   last_failure_type=f"HTTP {status}" if isinstance(status, int) else type(exc).__name__)
        # A TIFF may disappear even between the last check and opening it.
        # Never treat a missing credential or session file as a bad mosaic.
        lost_tiff = (isinstance(exc, (FileNotFoundError, PermissionError, IsADirectoryError))
                     and exc.filename and Path(exc.filename) == Path(row["local_file"]))
        if ((isinstance(exc, MosaicProofError) or lost_tiff) and worker.continue_transfers and phase == "transfer"
                and row["state"] in {"PREPARED", "TRANSFERRING"} and not any(
                    row.get(k) for k in ("manual_import", "operation", "submitted_at", "generation", "deleted_at"))):
            # PREPARED has never started a transfer. Re-admit it under the cap
            # later. A transfer that may have started keeps its full reservation.
            state = "WAITING_CAP" if row["state"] == "PREPARED" else "TRANSFER_RETRY"
            path = Path(row["local_file"])
            reason = f"Local mosaic unavailable: {path.name} ({type(exc).__name__})" if lost_tiff else str(exc)
            worker.hold_local_mosaic(path, reason)
            row.update(state=state, local_proof_hold=True, deferred_at=utc(),
                       last_failure_stage="Local mosaic verification", error=reason)
        elif isinstance(exc, ValueError):
            row.update(state="BLOCKED", error=str(exc))
        else:
            attempts[key] = attempts.get(key, 0) + 1
            delay = worker.config.upload.retry_wait_seconds
            transient = worker.continue_transfers and transient_transfer_error(exc)
            before_import = phase == "submit" and row["state"] == "STAGED" and staged_without_submission(row)
            rejected_file = (worker.continue_transfers and phase == "transfer"
                             and row["state"] == "TRANSFERRING" and isinstance(exc, CloudHTTPError)
                             and exc.action in {"Upload mosaic", "Transfer mosaic", "Resume transfer"}
                             and exc.status in {400, 410, 413, 422})
            if rejected_file or (transient and (phase == "transfer" or before_import)):
                # Count the interrupted attempts across restarts without logging bearer URLs.
                counter = "pre_submit_interruptions" if before_import else "transfer_interruptions"
                row[counter] = row.get(counter, 0) + 1
                delay = min(30, delay * attempts[key])
                # Earlier parked files get one fresh transfer attempt per eligible
                # later batch. New files retain their normal immediate retries.
                later = row.get("last_retry_batch")
                round_limit = 1 if rejected_file or (later and later == worker.lite_batch_id) else max(3, retries)
                if attempts[key] >= round_limit:
                    row.update(state="TRANSFER_RETRY", deferred_at=utc())
                    if before_import:
                        row["retry_staged_read"] = True
                retry_limits[key] = round_limit
            elif transient and phase == "submit" and saved_submission(row):
                # The POST may already have succeeded. Keep its file, generation
                # and active EE slot, and only replay the identical saved request.
                row["submit_interruptions"] = row.get("submit_interruptions", 0) + 1
                round_limit = 1 if row.get("submit_deferred") else max(3, retries)
                retry_limits[key] = round_limit
                delay = min(30, delay * attempts[key])
                if attempts[key] >= round_limit:
                    row["submit_deferred"] = True
            else:
                row.pop("submit_deferred", None)
                retry_limits.pop(key, None)
            retry_after[key] = time.monotonic() + delay
            row["error"] = (str(exc) if isinstance(exc, (AssetLookupInterrupted, CloudHTTPError, CloudServiceError)) else
                            f"{stage} interrupted ({type(exc).__name__}). Retained for resumable retry.")
        worker.save(row)
        worker.logger.warning("%s: %s", row["asset_id"], row["error"])
        halted = halted or worker.config.upload.fail_fast

    def progress_callback(row):
        last = [0.0]
        def progress(offset):
            now = time.monotonic()
            if now - last[0] >= poll or offset == row["size"]:
                events.put((row["asset_id"], offset, row["size"]))
                last[0] = now
        return progress

    with ThreadPoolExecutor(max_workers=limit, thread_name_prefix="swot-cloud-transfer") as pool:
        while True:
            now = time.monotonic()
            if monitoring_time() >= deadline and not halted:
                worker.logger.warning("Cloud deadline reached; finishing active transfers and saving pending work.")
                halted = True
            if stream is not None and stream.cancelled:
                halted = True
            for future in list(futures):
                if not future.done():
                    continue
                row = futures.pop(future)
                worker._transfers_in_flight.discard(row["asset_id"])
                try:
                    generation = future.result()
                    row.update(state="STAGED", generation=generation, staged_at=utc(), error="")
                    worker.save(row)
                except Exception as exc:
                    failure(row, "transfer", exc)
            while True:
                try:
                    aid, offset, size = events.get_nowait()
                except Empty:
                    break
                worker.logger.info("Cloud transfer %.1f%%: %s", 100 * offset / size, aid)
            if now >= next_poll:
                worker.reconcile()
                next_poll = now + poll
            if halted:
                if not futures:
                    break
                wait(futures, timeout=min(poll, 1), return_when=FIRST_COMPLETED)
                continue

            if not closed:
                try:
                    ready, closed = stream.read()
                    if ready:
                        remaining.extend(worker.plan_stream_files(ready))
                except Exception as exc:
                    # Capture generations for transfers already underway before
                    # returning the error. Resume can then reuse or release them.
                    stream_error = exc
                    halted = True
                    continue
                if stream.cancelled:
                    continue
            rows = worker.rows(pending_only=True)
            active = sum(r["state"] in {"INGESTING", "SUBMITTING"} for r in rows)
            for row in rows:
                if stream is not None and stream.cancelled:
                    break
                if row["state"] not in {"STAGED", "SUBMITTING"} or not eligible(row, "submit"):
                    continue
                if row["state"] != "SUBMITTING" and active >= max_tasks:
                    continue
                already_active = row["state"] == "SUBMITTING"
                try:
                    worker.advance(row)
                except Exception as exc:
                    failure(row, "submit", exc)
                if not already_active and row["state"] in {"INGESTING", "SUBMITTING"}:
                    active += 1
                if halted:
                    break
            if halted:
                continue

            # Reserve and launch only available slots, respecting aggregate staged bytes.
            pending_rows = worker.rows(pending_only=True)
            new_slots = max_tasks + 1 - len(pending_rows)
            if worker.continue_transfers and sum(deferred_submission(row) for row in pending_rows) >= max_tasks:
                new_slots = 0
            if stream is not None and not stream.has_batch_slot(pending_rows):
                new_slots = 0
            if getattr(worker, "exclusive_retry_asset", "") and any(
                    r["asset_id"] == worker.exclusive_retry_asset for r in pending_rows):
                new_slots = 0
            candidates = [r for r in pending_rows
                          if r["state"] in {"PREPARED", "TRANSFERRING"}
                          and r["asset_id"] not in worker._transfers_in_flight and eligible(r, "transfer")]
            waiting_for_bytes = False
            while len(futures) < limit:
                if stream is not None and stream.cancelled:
                    break
                row = candidates.pop(0) if candidates else None
                if row is None:
                    if not remaining or ((stream is not None or worker.continue_transfers) and new_slots <= 0):
                        break
                    index = 0
                    if stream is not None or worker.continue_transfers:
                        free_bytes = worker.cloud.staging_limit_gib * 2**30 - worker.staged_bytes()
                        # Keep a large TIFF on disk; a later ready group can fit in the meantime.
                        index = next((i for i, candidate in enumerate(remaining) if fits(candidate, free_bytes)), None)
                        if index is None:
                            waiting_for_bytes = True
                            break
                    item = remaining[index]
                    old = worker.journal.get(item.asset_id)
                    if (old is None or old["state"] in {"LOCAL_RETRY", "WAITING_CAP"}) and worker.staged_bytes() + item.planned_size > worker.cloud.staging_limit_gib * 2**30:
                        if not futures and not active:
                            worker.logger.warning(worker.staging_cap_message(item))
                        break
                    remaining.pop(index)
                    try:
                        row = worker.prepare(item)
                    except MosaicProofError as exc:
                        if worker.hold_local_mosaic(item.local_file, str(exc)):
                            continue
                        raise
                    if row["state"] not in {"PREPARED", "TRANSFERRING"}:
                        continue
                    new_slots -= 1
                remaining = [i for i in remaining if i.asset_id != row["asset_id"]]
                if row["asset_id"] in worker._transfers_in_flight:
                    continue
                try:
                    worker.prepare_transfer(row)
                    worker._transfers_in_flight.add(row["asset_id"])
                    future = pool.submit(worker.transport.upload_isolated, deepcopy(row), Path(row["local_file"]),
                                         worker.secrets, progress_callback(row))
                    futures[future] = row
                except Exception as exc:
                    worker._transfers_in_flight.discard(row["asset_id"])
                    failure(row, "transfer", exc)
                    if halted:
                        break
            if futures:
                wait(futures, timeout=min(poll, 1), return_when=FIRST_COMPLETED)
                continue
            pending = worker.rows(pending_only=True)
            if not remaining and all(deferred_submission(r) or
                                     (worker.config.upload.completion_mode == "submit_and_continue"
                                      and r["state"] == "INGESTING") for r in pending):
                if not closed:
                    stream.wait(min(poll, 1))
                    continue
                break
            monitorable = any(r["state"] == "INGESTING" and r.get("operation") for r in pending)
            active_now = sum(r["state"] in {"INGESTING", "SUBMITTING"} for r in pending)
            retryable = False
            for row in pending:
                key = (row["asset_id"], "transfer" if row["state"] in {"PREPARED", "TRANSFERRING"} else "submit")
                if (row["state"] in {"PREPARED", "TRANSFERRING", "STAGED", "SUBMITTING"}
                        and (row["state"] != "STAGED" or active_now < max_tasks)
                        and attempts.get(key, 0) < retry_limits.get(key, retries)):
                    retryable = True
                    break
            if not monitorable and not retryable:
                # All active EE slots can belong to saved requests whose replies
                # were lost. Keep their IDs and generations. A staged sibling
                # with no submission intent can use the normal staged retry path.
                uncertain = sum(deferred_submission(row) for row in pending) if worker.continue_transfers else 0
                if uncertain >= max_tasks:
                    for row in pending:
                        if row["state"] == "STAGED" and staged_without_submission(row) and not row.get("error"):
                            row.update(state="TRANSFER_RETRY", retry_staged_read=True, deferred_at=utc(),
                                       error="Staged file waiting for an available Earth Engine ingestion slot.")
                            worker.save(row)
                waiting_for_slot = bool(remaining and uncertain and new_slots <= 0)
                if (waiting_for_bytes or waiting_for_slot) and not closed:
                    stream.wait(min(poll, 1))
                    continue
                if waiting_for_bytes or waiting_for_slot:
                    reason = "Waiting for a saved Earth Engine submission to release capacity." if waiting_for_slot else ""
                    worker.logger.warning(reason or worker.staging_cap_message(remaining[0]))
                    if worker.continue_transfers:
                        # These TIFFs have no spare reservation. Leave the bytes on disk.
                        for item in remaining:
                            try:
                                worker.prepare(item, wait_for_capacity=True, capacity_reason=reason)
                            except MosaicProofError as exc:
                                if not worker.hold_local_mosaic(item.local_file, str(exc)):
                                    raise
                        remaining.clear()
                worker.logger.warning("Cloud queue/cap requires review; pending or failed copies retained for Resume.")
                break
            if closed and monitorable and not retryable and worker.wait_if_offline(pending):
                next_poll = 0
                continue
            time.sleep(min(poll, 1))
    if stream_error is not None:
        raise stream_error
    return remaining
