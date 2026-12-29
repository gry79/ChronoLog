"""Scheduled DuckDB backups stored next to the live database."""

from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from croniter import croniter

from app.db.connection import Database
from app.logger import log
from app.services.time_utils import now_local

AUTO_NAME = re.compile(r"^chronolog-auto-\d{8}-\d{6}(?:-\d{6})?\.duckdb$")
DEFAULT_RETAIN = 3
MIN_RETAIN = 1
MAX_RETAIN = 100
MAX_CRON_LEN = 120

_KEY_CRON = "cron_pattern"
_KEY_RETAIN = "retain_count"
_KEY_LAST_AT = "last_run_at"
_KEY_LAST_OK = "last_run_ok"
_KEY_LAST_FILE = "last_run_file"
_KEY_LAST_BYTES = "last_run_bytes"
_KEY_LAST_ERROR = "last_run_error"


class BackupError(Exception):
    """A backup setting the admin can correct."""


def normalize_cron(raw: str) -> str:
    """Return a 5-field cron pattern, or empty when scheduling is off."""
    text = " ".join(str(raw or "").split())
    if text == "":
        return ""
    if len(text) > MAX_CRON_LEN or len(text.split(" ")) != 5 or not croniter.is_valid(text):
        raise BackupError("Ungültiges Cron-Pattern.")
    return text


def parse_retain(raw: object) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise BackupError("Die Anzahl muss zwischen 1 und 100 liegen.") from exc
    if value < MIN_RETAIN or value > MAX_RETAIN:
        raise BackupError("Die Anzahl muss zwischen 1 und 100 liegen.")
    return value


def cron_matches(pattern: str, when: datetime) -> bool:
    minute = when.replace(second=0, microsecond=0)
    return bool(croniter.match(pattern, minute))


def next_run_at(pattern: str, now: datetime, last_run_at: Optional[datetime] = None) -> Optional[datetime]:
    """Next scheduled minute in server local time, or None when disabled."""
    if not pattern:
        return None
    minute = now.replace(second=0, microsecond=0)
    already = (
        last_run_at is not None
        and last_run_at.replace(second=0, microsecond=0) == minute
    )
    if cron_matches(pattern, minute) and not already:
        return minute
    return croniter(pattern, minute).get_next(datetime)


def server_timezone_label() -> str:
    local = datetime.now().astimezone()
    name = local.tzname() or time.tzname[0] or ""
    offset = local.strftime("%z")
    if len(offset) != 5:
        return name or "local"
    stamp = f"UTC{offset[:3]}:{offset[3:]}"
    if name and not name.upper().startswith("UTC") and name != stamp:
        return f"{name}, {stamp}"
    return stamp


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


