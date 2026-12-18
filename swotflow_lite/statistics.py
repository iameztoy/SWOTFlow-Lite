"""Shared engine statistics with explicit full-scope Lite coverage."""
from __future__ import annotations

import json
from swotflow_lite.project import cleanup_overlap_enabled
from swotflow.project.insights import collect_project_insights
from swotflow_lite.overlap import active_batches, checked_pipeline_state, enabled, observed_batch_checkpoint, submitted_sources
from swotflow_lite.runner import verified_source_evidence, cloud_rows
from swotflow_lite.statistics_details import collect_details, ReportSources
from swotflow_lite.grouping import batch_tiles, input_groups, EXACT, HEMISPHERE, scope_groups, project_groups


def collection_lineage(project: object, *, rows=(), read_history=None, groups=None) -> dict:
    """Expose unknown collection members without erasing this project's receipts.

    This is read-only accounting from the last complete inventory. It does not
    create lineage for a foreign asset or weaken the shared cleanup guard.
    """
    from swotflow.catalog.history import read_project_snapshot, represented_inputs, recent
    from swotflow.consolidation.core import snapshot_asset
    from swotflow.consolidation.register import timestamp
    from swotflow.core.metadata import product_identity_key
    from swotflow.verification.pipeline import VerificationStore, load_inventory, bound_ingestion, digest
    from swotflow.verification.inventory import InventoryError

    store = VerificationStore(project.root / "00_logs")
    try:
        inventory = load_inventory(store, project.config["destination_parent"])
        if not inventory:
            return {"status": "not_checked", "unresolved_assets": [], "conflicts": [], "checked_at": ""}
        manifest = (read_history() if read_history else read_project_snapshot(project.root))["mosaic_manifest"]
        represented, unresolved = represented_inputs(inventory, manifest)
        known = {row["asset_id"] for row in represented}
        memberships = {(row["asset_id"], row["filename"]) for row in represented}
        ingestions, pixels = store.ingestions(), store.cloud_receipts()
        inventory_time = inventory.get("finished_utc")
        current = recent(inventory_time)
        sources_by_asset = {}
        submissions = {r["asset_id"]:r for r in rows if r["state"] == "VERIFIED"}
        errors = {}
        assets_since_inventory = set()
        for asset in inventory["assets"]:
            receipt = ingestions.get(asset["id"], {})
            row = submissions.get(asset["id"])
            if row:
                from swotflow.earthengine.cloud.manifest import submitted_manifest, timestamp as ee_time
                from swotflow.verification.grid import check_grid
                try:
                    check_grid(row["receipt"].get("native_grid"), asset)
                    if row.get("manifest"):
                        submitted = submitted_manifest(row)
                        if any(asset.get("properties", {}).get(k) != v for k,v in submitted["properties"].items()):
                            raise ValueError("Submitted metadata does not match the saved inventory.")
                        if any(k in submitted and (not asset.get(k) or ee_time(submitted[k]) != ee_time(asset[k]))
                               for k in ("startTime", "endTime")):
                            raise ValueError("Acquisition time does not match the submitted mosaic.")
                except (ValueError, KeyError, TypeError) as exc:
                    errors[asset["id"]] = str(exc)
                    continue
            pixel = pixels.get(asset["id"], {})
            sources = (receipt.get("sources") if bound_ingestion(receipt, asset) else
                       pixel.get("sources") if pixel.get("passed") is True and pixel.get("mode") == "full"
                       and pixel.get("asset_fingerprint") == digest(snapshot_asset(asset)) else {})
            if sources:
                sources_by_asset[asset["id"]] = sources
        if current:
            listed = {a["id"] for a in inventory["assets"]}
            checked_at = timestamp(inventory_time)
            for asset_id, receipt in ingestions.items():
                if asset_id in listed or asset_id.rpartition("/")[0] != project.config["destination_parent"]:
                    continue
                observed_at = receipt.get("observed_utc")
                if (receipt.get("phase") == "confirmed" and receipt.get("asset_id") == asset_id and
                        all(receipt.get(k) for k in ("asset_fingerprint", "local_sha256", "token", "sources")) and
                        isinstance(observed_at, str) and recent(observed_at) and timestamp(observed_at) > checked_at):
                    # Individual GET verified this revision after the listing. Retain the
                    # observation until a newer inventory can include or invalidate it.
                    sources_by_asset[asset_id] = receipt["sources"]
                    assets_since_inventory.add(asset_id)
        known.update(sources_by_asset)
        memberships.update((asset_id, name) for asset_id, sources in sources_by_asset.items() for name in sources)
        owners = {}
        acquisition = groups.acquisition if groups is not None else product_identity_key
        for asset_id, name in memberships:
            owners.setdefault(acquisition(name) or name, set()).add((asset_id, name))
        conflicts = [{"acquisition": identity, "assets": sorted({a for a, _ in values}),
                      "sources": sorted({n for _, n in values})}
                     for identity, values in owners.items() if len(values) > 1]
        return {"status": "current" if current else "stale",
                "metadata_errors": errors,
                "unresolved_assets": [row for row in unresolved if row["asset_id"] not in known],
                "conflicts": conflicts,
                "observed_sources": {n:p for sources in sources_by_asset.values() for n,p in sources.items()},
                "asset_source_digests": {a:digest(s) for a,s in sources_by_asset.items()},
                "assets_since_inventory": sorted(assets_since_inventory),
                "sources_since_inventory": {n for a in assets_since_inventory for n in sources_by_asset[a]},
                "checked_at": inventory.get("finished_utc", "")}
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return {"status": "invalid", "unresolved_assets": [], "conflicts": [], "checked_at": "",
                "error": (f"{exc} Refresh the inventory under Cloud." if isinstance(exc, InventoryError) else
                          f"Inventory/lineage check unavailable ({type(exc).__name__}); Sync EE or review project history.")}


