"""Pass the automatic run's Stop signal to Google connection retries."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
import time
from typing import Callable


@dataclass
class Reconnect:
    wait: Callable[[float], bool]  # True when the operator stops the run.
    report: Callable[[str], None]
    extended: bool = False
    _paused: float = 0
    _waiting: int = 0
    _started: float = 0
    _lock: Lock = field(default_factory=Lock)

    def pause(self, seconds: float) -> bool:
        """Exclude overlapping outage waits only once from monitoring budgets."""
        with self._lock:
            if not self._waiting:
                self._started = time.monotonic()
            self._waiting += 1
        try:
            return self.wait(seconds)
        finally:
            with self._lock:
                self._waiting -= 1
                if not self._waiting:
                    self._paused += time.monotonic() - self._started

    def clock(self):
        with self._lock:
            return (self._started if self._waiting else time.monotonic()) - self._paused


_automatic = ContextVar("swotflow_google_reconnect", default=None)
_child_permit = "SWOTFLOW_LITE_GOOGLE_RETRY_PERMIT"
_child_extended = "SWOTFLOW_LITE_EXTENDED_RECOVERY"


@contextmanager
def automatic_reconnect(stop: Event | None, report: Callable[[str], None], *, extended=False):
    token = _automatic.set(Reconnect(stop.wait, report, extended) if stop is not None else None)
    try:
        yield
    finally:
        _automatic.reset(token)


def current_reconnect() -> Reconnect | None:
    local = _automatic.get()
    if local is not None:
        return local
    permit = os.environ.get(_child_permit)
    if not permit:
        return None
    parent, _, name = permit.partition("|")
    marker = Path(name)

    def wait(seconds: float) -> bool:
        end = time.monotonic() + seconds
        # Windows releases the delete-on-close file even if Lite crashes.
        # On POSIX also detect an orphaned child after a forced parent exit.
        while marker.is_file() and (os.name == "nt" or str(os.getppid()) == parent):
            remaining = end - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(remaining, 1))
        return True

    child = Reconnect(wait, lambda message: print(message, flush=True),
                      os.environ.get(_child_extended) == "1")
    _automatic.set(child)
    return child


def monitoring_time():
    """Monotonic time, excluding retry sleeps during automatic processing."""
    controller = current_reconnect()
    return controller.clock() if controller else time.monotonic()


@contextmanager
def child_reconnect_environment(stage: str):
    """Only automatic upload/sync subprocesses inherit permission to keep trying."""
    local = _automatic.get()
    if local is None or stage not in {"upload", "ee_sync"}:
        yield {}
        return
    with NamedTemporaryFile(prefix="swotflow-google-reconnect-") as permit:
        finished = Event()

        def relay_stop() -> None:
            while not finished.wait(0.5):
                if local.wait(0):
                    permit.close()
                    return

        monitor = Thread(target=relay_stop, name="lite-cloud-stop", daemon=True)
        monitor.start()
        try:
            yield {_child_permit: f"{os.getpid()}|{permit.name}", _child_extended: str(int(local.extended))}
        finally:
            finished.set()
            monitor.join()
