"""Allow one future zone batch's ordinary NASA download to start during local cleanup."""
from concurrent.futures import ThreadPoolExecutor
import shutil
import time
from threading import Event, Lock

from swotflow.earthengine.cloud.reconnect import database_task
from swotflow.processing import download
from swotflow.verification.download import provider_integrity
from swotflow_lite.group_pipeline import VerifiedGroups

MAX_EARLY_FILES = 8
MAX_EARLY_BYTES = 256 * 2**20


def prioritize_complete_groups(ordered, groups):
    """Prefer whole passes that fit the early budget. Keep every other name in order."""
    seen = set()
    preferred = []
    size = 0
    for name in ordered:
        if name in seen:
            continue
        group = groups[name]
        seen.update(group)
        sizes = [item.get("size", 0) for item in group.values()]
        if (all(isinstance(n, int) and n > 0 for n in sizes)
                and len(preferred) + len(group) <= MAX_EARLY_FILES
                and size + sum(sizes) <= MAX_EARLY_BYTES):
            preferred.extend(group)
            size += sum(sizes)
    chosen = set(preferred)
    return preferred + [name for name in ordered if name not in chosen]


class CleanupDownload:
    """Own one real downloader until the next normal group-processing stage adopts it."""

    def __init__(self, config, root, folder, stop, progress):
        self.groups = VerifiedGroups(config, root)
        self.batch_id = config["automation"]["lite_batch_id"]
        self.fingerprint = config["automation"]["lite_expected_sources_sha256"]
        self.config = download.parse_config(download.deep_merge(download.DEFAULT_CONFIG, config), folder.resolve())
        self.reserve = int(float(config["lite"]["min_free_gib"]) * 2**30)
        self.stop = stop
        self.cancelled = Event()
        self.foreground = Event()
        self.cleanup_done = None
        self.lock = Lock()
        self.report = progress
        self.early_names = {}
        self.early_verified = set()
        self.early_bytes = 0
        self.started_clock = time.monotonic()
        self.handoff = ""
        from swotflow.processing.automation import now_text
        self.started = now_text()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lite-cleanup-download")
        self.future = self.pool.submit(database_task(self.fetch, self.cancelled))

    def is_set(self):
        return self.cancelled.is_set() or self.stop.is_set()

    def bounded(self):
        release = getattr(self, "cleanup_done", None)
        return not self.foreground.is_set() or (release is not None and not release.is_set())

    def select(self, preview):
        ordered = self.groups.select(preview)
        return prioritize_complete_groups(ordered, self.groups.groups) if self.bounded() else ordered

    def width(self, granule):
        """One original at a time until adoption. Never anticipate reclaimed space."""
        if not self.bounded() and getattr(getattr(self, "groups", None), "pressure", None):
            return self.groups.pressure.width(granule)
        if not self.bounded() or self.is_set():
            return self.config.batch_size
        size, _, _ = provider_integrity(granule)
        while self.bounded() and not self.is_set():
            if (len(self.early_names) < MAX_EARLY_FILES and self.early_bytes + size <= MAX_EARLY_BYTES
                    and shutil.disk_usage(self.config.output_folder).free >= self.reserve + size):
                with self.lock:
                    if not self.bounded() or self.is_set():
                        return self.config.batch_size
                    self.early_names[granule.file_name] = size
                    self.early_bytes += size
                return 1
            event = getattr(self, "cleanup_done", None) if self.foreground.is_set() else self.foreground
            if event is not None:
                event.wait(0.25)
        return self.config.batch_size

    def relay(self, count, total, message):
        with self.lock:
            self.report(count, total, message)

    def verified(self, names):
        with self.lock:
            if not self.foreground.is_set():
                self.early_verified.update(n for n in names if n in self.early_names)
        self.groups.verified(names)

    def fetch(self):
        try:
            return download.run_download(self.config, progress_callback=self.relay, stop_event=self,
                                         on_selection=self.select, on_verified=self.verified,
                                         transfer_width=self.width)
        finally:
            self.groups.ready.put(None)

    def matches(self, config, download_config):
        return (self.batch_id == config["automation"].get("lite_batch_id")
                and self.fingerprint == config["automation"].get("lite_expected_sources_sha256")
                and self.config == download_config)

    def adopt(self, progress):
        with self.lock:
            self.report = progress
            self.foreground.set()
            size = sum(self.early_names[n] for n in self.early_verified)
            seconds = time.monotonic() - self.started_clock
            self.handoff = (f"Early NASA download started {seconds:.1f} s before foreground admission. "
                            f"{len(self.early_verified)} new source file(s), {size} bytes verified by handoff.")
        return self.future

    def close(self):
        self.cancelled.set()
        self.foreground.set()
        self.pool.shutdown(wait=True)


def next_cleanup_download(project, current, upcoming, folder, stop, progress):
    """Only untouched, disjoint batches with an authenticated session and disk headroom."""
    from swotflow_lite.grouped_runner import group_config
    from swotflow_lite.grouping import source_group_key, HEMISPHERE
    from swotflow_lite.runner import storage_problem

    if (stop.is_set() or not download.session_authenticated()
            or upcoming.get("state") != "pending" or upcoming.get("run_dir")
            or (folder / "automation_run.json").exists()
            or not {n.casefold() for n in current["expected"]}.isdisjoint(n.casefold() for n in upcoming["expected"])):
        return None
    # Distinct filenames in adjacent latitude bands can still belong to the same output.
    prior_groups = {source_group_key(n, HEMISPHERE) for n in current["expected"]}
    if (not prior_groups.isdisjoint(source_group_key(n, HEMISPHERE) for n in upcoming["expected"])
            or storage_problem(project, upcoming)):
        return None
    config = group_config(project, upcoming, folder, False)
    if not upcoming.get("groups") or not config["lite"].get("process_verified_groups", True):
        return None
    def report(count, total, message):
        progress(f"{upcoming['tile']} {upcoming['start']} / early NASA download: {message}")
    return CleanupDownload(config, project.root, folder, stop, report)
