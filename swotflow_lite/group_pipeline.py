"""Prepare complete, catalogue-bound source groups while NASA downloads continue."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from queue import Empty, Queue
from threading import Event
from typing import Callable

import yaml

from swotflow.earthengine.cloud.reconnect import database_task
from swotflow.processing import automation as engine
from swotflow.processing.automation_years import storage_reserve_failure
from swotflow.processing.download import DownloadConfig, DownloadPreview, DownloadResult
from swotflow.processing.mosaic import expected_mosaic_groups, parse_config
from swotflow.verification.pipeline import VerificationStore, digest, verified_group_artifacts


class VerifiedGroups:
    """One download thread owns readiness. The controller owns science and checkpoints."""

    def __init__(self, config: dict, root: Path):
        self.config = deepcopy(config)
        self.root = root
        self.ready: Queue[list[dict] | None] = Queue()
        self.pending: dict[str, set[str]] = {}
        self.groups: dict[str, dict] = {}
        self.mosaic = None
        from swotflow_lite.adaptive import current
        self.pressure = current.get()

    def select(self, preview: DownloadPreview) -> list[str]:
        if not preview.history_scan_id:
            raise ValueError("Verified group preparation requires a completed NASA catalogue scan.")
        self.config["mosaic"]["selection_scan_id"] = preview.history_scan_id
        mosaic = parse_config(self.config, self.root)
        expected = mosaic.expected_sources
        selected = [g.file_name for g in preview.selected_granules]
        if (not mosaic.require_all_inputs or mosaic.selection_scan_id != preview.history_scan_id
                or not expected or any(not v or not v.get("hash") for v in expected.values())
                or digest(expected) != self.config["automation"]["lite_expected_sources_sha256"]
                or len(selected) != len(expected) or set(selected) != expected.keys()):
            raise ValueError("NASA inputs differ from the saved Lite batch. Refresh Catalogue / plan before processing.")
        self.mosaic = mosaic
        groups = expected_mosaic_groups(expected, mosaic)
        ordered = []
        keys = sorted(groups, key=lambda group: (group.start_date, group.cycle_id, group.pass_id))
        for key in (self.pressure.prioritize(keys, groups) if self.pressure else keys):
            group = groups[key]
            ordered.extend(group)
            remaining = set(group)
            for name in group:
                self.pending[name] = remaining
                self.groups[name] = group
        return ordered

    def verified(self, names: list[str]) -> None:
        ready = []
        for name in names:
            remaining = self.pending.pop(name, None)
            if remaining is not None:
                remaining.remove(name)
                if not remaining:
                    ready.append(self.groups[name])
        if ready:
            self.ready.put(ready)


def download_and_prepare(state: engine.AutomationRunState, tile: str, path: Path,
                         download_config: DownloadConfig, download_progress: Callable,
                         progress: engine.ProgressCallback | None, stop: Event | None,
                         download: Callable[..., DownloadResult], *, early=None) -> DownloadResult:
    """Join all readers before cleanup. On interruption, only ordinary proofs survive."""
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    if early is not None and not early.matches(config, download_config):
        early.close()
        # A changed configuration must not start a full-width replacement while
        # the previous window is still using the disk for cleanup.
        released = getattr(early, "cleanup_done", None)
        if released is not None:
            while not released.wait(.25):
                if stop and stop.is_set():
                    break
        early = None
    groups = early.groups if early else VerifiedGroups(config, state.config.project_root)
    cancelled = Event()

    class Stop:
        def is_set(self) -> bool:
            return cancelled.is_set() or bool(stop and stop.is_set())

    stopping = Stop()

    def fetch() -> DownloadResult:
        try:
            options = {"transfer_width": groups.pressure.width} if groups.pressure else {}
            return download(download_config, progress_callback=download_progress, stop_event=stopping,
                            on_selection=groups.select, on_verified=groups.verified, **options)
        finally:
            groups.ready.put(None)

    first = {}
    last = {}
    successful = True
    prepared = 0

    def run_stage(stage: str, members: set[str], folder: Path) -> engine.AutomationStageResult:
        config = deepcopy(groups.config)
        if early is not None and getattr(early, "cleanup_done", None) is not None and early.bounded():
            config[stage]["workers"] = 1
        config["automation"]["lite_recovery_inputs"] = sorted(members)
        # Shared manifests and proofs remain authoritative. Per-wave diagnostic
        # files never overwrite the final batch report or a preceding failure.
        config["extract"]["errors_csv"] = str(folder / "extract_errors.csv")
        config["mosaic"].update(report_csv=str(folder / "mosaic_report.csv"),
                                mixed_crid_report_csv=str(folder / "mixed_crid_report.csv"))
        stage_path = folder / (stage + ".yaml")
        engine.write_tile_config(config, stage_path)
        blocked = storage_reserve_failure(state, config, tile, stage)
        if blocked:
            raise OSError(blocked.message)
        result = engine.execute_command_result(state, tile, stage, stage_path,
                                               Path(config["gdal"]["python"]), progress_callback=progress)
        first.setdefault(stage, result.start_time)
        last[stage] = result.end_time
        result.stage = "group_" + stage
        engine.append_stage_result(state, result)
        if progress:
            progress(tile, result.stage, result.status, result.message)
        return result

    with ExitStack() as workers:
        if early is None:
            producer = workers.enter_context(ThreadPoolExecutor(max_workers=1, thread_name_prefix="lite-nasa"))
            future = producer.submit(database_task(fetch, cancelled))
        else:
            workers.callback(early.close)
            future = early.adopt(download_progress)
        try:
            finished = False
            while not finished and (ready := groups.ready.get()) is not None:
                # Groups can accumulate while GDAL runs. Use available mosaic
                # workers on the backlog without waiting for another group.
                while True:
                    try:
                        another = groups.ready.get_nowait()
                    except Empty:
                        break
                    if another is None:
                        finished = True
                        break
                    ready.extend(another)
                width = max(1, int(groups.config["mosaic"].get("workers", 1)))
                offset = 0
                while offset < len(ready):
                    if stopping.is_set():
                        break
                    bounded = early is not None and getattr(early, "cleanup_done", None) is not None and early.bounded()
                    wave = ready[offset:offset + (1 if bounded else width)]
                    offset += len(wave)
                    members = {n for group in wave for n in group}
                    folder = path.parent / "verified_groups" / digest(sorted(members))[:20]
                    extracted = run_stage("extract", members, folder)
                    if extracted.status != "success":
                        successful = False
                        bad = set(extracted.unreadable_sources)
                        if not bad or not bad <= members:
                            continue
                        wave = [group for group in wave if bad.isdisjoint(group)]
                        members = {n for group in wave for n in group}
                    if members and not stopping.is_set():
                        result = run_stage("mosaic", members, folder)
                        if result.status == "success":
                            prepared += len(wave)
                        else:
                            successful = False
            result = future.result()
        finally:
            cancelled.set()

    if (successful and prepared and not (stop and stop.is_set())
            and not result.stopped and not result.missing_granules and not result.failures):
        mosaic = groups.mosaic
        expected = {frozenset(s): s for s in expected_mosaic_groups(mosaic.expected_sources, mosaic).values()}
        covered, _ = verified_group_artifacts(mosaic, VerificationStore(mosaic.manifest_csv.parent),
                                               expected, groups.config["destination_parent"])
        if covered == expected.keys():
            for stage in ("extract", "mosaic"):
                state.prepared_stages[path, stage] = engine.AutomationStageResult(
                    state.run_id, tile, stage, "success", first[stage], last[stage],
                    config_path=str(path), message=f"Verified {len(covered)} complete source groups; "
                                                   f"{prepared} prepared during download. See group stage receipts.")
    return result
