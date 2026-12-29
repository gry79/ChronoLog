"""Scheduled backups: cron settings, files, retention, and admin access."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from app.db.connection import Database
from app.db.migrations import MIGRATIONS, run_migrations
from app.security import hash_password
from app.services.backup_service import (
    BackupError,
    BackupService,
    cron_matches,
    next_run_at,
    normalize_cron,
    parse_retain,
    scheduler_running,
    start_scheduler,
    stop_scheduler,
)
from tests.support import ChronoTest


class CronPatternTests(ChronoTest):
    def test_valid_and_invalid_patterns(self) -> None:
        self.assertEqual(normalize_cron("  0  2 * * * "), "0 2 * * *")
        self.assertEqual(normalize_cron(""), "")
        self.assertEqual(normalize_cron("   "), "")
        for bad in ("99 2 * * *", "0 2 * *", "0 0 2 * * *", "every day", "* * * * * *"):
            with self.assertRaises(BackupError):
                normalize_cron(bad)

    def test_retain_bounds_and_default(self) -> None:
        self.assertEqual(parse_retain("3"), 3)
        self.assertEqual(parse_retain(1), 1)
        self.assertEqual(parse_retain("100"), 100)
        for bad in ("0", "101", "drei", ""):
            with self.assertRaises(BackupError):
                parse_retain(bad)

    def test_next_run_uses_the_given_clock(self) -> None:
        now = datetime(2026, 12, 29, 1, 15, 0)
        self.assertEqual(next_run_at("0 2 * * *", now), datetime(2026, 12, 29, 2, 0))
        due = datetime(2026, 12, 29, 2, 0, 30)
        self.assertEqual(next_run_at("0 2 * * *", due), datetime(2026, 12, 29, 2, 0))
        self.assertEqual(
            next_run_at("0 2 * * *", due, last_run_at=datetime(2026, 12, 29, 2, 0, 5)),
            datetime(2026, 12, 30, 2, 0),
        )
        self.assertIsNone(next_run_at("", now))
        self.assertTrue(cron_matches("0 2 * * *", datetime(2026, 12, 29, 2, 0, 44)))
        self.assertFalse(cron_matches("0 2 * * *", datetime(2026, 12, 29, 2, 1, 0)))


class ScheduledBackupTests(ChronoTest):
    def setUp(self) -> None:
        super().setUp()
        self.register()
        self.service = self.app.config["BACKUP"]

    def test_defaults_are_disabled_and_keep_three(self) -> None:
        loaded = self.service.load()
        self.assertEqual(loaded["cron"], "")
        self.assertEqual(loaded["retain"], 3)

    def test_settings_survive_the_migration(self) -> None:
        with TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "chronolog.db")
            db.connect()
            self.addCleanup(db.close)
            for version, description, statements in MIGRATIONS:
                if version >= 6:
                    break
                for sql in statements:
                    db.execute(sql)
                db.execute(
                    "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                    [version, description],
                )
            run_migrations(db)
            row = db.fetchone("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
            self.assertEqual(int(row[0]), 6)
            service = BackupService(db)
            self.assertEqual(service.load()["retain"], 3)
            service.save("15 4 * * 1", 5)
            again = BackupService(db).load()
            self.assertEqual(again["cron"], "15 4 * * 1")
            self.assertEqual(again["retain"], 5)

    def test_tick_writes_a_valid_database_once_per_minute(self) -> None:
        self.service.save("15 3 * * *", 3)
        early = datetime(2026, 12, 29, 3, 14, 10)
        self.assertFalse(self.service.tick(early))
        self.assertEqual(self.service.list_files(), [])

        due = datetime(2026, 12, 29, 3, 15, 20)
        self.assertTrue(self.service.tick(due))
        files = self.service.list_files()
        self.assertEqual(len(files), 1)
        path = self.db.db_path.parent / files[0]["name"]
        self.assertRegex(path.name, r"^chronolog-auto-\d{8}-\d{6}(?:-\d{6})?\.duckdb$")
        con = duckdb.connect(str(path), read_only=True)
        try:
            self.assertEqual(
                con.execute("SELECT username FROM users WHERE id = 1").fetchone()[0],
                "ada",
            )
            version = con.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()[0]
            self.assertEqual(int(version), 6)
        finally:
            con.close()

        self.assertFalse(self.service.tick(due))
        self.assertEqual(len(self.service.list_files()), 1)
        loaded = self.service.load()
        self.assertTrue(loaded["last_ok"])
        self.assertEqual(loaded["last_file"], files[0]["name"])
        self.assertGreater(loaded["last_bytes"], 0)

    def test_missed_minutes_are_not_replayed(self) -> None:
        self.service.save("0 2 * * *", 3)
        self.assertFalse(self.service.tick(datetime(2026, 12, 29, 1, 59, 0)))
        self.assertFalse(self.service.tick(datetime(2026, 12, 29, 3, 0, 0)))
        self.assertEqual(self.service.list_files(), [])

    def test_retention_keeps_newest_and_leaves_other_files(self) -> None:
        folder = self.db.db_path.parent
        live = self.db.db_path
        wal = Path(str(live) + ".wal")
        wal.write_bytes(b"wal")
        pre = folder / f"{live.name}.pre-restore-20260101-010101.duckdb"
        pre.write_bytes(b"pre")
        names = [
            "chronolog-auto-20260101-010101.duckdb",
            "chronolog-auto-20260102-010101.duckdb",
            "chronolog-auto-20260103-010101.duckdb",
            "chronolog-auto-20260104-010101.duckdb",
            "chronolog-auto-20260105-010101.duckdb",
        ]
        for name in names:
            (folder / name).write_bytes(b"old")
        removed = self.service.prune(3)
        self.assertEqual(
            removed,
            [
                "chronolog-auto-20260101-010101.duckdb",
                "chronolog-auto-20260102-010101.duckdb",
            ],
        )
        kept = sorted(item["name"] for item in self.service.list_files())
        self.assertEqual(kept, names[2:])
        self.assertTrue(live.is_file())
        self.assertEqual(wal.read_bytes(), b"wal")
        self.assertEqual(pre.read_bytes(), b"pre")

    def test_scheduler_starts_once_and_stops(self) -> None:
        self.addCleanup(stop_scheduler)
        start_scheduler(self.service)
        start_scheduler(self.service)
        self.assertTrue(scheduler_running())
        stop_scheduler()
        self.assertFalse(scheduler_running())

    def test_create_app_does_not_start_the_scheduler(self) -> None:
        self.assertFalse(scheduler_running())


class CronBackupAccessTests(ChronoTest):
    def setUp(self) -> None:
        super().setUp()
        self.register()

    def test_page_shows_the_schedule_card(self) -> None:
        page = self.client.get("/admin/backup")
        text = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Automatische Backups", text)
        self.assertIn('name="cron_pattern"', text)
        self.assertIn('name="retain_count"', text)
        self.assertIn("Jetzt Backup erstellen", text)
        self.assertEqual(page.headers.get("Cache-Control"), "no-store")

    def test_invalid_pattern_is_rejected(self) -> None:
        response = self.client.post(
            "/admin/backup/schedule",
            data={
                "csrf_token": self.csrf("/admin/backup"),
                "cron_pattern": "99 2 * * *",
                "retain_count": "3",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Ungültiges Cron-Pattern.", response.get_data(as_text=True))
        self.assertEqual(self.app.config["BACKUP"].load()["cron"], "")

    def test_save_manual_run_and_download(self) -> None:
        saved = self.client.post(
            "/admin/backup/schedule",
            data={
                "csrf_token": self.csrf("/admin/backup"),
                "cron_pattern": "0 2 * * *",
                "retain_count": "2",
            },
        )
        self.assertEqual(saved.status_code, 302)
        loaded = self.app.config["BACKUP"].load()
        self.assertEqual(loaded["cron"], "0 2 * * *")
        self.assertEqual(loaded["retain"], 2)

        created = self.client.post(
            "/admin/backup/run",
            data={"csrf_token": self.csrf("/admin/backup")},
        )
        self.assertEqual(created.status_code, 302)
        files = self.app.config["BACKUP"].list_files()
        self.assertEqual(len(files), 1)
        downloaded = self.client.post(
            "/admin/backup/auto-download",
            data={
                "csrf_token": self.csrf("/admin/backup"),
                "filename": files[0]["name"],
            },
        )
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.headers.get("Cache-Control"), "no-store")
        self.assertTrue(downloaded.data.startswith(b"DUCK") or len(downloaded.data) > 100)

        traversal = self.client.post(
            "/admin/backup/auto-download",
            data={
                "csrf_token": self.csrf("/admin/backup"),
                "filename": "../chronolog.db",
            },
        )
        self.assertEqual(traversal.status_code, 404)

    def test_mutations_require_csrf(self) -> None:
        for path in (
            "/admin/backup/schedule",
            "/admin/backup/run",
            "/admin/backup/auto-download",
        ):
            self.assertEqual(self.client.get(path).status_code, 405)
            missing = self.client.post(path, data={})
            self.assertEqual(missing.status_code, 400)

    def test_non_admin_and_impersonation_are_denied(self) -> None:
        bob = self.app.config["USERS"].create(
            "bob",
            "Bob",
            "Builder",
            "bob@example.com",
            hash_password("secret1"),
        )
        other = self.app.test_client()
        other.environ_base["HTTP_ACCEPT_LANGUAGE"] = "de"
        other.post("/login", data={"username": "bob", "password": "secret1"})
        with self.assertLogs("chronolog", level="WARNING") as captured:
            denied = other.post(
                "/admin/backup/schedule",
                data={"cron_pattern": "0 2 * * *", "retain_count": "3"},
            )
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(any("Denied admin access" in line for line in captured.output))

        started = self.client.post(
            f"/admin/users/{bob.id}/impersonate",
            data={"csrf_token": self.csrf("/admin/users")},
        )
        self.assertEqual(started.status_code, 302)
        blocked = self.client.post(
            "/admin/backup/run",
            data={"csrf_token": "unused"},
        )
        self.assertEqual(blocked.status_code, 403)
