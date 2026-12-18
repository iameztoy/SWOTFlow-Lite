"""Only the controller schedules retries. No extra download, Cloud or project writer."""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
from heapq import heappop, heappush
import time

from swotflow.core.power import keep_system_awake
from swotflow_lite.handoff import finishing_batch
from swotflow_lite.project import write_json

DELAYS = (60, 300, 900, 1800, 3600)
retry_probe = ContextVar("nasa_retry_probe", default=0)


def delay_for(attempt, retry_after=0):
    return max(DELAYS[min(attempt, len(DELAYS)) - 1], retry_after)


def local_time(seconds):
    return datetime.fromtimestamp(seconds).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def wait_until(deadline, stop, poll=None):
    """Stop interrupts immediately. An export request can also end a long wait."""
    while not stop.is_set() and not finishing_batch(stop):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        if poll:
            poll()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                continue
        stop.wait(min(remaining, 1 if hasattr(stop, "after_batch") else 30))
    return False


def search_with_recovery(search, label, progress, stop):
    """Repeat just the unavailable catalogue query. Never install a partial plan."""
    from swotflow.catalog.history import CatalogueUnavailable
    attempt = 0
    while True:
        try:
            return search()
        except CatalogueUnavailable as error:
            if stop is None:
                raise
            attempt += 1
            delay = delay_for(attempt, error.retry_after)
            progress(f"Waiting for NASA catalogue · {label} · retry {attempt} at {local_time(time.time()+delay)}. "
                     "Stop after current stage ends the wait.")
            with keep_system_awake(enabled=True, keep_display_awake=False):
                if not wait_until(time.monotonic() + delay, stop):
                    raise InterruptedError("Catalogue planning stopped. Previous plan preserved.") from None


def end_schedules(plan):
    """Keep the gaps but do not advertise a live timer after Stop or exit."""
    changed = False
    for batch in plan.get("batches", ()):
        if batch.pop("nasa_retry", None):
            changed = True
            if batch["state"] == "download_pending":
                batch["detail"] = "Automatic retries ended. Start / Resume rechecks this NASA window."
    if plan.get("pipeline", {}).get("state") == "waiting_for_nasa":
        plan["pipeline"].update(state="paused", detail="NASA wait ended. Resume keeps verified files.")
        changed = True
    return changed


