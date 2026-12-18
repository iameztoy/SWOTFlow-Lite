"""Execute one bounded native zone/hemisphere batch with the shared stage engines.

Each native mosaic requires its complete group of selected sources. Other passes
can prepare independently. Scientific receipts govern Resume and deletion.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sqlite3
import threading
from typing import Callable
import yaml

from swotflow.project.insights import plan_batch_intermediates
from swotflow.processing import automation as engine
from swotflow.processing.mosaic import parse_config as mosaic_config
from swotflow.processing.automation_years import storage_reserve_failure
from swotflow.verification.pipeline import VerificationStore, catalogue_selection, verified_group_artifacts
from swotflow.verification.resume import verified_resume_stages
from swotflow.verification.download import assert_project_not_reset
from swotflow.verification.file_cache import CleanupHashCache
from swotflow_lite.grouping import HEMISPHERE, batch_tiles, configure_batch_execution, input_groups, source_tile
from swotflow_lite.overlap import completion_mode


def group_config(project: object, batch: dict, folder: Path, automatic: bool) -> dict:
    """Keep original inputs/metadata paths but scope every stage to all member bands."""
    config = engine.build_tile_config_dict(project.config, batch['tile'], folder,
        start_date=batch['start'], end_date=batch['end'], include_upload=automatic)
    tiles = batch_tiles(batch)
    for section in ('download','duplicates','extract','mosaic','upload'):
        config[section]['utm_tiles'] = list(tiles)
    for section in ('processing','download'):
        config[section].update(acquisition_start_date=batch['start'],acquisition_end_date=batch['end'])
    config['mosaic'].update(grouping_mode=HEMISPHERE, target_crs_label='')
    config['upload'].update(backend='gcs',completion_mode=completion_mode(project.config))
    config['cleanup'].update(mosaics_enabled=project.config['lite']['cleanup_mosaics'],mosaic_policy='confirmed_ingestion')
    # Raw/extracted cleanup is explicitly member-scoped below. Do not mistake the
    # output's N/S hemisphere token for a source latitude-band tile.
    config['automation']['yearly_batch'] = False
    configure_batch_execution(config, batch, folder)
    return config


def bind_selection(config: dict, batch: dict, scan_id: str = '') -> str:
    """Fail before mosaicking if a new NASA response differs from the frozen plan."""
    logs = Path(config['mosaic']['manifest_csv']).parent
    selection = catalogue_selection(logs, config['download'], scan_id)
    if selection is None or selection[1] != batch['expected']:
        raise ValueError('NASA selection differs from the saved batch. Refresh Catalogue / plan; no partial grouped mosaic is accepted.')
    config['mosaic']['selection_scan_id'] = selection[0]
    return selection[0]


class IncompleteMosaics(ValueError):
    """Only groups with exact evidence can be passed on to the publisher."""

    def __init__(self, missing: set[frozenset], local: dict, issues: dict) -> None:
        self.names = sorted(name for group in missing for name in group)
        self.local = local
        reason = "; ".join(sorted(issues.get(group, "no matching receipt for the group containing " + min(group))
                                  for group in missing))
        super().__init__(f"Grouped mosaic coverage is incomplete or changed. Held {len(missing)} group(s) for Resume. {reason}")


def verify_group_outputs(config: dict, batch: dict, root: Path, *, hash_cache=None) -> dict:
    """Require exact membership of every group, with current local or bound EE bytes."""
    mo = mosaic_config(config, root)
    store = VerificationStore(mo.manifest_csv.parent)
    expected = {frozenset(sources): sources for sources in input_groups(batch['expected'], mo.grouping_mode).values()}
    if not expected:
        raise ValueError('A grouped processing batch must contain expected original inputs.')
    issues = {}
    covered, local = verified_group_artifacts(mo, store, expected, config.get('destination_parent', ''),
                                              hash_cache=hash_cache, issues=issues)
    if len({frozenset(sources) for _, sources in local.values()}) != len(local):
        raise ValueError("Multiple local mosaics claim the same planned sources. Review the files before upload.")
    if covered != set(expected):
        raise IncompleteMosaics(set(expected) - covered, local, issues)
    return local


def clean_members(state, config, batch, stage, report, *, completed=(), check_retained=False):
    from swotflow.core.sidecars import geotiff_sidecars
    owners = {name: source_tile(name) for name in batch["expected"]}
    def retained_source(tile):
        raw = stage == "raw_cleanup"
        directory = Path(config["download" if raw else "extract"]["output_folder"])
        for name, owner in owners.items():
            if owner == tile:
                original = directory / name
                raster = original.with_suffix(".tif")
                targets = [original] if raw else [raster, *geotiff_sidecars(raster)]
                if any(target.exists() for target in targets):
                    return name
        return None

    tiles = [tile for tile in batch_tiles(batch) if (tile, stage) not in completed
             or (check_retained and retained_source(tile))]
    if not tiles:
        return True
    planned = plan_batch_intermediates(config, stage.removesuffix("_cleanup"), owners)
    successful = True
    for tile in tiles:
        result = engine.execute_cleanup_result(state, config, tile, stage, planned=planned.get(tile, []))
        if check_retained and result.status == "success":
            name = retained_source(tile)
            if name:
                result.status = "warning"
                result.message += f" A protected file remains for {name}. Resume will recheck."
        engine.append_stage_result(state, result)
        report(tile, stage, result.status, result.message)
        successful &= result.status == "success"
    return successful


def run_group_batch(project: object, batch: dict, folder: Path, automatic: bool,
                    stop: threading.Event, progress: Callable[[str],None], *, stage_progress=None,
                    early_download=None, on_cleanup=None) -> engine.AutomationRunState:
    """Resume shared stages, checking headroom, source selection and group completeness."""
    assert_project_not_reset(project.root/'00_logs')
    config = group_config(project, batch, folder, automatic)
    automation = engine.AutomationConfig(project.root, deepcopy(config), batch_tiles(batch), batch['start'], batch['end'],
        include_upload=automatic,cleanup_enabled=project.config['lite']['cleanup_intermediates'],
        min_free_space_gb=project.config['lite']['min_free_gib'],run_id=batch['id']+'_'+('automatic' if automatic else 'prepare'),run_dir=folder)
    path = folder/'group_config.yaml'
    hash_cache=CleanupHashCache()
    def verify():
        verify_group_outputs(config,batch,project.root,hash_cache=hash_cache)
    with engine.automation_lock(project.root), engine.keep_system_awake(enabled=True,keep_display_awake=False):
        state = engine.load_automation_run_state(folder/'automation_run.json') if (folder/'automation_run.json').exists() else engine.ensure_run_state(automation)
        state.config=automation;state.errors=[];state.stopped=False;state.stop_reason=''
        state.preflight_ok=True;state.started_at=engine.now_text();state.finished_at=''
        latest = list(engine.latest_stage_results_by_key(state).values())
        completed = {r.stage for r in latest if r.status == 'success'}
        for stage in ('raw_cleanup', 'extracted_cleanup'):
            if not set(batch_tiles(batch)) <= {r.tile for r in latest if r.stage == stage and r.status == 'success'}:
                completed.discard(stage)
        reusable=set()
        if path.exists():
            saved=yaml.safe_load(path.read_text(encoding='utf-8')) or {}
            try:
                reusable,scan=verified_resume_stages(config,saved,completed,project.root)
                if scan:bind_selection(config,batch,scan)
            except (OSError,ValueError,sqlite3.Error,yaml.YAMLError) as exc:
                reusable=set();progress('Rechecking grouped stage evidence: '+str(exc))
        engine.write_tile_config(config,path);engine.write_run_state(state)
        stages=['download','duplicates','extract','raw_cleanup','mosaic','extracted_cleanup']
        if automatic:stages.extend(['upload','ee_sync','mosaic_cleanup'])
        callback=stage_progress or (lambda tile,stage,status,message:progress(f'{tile} / {stage}: {message}'))
        try:
            for stage in stages:
                if stop.is_set():
                    state.stopped=True;state.stop_reason='Stop requested after current stage';break
                if stage in reusable:
                    progress(f'{batch["tile"]} / {stage}: verified Resume evidence reused.');continue
                blocked=storage_reserve_failure(state,config,batch['tile'],stage)
                if blocked:
                    engine.append_stage_result(state,blocked)
                    state.stopped=True;state.stop_reason=blocked.message;break
                progress(f'{batch["tile"]} / {stage}: starting across {", ".join(batch_tiles(batch))}')
                if stage.endswith('_cleanup'):
                    enabled=project.config['lite']['cleanup_mosaics'] if stage=='mosaic_cleanup' else project.config['lite']['cleanup_intermediates']
                    if not enabled:
                        engine.append_stage_result(state,engine.stage_skipped_result(state,batch['tile'],stage,'Cleanup disabled.'))
                        continue
                    if state.intermediate_cleanup_deferred:
                        continue
                    # Recheck every grouped output before deleting any extracted source.
                    if stage=='extracted_cleanup':verify()
                    if on_cleanup is not None and (stage == 'extracted_cleanup' or
                            (stage == 'raw_cleanup' and (path, 'mosaic') in state.prepared_stages)):
                        defer = on_cleanup()
                        on_cleanup = None
                        if defer is True and not automatic and stage == 'raw_cleanup':
                            # The stream already verified every mosaic. The controller will
                            # journal cleanup ownership before handing off any deletion.
                            state.intermediate_cleanup_deferred = True
                            continue
                    if stage == 'mosaic_cleanup':
                        result=engine.execute_cleanup_result(state,config,'ALL',stage)
                        engine.append_stage_result(state,result);callback('ALL',stage,result.status,result.message)
                    else:
                        clean_members(state, config, batch, stage, callback)
                    continue
                if stage=='download':
                    result=engine.execute_download_result(state,batch['tile'],path,progress_callback=callback,stop_event=stop,
                                                          **({'early_download': early_download} if early_download else {}))
                else:
                    if stage=='upload':verify()
                    result=engine.execute_command_result(state,batch['tile'],stage,path,Path(config['gdal']['python']),progress_callback=callback)
                engine.append_stage_result(state,result);callback(batch['tile'],stage,result.status,result.message)
                if result.status=='failed':
                    if stop.is_set():
                        state.stopped=True;state.stop_reason='Stop requested during current stage'
                    else:state.errors.append(result.message)
                    break
                if stage=='download':
                    bind_selection(config,batch);engine.write_tile_config(config,path)
                elif stage=='mosaic':verify()
                elif stage=='ee_sync':
                    engine.execute_deferred_upload_repair_if_needed(state,automation,Path(config['gdal']['python']),callback,stop)
            if not state.errors and not state.stopped:verify()
        except IncompleteMosaics as exc:
            # Reuse the normal named mosaic recovery route. No cleanup of held groups.
            state.errors.append(str(exc))
            engine.append_stage_result(state,engine.AutomationStageResult(state.run_id,batch['tile'],'mosaic','failed',
                engine.now_text(),engine.now_text(),return_code=1,message=str(exc),config_path=str(path),
                failed_mosaic_sources=exc.names))
        except (ValueError,OSError,sqlite3.Error,yaml.YAMLError) as exc:
            state.errors.append(str(exc))
            engine.append_stage_result(state,engine.AutomationStageResult(state.run_id,batch['tile'],'group_accounting','failed',
                engine.now_text(),engine.now_text(),return_code=1,message=str(exc)))
        finally:
            state.finished_at='' if state.intermediate_cleanup_deferred else engine.now_text()
            engine.write_run_state(state)
        return state
