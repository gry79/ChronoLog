"""Thread-safe DuckDB connection wrapper."""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

import duckdb

from app.logger import log
from app.services.time_utils import now_local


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
            try:
                target = tmp / "chronolog-backup.duckdb"
                self._write_backup_unlocked(target)
                return target.read_bytes()
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

    def backup_to(self, target: Path) -> None:
        """Write a standalone copy to target while holding the write lock."""
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.unlink()
        with self._lock:
            self._write_backup_unlocked(target)

    def _write_backup_unlocked(self, target: Path) -> None:
        alias = "chronolog_backup"
        attached = False
        try:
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
            self.conn.execute(f"COPY FROM DATABASE {source} TO {_quote_ident(alias)}")
            self.conn.execute(f"CHECKPOINT {_quote_ident(alias)}")
            self.conn.execute(f"DETACH {_quote_ident(alias)}")
            attached = False
        finally:
            if attached:
                try:
                    self.conn.execute(f"DETACH {_quote_ident(alias)}")
                except Exception:
                    log.exception("Could not detach backup database")

    def restore_from(self, staged: Path, migrate) -> Path:
        """Replace the live database with a validated backup.

        A pre-restore copy is written first. If opening or migrating the new
        file fails, that copy is put back before the error is raised.
        """
        with self._lock:
            stamp = now_local().strftime("%Y%m%d-%H%M%S")
            pre = self.db_path.with_name(
                f"{self.db_path.name}.pre-restore-{stamp}.duckdb"
            )
            if pre.exists():
                stamp = now_local().strftime("%Y%m%d-%H%M%S-%f")
                pre = self.db_path.with_name(
                    f"{self.db_path.name}.pre-restore-{stamp}.duckdb"
                )
            self._write_backup_unlocked(pre)
            incoming = self.db_path.with_name(f".{self.db_path.name}.restore.tmp")
            if incoming.exists():
                incoming.unlink()
            shutil.copy2(staged, incoming)
            try:
                self.conn.execute("CHECKPOINT")
                self._close_unlocked()
                self._remove_wal()
                os.replace(incoming, self.db_path)
                self._conn = duckdb.connect(str(self.db_path))
                migrate(self)
                self.conn.execute("DELETE FROM sessions")
                self.conn.execute("DELETE FROM webauthn_challenges")
                self._prune_pre_restore()
                return pre
            except Exception:
                log.exception("Database restore failed; rolling back")
                self._rollback_restore(pre)
                raise
            finally:
                if incoming.exists():
                    incoming.unlink()

    def _rollback_restore(self, pre: Path) -> None:
        try:
            self._close_unlocked()
        except Exception:
            log.exception("Could not close database during restore rollback")
        self._remove_wal()
        rescue = self.db_path.with_name(f".{self.db_path.name}.rollback.tmp")
        shutil.copy2(pre, rescue)
        os.replace(rescue, self.db_path)
        self._conn = duckdb.connect(str(self.db_path))

    def _close_unlocked(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _remove_wal(self) -> None:
        wal = Path(str(self.db_path) + ".wal")
        if wal.exists():
            wal.unlink()

    def _prune_pre_restore(self) -> None:
        copies = sorted(
            self.db_path.parent.glob(f"{self.db_path.name}.pre-restore-*.duckdb"),
            key=lambda path: path.name,
        )
        for old in copies[:-3]:
            old.unlink()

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
