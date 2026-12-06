"""Publish complete project checkpoints even when Windows readers briefly hold them open."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Iterator, TextIO
from weakref import WeakValueDictionary


# ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION.
_WINDOWS_LOCK_ERRORS = {5, 32, 33}
_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 2.0, 2.0)
_writers = WeakValueDictionary()
_writers_guard = threading.Lock()


def _publish(temporary: Path, destination: Path) -> None:
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            os.replace(temporary, destination)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in _WINDOWS_LOCK_ERRORS:
                raise
            if attempt == len(_RETRY_DELAYS):
                exc.strerror = (f"{exc.strerror or 'Access denied'}. Windows still blocks saving the checkpoint. "
                                "Close programs holding the file or check folder permissions, then retry.")
                raise
            time.sleep(_RETRY_DELAYS[attempt])


@contextmanager
def checkpoint_text(path: Path, *, newline: str | None = None, durable: bool = True) -> Iterator[TextIO]:
    """Keep the previous file available until the replacement is ready."""
    # Project locks exclude other controllers. Within this process a delayed save
    # must finish before the next writer snapshots the same destination.
    with _writers_guard:
        writer = _writers.setdefault(path.absolute(), threading.Lock())
    with writer:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", newline=newline,
                                             prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                yield stream
                if durable:
                    stream.flush()
                    os.fsync(stream.fileno())
            _publish(temporary, path)
        except BaseException as exc:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as cleanup_error:
                    exc.add_note(f"Could not remove temporary checkpoint {temporary}: {cleanup_error}")
            raise
