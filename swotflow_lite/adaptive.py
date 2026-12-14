"""Transient scheduling hints. Never change group membership, worker limits or checkpoints."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock


current = ContextVar("lite_download_pressure", default=None)


class Pressure:
    """Track distinct TIFFs handed to the single publisher but not yet staged."""

    def __init__(self, config, progress):
        self.target = max(1, min(config["cloud_upload"].get("concurrent_uploads", 2),
                                 config["upload"].get("max_active_ingestions") or 2))
        self.threads = config["download"]["threads"]
        self.limit = config["download"]["batch_size"]
        self.backlog = set()
        self.lock = Lock()
        self.reduced = False
        self.progress = progress

    def notify(self, filename):
        with self.lock:
            self.backlog.add(Path(filename).name)

    def staged(self, row):
        if row.get("state") in {"PREPARED", "TRANSFERRING"}:
            return
        with self.lock:
            self.backlog.discard(Path(row.get("local_file", "")).name)

    def width(self, granule):
        # Hysteresis avoids repeatedly changing width around a single threshold.
        with self.lock:
            count = len(self.backlog)
            previous = self.reduced
            if count >= self.target * 2:
                self.reduced = True
            elif count <= self.target // 2:
                self.reduced = False
            reduced = self.reduced
        width = min(self.limit, max(1, self.threads // 4)) if reduced else self.limit
        if previous != reduced:
            self.progress(f"Adaptive downloads · {count} mosaics waiting for transfer · up to "
                          f"{min(width, self.threads)} simultaneous NASA files in the next request.")
        return width

    def prioritize(self, keys, groups):
        """Feed an empty queue quickly. Then return to chronological order."""
        with self.lock:
            if self.backlog:
                return keys
        first = sorted(keys, key=lambda k: sum(v.get("size", 0) for v in groups[k].values()))[:self.target]
        selected = set(first)
        return first + [k for k in keys if k not in selected]


@contextmanager
def schedule(config, progress):
    options = config["lite"]
    enabled = (options.get("adaptive_downloads", False) and options.get("process_verified_groups", True)
               and options.get("prepare_one_ahead", False) and options["mode"] == "automatic")
    token = current.set(Pressure(config, progress) if enabled else None)
    try:
        yield
    finally:
        current.reset(token)
