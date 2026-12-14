from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock


MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_migration_lock = Lock()


class Database:
    """One connection per transaction, with numbered SQL migrations."""

    def __init__(self, path: str | Path, *, timeout_seconds: float = 10.0) -> None:
        self.path = Path(path)
        self.timeout_seconds = timeout_seconds

    def initialize(self) -> None:
        scripts = sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))
        versions = [int(script.name[:3]) for script in scripts]
        if not versions or versions != list(range(1, len(scripts) + 1)):
            raise RuntimeError("Missing or duplicate SQL migration")

        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The single-process server can open the same project from several threads.
        with _migration_lock, closing(self._connect(create=True)) as connection:
            current = connection.execute("PRAGMA user_version").fetchone()[0]
            if current > len(scripts):
                raise RuntimeError(f"Unsupported newer database version {current}")
            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode.lower() != "wal":
                raise RuntimeError("SQLite WAL mode unavailable")
            for version, script in enumerate(scripts[current:], start=current + 1):
                sql = script.read_text(encoding="utf-8")
                # executescript must include BEGIN. The connection context rolls back
                # both DDL and user_version if any statement fails.
                with connection:
                    connection.executescript(
                        f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;"
                    )

    def _connect(self, *, create: bool = False) -> sqlite3.Connection:
        # Never silently recreate a database removed after opening the project.
        mode = "rwc" if create else "rw"
        uri = f"{self.path.absolute().as_uri()}?mode={mode}"
        connection = sqlite3.connect(uri, uri=True, timeout=self.timeout_seconds)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as connection, connection:
            yield connection

    def journal_mode(self) -> str:
        with self.connection() as connection:
            return str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
