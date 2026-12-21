"""Recover confirmed SQLite contention in automatic runs, at safe statement boundaries."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import sqlite3
from time import monotonic

from swotflow.earthengine.cloud.reconnect import database_reconnect

BUSY_SECONDS = 1.0
DELAYS = (1, 2, 5, 10, 30)
REOPEN_SECONDS = 5 * 60
STALL_SECONDS = 30 * 60
_LOG = logging.getLogger("ee_ui_uploader")


class DatabaseWaitStopped(InterruptedError):
    """The operator stopped before a pending database operation could finish."""


def busy(error):
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(error).lower() in {"database is locked", "database table is locked", "database schema is locked"}


class LockWait:
    """One blocked operation. Only a fresh lock failure can trigger escalation."""

    def __init__(self, controller, name, operation, *, started=None):
        self.controller = controller
        self.name = name
        self.operation = operation
        self.started = monotonic() if started is None else started
        self.attempt = 0
        self.refreshed = False

    def retry(self, release=None):
        """At five minutes refresh once. At thirty, release between every attempt."""
        elapsed = monotonic() - self.started
        seconds = DELAYS[min(self.attempt, len(DELAYS) - 1)]
        self.attempt += 1
        stalled = elapsed >= STALL_SECONDS
        renew = stalled or (not self.refreshed and elapsed >= REOPEN_SECONDS)
        action = ""
        if renew:
            self.refreshed = True
            if release is not None:
                release()
                action = (" Reopening the verification lock file." if self.operation == "verification writer"
                          else " Reopening the database connection.")
            else:
                action = " Preserving the active transaction or read."
        state = "Database stalled" if stalled else "Database busy"
        message = (f"{state} · {self.name} · {self.operation} · {int(elapsed)} s waiting · "
                   f"retry {self.attempt} in {seconds} s.{action}")
        _LOG.warning(message)
        self.controller.report(message)
        if self.controller.pause(seconds):
            raise DatabaseWaitStopped(
                f"Stopped waiting for {self.name} during {self.operation}. Resume rechecks saved work.")

    def recovered(self):
        message = f"Database available · {self.name} · {self.operation} · continuing after {int(monotonic() - self.started)} s."
        _LOG.info(message)
        self.controller.report(message)


# Only restore known connection settings. Do not replay queries, writes or a transaction.
_SETUP = {"PRAGMA journal_mode=WAL", "PRAGMA synchronous=FULL", "PRAGMA synchronous=NORMAL",
          "PRAGMA foreign_keys=ON", "PRAGMA query_only=ON"}


class _AutomaticConnection:
    """Keep the caller's session stable while replacing an idle SQLite handle."""

    def __init__(self, db, controller, path, readonly, timeout):
        self._db = db
        self.controller = controller
        self.path = path
        self.readonly = readonly
        self.timeout = timeout
        self._settings = []

    @property
    def row_factory(self):
        return self._db.row_factory

    @row_factory.setter
    def row_factory(self, factory):
        self._db.row_factory = factory

    @property
    def in_transaction(self):
        return self._db is not None and self._db.in_transaction

    def close(self):
        if self._db is not None:
            self._db.close()
            self._db = None

    def rollback(self):
        if self._db is not None:
            self._db.rollback()

    def cursor(self):
        self._settings = None  # The caller can now own a live cursor.
        return self._db.cursor()

    def executemany(self, sql, parameters, /):
        self._settings = None
        return self._db.executemany(sql, parameters)

    def _reopen(self, identity, factory):
        # Never create a replacement database or switch project files during a wait.
        if not os.path.samestat(identity, self.path.stat()):
            raise sqlite3.OperationalError(f"{self.path.name} changed while locked. Review the project before Resume.")
        mode = "ro" if self.readonly else "rw"
        db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=self.timeout)
        try:
            if not os.path.samestat(identity, self.path.stat()):
                raise sqlite3.OperationalError(f"{self.path.name} changed during recovery. Review the project before Resume.")
            db.row_factory = factory
            for setting in self._settings:
                cursor = db.execute(setting)
                if setting == "PRAGMA journal_mode=WAL" and cursor.fetchone()[0].lower() != "wal":
                    raise sqlite3.OperationalError("Could not restore SQLite WAL mode.")
                cursor.close()
        except BaseException:
            db.close()
            raise
        self._db = db

    def execute(self, sql, parameters=(), /):
        try:
            result = self._db.execute(sql, parameters)
        except sqlite3.OperationalError as error:
            statement = sql.lstrip().upper()
            if (not busy(error) or self.in_transaction or not statement.startswith((
                    "BEGIN IMMEDIATE", "SELECT ", "PRAGMA ", "CREATE INDEX IF NOT EXISTS ",
                    "CREATE TABLE IF NOT EXISTS "))):
                raise
            label = "writer admission" if statement.startswith("BEGIN") else statement.split()[0]
            result = self._retry(sql, parameters, label)
        if self._settings is not None:
            if sql in _SETUP:
                self._settings.append(sql)
            elif result.description is not None or sql.startswith("PRAGMA "):
                # A SELECT may own a read transaction. Preserve it and unknown settings.
                self._settings = None
        return result

    def _retry(self, sql, parameters, label):
        blocked = LockWait(self.controller, self.path.name, label)
        renew = self._settings is not None
        identity = self.path.stat() if renew else None
        factory = self.row_factory
        while True:
            blocked.retry(self.close if renew else None)
            try:
                if self._db is None:
                    self._reopen(identity, factory)
                result = self._db.execute(sql, parameters)
            except sqlite3.OperationalError as error:
                if not busy(error) or self.in_transaction:
                    raise
            else:
                blocked.recovered()
                return result

    def commit(self):
        blocked = None
        while True:
            try:
                self._db.commit()
            except sqlite3.OperationalError as error:
                # SQLITE_BUSY at COMMIT leaves this exact transaction open.
                if not busy(error) or not self.in_transaction:
                    raise
                if blocked is None:
                    blocked = LockWait(self.controller, self.path.name, "commit")
                blocked.retry()
            else:
                if blocked:
                    blocked.recovered()
                return


def connect(path: Path, *, readonly=False, timeout=30):
    target = path.resolve().as_uri() + "?mode=ro" if readonly else path
    controller = database_reconnect()
    if controller is None:
        return sqlite3.connect(target, uri=readonly, timeout=timeout)
    timeout = min(timeout, BUSY_SECONDS)
    db = sqlite3.connect(target, uri=readonly, timeout=timeout)
    return _AutomaticConnection(db, controller, path, readonly, timeout)