class RecoveryQueue:
    """Schedule only positively identified transient failures, never arbitrary stage errors."""
    def __init__(self, project, plan, stop, progress):
        self.project, self.plan, self.stop, self.progress = project, plan, stop, progress
        self.enabled = project.config["lite"].get("unattended_recovery", False)
        self.timers = []
        self.counts = {}
        self.next_poll = 0
        self.service_pause = 0
        self.consecutive_empty = 0

    def schedule(self, batch, result):
        key = batch["id"]
        attempt = self.counts[key] = self.counts.get(key, 0) + 1
        delay = delay_for(attempt, result.nasa_retry_after)
        deadline = time.monotonic() + delay
        when = time.time() + delay
        batch["nasa_retry"] = {"attempt": attempt, "at": datetime.fromtimestamp(
            when, timezone.utc).isoformat(timespec="seconds"), "issue": result.nasa_issue}
        # A sustained service outage must not fan out into thousands of parallel retries.
        empty = not result.unverified_sources or len(result.unverified_sources) == len(batch["expected"])
        self.consecutive_empty = self.consecutive_empty + 1 if empty else 0
        if result.nasa_retry_after or self.consecutive_empty >= 2:
            self.service_pause = max(self.service_pause, time.monotonic() + max(
                result.nasa_retry_after, delay_for(self.consecutive_empty - 1) if self.consecutive_empty >= 2 else 0))
        heappush(self.timers, (deadline, self.number, attempt))
        return f"NASA retry {attempt} due {local_time(when)}. Other complete groups can continue."

    def can_start_early_download(self):
        """A new speculative transfer must not continually displace a due retry."""
        now = time.monotonic()
        return self.service_pause <= now and (not self.timers or self.timers[0][0] > now)

    def _poll(self):
        if time.monotonic() < self.next_poll:
            return
        from swotflow_lite import runner, overlap
        if not any(row["state"] == "INGESTING" and row.get("operation") for row in runner.cloud_rows(self.project)):
            # No publisher is running during this wait. Avoid scanning a large
            # journal thousands of times when no pending EE task can change.
            self.next_poll = float("inf")
            return
        interval = float(self.project.config.get("execution", {}).get("task_poll_seconds", 20))
        self.next_poll = time.monotonic() + max(5, interval)
        overlap.reconcile(self.project, self.progress, context=self.poll_context)
        overlap.refresh(self.project, self.plan)

    def _wait(self, deadline, before_wait):
        if self.stop.is_set() or finishing_batch(self.stop):
            return False
        if before_wait is not None and not before_wait():
            raise RuntimeError("Cloud handoff requires review. NASA work is saved for Resume.")
        delay = deadline - time.monotonic()
        if delay <= 0:
            return True
        automatic = self.project.config["lite"]["mode"] == "automatic"
        detail = f"Waiting for NASA · next check {local_time(time.time() + delay)}. Stop after current stage ends the wait."
        self.progress(detail)
        self.plan.setdefault("pipeline", {}).update(state="waiting_for_nasa", detail=detail)
        path = self.project.root / "00_logs/lite_plan.json"
        write_json(path, self.plan)
        self.next_poll = 0
        self.poll_context = {"plan": self.plan}
        with keep_system_awake(enabled=True, keep_display_awake=False):
            try:
                ready = wait_until(deadline, self.stop, self._poll if automatic else None)
            finally:
                self.poll_context.clear()
        self.plan["pipeline"].update(state="running" if ready else "paused",
            detail="Retrying NASA." if ready else "NASA wait stopped. Resume keeps verified files.")
        write_json(path, self.plan)
        return ready

    def attempts(self, before_wait=None, can_interrupt=None, *, before_idle=None):
        from swotflow_lite.download_recovery import batch_attempts, held_group_due
        batches = self.plan["batches"]
        retry_groups = self.project.config["lite"].get("retry_groups", False)
        retried = set()

        def finish_pass():
            if self.stop.is_set() or finishing_batch(self.stop):
                return False
            if before_wait is not None and not before_wait():
                raise RuntimeError("Cloud handoff requires review. Outstanding work is saved for Resume.")
            return True

        def finish_windows():
            # A persistent 502 can keep this queue alive for days. Give earlier
            # Cloud failures one chance before the long wait, once per run.
            if not retry_groups and not (self.timers and before_idle):
                return True
            if not finish_pass():
                return False
            if self.timers and before_idle is not None and not before_idle():
                if self.stop.is_set() or finishing_batch(self.stop):
                    return False
                raise RuntimeError("Cloud retry requires review. Outstanding work is saved for Resume.")
            return True

        ordinary = batch_attempts(batches, retry_groups, before_retries=finish_windows)
        # An explicit Resume always rechecks the saved work immediately. The old
        # run's timer is diagnostic only and never authorizes an unattended start.
        end_schedules(self.plan)
        if not self.enabled:
            yield from ordinary
            return
        upcoming = next(ordinary, None)
        previous_retry = False
        while upcoming or self.timers:
            if self.stop.is_set() or finishing_batch(self.stop):
                return
            while self.timers:
                deadline, number, attempt = self.timers[0]
                batch = batches[number - 1]
                if batch["state"] == "download_pending" and batch.get("nasa_retry", {}).get("attempt") == attempt:
                    break
                heappop(self.timers)
            if not upcoming and not self.timers:
                break
            earliest = max(self.service_pause, 0 if upcoming else self.timers[0][0])
            if earliest > time.monotonic():
                if not self._wait(earliest, before_wait):
                    return
                continue
            # At most one due retry between ordinary windows. A live early download
            # owns the next window until the controller has adopted it.
            timed = bool(self.timers) and (not upcoming or (
                not previous_retry and self.timers[0][0] <= time.monotonic()
                and (can_interrupt is None or can_interrupt())))
            if timed:
                _, self.number, round_number = heappop(self.timers)
                batch = batches[self.number - 1]
                batch.pop("nasa_retry", None)
                self.progress(f"Retrying NASA · {batch['tile']} {batch['start']} · attempt {round_number}.")
                work = self.number, batch, True
            else:
                self.number, batch, catch_up = upcoming
                if catch_up and held_group_due(batch):
                    if self.number in retried:
                        upcoming = next(ordinary, None)
                        continue
                    retried.add(self.number)
                work = upcoming
                round_number = self.consecutive_empty
            # After an empty window, probe even the next independent window
            # before using full-width transfers. Do not affect other threads.
            token = retry_probe.set(round_number)
            try:
                yield work
            finally:
                retry_probe.reset(token)
            if not timed:
                upcoming = next(ordinary, None)
            elif (retry_groups and (not upcoming or upcoming[2]) and self.number not in retried
                  and not batch.get("nasa_retry")):
                # The last NASA retry can produce the first local failure *after*
                # the ordinary pass. Recheck that window once, without a new scan.
                if not finish_pass():
                    return
                if held_group_due(batch):
                    retried.add(self.number)
                    yield self.number, batch, True
            previous_retry = bool(timed)
            if not batch.get("nasa_retry"):
                self.consecutive_empty = 0
                self.service_pause = 0
