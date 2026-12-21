"""Finish one verified zone batch's scoped raw and extracted cleanup during the next."""
from pathlib import Path
from contextvars import copy_context
import sqlite3
from threading import Event

import yaml

from swotflow.processing import automation as engine
from swotflow.verification.download import assert_project_not_reset
from swotflow.verification.file_cache import CleanupHashCache
from swotflow.verification.pipeline import digest
from swotflow_lite import grouped_runner
from swotflow_lite.project import write_json


def finish_batch(project, batch, stop, progress, *, recovering=False):
    """Only this worker owns the old run checkpoint until the controller joins it."""
    assert_project_not_reset(project.root / "00_logs")
    identifier = batch["id"]
    if Path(identifier).name != identifier or identifier in {"", ".", ".."}:
        raise ValueError("Invalid batch identifier in the cleanup checkpoint.")
    folder = project.root / "00_logs" / "lite_runs" / identifier / "grouped"
    if folder.resolve() != Path(batch["run_dir"]).resolve():
        raise ValueError("Cleanup checkpoint belongs to a different batch folder.")
    state = engine.load_automation_run_state(folder / "automation_run.json")
    config = yaml.safe_load((folder / "group_config.yaml").read_text(encoding="utf-8"))
    active = grouped_runner.group_config(project, batch, folder, False)
    if (not config or config["automation"].get("lite_expected_sources_sha256") != digest(batch["expected"])
            or config["automation"].get("lite_batch_id") != identifier
            or state.config.project_root.resolve() != project.root.resolve() or state.run_dir.resolve() != folder.resolve()
            or config["destination_parent"] != active["destination_parent"]
            or any(Path(config[section][key]).resolve() != Path(active[section][key]).resolve()
                   for section in ("download", "extract", "mosaic") for key in ("output_folder", "manifest_csv"))):
        raise ValueError("Saved cleanup scope differs from the catalogue batch.")
    scan_id = config["mosaic"].get("selection_scan_id")
    if not scan_id:
        raise ValueError("Cleanup needs the original completed NASA catalogue scan.")
    grouped_runner.bind_selection(config, batch, scan_id)
    latest = engine.latest_stage_results_by_key(state)
    if not all((batch["tile"], stage) in latest and latest[batch["tile"], stage].status == "success"
               for stage in ("download", "extract", "mosaic")):
        raise ValueError("The completed download, extraction and mosaic checkpoints are required for cleanup.")
    completed = {key for key, result in latest.items() if result.status == "success"}
    cache = CleanupHashCache()
    def report(tile, stage, status, message):
        progress(f"{tile} / {stage}: {message}")
    for stage in ("raw_cleanup", "extracted_cleanup"):
        if stop.is_set():
            return False
        # A fresh handoff already froze every mosaic. Resume must establish this
        # again, and both routes check the groups before removing extracted TIFFs.
        if recovering or stage == "extracted_cleanup":
            grouped_runner.verify_group_outputs(config, batch, project.root, hash_cache=cache)
        if not grouped_runner.clean_members(state, config, batch, stage, report, completed=completed,
                                           check_retained=True):
            return False
    state.finished_at = engine.now_text()
    engine.write_run_state(state)
    return True


class BatchCleanup:
    """Single cleanup worker; the pipeline controller alone changes the Lite plan."""
    def __init__(self, project, plan, stop, progress, pool):
        self.project, self.plan, self.stop, self.progress = project, plan, stop, progress
        self.pool = pool
        self.path = project.root / "00_logs/lite_plan.json"
        self.owner = self.future = None

    def _finish(self, batch, released, *, recovering=False):
        try:
            return finish_batch(self.project, batch, self.stop, self.progress, recovering=recovering), ""
        except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error, yaml.YAMLError) as exc:
            return False, str(exc)
        finally:
            released.set()

    def start(self, batch, early):
        if self.owner is not None:
            raise RuntimeError("The previous batch still owns the cleanup worker.")
        batch["cleanup_pending"] = True
        write_json(self.path, self.plan)
        released = Event()
        early.cleanup_done = released
        self.owner = batch
        self.future = self.pool.submit(copy_context().run, self._finish, batch, released)
        self.progress(f"{batch['tile']} {batch['start']}: verified cleanup can run alongside the next zone batch.")

    def _record(self, batch, result):
        done, error = result
        if done:
            batch.pop("cleanup_pending", None)
            batch.pop("cleanup_detail", None)
        else:
            batch["cleanup_detail"] = error or "Local cleanup retained files or was paused. Resume will recheck."
            self.progress(f"{batch['tile']} {batch['start']}: {batch['cleanup_detail']}")
        write_json(self.path, self.plan)

    def join(self):
        if self.owner is not None:
            self._record(self.owner, self.future.result())
            self.owner = self.future = None

    def recover(self):
        for batch in self.plan["batches"]:
            if self.stop.is_set():
                break
            if batch.get("cleanup_pending") and self.project.config["lite"]["cleanup_intermediates"]:
                self._record(batch, self._finish(batch, Event(), recovering=True))
