"""Thread-safe DuckDB connection wrapper."""

from __future__ import annotations

import shutil
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

import duckdb

from app.logger import log


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class Database:
    """Single-file DuckDB access with a write lock for web concurrency."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: Optional[duckdb.DuckDBPyConnection] = None

    def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not self.db_path.exists()
        self._conn = duckdb.connect(str(self.db_path))
        if is_new:
            log.info("Created new database at %s", self.db_path)
        else:
            log.info("Opened database at %s", self.db_path)

    def reconnect(self) -> None:
        """Close and reopen the connection (e.g. after a FatalException)."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
            self._conn = duckdb.connect(str(self.db_path))
            log.warning("Reconnected to database at %s", self.db_path)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
                log.info("Database connection closed")

    @property
    def conn(self) -> duckdb.DuckDBPyConnection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    def _is_fatal(self, exc: BaseException) -> bool:
        name = type(exc).__name__
        return name == "FatalException" or "FatalException" in name

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> duckdb.DuckDBPyConnection:
        with self._lock:
            try:
                if params is None:
                    return self.conn.execute(sql)
                return self.conn.execute(sql, list(params))
            except Exception as exc:
                if self._is_fatal(exc):
                    log.error("DuckDB fatal error on execute – reconnecting: %s", exc)
                    self.reconnect()
                raise

    def fetchall(self, sql: str, params: Sequence[Any] | None = None) -> list[tuple]:
        with self._lock:
            try:
                cur = self.conn.execute(sql) if params is None else self.conn.execute(sql, list(params))
                return cur.fetchall()
            except Exception as exc:
                if self._is_fatal(exc):
                    log.error("DuckDB fatal error on fetchall – reconnecting: %s", exc)
                    self.reconnect()
                raise

    def fetchone(self, sql: str, params: Sequence[Any] | None = None) -> Optional[tuple]:
        with self._lock:
            try:
                cur = self.conn.execute(sql) if params is None else self.conn.execute(sql, list(params))
                row = cur.fetchone()
                # DuckDB 2 keeps a result open until a fetch returns no rows.
                # Drain it so the next statement on this connection can run.
                self._drain_result(cur)
                return row
            except Exception as exc:
                if self._is_fatal(exc):
                    log.error("DuckDB fatal error on fetchone – reconnecting: %s", exc)
                    self.reconnect()
                raise

    @staticmethod
    def _drain_result(cur: Any) -> None:
        try:
            cur.fetchall()
        except Exception:
            pass

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Run a block as one transaction, holding the connection lock throughout.

        The lock must cover the whole transaction. Releasing it between
        statements lets another request run on the same connection and join
        the open transaction.
        """
        with self._lock:
            self.conn.execute("BEGIN TRANSACTION")
            try:
                yield
            except Exception:
                try:
                    self.conn.execute("ROLLBACK")
                except Exception:
                    try:
                        self.reconnect()
                    except Exception:
                        pass
                raise
            else:
                self.conn.execute("COMMIT")

    def executemany(self, sql: str, params_seq: Sequence[Sequence[Any]]) -> None:
        with self._lock:
            try:
                self.conn.executemany(sql, list(params_seq))
            except Exception as exc:
                if self._is_fatal(exc):
                    log.error("DuckDB fatal error on executemany – reconnecting: %s", exc)
                    self.reconnect()
                raise

    def backup_bytes(self) -> bytes:
        """Write a standalone copy of this database and return its bytes.

        The copy is made on the open connection while the write lock is held,
        so no other request can change the file in the middle of the copy.
        """
        with self._lock:
            tmp = Path(tempfile.mkdtemp(prefix="chronolog-backup-"))
            alias = "chronolog_backup"
            attached = False
            try:
                target = tmp / "chronolog-backup.duckdb"
                cur = self.conn.execute("SELECT current_database()")
                current = cur.fetchone()
                cur.fetchall()
                if not current or not current[0]:
                    raise RuntimeError("DuckDB did not report the current database name")
                source = _quote_ident(str(current[0]))
                self.conn.execute(
                    f"ATTACH {_quote_literal(str(target))} AS {_quote_ident(alias)}"
                )
                attached = True
                self.conn.execute(
                    f"COPY FROM DATABASE {source} TO {_quote_ident(alias)}"
                )
                self.conn.execute(f"CHECKPOINT {_quote_ident(alias)}")
                self.conn.execute(f"DETACH {_quote_ident(alias)}")
                attached = False
                return target.read_bytes()
            finally:
                if attached:
                    try:
                        self.conn.execute(f"DETACH {_quote_ident(alias)}")
                    except Exception:
                        log.exception("Could not detach backup database")
                shutil.rmtree(tmp, ignore_errors=True)

    def allocate_id(self, table: str, sequence: str) -> int:
        """
        Allocate a new integer primary key.

        DuckDB sequences can drift behind MAX(id) (e.g. after restores or
        failed writes). Always ensure the returned id is greater than MAX(id).
        """
        allowed = {
            "users": "users_id_seq",
            "chronos": "chronos_id_seq",
            "chronos_special_days": "chronos_special_days_id_seq",
            "time_entries": "time_entries_id_seq",
            "absences": "absences_id_seq",
        }
        if table not in allowed or allowed[table] != sequence:
            raise ValueError(f"Refusing allocate_id for unexpected table/sequence: {table}/{sequence}")

        with self._lock:
            max_row = self.fetchone(f"SELECT COALESCE(MAX(id), 0) FROM {table}")
            max_id = int(max_row[0]) if max_row else 0
            nid = int(self.fetchone(f"SELECT nextval('{sequence}')")[0])
            # Cap the catch-up loop (should be tiny; guards against runaway)
            for _ in range(max(max_id + 2, 8)):
                if nid > max_id:
                    return nid
                nid = int(self.fetchone(f"SELECT nextval('{sequence}')")[0])
            # Fallback if sequence is badly broken: use max+1 without sequence
            log.warning(
                "Sequence %s lagged behind %s (max_id=%s); using max_id+1=%s",
                sequence,
                table,
                max_id,
                max_id + 1,
            )
            return max_id + 1
