"""Wait for a busy database at safe SQLite boundaries in automatic Lite runs."""
from __future__ import annotations

import logging
from pathlib import Path
import sqlite3

from swotflow.earthengine.cloud.reconnect import current_reconnect

BUSY_SECONDS = 1.0
DELAYS = (1, 2, 5, 10, 30)


class DatabaseWaitStopped(InterruptedError):
    """The operator stopped before a pending database operation could finish."""


def busy(error):
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(error).lower() in {"database is locked", "database table is locked", "database schema is locked"}


def wait(controller, name, operation, attempt):
    seconds = DELAYS[min(attempt, len(DELAYS) - 1)]
    message = f"Database busy · {name} · {operation} · retry {attempt + 1} in {seconds} s."
    logging.getLogger("ee_ui_uploader").warning(message)
    controller.report(message)
    if controller.pause(seconds):
        raise DatabaseWaitStopped(f"Stopped waiting for {name} during {operation}. Resume rechecks saved work.")


class _AutomaticConnection(sqlite3.Connection):
    """No transaction replay. Only a failed read, setup, admission or live commit can wait."""

    def execute(self, sql, parameters=(), /):
        attempt = 0
        while True:
            try:
                result = super().execute(sql, parameters)
                break
            except sqlite3.OperationalError as error:
                statement = sql.lstrip().upper()
                if (not busy(error) or self.in_transaction or not statement.startswith((
                        "BEGIN IMMEDIATE", "SELECT ", "PRAGMA ", "CREATE INDEX IF NOT EXISTS ",
                        "CREATE TABLE IF NOT EXISTS "))):
                    raise
                label = "writer admission" if statement.startswith("BEGIN") else statement.split()[0]
                wait(self.controller, self.database_name, label, attempt)
                attempt += 1
        if attempt:
            self.controller.report(f"Database available · {self.database_name} · continuing.")
        return result

    def commit(self):
        attempt = 0
        while True:
            try:
                return super().commit()
            except sqlite3.OperationalError as error:
                # SQLITE_BUSY at COMMIT leaves this exact transaction open.
                if not busy(error) or not self.in_transaction:
                    raise
                wait(self.controller, self.database_name, "commit", attempt)
                attempt += 1


def connect(path: Path, *, readonly=False, timeout=30):
    target = path.resolve().as_uri() + "?mode=ro" if readonly else path
    controller = current_reconnect()
    if controller is None:
        return sqlite3.connect(target, uri=readonly, timeout=timeout)
    db = sqlite3.connect(target, uri=readonly, timeout=min(timeout, BUSY_SECONDS), factory=_AutomaticConnection)
    db.controller = controller
    db.database_name = path.name
    return db
