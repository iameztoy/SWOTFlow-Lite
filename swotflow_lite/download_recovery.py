"""Schedule one catch-up pass for incomplete NASA downloads within a Lite run."""
from collections.abc import Iterator


def batch_attempts(batches: list[dict], retry_groups=False) -> Iterator[tuple[int, dict, bool]]:
    """Keep normal batch order. Retry each deferred window at most once per invocation."""
    def eligible(batch):
        if batch["state"] == "download_pending":
            return True
        names = batch.get("unverified_sources")
        return (retry_groups and batch["state"] in {"source_read_pending", "mosaic_pending"}
                and bool(names) and set(names) <= batch["expected"].keys())

    deferred = []
    for number, batch in enumerate(batches, 1):
        yield number, batch, False
        if eligible(batch):
            deferred.append((number, batch))
    for number, batch in deferred:
        if eligible(batch):
            yield number, batch, True


def pending_source(state, batch: dict, retry: bool) -> tuple[str, str] | None:
    """Use the current download receipt. Annual accounting can also report its consequences."""
    if state.stopped or not state.preflight_ok:
        return None
    for result in reversed(getattr(state, "stage_results", ())):
        if result.stage in {"year_gate", "reconciliation"}:
            continue
        if result.status != "failed":
            return None
        names = (result.unreadable_sources if result.stage == "extract" else
                 result.failed_mosaic_sources if result.stage == "mosaic" else [])
        if names:
            if not batch["expected"].keys() >= set(names):
                return None
            batch["unverified_sources"] = list(names)
            batch["local_holds"] = {result.stage: list(names)}
            return ("source_read_pending" if result.stage == "extract" else "mosaic_pending",
                    f"Affected mosaic groups are held for review and Resume. {result.message}")
        if result.stage != "download" or not result.retry_source_download:
            return None
        names = result.unverified_sources
        if not batch["expected"].keys() >= set(names):
            return None  # A changed selection needs review against the saved plan.
        batch["unverified_sources"] = list(names)
        batch["local_holds"] = {"download": list(names)}
        next_step = ("Still pending. Start / Resume retries this window." if retry else
                     "Continuing other batches; this window is queued for one catch-up attempt.")
        if not names:
            next_step += " The whole window awaits a complete source check."
        return "download_pending", f"{next_step} {result.message}"
    return None
