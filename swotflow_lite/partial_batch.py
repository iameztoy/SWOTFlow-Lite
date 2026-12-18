"""Finish independent mosaics when a stage identifies particular failed inputs."""
from pathlib import Path

import yaml

from swotflow.processing import automation as engine
from swotflow.processing.mosaic import parse_config
from swotflow.verification.pipeline import VerificationStore, digest, product_name, verified_group_artifacts
from swotflow_lite.grouping import EXACT, batch_tiles, input_groups


def hold_mosaic_sources(batch: dict, names: list[str], detail: str) -> None:
    """Keep local holds alongside any live NASA timer and its original missing files."""
    if not names or not set(names) <= batch["expected"].keys():
        raise ValueError("Held mosaic is outside its original NASA batch.")
    holds = batch.setdefault("local_holds", {})
    holds["mosaic"] = sorted(set(holds.get("mosaic", [])) | set(names))
    batch["unverified_sources"] = sorted(set(batch.get("unverified_sources", [])) | set(names))
    if batch["state"] in {"download_pending", "source_read_pending", "mosaic_pending"}:
        batch["detail"] = (batch.get("detail", "") + " " + detail).strip()
    else:
        batch.update(state="mosaic_pending", detail=detail)


def available_groups(batch):
    held = set(batch.get("unverified_sources", ()))
    if not held or not held <= batch["expected"].keys():
        return {}  # An unlocated error cannot justify choosing a smaller input list.
    groups = input_groups(batch["expected"], batch.get("grouping_mode", EXACT))
    return {frozenset(sources): sources for sources in groups.values() if held.isdisjoint(sources)}


def prepare_siblings(project, batch, state, folder, stop, progress):
    """Keep the original catalogue window and run standard science on whole groups only."""
    groups = available_groups(batch)
    if not groups or stop.is_set():
        return {}
    failed = next(r for r in reversed(state.stage_results)
                  if r.stage in {"download", "extract", "mosaic"} and r.status == "failed")
    config = yaml.safe_load(Path(failed.config_path).read_text(encoding="utf-8"))
    mosaic = parse_config(config, project.root)
    if (mosaic.expected_sources != batch["expected"] or not mosaic.require_all_inputs
            or mosaic.grouping_mode != batch.get("grouping_mode", EXACT)
            or config["destination_parent"] != project.config["destination_parent"]):
        raise ValueError("Recovery requires the original verified NASA selection, grouping and destination.")
    store = VerificationStore(mosaic.manifest_csv.parent)
    config["mosaic"]["selection_scan_id"] = mosaic.selection_scan_id
    settings = config.setdefault("automation", {})
    settings["lite_expected_sources_sha256"] = digest(batch["expected"])
    folder = folder / "independent_groups"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "config.yaml"
    # Keep the original error reports and the shared workflow manifest beside them.
    for section, key in (("extract", "errors_csv"), ("mosaic", "report_csv"), ("mosaic", "mixed_crid_report_csv")):
        if config[section].get(key):
            report = Path(config[section][key])
            config[section][key] = str(report.with_name("independent_" + report.name))

    def process(stage, wanted):
        settings["lite_recovery_inputs"] = sorted(wanted)
        engine.write_tile_config(config, path)
        def update(tile, step, status, message):
            progress(f"{tile} / independent {step}: {message}")
        result = engine.execute_command_result(state, batch["tile"], stage, path,
                                               Path(config["gdal"]["python"]), progress_callback=update)
        result.stage = "independent_" + stage
        engine.append_stage_result(state, result)
        if result.status == "failed":
            names = set(result.unreadable_sources if stage == "extract" else result.failed_mosaic_sources)
            if not names or not names <= wanted:
                raise ValueError(result.message)
            batch["local_holds"].setdefault(stage, []).extend(sorted(names))
            batch["unverified_sources"] = sorted(set(batch["unverified_sources"]) | names)
            for membership in list(groups):
                if not membership.isdisjoint(names):
                    del groups[membership]

    issues = {}
    covered, local = verified_group_artifacts(mosaic, store, groups, config["destination_parent"], issues=issues)
    if failed.stage == "download" and (damaged := issues.keys() - covered):
        # A TIFF accepted at download time can disappear before this handoff.
        # Don't start extraction for a group whose originals were already cleaned.
        raw = Path(config["processing"]["raw_downloads"])
        for key in damaged:
            if not all((raw / name).is_file() for name in key):
                message = f"Holding {issues[key]} for Resume with its original NASA inputs."
                hold_mosaic_sources(batch, sorted(groups.pop(key)), message)
                progress(message)

    def outstanding():
        return {n for key, sources in groups.items() if key not in covered for n in sources}

    wanted = outstanding()
    if failed.stage == "download" and wanted:
        process("extract", wanted)
    if stop.is_set():
        return {}
    if failed.stage != "mosaic" and wanted:
        if ready := outstanding():
            process("mosaic", ready)
        # Refresh after a worker ran. With no worker, the initial evidence is current.
        covered, local = verified_group_artifacts(mosaic, store, groups, config["destination_parent"])
    if missing := outstanding():
        message = f"Holding {len(groups) - len(covered)} unresolved mosaic group(s) for Resume. Exact source evidence is missing."
        hold_mosaic_sources(batch, sorted(missing), message)
        progress(message)
    if project.config["lite"]["cleanup_intermediates"] and covered and not stop.is_set():
        safe = {name for membership in covered for name in membership}
        for tile in batch_tiles(batch):
            for stage in ("raw", "extracted"):
                if stop.is_set():
                    return local
                started = engine.now_text()
                count, size, errors = engine.cleanup_stage(config, tile, stage, retain_path=lambda p: product_name(p) not in safe)
                result = engine.AutomationStageResult(state.run_id, tile, f"independent_{stage}_cleanup",
                        "warning" if errors else "success", started, engine.now_text(), deleted_files=count,
                        deleted_bytes=size, message="; ".join(errors) or "Cleaned verified independent groups.")
                engine.append_stage_result(state, result)
    progress(f"{batch['tile']}: {len(covered)} independent mosaic group(s) covered; affected groups retained.")
    return local
