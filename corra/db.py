"""Database access.

One SQLite connection per request (or per thread), with:
  * foreign keys on, WAL mode (readers don't block the writer)
  * a busy timeout, so concurrent writers wait instead of crashing
  * ``write_transaction()``: BEGIN IMMEDIATE takes the write lock up front, so two money
    movements can never interleave. That's what makes double-spending impossible.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from flask import current_app, g

SCHEMA = Path(__file__).with_name("schema.sql")


class Database:
    """A small wrapper around one SQLite file."""

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        if self.path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    SCHEMA_VERSION = 3

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            has_tables = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'users'").fetchone()
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if has_tables and version < self.SCHEMA_VERSION:
                raise RuntimeError(
                    f"The database at {self.path} uses an older Corra schema (v{version}). "
                    "It's demo data, so delete that file and run `flask --app corra seed` to recreate it.")
            conn.executescript(SCHEMA.read_text(encoding="utf-8"))
        finally:
            conn.close()

    @staticmethod
    @contextmanager
    def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        """All-or-nothing block that holds the write lock. Rolls back on any error."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")


def get_db() -> sqlite3.Connection:
    """The connection for the current request, opened on first use and closed afterwards."""
    if "db" not in g:
        g.db = current_app.extensions["corra_db"].connect()
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()
