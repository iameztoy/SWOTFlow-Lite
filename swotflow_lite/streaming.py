"""Transfer complete mosaic groups from the local producer to the sole Cloud writer."""
from __future__ import annotations

from pathlib import Path
from threading import Condition, Event

from swotflow.verification.pipeline import VerificationStore, verified_group_artifacts
from swotflow_lite.grouping import input_groups
from swotflow_lite.overlap import active_batches


class ReadyMosaics:
    """Notifications are hints. Only committed local evidence can admit a TIFF."""

    def __init__(self, mosaic_config, batch: dict, plan: dict, stop: Event, max_batches: int, *, progress=None):
        self.config = mosaic_config
        self.output = mosaic_config.output_folder.resolve()
        self.store = VerificationStore(mosaic_config.manifest_csv.parent)
        self.expected = {frozenset(s): s for s in input_groups(batch["expected"], mosaic_config.grouping_mode).values()}
        self.batch_id = batch["id"]
        self.plan = plan
        self.max_batches = max_batches
        self.stop = stop
        self.progress = progress
        self._changed = Condition()
        self._ready: dict[Path, tuple | None] = {}
        self._announced: set[Path] = set()
        self._owners: dict[frozenset, Path] = {}
        self._sent: dict[Path, tuple] = {}
        self._closed = False
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        return self.stop.is_set() or self._cancelled

    def notify(self, filename: str) -> None:
        if Path(filename).name != filename or Path(filename).suffix.lower() not in {".tif", ".tiff"}:
            raise ValueError("Invalid mosaic checkpoint filename.")
        path = self.output / filename
        with self._changed:
            if not self._closed and path not in self._announced:
                self._announced.add(path)
                self._ready[path] = None
                self._changed.notify()

    def finish(self, files: dict) -> None:
        """Include reusable local mosaics whose stage was skipped on Resume."""
        with self._changed:
            self._ready.update(files)
            self._closed = True
            self._changed.notify()

    def cancel(self) -> None:
        with self._changed:
            self._cancelled = self._closed = True
            self._ready.clear()
            self._changed.notify()

    def _defer_notification(self, path: Path) -> None:
        """The producer must still account for every planned group at final handoff."""
        from swotflow_lite.adaptive import current
        if pressure := current.get():
            pressure.staged({"local_file": str(path)})
        if self.progress:
            self.progress(f"Local evidence unavailable for {path.name}. Rechecking at the final group handoff.")

    def read(self) -> tuple[dict, bool]:
        """Read one wave atomically with its end-of-stream marker on the Cloud thread."""
        with self._changed:
            ready, self._ready = self._ready, {}
            closed = self._closed
        verified = {}
        for path, evidence in ready.items():
            if self.cancelled:
                break
            if evidence is None:
                proof = self.store.artifact(path)
                if path.resolve().parent != self.output:
                    raise ValueError(f"Mosaic outside the configured output folder: {path.name}.")
                if not proof:
                    self._defer_notification(path)
                    continue
                if proof.get("stage") != "mosaic":
                    raise ValueError(f"No committed local mosaic proof for {path.name}.")
                # Read only this group's indexed extraction receipts. The full-batch
                # check still runs before extracted cleanup and at the final handoff.
                artifacts = {p: self.store.artifact(Path(p)) or {} for p in proof["inputs"]}
                if not all(artifacts.values()):
                    self._defer_notification(path)
                    continue
                originals = {}
                for extracted in artifacts.values():
                    source = extracted.get("sources", {})
                    if extracted.get("stage") != "extract" or len(source) != 1 or originals.keys() & source.keys():
                        raise ValueError(f"Missing or conflicting extraction evidence for {path.name}.")
                    originals.update(source)
                if originals != proof.get("sources"):
                    raise ValueError(f"Extraction receipts differ from the NASA source list for {path.name}.")
                artifacts[str(path)] = proof
                _, local = verified_group_artifacts(self.config, self.store, self.expected, "",
                                                    artifacts=artifacts)
                evidence = local.get(path)
                if evidence is None and self.expected.get(frozenset(originals)) == originals:
                    self._defer_notification(path)
                    continue
            if evidence is None or self.expected.get(frozenset(evidence[1])) != evidence[1]:
                raise ValueError(f"Incomplete or changed NASA input group for {path.name}.")
            owner = self._owners.setdefault(frozenset(evidence[1]), path)
            if owner != path:
                raise ValueError(f"Two mosaic outputs claim the same NASA group: {owner.name}, {path.name}.")
            if path in self._sent:
                if self._sent[path] != evidence:
                    raise ValueError(f"Mosaic changed between early handoff and completed batch: {path.name}.")
                continue
            self._sent[path] = evidence
            verified[path] = evidence
        return verified, closed

    def wait(self, seconds: float) -> None:
        with self._changed:
            if not self._ready and not self._closed and not self.cancelled:
                self._changed.wait(seconds)

    def has_batch_slot(self, pending_rows: list[dict]) -> bool:
        """Bound new admissions while the same publisher drains earlier reservations."""
        if not pending_rows:
            return True
        pending = active_batches(self.plan, pending_rows) - {self.batch_id}
        return len(pending) < self.max_batches
