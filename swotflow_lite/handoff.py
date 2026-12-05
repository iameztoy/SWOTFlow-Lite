"""Transfer ownership and reconcile the existing Cloud journal on the receiving PC."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
from threading import Event
from typing import Callable

from swotflow.project.lock import _operation_lock, upload_lock


PARKED = "00_logs/lite_transfer_out.json"
RECEIVED = "00_logs/lite_transfer_in.json"


class TransferStop(Event):
    """A normal stage stop with an independent, optional batch admission stop."""
    def __init__(self) -> None:
        super().__init__()
        self.after_batch = Event()

    def clear(self) -> None:
        super().clear()
        self.after_batch.clear()


def finishing_batch(stop: Event) -> bool:
    return isinstance(stop, TransferStop) and stop.after_batch.is_set()


def finish_for_export(project, plan: dict, stop: Event, progress, automatic: bool) -> dict:
    from swotflow_lite import overlap, runner
    from swotflow_lite.project import write_json
    detail = "Paused between batches for project transfer. Remaining batches keep their saved state."
    pipeline = plan.setdefault("pipeline", {})
    if automatic and not stop.is_set():
        progress("Finishing admitted Earth Engine tasks and verified cleanup before transfer…")
        if overlap.wait_for_room(project, plan, stop, progress, drain=True):
            runner.sync_and_cleanup(project, progress)
            overlap.refresh(project, plan)
        else:
            detail += " " + pipeline.get("detail", "")
    pipeline.update(state="paused", detail=detail)
    write_json(project.root / "00_logs/lite_plan.json", plan)
    return plan


def assert_writable(root: Path) -> None:
    if (root / PARKED).exists():
        raise ValueError("This copy was exported and is paused for transfer. Resume on the receiving computer. "
                         "If the ZIP has never been imported, use Project → Cancel outgoing transfer.")


def settings_lock(root: Path):
    return _operation_lock(root / "00_logs/.lite-settings.lock", "Project settings or a transfer are in use.")


def cloud_destination(config: dict) -> dict:
    cloud = config.get("cloud_upload", {})
    return {"collection": config.get("destination_parent", ""), **{k: cloud.get(k, "") for k in ("project", "bucket", "prefix")}}


@contextmanager
def cloud_operation(project, progress: Callable[[str], None] = lambda _: None):
    from swotflow_lite.project import lite_lock, write_json
    from swotflow_lite.runner import make_cloud_worker
    with lite_lock(project.root):
        path = project.root / RECEIVED
        if path.exists():
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["needs_sync"]:
                if record["destination"] != cloud_destination(project.config):
                    raise ValueError("Restore the exported bucket, prefix, Google project and EE collection before the first sync.")
                progress("Checking the imported project's Earth Engine inventory and saved upload tasks…")
                with upload_lock(project.root / "00_logs"):
                    worker = make_cloud_worker(project)
                    try:
                        worker.sync_earth_engine_inventory(strict=True)
                        worker.transport.bucket_info()
                        worker.reconcile(strict=True)
                    finally:
                        worker.report.write()
                record["needs_sync"] = False
                write_json(path, record)
        yield
