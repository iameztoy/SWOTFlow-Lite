"""Catalogue-complete batches keep whole UTC days and native mosaic groups."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from datetime import date, datetime, timezone
import hashlib
import json
import time
from swotflow_lite.progress_data import Progress
from pathlib import Path
from typing import Callable

from swotflow.processing.download import DownloadGranule, build_download_preview, parse_config
from swotflow.core.metadata import parse_swot_l2_hr_raster_metadata
from swotflow.catalog.history import CatalogHistory
from swotflow.verification.pipeline import expected_checksum, product_name
from swotflow_lite.project import write_json, validate, lite_lock
from swotflow_lite.grouping import EXACT, HEMISPHERE, scope_groups, source_tile, protect_started_groups, WINDOWS
from swotflow.processing.mosaic import MosaicConfig, group_key


def science_identity(config: dict) -> str:
    """Workers/cleanup may change; source selection, science and destination may not."""
    value = {k: config.get(k, {}) for k in ("metadata", "destination_parent")}
    value.update(projection=config["extract"].get("target_crs_mode"),
        resampling=config["extract"].get("resampling_alg"), grouping=config["mosaic"].get("grouping_mode"),
        versions=config["download"].get("product_version_filter"),
        pyramids=config["upload"].get("pyramiding_policy"))
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def group_batches(granules: list[DownloadGranule], *, target: int, source_gib: float,
                  expected: dict[str, dict], grouping_mode: str = EXACT, window: str = "adaptive") -> list[dict]:
    """Accumulate whole acquisition days; a larger day is explicitly oversized.

    Day boundaries preserve all cycle/pass/descriptor groups, including overlaps.
    The byte value is provider source volume, not a claim about TIFF expansion.
    """
    if window not in WINDOWS.values():
        raise ValueError("Unsupported processing window: " + window)
    def window_key(day: str) -> str:
        if window == "year":
            return day[:4]
        if window == "half_year":
            return day[:4] + ("-H1" if day[5:7] <= "06" else "-H2")
        if window == "month":
            return day[:7]
        if window == "half_month":
            return day[:7] + ("-first" if int(day[8:10]) <= 15 else "-second")
        return "adaptive"

    days: dict[str, list] = defaultdict(list)
    grouping = MosaicConfig(Path('.'), Path('.'), grouping_mode=grouping_mode)
    grids = set()
    for granule in granules:
        parsed = parse_swot_l2_hr_raster_metadata(granule.file_name)
        if not parsed or not expected.get(product_name(granule.file_name), {}).get("hash"):
            raise ValueError("Missing filename/provider checksum evidence: " + granule.file_name)
        fields = parsed.fields
        key = group_key(parsed, grouping)
        grids.add(key.coordinate_system)
        stamp = fields["range_beginning"][:8]
        day = date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:8])).isoformat()
        days[day].append((granule, key))
    if len(grids) > 1:
        raise ValueError("A Lite batch must stay within one native tile or zone/hemisphere.")
    result: list[dict] = []
    active: list = []
    active_keys = set()
    active_bytes = 0

    def finish() -> None:
        nonlocal active_bytes
        if not active:
            return
        files = sorted(product_name(g.file_name) for _, g, _ in active)
        checksums = {name: expected[name] for name in files}
        volume = sum(v["size"] for v in checksums.values())
        groups = len({key for _, _, key in active})
        identity = hashlib.sha256(json.dumps(checksums, sort_keys=True).encode()).hexdigest()[:16]
        token = active[0][2].coordinate_system
        result.append({"id": token + "_" + active[0][0] + "_" + identity,
                       "tile": token, "start": active[0][0], "end": active[-1][0],
                       "expected": checksums, "groups": groups, "source_bytes": volume,
                       "oversized_day": volume > source_gib * 2**30 or groups > target,
                       "state": "pending", "detail": "", "processing_window": window})
        active.clear()
        active_keys.clear()
        active_bytes = 0

    for day, rows in sorted(days.items()):
        day_bytes = sum(expected[product_name(g.file_name)]["size"] for g, _ in rows)
        day_keys = {k for _, k in rows}
        if active and (window_key(day) != window_key(active[0][0]) or len(active_keys) + len(day_keys - active_keys) > target
                       or active_bytes + day_bytes > source_gib * 2**30):
            finish()
        active.extend((day, granule, key) for granule, key in rows)
        active_keys.update(day_keys)
        active_bytes += day_bytes
    finish()
    return result


def plan_zone_batches(granules: list[DownloadGranule], *, previous: list[dict], token: str,
                      start: str, end: str, expected: dict[str, dict], target: int,
                      source_gib: float, window: str) -> list[dict]:
    """Rebatch only unstarted work; retain completed/interrupted windows and IDs.

    Keeping old windows intact prevents new download scopes overlapping cleaned
    or partially completed work. Changed NASA membership inside a started window
    needs explicit replacement review, not an implicit second mosaic.
    """
    protected = sorted((b for b in previous if b['tile'] == token
        and b['end'] >= start and b['start'] <= end
        and (b.get('run_dir') or b.get('state', 'pending') not in {'pending', 'storage_pause'})),
        key=lambda b: b['start'])
    days = defaultdict(list)
    for granule in granules:
        stamp = parse_swot_l2_hr_raster_metadata(granule.file_name).fields['range_beginning'][:8]
        days[date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:8])).isoformat()].append(granule)
    ordered = sorted(days)
    position = 0
    result = []
    def append_pending(items: list) -> None:
        result.extend(group_batches(items, target=target, source_gib=source_gib,
            expected=expected, grouping_mode=HEMISPHERE, window=window))
    last_end = ''
    for old in protected:
        if old['start'] < start or old['end'] > end or old['start'] <= last_end:
            raise ValueError('Started zone windows cannot be truncated or overlap. Keep the original scope or use a separate project.')
        before = []
        while position < len(ordered) and ordered[position] < old['start']:
            before.extend(days[ordered[position]]); position += 1
        append_pending(before)
        names = []
        while position < len(ordered) and ordered[position] <= old['end']:
            names.extend(product_name(g.file_name) for g in days[ordered[position]])
            position += 1
        if {n: expected[n] for n in names} != old['expected']:
            raise ValueError('NASA inputs changed inside an already-started zone batch. Existing checkpoints are preserved; use a separate project/collection for replacement review.')
        result.append(deepcopy(old))
        last_end = old['end']
    append_pending([g for day in ordered[position:] for g in days[day]])
    return result


def check_source_partition(snapshot: dict, expected: dict, batches: list[dict], assigned: set[str]) -> None:
    """Account for each preferred NASA file once against the saved catalogue decisions."""
    remaining = {product_name(row["filename"]) for row in snapshot["selections"] if row["selected"]}
    for batch in batches:
        for name, checksum in batch["expected"].items():
            if name in assigned or name not in remaining or not checksum.get("hash") or checksum != expected.get(name):
                raise ValueError(f"Planned source is repeated, unexpected or has a different NASA checksum: {name}. "
                                 "The previous plan was preserved.")
            remaining.remove(name)
            assigned.add(name)
    if remaining:
        raise ValueError(f"The plan missed {len(remaining)} preferred NASA source(s), including {min(remaining)}. "
                         "The previous plan was preserved.")


def build_plan(project: object, progress: Callable[[str], None] = lambda _: None, *, on_progress=None, stop=None) -> dict:
    """Persist every NASA scan and reuse immutable batches on explicit refresh."""
    from swotflow.project.lock import automation_lock
    with lite_lock(project.root), automation_lock(project.root):
        return _build_plan(project, progress, on_progress=on_progress, stop=stop)


def _build_plan(project: object, progress: Callable[[str], None], *, on_progress=None, stop=None) -> dict:
    """Build under project locks; failed searches never replace the old plan."""
    config, root = project.config, project.root
    validate(config)
    path = root / "00_logs" / "lite_plan.json"
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    signature = science_identity(config)
    if old and old["science"] != signature:
        raise ValueError("Science or EE destination changed. Create a separate project; existing checkpoints remain unchanged.")
    prior = {b["id"]: b for b in old.get("batches", [])}
    batches, scans = [], []
    assigned: set[str] = set()
    first, last = config["download"]["start_date"], config["download"]["end_date"]
    grouping_mode = config["mosaic"].get("grouping_mode", EXACT)
    groups = scope_groups(config)
    years = range(int(first[:4]), int(last[:4]) + 1)
    search_total = len(groups) * len(years)
    scanned = 0
    started = time.monotonic()
    for token, tiles in groups.items():
        for year in years:
            start, end = max(first, f"{year}-01-01"), min(last, f"{year}-12-31")
            scope = deepcopy(config)
            scope["download"].update(start_date=start, end_date=end, utm_tiles=tiles,
                                     acquisition_start_date=start, acquisition_end_date=end)
            if on_progress:
                remaining = (time.monotonic() - started) * (search_total - scanned) / scanned if scanned else None
                on_progress(Progress("Catalogue searches", scanned, search_total, f"{token} · {start} to {end}", remaining))
            progress(f"NASA catalogue: {token} ({', '.join(tiles)}), {start} to {end}")
            if stop is not None and stop.is_set():
                raise InterruptedError("Catalogue planning stopped. Previous plan preserved.")
            from swotflow_lite.unattended import search_with_recovery
            preview = search_with_recovery(lambda: build_download_preview(parse_config(scope, root)),
                f"{token} {start} to {end}", progress, stop if config["lite"].get("unattended_recovery") else None)
            snapshot = CatalogHistory(root/"00_logs/nasa_catalog_history.sqlite3").snapshot(preview.history_scan_id)
            if snapshot["status"] != "complete":
                raise ValueError("NASA search is incomplete; no processing plan was replaced.")
            expected = {product_name(c["filename"]): expected_checksum(c) for c in snapshot["candidates"]}
            options = dict(target=config["lite"]["batch_mosaics"],
                           source_gib=config["lite"]["batch_source_gib"], expected=expected)
            if grouping_mode == HEMISPHERE:
                current = plan_zone_batches(preview.selected_granules, previous=list(prior.values()),
                    token=token, start=start, end=end,
                    window=config["lite"].get("zone_batch_window", "adaptive"), **options)
            else:
                current = group_batches(preview.selected_granules, grouping_mode=grouping_mode, **options)
            check_source_partition(snapshot, expected, current, assigned)
            for batch in current:
                batch["scan_id"] = preview.history_scan_id
                if grouping_mode == HEMISPHERE:
                    batch.update(tiles=list(tiles), grouping_mode=grouping_mode)
                if batch["id"] in prior:
                    for k in ("state", "detail", "run_mode", "run_dir", "unverified_sources", "local_holds",
                              "local_finish_pending", "cleanup_pending", "cleanup_detail"):
                        if k in prior[batch["id"]]:
                            batch[k] = prior[batch["id"]][k]
                batches.append(batch)
            for tile in tiles:
                scans.append({"tile": tile, "start": start, "end": end, "scan_id": preview.history_scan_id,
                              "preferred_files": sum(source_tile(g.file_name)==tile for g in preview.selected_granules),
                              "all_candidates": sum(source_tile(g.file_name)==tile for g in preview.granules)})
            scanned += 1
    if stop is not None and stop.is_set():
        raise InterruptedError("Catalogue planning stopped. Previous plan preserved.")
    if grouping_mode == HEMISPHERE:
        protect_started_groups(old, batches)
    plan = {"schema_version": 1, "science": signature,
            "scope": {"tiles": list(config["download"]["utm_tiles"]), "start": first, "end": last},
            "scans": scans, "batches": batches,
            "scheduling": {"zone_batch_window": config["lite"].get("zone_batch_window", "adaptive"),
                           "batch_mosaics": config["lite"]["batch_mosaics"],
                           "batch_source_gib": config["lite"]["batch_source_gib"]}}
    from swotflow_lite.update_statistics import plan_identity
    plan["planned_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    plan["update_sequence"] = old.get("update_sequence", 0) + 1
    plan["previous_update_id"] = plan_identity(old) if old else ""
    if old:
        archive = root/"00_logs/lite_plan_history"/(hashlib.sha256(json.dumps(old,sort_keys=True).encode()).hexdigest()+".json")
        write_json(archive, old)
    write_json(path, plan)
    if on_progress:
        on_progress(Progress("Catalogue searches", scanned, search_total, "Plan saved"))
    return plan
