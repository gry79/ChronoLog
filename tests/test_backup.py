"""Admin download of a consistent DuckDB backup."""

from __future__ import annotations

import re
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

import duckdb

from app.security import hash_password
from tests.support import ChronoTest


class BackupDownloadTests(ChronoTest):
    def setUp(self) -> None:
        super().setUp()
        self.register()
        self.user = self.app.config["USERS"].get_by_id(1)
        chronos = self.app.config["CHRONOS_REPO"].create("Standard", 8.0)
        self.app.config["USERS"].update_profile(
            self.user.id,
            self.user.username,
            self.user.first_name,
            self.user.last_name,
            chronos_id=chronos.id,
        )
        today = date.today()
        self.db.execute(
            """
            INSERT INTO time_entries
                (id, user_id, entry_date, time_from, time_to, description, sort_order)
            VALUES (1, ?, ?, '08:00', '09:00', 'backup-entry', 0)
            """,
            [self.user.id, today],
        )
        self.db.execute(
            """
            INSERT INTO absences (id, user_id, date_from, date_to, hours, description)
            VALUES (1, ?, ?, ?, 2, 'backup-absence')
            """,
            [self.user.id, today, today],
        )

    def _download(self, client=None):
        client = client or self.client
        token = self.csrf("/admin/backup") if client is self.client else None
        if token is None:
            page = client.get("/time").get_data(as_text=True)
            match = re.search(r'name="csrf_token" value="([^"]+)"', page)
            token = match.group(1) if match else ""
        return client.post("/admin/backup/download", data={"csrf_token": token})

    def test_admin_downloads_a_consistent_database(self) -> None:
        created: list[Path] = []
        real_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            created.append(Path(path))
            return path

        with patch("app.db.connection.tempfile.mkdtemp", side_effect=tracking_mkdtemp):
            response = self._download()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "application/octet-stream")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        disposition = response.headers["Content-Disposition"]
        self.assertRegex(
            disposition,
            r'^attachment; filename="chronolog-backup-\d{8}-\d{6}\.duckdb"$',
        )
        self.assertTrue(created)
        self.assertFalse(created[0].exists())

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "opened-backup.duckdb"
            path.write_bytes(response.data)
            self.assertFalse(Path(str(path) + ".wal").exists())
            con = duckdb.connect(str(path))
            try:
                tables = {
                    row[0]
                    for row in con.execute(
                        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
                    ).fetchall()
                }
                for name in (
                    "users",
                    "sessions",
                    "time_entries",
                    "absences",
                    "schema_migrations",
                    "chronos",
                ):
                    self.assertIn(name, tables)
                self.assertEqual(
                    con.execute("SELECT username FROM users WHERE id = 1").fetchone()[0],
                    "ada",
                )
                self.assertEqual(
                    con.execute(
                        "SELECT description FROM time_entries WHERE description = 'backup-entry'"
                    ).fetchone()[0],
                    "backup-entry",
                )
                self.assertEqual(
                    con.execute(
                        "SELECT description FROM absences WHERE description = 'backup-absence'"
                    ).fetchone()[0],
                    "backup-absence",
                )
                version = con.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
                ).fetchone()[0]
                self.assertEqual(int(version), 5)
                self.assertEqual(
                    con.execute("SELECT nextval('users_id_seq')").fetchone()[0],
                    2,
                )
            finally:
                con.close()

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
            denied = other.get("/admin/backup")
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(any("Denied admin access" in line for line in captured.output))

        token = self.csrf("/admin/users")
        started = self.client.post(
            f"/admin/users/{bob.id}/impersonate",
            data={"csrf_token": token},
        )
        self.assertEqual(started.status_code, 302)
        blocked = self.client.get("/admin/backup")
        self.assertEqual(blocked.status_code, 403)

    def test_download_requires_post_and_csrf(self) -> None:
        self.assertEqual(self.client.get("/admin/backup/download").status_code, 405)
        missing = self.client.post("/admin/backup/download", data={})
        self.assertEqual(missing.status_code, 400)
        page = self.client.get("/admin/backup")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Backup herunterladen", page.get_data(as_text=True))
