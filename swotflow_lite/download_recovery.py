"""Schedule one catch-up pass for incomplete NASA downloads within a Lite run."""
from collections.abc import Iterator
import signal


def decoder_crashed(result) -> bool:
    """Only native worker crashes, never a stop, disk guard or validation failure."""
    # Unix SIGSEGV / SIGBUS / SIGABRT and Windows access violation / stack overflow.
    # subprocess can expose a Windows NTSTATUS as either a signed or unsigned int.
    code = getattr(result, "return_code", None)
    signals = {-signal.SIGSEGV, -signal.SIGABRT}
    if hasattr(signal, "SIGBUS"):
        signals.add(-signal.SIGBUS)
    return (result.stage in {"extract", "mosaic"} and isinstance(code, int)
            and (code in signals or (code & 0xFFFFFFFF) in {0xC0000005, 0xC00000FD}))


def held_group_due(batch: dict) -> bool:
    """Only named, in-scope groups can be retried without an operator decision."""
    names = batch.get("unverified_sources")
    return (batch["state"] in {"source_read_pending", "mosaic_pending"}
            and bool(names) and set(names) <= batch["expected"].keys())


def batch_attempts(batches: list[dict], retry_groups=False, *, before_retries=None) -> Iterator[tuple[int, dict, bool]]:
    """Keep normal batch order. Retry each deferred window at most once per invocation."""
    for number, batch in enumerate(batches, 1):
        yield number, batch, False
    # A publisher can report a hold while the next batch is processing. Finish
    # that writer before scanning the live plan, including the final window.
    if before_retries is not None and not before_retries():
        return
    for number, batch in enumerate(batches, 1):
        if ((batch["state"] == "download_pending" and not batch.get("nasa_retry"))
                or (retry_groups and held_group_due(batch))):
            yield number, batch, True


def pending_source(state, batch: dict, retry: bool, recovery=None) -> tuple[str, str] | None:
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
        if decoder_crashed(result):
            # There is no trustworthy list of failed files. Do not select a
            # subset or undo any already committed, complete-group receipts.
            batch["unverified_sources"] = []
            batch.setdefault("local_holds", {}).setdefault(result.stage, [])
            return ("attention", f"{result.stage} worker exited unexpectedly ({result.return_code}). "
                    "Unfinished groups in this batch are held for Resume. Other batches can continue.")
        if result.stage != "download":
            return None
        names = result.unverified_sources
        if not batch["expected"].keys() >= set(names):
            return None  # A changed selection needs review against the saved plan.
        batch["unverified_sources"] = list(names)
        if names:
            batch["local_holds"] = {"download": list(names)}
        # A failed catalogue scan cannot clear earlier named gaps or authorize
        # sibling processing. An empty unverified_sources list blocks siblings.
        # Always preserve named failures, even if a single non-network error
        # prevents the rest of the window from being retried automatically.
        issue = getattr(result, "nasa_issue", "")
        # A partial response after one sign-in refresh may have left just
        # one named source unavailable. Keep its bounded catch-up, without
        # scheduling access failures on the indefinite outage timer.
        if issue == "action" and (not result.retry_source_download or not names
                                  or set(names) == batch["expected"].keys()):
            return None
        # A named checksum/size failure is isolated even if the user did
        # not opt into waiting through service outages.
        if issue == "review" and names and not result.retry_source_download:
            return "attention", f"Held for review. Continuing other complete groups. {result.message}"
        if recovery is not None and recovery.enabled:
            if (issue == "temporary" and names) or (issue == "catalogue" and not names):
                return "download_pending", f"{recovery.schedule(batch, result)} {result.message}"
        if not result.retry_source_download:
            return None
        next_step = ("Still pending. Start / Resume retries this window." if retry else
                     "Continuing other batches; this window is queued for one catch-up attempt.")
        if not names:
            next_step += " The whole window awaits a complete source check."
        return "download_pending", f"{next_step} {result.message}"
    return None
