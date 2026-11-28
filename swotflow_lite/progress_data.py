"""Processing progress calculated from existing batch receipts and session timing."""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Callable


@dataclass(frozen=True)
class Progress:
    label: str
    done: int
    total: int
    detail: str = ""
    remaining: float | None = None


class BatchProgress:
    """Credit all mosaics in a batch only once it reaches the selected endpoint."""
    def __init__(self, batches: list[dict], automatic: bool, notify: Callable[[Progress], None]):
        self.weights = {b["id"]: b["groups"] for b in batches}
        self.total = sum(self.weights.values())
        self.label = "Mosaics in EE-verified batches" if automatic else "Mosaics in prepared or EE-verified batches"
        self.notify = notify
        self.completed: set[str] = set()
        self.fresh: set[str] = set()
        self.first_fresh: float | None = None
        self.done = 0
        self.measured = 0
        self.rate: float | None = None

    def starting(self, batch: dict, number: int, fresh: bool) -> None:
        if fresh:
            self.fresh.add(batch["id"])
            if self.first_fresh is None:
                self.first_fresh = time.monotonic()
        self.display(f"Batch {number}/{len(self.weights)} · {batch['tile']} · {batch['start']} to {batch['end']}")

    def verified(self, receipts: set[str]) -> None:
        if receipts == self.completed:
            return
        added = receipts - self.completed
        removed = self.completed - receipts
        self.completed = receipts.copy()
        self._count(added, removed)

    def complete(self, batch: dict) -> None:
        key = batch["id"]
        if key not in self.completed:
            self.completed.add(key)
            self._count({key}, set())

    def _count(self, added: set[str], removed: set[str]) -> None:
        def weight(keys):
            return sum(self.weights[k] for k in keys)

        self.done += weight(added) - weight(removed)
        delta = weight(added & self.fresh) - weight(removed & self.fresh)
        if delta and self.first_fresh is not None:
            self.measured += delta
            elapsed = time.monotonic() - self.first_fresh
            self.rate = elapsed / self.measured if self.measured and elapsed >= 1 else None
        self.display()

    def display(self, detail: str = "") -> None:
        remaining = self.total - self.done
        estimate = self.rate * remaining if self.rate is not None and remaining > 0 else None
        self.notify(Progress(self.label, self.done, self.total, detail, estimate))
