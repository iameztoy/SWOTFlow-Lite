"""Read-only project audit from the same verified memberships as Statistics."""
from collections import defaultdict
from datetime import date

from swotflow.verification.pipeline import digest


def cleanup_queue(cloud, enabled):
    """Count generations, not assets. A manual import can have two pending copies."""
    if not enabled:
        return []
    rows = []
    for row in cloud:
        if row.get("state") != "VERIFIED":
            continue
        for kind, copy in (("Staging", row), ("Manual original", row.get("manual_import", {}))):
            if copy.get("generation") and not copy.get("deleted_at"):
                rows.append(dict(asset_id=row["asset_id"], stage=kind, state="cleanup pending",
                                 object=copy.get("object", ""), bytes=row.get("size", 0),
                                 detail=copy.get("cleanup_error") or "Awaiting confirmed removal",
                                 action="Sync EE / clean verified copies"))
    return rows


def cleanup_message(rows):
    if not rows:
        return ""
    return (f"Cloud cleanup pending · {len(rows)} copies · {sum(r['bytes'] for r in rows)/2**20:.2f} MiB. "
            "Ingestion is recorded. Use Cloud → Sync EE / clean verified copies.")


def remaining_cleanup(project):
    """Fetch only retained, verified rows when reporting completion."""
    import json
    import sqlite3
    from contextlib import closing
    path = project.root / "00_logs/cloud_uploads.sqlite3"
    if not path.is_file() or not project.config.get("cloud_upload", {}).get("delete_after_verification", True):
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        rows = db.execute("SELECT payload FROM uploads WHERE collection=? AND state='VERIFIED' "
                          "AND (deleted_at IS NULL OR payload LIKE '%\"manual_import\"%')",
                          (project.config.get("destination_parent"),))
        return cleanup_queue((json.loads(r[0]) for r in rows), True)


def add_integrity(result, groups, cloud, lineage, enabled):
    tables = result["tables"]
    held = cleanup_queue(cloud, enabled)
    queue = list(held)
    sources = defaultdict(list)
    for row in cloud:
        if originals := row.get("receipt", {}).get("sources"):
            sources[digest(originals)].append(row)
        state = row["state"]
        if state == "VERIFIED":
            continue
        if state in {"SUBMITTING", "INGESTING", "TRANSFERRING", "PREPARED", "STAGED"}:
            if not row.get("error"):
                continue
            action = "Sync the recorded operation before retrying"
        elif state in {"LOCAL_RETRY", "TRANSFER_RETRY", "WAITING_CAP"}:
            action = "Keep the local TIFF for automatic recovery or Resume"
        elif row.get("manual_import"):
            action = "Review the existing manual batch and resume it"
        else:
            action = "Review the Cloud record before retrying"
        queue.append(dict(stage=row.get("last_failure_stage") or "Cloud", asset_id=row["asset_id"], state=state,
                          filename=row.get("local_file", ""), detail=row.get("error", ""), action=action))
    for item in tables["download_gaps"]:
        action = "Resume the held group with its original selection"
        if item.get("needs_review"):
            action = "Review the failed transfer before Resume"
        elif item.get("retry_at_utc"):
            action = f"Last scheduled NASA retry {item['retry_at_utc']} while running"
        queue.append(dict(item, stage="NASA / local", action=action))
    named = {item["batch"] for item in tables["download_gaps"]}
    for b in tables["batches"]:
        if b.get("cleanup_pending"):
            queue.append(dict(stage="Local cleanup", batch=b["id"], state="pending", detail=b["detail"],
                              action="Resume verified intermediate cleanup"))
        if b["id"] not in named and b["state"] in {"attention", "storage_pause", "download_pending",
                                                    "source_read_pending", "mosaic_pending", "paused"}:
            queue.append(dict(stage="Batch", batch=b["id"], state=b["state"], detail=b["detail"],
                              action="Review the saved checkpoint and Resume"))
    for issue in result["conflicts"] + lineage.get("conflicts", []):
        queue.append(dict(stage="Lineage", state="Ownership conflict", detail=issue,
                          action="Review both owners. Do not resubmit."))
    groups_table = []
    confirmed = empty = mismatch = duplicate = original_count = 0
    current = lineage["status"] == "current"
    for key, expected in groups.by_key.items():
        signature = digest(expected)
        matches = sources.get(signature, [])
        row = matches[0] if len(matches) == 1 else {}
        asset = row.get("asset_id", "")
        props = row.get("manifest", {}).get("properties", {})
        valid = props.get("swot_valid_source_count", "")
        if len(matches) > 1:
            state = "Duplicate ownership"
            duplicate += 1
        elif row.get("state") != "VERIFIED":
            state = row.get("state", "Awaiting verified upload")
        elif not current:
            state = "Refresh EE inventory"
        elif (lineage.get("asset_source_digests", {}).get(asset) != signature
              or asset in lineage.get("metadata_errors", {})):
            state = "Review EE evidence"
            mismatch += 1
            queue.append(dict(stage="Earth Engine", asset_id=asset, state=state,
                              detail=lineage.get("metadata_errors", {}).get(asset, "Missing or changed revision"),
                              action="Sync EE and review the recorded revision"))
        else:
            state = "Verified"
            confirmed += 1
            original_count += len(expected)
            empty += int(valid == 0)
        groups_table.append(dict(date=date.fromisoformat(key.start_date).isoformat(), grid=key.coordinate_system,
                                 cycle=key.cycle_id, pass_id=key.pass_id, state=state, sources=len(expected),
                                 valid_sources=valid, asset_id=asset, sources_sha256=signature))
    status = ("Refresh plan" if not result["scope_matches"] else "Sync EE" if not current else
              "Review" if duplicate or mismatch or result["conflicts"] or lineage.get("conflicts")
              or lineage.get("unresolved_assets") or result.get("warnings") else
              "In progress" if not result["complete"] or confirmed != len(groups_table) else
              "Cleanup pending" if held or any(b.get("cleanup_pending") for b in tables["batches"]) else "Verified")
    audit = {"Project integrity": status, "Expected preferred NASA files": len(groups.by_name),
             "Preferred files confirmed in matching EE groups": original_count,
             "Preferred files awaiting confirmation": len(groups.by_name)-original_count,
             "Expected mosaics": len(groups_table), "Confirmed EE mosaics": confirmed,
             "Mosaics awaiting confirmation": len(groups_table)-confirmed, "Confirmed empty mosaics": empty,
             "Duplicate mosaic groups": duplicate, "EE revisions needing review": mismatch,
             "Cloud copies awaiting removal": len(held), "Cloud bytes awaiting removal": sum(r["bytes"] for r in held),
             "Inventory checked": lineage.get("checked_at", "")}
    result["integrity"] = audit
    tables.update(integrity=[{"metric": k, "value": v} for k, v in audit.items()],
                  integrity_groups=groups_table, recovery=queue, pending_cleanup=held)
    result["definitions"].update(
        integrity="Saved NASA plan and most recent EE evidence. Use Cloud sync to refresh. Empty mosaics are counted separately.",
        integrity_groups="One row per complete planned group. Source counts include empty inputs. Valid sources have usable WSE and quality.",
        recovery="Recorded exceptions and retained files. Resume uses the original checkpoints. Review uncertain operations before retrying.",
        pending_cleanup="Verified ingestions whose staging or manual generation still awaits confirmed removal. No live bucket read.")
    if held:
        result["warnings"].append(cleanup_message(held))