class BackupService:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._run_lock = threading.Lock()
        self._minute_lock = threading.Lock()
        self._seen_minute: Optional[datetime] = None

    @property
    def directory(self) -> Path:
        return self.db.db_path.parent

    def _get_map(self) -> dict[str, str]:
        rows = self.db.fetchall("SELECT key, value FROM backup_settings")
        return {str(key): str(value) for key, value in rows}

    def _put(self, key: str, value: str) -> None:
        existing = self.db.fetchone(
            "SELECT key FROM backup_settings WHERE key = ?", [key]
        )
        if existing:
            self.db.execute(
                "UPDATE backup_settings SET value = ? WHERE key = ?",
                [value, key],
            )
        else:
            self.db.execute(
                "INSERT INTO backup_settings (key, value) VALUES (?, ?)",
                [key, value],
            )

    def load(self) -> dict:
        data = self._get_map()
        cron = data.get(_KEY_CRON, "")
        try:
            cron = normalize_cron(cron)
        except BackupError:
            cron = ""
        try:
            retain = parse_retain(data.get(_KEY_RETAIN, str(DEFAULT_RETAIN)))
        except BackupError:
            retain = DEFAULT_RETAIN
        last_at = _parse_stamp(data.get(_KEY_LAST_AT, ""))
        last_ok = data.get(_KEY_LAST_OK)
        try:
            last_bytes = int(data.get(_KEY_LAST_BYTES, "") or 0)
        except ValueError:
            last_bytes = 0
        return {
            "cron": cron,
            "retain": retain,
            "last_at": last_at,
            "last_ok": None if last_ok is None else last_ok == "1",
            "last_file": data.get(_KEY_LAST_FILE, ""),
            "last_bytes": last_bytes,
            "last_size_label": format_size(last_bytes) if last_bytes else "",
            "last_error": data.get(_KEY_LAST_ERROR, ""),
        }

    def save(self, cron_raw: str, retain_raw: object) -> dict:
        cron = normalize_cron(cron_raw)
        retain = parse_retain(retain_raw)
        self._put(_KEY_CRON, cron)
        self._put(_KEY_RETAIN, str(retain))
        return self.load()

    def list_files(self) -> list[dict]:
        items = []
        if not self.directory.is_dir():
            return items
        for path in self.directory.iterdir():
            if not path.is_file() or not AUTO_NAME.match(path.name):
                continue
            stat = path.stat()
            items.append(
                {
                    "name": path.name,
                    "size": stat.st_size,
                    "size_label": format_size(stat.st_size),
                    "mtime": datetime.fromtimestamp(stat.st_mtime),
                }
            )
        items.sort(key=lambda item: item["name"], reverse=True)
        return items

    def resolve_file(self, name: str) -> Optional[Path]:
        if not AUTO_NAME.match(name or ""):
            return None
        path = self.directory / name
        if not path.is_file():
            return None
        return path

    def prune(self, retain: int) -> list[str]:
        files = sorted(
            path
            for path in self.directory.iterdir()
            if path.is_file() and AUTO_NAME.match(path.name)
        )
        removed = []
        extra = files[:-retain] if retain < len(files) else []
        for old in extra:
            old.unlink()
            removed.append(old.name)
            log.info("Removed old automatic backup file=%s", old.name)
        return removed

    def run_backup(self, trigger: str, admin_id=None, admin_name=None, ip=None) -> Path:
        with self._run_lock:
            started = time.monotonic()
            stamp = now_local()
            name = self._unique_name(stamp)
            final = self.directory / name
            tmp = self.directory / f".{name}.tmp"
            try:
                if tmp.exists():
                    tmp.unlink()
                self.db.backup_to(tmp)
                wal = Path(str(tmp) + ".wal")
                if wal.exists():
                    wal.unlink()
                os.replace(tmp, final)
                size = final.stat().st_size
                removed = self.prune(self.load()["retain"])
                self._record(True, stamp, name, size, "")
                log.info(
                    "Automatic backup finished trigger=%s admin_id=%s admin=%s ip=%s file=%s bytes=%s seconds=%.3f removed=%s",
                    trigger,
                    admin_id if admin_id is not None else "-",
                    admin_name or "-",
                    ip or "-",
                    name,
                    size,
                    time.monotonic() - started,
                    ",".join(removed) if removed else "-",
                )
                return final
            except Exception as exc:
                self._record(False, stamp, "", 0, str(exc)[:300])
                log.exception(
                    "Automatic backup failed trigger=%s admin_id=%s admin=%s ip=%s seconds=%.3f",
                    trigger,
                    admin_id if admin_id is not None else "-",
                    admin_name or "-",
                    ip or "-",
                    time.monotonic() - started,
                )
                raise
            finally:
                if tmp.exists():
                    tmp.unlink()
                leftover = Path(str(tmp) + ".wal")
                if leftover.exists():
                    leftover.unlink()

    def tick(self, now: Optional[datetime] = None) -> bool:
        """Run at most once for the current minute. Missed minutes are not replayed."""
        now = now or now_local()
        minute = now.replace(second=0, microsecond=0)
        with self._minute_lock:
            if self._seen_minute == minute:
                return False
            self._seen_minute = minute
        settings = self.load()
        pattern = settings["cron"]
        if not pattern or not cron_matches(pattern, minute):
            return False
        try:
            self.run_backup("schedule")
        except Exception:
            return False
        return True

    def snapshot(self, now: Optional[datetime] = None) -> dict:
        now = now or now_local()
        settings = self.load()
        nxt = next_run_at(settings["cron"], now, settings["last_at"])
        return {
            **settings,
            "next_run": nxt,
            "timezone": server_timezone_label(),
            "files": self.list_files(),
        }

    def _unique_name(self, stamp: datetime) -> str:
        name = stamp.strftime("chronolog-auto-%Y%m%d-%H%M%S.duckdb")
        if not (self.directory / name).exists():
            return name
        return stamp.strftime("chronolog-auto-%Y%m%d-%H%M%S-%f.duckdb")

    def _record(self, ok: bool, stamp: datetime, name: str, size: int, error: str) -> None:
        self._put(_KEY_LAST_AT, stamp.strftime("%Y-%m-%d %H:%M:%S"))
        self._put(_KEY_LAST_OK, "1" if ok else "0")
        self._put(_KEY_LAST_FILE, name)
        self._put(_KEY_LAST_BYTES, str(size))
        self._put(_KEY_LAST_ERROR, error)


def _parse_stamp(raw: str) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


_sched_lock = threading.Lock()
_sched_stop = threading.Event()
_sched_thread: Optional[threading.Thread] = None


def start_scheduler(service: BackupService) -> None:
    """Start the minute ticker once per process."""
    global _sched_thread
    with _sched_lock:
        if _sched_thread is not None and _sched_thread.is_alive():
            log.info("Backup scheduler already running")
            return
        _sched_stop.clear()
        _sched_thread = threading.Thread(
            target=_scheduler_loop,
            args=(service,),
            name="chronolog-backup",
            daemon=True,
        )
        _sched_thread.start()
    log.info("Backup scheduler started")


def stop_scheduler() -> None:
    global _sched_thread
    with _sched_lock:
        thread = _sched_thread
        _sched_stop.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=5)
    with _sched_lock:
        if _sched_thread is thread:
            _sched_thread = None
    log.info("Backup scheduler stopped")


def scheduler_running() -> bool:
    thread = _sched_thread
    return thread is not None and thread.is_alive()


def _scheduler_loop(service: BackupService) -> None:
    while not _sched_stop.is_set():
        try:
            service.tick()
        except Exception:
            log.exception("Backup scheduler tick failed")
        now = now_local()
        delay = 60 - now.second - (now.microsecond / 1_000_000)
        if delay < 0.2:
            delay = 0.2
        _sched_stop.wait(delay)
