"""Source and mosaic accounting for each published Lite catalogue plan."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
import json
from pathlib import Path

from swotflow.verification.pipeline import VerificationStore, digest
from swotflow_lite.grouping import EXACT, input_groups, source_tile


def plan_identity(plan: dict) -> str:
    """Identify a catalogue decision independently of mutable execution checkpoints."""
    scans = sorted({row["scan_id"] for row in plan.get("scans", []) if row.get("scan_id")})
    identity = {"scope": plan.get("scope"), "science": plan.get("science"), "scans": scans}
    if not scans:
        identity["inputs"] = [b["expected"] for b in plan.get("batches", [])]
    return digest(identity)


def added_dates(old: dict, new: dict) -> list[str]:
    """Return inclusive ranges newly requested on the time axis, including empty dates."""
    first, last = date.fromisoformat(new["start"]), date.fromisoformat(new["end"])
    ranges = [(first, last)]
    if old:
        a, b = date.fromisoformat(old["start"]), date.fromisoformat(old["end"])
        ranges = []
        if first < a:
            ranges.append((first, min(last, a - timedelta(days=1))))
        if last > b:
            ranges.append((max(first, b + timedelta(days=1)), last))
    return [str(a) if a == b else f"{a} to {b}" for a, b in ranges]


def ordered_revisions(revisions: list, searches: list) -> list:
    """Use the catalogue ledger order for legacy plans, never their hash filenames."""
    order = {s["id"]: i for i, s in enumerate(reversed(searches))}
    unique = {r["update_id"]: r for r in reversed(revisions) if r.get("start")}
    archived = [r for r in unique.values() if r["revision"] != "current"]
    current = [r for r in unique.values() if r["revision"] == "current"]
    legacy = [r for r in archived if not r.get("update_sequence")]
    def scan_order(row: dict) -> int:
        return max((order[s] for s in row["scan_ids"] if s in order), default=-1)
    if len(legacy) > 1:
        ranks = [scan_order(row) for row in legacy]
        if -1 in ranks or len(set(ranks)) != len(ranks):
            raise ValueError("Earlier plan order cannot be established from the retained NASA searches.")
    return sorted(legacy, key=scan_order) + sorted(
        (r for r in archived if r.get("update_sequence")), key=lambda r: r["update_sequence"]
    ) + current


def local_mosaics(logs: Path, grouping: str) -> dict:
    """Index completed mosaic receipts even after local TIFF cleanup."""
    store = VerificationStore(logs)
    outputs = {}
    if store.path.is_file():
        with store.connection() as db:
            for row in db.execute("SELECT payload FROM artifacts WHERE stage='mosaic' ORDER BY seq"):
                proof = json.loads(row[0])
                if proof.get("sources") and proof.get("settings", {}).get("grouping_mode") == grouping:
                    outputs[digest(proof["sources"])] = Path(proof["path"]).name
    return outputs


def update_tables(project, plan: dict, revisions: list, searches: list,
                  cloud: list, represented: dict, lineage: dict, *, source_index=None) -> dict:
    """Compare successive selections and show the latest saved outcome for their additions."""
    tables = {"update_summaries": [], "update_files": [], "update_mosaics": []}
    if not plan.get("scope"):
        return tables
    logs = project.root / "00_logs"
    grouping = project.config["mosaic"].get("grouping_mode", EXACT)
    local = local_mosaics(logs, grouping)
    transfers = defaultdict(list)
    for row in cloud:
        sources = row.get("receipt", {}).get("sources")
        if sources:
            transfers[digest(sources)].append(row)
    conflicts = {n for item in lineage.get("conflicts", []) for n in item.get("sources", [])}
    confirmed_since_inventory = set(lineage.get("assets_since_inventory", ()))
    current = {n: p for b in plan["batches"] for n, p in b["expected"].items()}
    scan_times = {s["id"]: s.get("started", "") for s in searches}
    previous, scope, previous_id = {}, {}, ""
    seen = set()
    for index, revision in enumerate(ordered_revisions(revisions, searches), 1):
        saved = plan if revision["revision"] == "current" else json.loads(
            (logs / "lite_plan_history" / revision["revision"]).read_text(encoding="utf-8"))
        update_id = revision["update_id"]
        selected = {n: p for b in saved["batches"] for n, p in b["expected"].items()}
        new_scope = saved["scope"]
        catalogue_time = max((scan_times.get(s, "") for s in revision["scan_ids"]), default="")
        recorded = revision["planned_at"] or catalogue_time
        since = recorded[:16].replace("T", " ") if recorded else f"{new_scope['start']} to {new_scope['end']}"
        label = f"{'Initial plan' if not previous_id else 'Update'} {index} · {since}"
        summary = {"update_id": update_id, "label": label, "planned_at": revision["planned_at"],
                   "catalogue_time": catalogue_time, "start": new_scope["start"], "end": new_scope["end"],
                   "kind": "Update" if previous_id else "Initial plan"}
        if saved.get("previous_update_id", previous_id) != previous_id:
            summary.update(kind="Comparison unavailable", detail="The preceding saved plan is unavailable.")
        else:
            changed = {n for n, proof in selected.items() if previous.get(n) != proof}
            new_tiles = sorted(set(new_scope["tiles"]) - set(scope.get("tiles", [])))
            summary.update(added_dates=added_dates(scope, new_scope), added_tiles=new_tiles,
                           new_files=0, new_files_processed=0, revised_files=0, returning_files=0,
                           mosaics=0, ee_verified=0, pending_mosaics=0, pending_files=0, outside_current_scope=0)
            for batch in saved["batches"]:
                if changed.isdisjoint(batch["expected"]):
                    continue
                groups = (source_index.groups(batch["expected"]) if source_index is not None
                          else input_groups(batch["expected"], grouping))
                for key, sources in groups.items():
                    additions = sorted(changed.intersection(sources))
                    if not additions:
                        continue
                    changed.difference_update(additions)
                    signature = digest(sources)
                    matches = transfers[signature]
                    assets = sorted({r["asset_id"] for r in matches})
                    verified = (len(assets) == 1 and any(r["state"] == "VERIFIED" for r in matches)
                                and all(represented.get(n) == p for n, p in sources.items())
                                and conflicts.isdisjoint(sources))
                    if verified:
                        verified = (lineage.get("status") in {"current", "stale"} and
                                    lineage.get("asset_source_digests", {}).get(assets[0]) == signature)
                    in_scope = all(current.get(n) == p for n, p in sources.items())
                    processed = signature in local or bool(matches)
                    if verified:
                        if assets[0] in confirmed_since_inventory:
                            state = "EE verified since last inventory"
                        else:
                            state = "EE verified" if lineage["status"] == "current" else "EE verified at last inventory"
                    elif not in_scope:
                        state = "Outside current plan"
                    elif len(assets) > 1 or not conflicts.isdisjoint(sources):
                        state = "Ownership conflict"
                    elif matches:
                        state = matches[-1]["state"]
                        if state == "VERIFIED":
                            state = "EE verification needs review"
                    else:
                        state = "Awaiting upload" if processed else "Awaiting mosaic"
                    is_pending = in_scope and not verified
                    common = {"update_id": update_id, "date": date.fromisoformat(key.start_date).isoformat(),
                              "cycle": key.cycle_id, "pass": key.pass_id, "grid": key.coordinate_system,
                              "state": state, "pending": is_pending, "asset_id": ", ".join(assets)}
                    tables["update_mosaics"].append({**common, "descriptor": key.descriptor,
                        "local_mosaic": local.get(signature, ""), "added_inputs": len(additions),
                        "total_inputs": len(sources), "error": "; ".join(r["error"] for r in matches if r.get("error"))})
                    summary["mosaics"] += 1
                    summary["ee_verified"] += int(verified)
                    summary["pending_mosaics"] += int(is_pending)
                    summary["pending_files"] += len(additions) if is_pending else 0
                    summary["outside_current_scope"] += int(not in_scope and not verified)
                    for n in additions:
                        reason = "New" if n not in seen else "Revised checksum" if n in previous else "Returning"
                        summary["new_files"] += int(reason == "New")
                        summary["new_files_processed"] += int(reason == "New" and processed)
                        summary["revised_files"] += int(reason == "Revised checksum")
                        summary["returning_files"] += int(reason == "Returning")
                        tile = source_index.tile(n) if source_index is not None else source_tile(n)
                        tables["update_files"].append({**common, "filename": n, "tile": tile,
                            "change": reason, "processed": processed})
        tables["update_summaries"].append(summary)
        seen.update(selected)
        scope, previous, previous_id = new_scope, selected, update_id
    return tables