def compare_collections(client, first, second):
    """Compare reported source digests, independently of names. No project writes."""
    from swotflow.verification.inventory import validate_children
    import re

    def index(collection):
        if not re.fullmatch(r"projects/[A-Za-z0-9_-]+/assets/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+", collection):
            raise ValueError("Provide the full Earth Engine collection ID.")
        if (client.asset(collection) or {}).get("type") != "IMAGE_COLLECTION":
            raise ValueError("Both destinations must be readable Earth Engine image collections.")
        params = dict(parent=collection, view="FULL", pageSize=1000)
        seen, members = set(), []
        while True:
            page = client.ee.data.listAssets(dict(params))
            members.extend(page.get("assets", []))
            cursor = page.get("nextPageToken")
            if not cursor:
                break
            if cursor in seen:
                raise ValueError("EE returned a repeated inventory page. Please retry.")
            params["pageToken"] = cursor
            seen.add(cursor)
        validate_children(collection, members)
        result = defaultdict(list)
        skipped = 0
        for item in members:
            props = item.get("properties", {})
            signature = props.get("swotflow_sources_sha256", "")
            if not re.fullmatch("[a-f0-9]{64}", str(signature)):
                skipped += 1
                continue
            result[signature].append((item["id"], props.get("swotflow_sha256")))
        return result, skipped

    if first == second:
        raise ValueError("Choose a different collection to compare.")
    a, left = index(first)
    b, right = index(second)
    rows = []
    for fingerprint in sorted(a.keys() & b.keys()):
        for source, sha in a[fingerprint]:
            for other, other_sha in b[fingerprint]:
                same = bool(sha == other_sha and re.fullmatch("[a-f0-9]{64}", str(sha)))
                rows.append(dict(match="Same sources and TIFF digest" if same else "Same sources",
                                 asset=source, other_asset=other, sources_sha256=fingerprint))
    from datetime import datetime, timezone
    checked = datetime.now(timezone.utc).isoformat(timespec="seconds")
    skipped = left + right
    return rows, (f"Compared at {checked}. Found {len(rows)} matching pairs in {first} and {second}. "
                  f"Excluded {skipped} {'image' if skipped == 1 else 'images'} with no usable source digest. "
                  "Run Compare again to refresh.")