def snapshot(project: object) -> dict:
    """Never count a local or bucket copy as a completed EE acquisition."""
    insights = collect_project_insights(project.config, include_cleanup=False, include_all_rows=True)
    metrics = dict(insights.metrics)
    path = project.root/"00_logs/lite_plan.json"
    plan = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    groups = project_groups(project, plan)
    cloud = cloud_rows(project)
    represented, conflicts = verified_source_evidence(project, groups, rows=cloud)
    from functools import lru_cache
    from swotflow.catalog.history import read_project_snapshot
    @lru_cache(maxsize=1)
    def history():
        return read_project_snapshot(project.root)
    lineage = collection_lineage(project, rows=cloud, read_history=history, groups=groups)
    # A newer inventory can invalidate a previously VERIFIED queue receipt.
    if lineage["status"] == "current":
        observed = lineage.get("observed_sources", {})
        represented = {k:v for k,v in represented.items() if observed.get(k) == v}
    from swotflow_lite.overlap import deferred_sources
    submitted = submitted_sources(cloud, groups)
    deferred = deferred_sources(cloud, groups)
    active = active_batches(plan, cloud) if plan else set()
    verified_groups = set()
    ingesting_groups = set()
    for sources in groups.by_key.values():
        representative = next(iter(sources))
        if all(represented.get(n) == v for n, v in sources.items()):
            verified_groups.add(representative)
        elif all(submitted.get(n) == v for n, v in sources.items()):
            ingesting_groups.add(representative)
    rows = []
    download_gaps = []
    for position, batch in enumerate(plan.get("batches", []), 1):
        count = sum(represented.get(k) == v for k,v in batch["expected"].items())
        all_verified = bool(batch["expected"]) and count == len(batch["expected"])
        checkpoint = observed_batch_checkpoint(batch, all_verified, represented, submitted, active, deferred)
        state, detail = checkpoint or (batch["state"], batch.get("detail", ""))
        retry = batch.get("nasa_retry", {}) if state == "download_pending" else {}
        if state not in {"ee_verified", "ee_pending"}:
            states = {"download":"download_pending", "extract":"source_read_pending", "mosaic":"mosaic_pending"}
            holds = [(states[stage], names) for stage, names in batch.get("local_holds", {}).items() if stage in states]
            if not holds and state in states.values():
                holds = [(state, batch.get("unverified_sources", []))]
            for kind, names in holds:
                download_gaps.extend({"filename": name, "tile": batch["tile"], "start": batch["start"],
                                      "end": batch["end"], "batch": batch["id"], "state": kind,
                                      "detail": detail if kind == "mosaic_pending" else "",
                                      "retry_at_utc":retry.get("at", "") if kind == "download_pending" else "",
                                      "needs_review":state == "attention"}
                                     for name in sorted(set(names))
                                     if name in batch["expected"] and represented.get(name) != batch["expected"][name])
        rows.append({"order": position, "processing_window":batch.get("processing_window", "adaptive"),
                     "mosaics":batch.get("groups",0), "source_gib":round(batch.get("source_bytes",0)/2**30,3), "id": batch["id"], "tile": batch["tile"], "start": batch["start"], "end": batch["end"],
                     "source_tiles":batch_tiles(batch), "grouping":batch.get('grouping_mode',EXACT),
                     "expected":len(batch["expected"]), "verified": count, "state": state,
                     "retry_at_utc":retry.get("at", ""), "scheduled_attempt":retry.get("attempt", ""),
                     "ee_verified_mosaics":len(batch["expected"].keys() & verified_groups),
                     "ee_ingesting_mosaics":len(batch["expected"].keys() & ingesting_groups),
                     "cleanup_pending": bool(batch.get("cleanup_pending")),
                     "detail": detail + (" " + batch.get("cleanup_detail", "Local intermediate cleanup pending.")
                                         if batch.get("cleanup_pending") else "")})
    expected = {k:v for b in plan.get("batches", []) for k,v in b["expected"].items()}
    verified = sum(represented.get(k) == v for k,v in expected.items())
    metrics = {"Lite preferred NASA originals in current plan":str(len(expected)),
               "Lite batches awaiting NASA download recovery":str(len(
                   {b["id"] for b in rows if b["state"] == "download_pending"} |
                   {r["batch"] for r in download_gaps if r["state"] == "download_pending"})),
               "Unattended NASA recovery selected":"yes" if project.config["lite"].get("unattended_recovery") else "no",
               "Lite named files awaiting NASA download recovery":str(sum(r["state"] == "download_pending" for r in download_gaps)),
               "Lite named inputs awaiting extraction review":str(sum(r["state"] == "source_read_pending" for r in download_gaps)),
               "Lite named inputs in held mosaics":str(sum(r["state"] == "mosaic_pending" for r in download_gaps)),
               "Lite mosaics awaiting bucket transfer retry":str(sum(r["state"] == "TRANSFER_RETRY" for r in cloud)),
               "Lite mosaics waiting locally for staging capacity":str(sum(r["state"] == "WAITING_CAP" or r.get("capacity_pending", False) for r in cloud)),
               "Lite batch overlap": "enabled" if enabled(project.config) else "disabled",
               "Lite group processing during NASA downloads": "enabled" if project.config["lite"].get("process_verified_groups", True) else "disabled",
               "Adaptive NASA downloads selected": "yes" if project.config["lite"].get("adaptive_downloads") else "no",
               "Additional local group recovery selected": "yes" if project.config["lite"].get("retry_groups") else "no",
               "Shared bucket accounting selected": "yes" if project.config.get("cloud_upload", {}).get("shared_bucket") else "no",
               "Lite NASA download during zone cleanup": "enabled" if cleanup_overlap_enabled(project.config) else "disabled",
               "Lite mosaic preparation during zone cleanup": "enabled" if cleanup_overlap_enabled(project.config)
                         and project.config["lite"].get("prepare_during_cleanup") else "disabled",
               "Lite batches awaiting local intermediate cleanup": str(sum(bool(b.get("cleanup_pending")) for b in plan.get("batches", []))),
               "Lite local batch lookahead": "enabled" if enabled(project.config) and project.config["lite"].get("prepare_one_ahead") else "disabled",
               "Lite scheduler status":checked_pipeline_state(plan.get('pipeline',{}).get('state','sequential'), rows),
               "Lite originals represented in last verified EE assets":str(verified),
               "Lite originals still awaiting verified EE coverage":str(len(expected)-verified),
               "Lite conflicting acquisition ownership":str(len(conflicts)),
               "Lite collection lineage inventory":lineage["status"],
               "Lite EE images confirmed since last collection inventory":str(len(lineage.get("assets_since_inventory", []))),
               "Lite collection assets with unresolved source lineage":str(len(lineage["unresolved_assets"])),
               "Lite collection conflicting acquisition ownership":str(len(lineage["conflicts"])),
               "Lite plan scope":str(plan.get("scope", "Not planned")), **metrics}
    index = ReportSources(expected, project.config["mosaic"].get("grouping_mode", EXACT))
    exact_count = index.exact_count
    grouped_count=sum((b['groups'] if 'groups' in b else len(input_groups(b['expected'],b.get('grouping_mode',EXACT)))) for b in plan.get('batches',[]))
    metrics.update({'Lite planned mosaics':str(grouped_count),
                    'Lite mosaics with tile-by-tile grouping':str(exact_count),
                    'Lite planned asset reduction from grouping':str(exact_count-grouped_count)})
    metrics['Lite ingestion batches awaiting verification'] = str(len(active))
    manual = [r for r in cloud if r.get("manual_import")]
    metrics.update({
        "Manual batches: source copies removed":str(sum(bool(r["manual_import"].get("deleted_at")) for r in manual)),
        "Manual batches: known original bucket GiB retained":f"{sum(r['size'] for r in manual if r['manual_import'].get('generation') and not r['manual_import'].get('deleted_at'))/2**30:.3f}",
        "Manual batches: owned-copy GiB retained":f"{sum(r['size'] for r in manual if r.get('generation') and not r.get('deleted_at'))/2**30:.3f}",
        "Manual batches: originals awaiting browser upload":str(sum(not r['manual_import'].get('generation') for r in manual)),
        "Manual batches: source cleanup errors":str(sum(bool(r['manual_import'].get('cleanup_error')) for r in manual))})
    inputs_complete = bool(expected) and not conflicts and verified == len(expected)
    details = collect_details(project, plan, represented, lineage, insights, cloud, read_history=history, index=index)
    del index
    complete = inputs_complete and bool(details["tiles"]) and all(t["state"] in {"complete", "no_available_acquisitions"} for t in details["tiles"])
    metrics = {"Lite finished tiles across entire requested period":f"{details['finished_tiles']}/{len(details['tiles'])}",
               "Lite tile completion states":str(details["tile_status_counts"]),
               "Lite saved plan matches project scope":"Yes" if details["scope_matches"] else "No — refresh Catalogue / plan",
               "EE inventory checked at":lineage.get("checked_at", "") or "Not checked", **metrics}
    details["tables"]["metrics"] = [{"metric":k,"value":v} for k,v in metrics.items()]
    details["tables"]["batches"] = rows
    details["tables"]["download_gaps"] = download_gaps
    zone_rows = []
    if project.config['mosaic'].get('grouping_mode') == HEMISPHERE:
        for token, members in scope_groups(project.config).items():
            original_tiles = [t for t in details['tiles'] if t['tile'] in members]
            selected_batches = [b for b in rows if b['tile'] == token]
            sources = {n:p for b in plan.get('batches',[]) if b['tile']==token for n,p in b['expected'].items()}
            states = {t['state'] for t in original_tiles}
            finished = bool(original_tiles) and len(original_tiles)==len(members) and states <= {'complete','no_available_acquisitions'}
            zone_rows.append({'grid':token,'source_tiles':members,
                'state':'complete' if finished and sources else 'no_available_acquisitions' if finished else 'plan_required' if not details['scope_matches'] or 'plan_required' in states else 'incomplete',
                'expected':len(sources),'verified':sum(represented.get(n)==p for n,p in sources.items()),
                'batches':len(selected_batches),'locally_ready_batches':sum(b['state']=='locally_ready' for b in selected_batches),
                'verified_batches':sum(b['state']=='ee_verified' for b in selected_batches),
                'mosaics':sum(b['mosaics'] for b in selected_batches),
                'start':project.config['download']['start_date'],'end':project.config['download']['end_date']})
    details['tables']['zones'] = zone_rows
    details['definitions']['zones'] = 'Full requested scope per zone/hemisphere. Original tiles and filenames remain separate in the source tables; local-ready is not EE-complete.'

    result = {**details,"metrics":metrics,"batches":rows,"scope":plan.get("scope"),
            "empty_catalogue_windows":[s for s in plan.get("scans",[]) if s["preferred_files"]==0],
            "project_inputs_complete":inputs_complete, "complete":complete,
            "status":"not_planned" if not plan else "plan_required" if not details["scope_matches"] or any(t["state"]=="plan_required" for t in details["tiles"]) else "no_available_acquisitions" if not expected else "ee_verified" if complete else "collection_review_required" if inputs_complete else "incomplete",
            "collection_lineage":{k:v for k,v in lineage.items() if k not in {"asset_source_digests", "sources_since_inventory"}},
            "conflicts":conflicts,
            "note":"EE values reflect recorded verification; use Sync EE for a fresh remote check. Local-only processing is not EE completion."}
    from swotflow_lite.integrity import add_integrity
    add_integrity(result, groups, cloud, lineage, project.config.get("cloud_upload", {}).get("delete_after_verification", True))
    return result
