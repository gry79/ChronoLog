"""Validate a DuckDB backup and keep it until the admin confirms the restore."""

from __future__ import annotations

import os
import secrets
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import duckdb

from app.db.connection import Database
from app.db.migrations import MIGRATIONS
from app.logger import log
from app.services.time_utils import now_local

RESTORE_MAX_BYTES = 100 * 1024 * 1024
STAGING_TTL = timedelta(minutes=10)
SUPPORTED_SCHEMA = max(version for version, _description, _sql in MIGRATIONS)

_CORE_TABLES = (
    "schema_migrations",
    "users",
    "sessions",
    "chronos",
    "chronos_special_days",
    "time_entries",
    "month_closures",
    "absences",
)


@dataclass
class StagedRestore:
    token: str
    path: Path
    directory: Path
    user_id: int
    session_id: str
    expires_at: datetime
    preview: dict


class RestoreError(Exception):
    """The uploaded file cannot be restored. The live database is unchanged."""


def _staging() -> dict[str, StagedRestore]:
    return _STORE


_STORE: dict[str, StagedRestore] = {}


def cleanup_expired() -> None:
    now = now_local()
    expired = [token for token, item in _STORE.items() if item.expires_at <= now]
    for token in expired:
        drop(token)


def drop(token: str) -> None:
    item = _STORE.pop(token, None)
    if item is not None:
        shutil.rmtree(item.directory, ignore_errors=True)


def drop_session(session_id: str) -> None:
    for token, item in list(_STORE.items()):
        if item.session_id == session_id:
            drop(token)


def get_for_session(token: str, user_id: int, session_id: str) -> Optional[StagedRestore]:
    cleanup_expired()
    item = _STORE.get(token)
    if item is None:
        return None
    if item.user_id != user_id or item.session_id != session_id:
        return None
    if item.expires_at <= now_local():
        drop(token)
        return None
    return item


def pending_for_session(user_id: int, session_id: str) -> Optional[StagedRestore]:
    cleanup_expired()
    for item in _STORE.values():
        if item.user_id == user_id and item.session_id == session_id:
            return item
    return None


def stage_upload(data: bytes, user_id: int, session_id: str, max_bytes: int) -> StagedRestore:
    cleanup_expired()
    if not data:
        raise RestoreError("Keine Datei hochgeladen.")
    if len(data) > max_bytes:
        raise RestoreError("Die Datei ist grösser als 100 MB.")
    drop_session(session_id)
    directory = Path(tempfile.mkdtemp(prefix="chronolog-restore-"))
    os.chmod(directory, 0o700)
    path = directory / "upload.duckdb"
    path.write_bytes(data)
    try:
        preview = validate_backup(path)
    except RestoreError:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(directory, ignore_errors=True)
        log.warning("Backup validation failed: %s", exc)
        raise RestoreError("Die Datei ist keine gültige DuckDB-Datenbank.") from exc
    token = secrets.token_urlsafe(32)
    item = StagedRestore(
        token=token,
        path=path,
        directory=directory,
        user_id=user_id,
        session_id=session_id,
        expires_at=now_local() + STAGING_TTL,
        preview=preview,
    )
    _STORE[token] = item
    return item


def validate_backup(path: Path) -> dict:
    if not path.is_file() or path.stat().st_size == 0:
        raise RestoreError("Die Datei ist keine gültige DuckDB-Datenbank.")
    try:
        con = duckdb.connect(str(path), read_only=True)
    except Exception as exc:
        raise RestoreError("Die Datei ist keine gültige DuckDB-Datenbank.") from exc
    try:
        tables = {
            row[0]
            for row in con.execute(
                "SELECT table_name FROM information_schema.tables"
            ).fetchall()
        }
        missing = [name for name in _CORE_TABLES if name not in tables]
        if missing:
            raise RestoreError("Die Datei enthält nicht alle ChronoLog-Tabellen.")
        row = con.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()
        if row is None or row[0] is None:
            raise RestoreError("Die Schema-Version fehlt.")
        version = int(row[0])
        if version < 1 or version > SUPPORTED_SCHEMA:
            raise RestoreError("Die Schema-Version wird von dieser Anwendung nicht unterstützt.")
        admins = con.execute(
            "SELECT COUNT(*) FROM users WHERE is_admin = TRUE"
        ).fetchone()
        if not admins or int(admins[0]) < 1:
            raise RestoreError("Das Backup enthält keinen Administrator.")
        users = int(con.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        entries = int(con.execute("SELECT COUNT(*) FROM time_entries").fetchone()[0])
        absences = int(con.execute("SELECT COUNT(*) FROM absences").fetchone()[0])
        span = con.execute(
            "SELECT MIN(entry_date), MAX(entry_date) FROM time_entries"
        ).fetchone()
        return {
            "schema_version": version,
            "users": users,
            "admins": int(admins[0]),
            "time_entries": entries,
            "absences": absences,
            "first_entry": span[0].isoformat() if span and span[0] else "",
            "last_entry": span[1].isoformat() if span and span[1] else "",
            "size": path.stat().st_size,
        }
    finally:
        con.close()


def apply_restore(db: Database, staged: Path, migrate) -> Path:
    return db.restore_from(staged, migrate)
