"""Two-step admin restore of a DuckDB backup."""

from __future__ import annotations

import io
import re
from datetime import date
from pathlib import Path

import duckdb

from app.db.connection import Database
from app.db.migrations import MIGRATIONS, run_migrations
from app.security import hash_password
from app.services import restore_service
from tests.support import ChronoTest


class RestoreTests(ChronoTest):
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
            VALUES (1, ?, ?, '08:00', '09:00', 'im-backup', 0)
            """,
            [self.user.id, today],
        )
        self.backup = self._download_backup()

    def _download_backup(self) -> bytes:
        token = self.csrf("/admin/backup")
        response = self.client.post("/admin/backup/download", data={"csrf_token": token})
        self.assertEqual(response.status_code, 200)
        return response.data

    def _upload(self, payload: bytes, name: str = "backup.duckdb"):
        token = self.csrf("/admin/backup")
        return self.client.post(
            "/admin/backup/upload",
            data={
                "csrf_token": token,
                "backup": (io.BytesIO(payload), name),
            },
            content_type="multipart/form-data",
        )

    def _token_from(self, html: str) -> str:
        match = re.search(r'name="staging_token" value="([^"]+)"', html)
        self.assertIsNotNone(match, html[:500])
        return match.group(1)

    def _step_up(self, staging_token: str):
        token = self.csrf("/admin/backup")
        return self.client.post(
            "/admin/backup/step-up",
            data={
                "csrf_token": token,
                "staging_token": staging_token,
                "password": "secret1",
            },
        )

    def test_restore_replaces_the_database_and_ends_sessions(self) -> None:
        self.db.execute(
            "UPDATE time_entries SET description = 'nach-dem-backup' WHERE id = 1"
        )
        uploaded = self._upload(self.backup)
        html = uploaded.get_data(as_text=True)
        self.assertEqual(uploaded.status_code, 200)
        self.assertIn("Schema-Version", html)
        staging = self._token_from(html)

        blocked = self.client.post(
            "/admin/backup/restore",
            data={
                "csrf_token": self.csrf("/admin/backup"),
                "staging_token": staging,
                "confirm_restore": "yes",
            },
        )
        self.assertEqual(blocked.status_code, 403)

        stepped = self._step_up(staging)
        self.assertEqual(stepped.status_code, 200)
        self.assertIn("Wiederherstellen", stepped.get_data(as_text=True))

        restored = self.client.post(
            "/admin/backup/restore",
            data={
                "csrf_token": self.csrf("/admin/backup"),
                "staging_token": staging,
                "confirm_restore": "yes",
            },
        )
        self.assertEqual(restored.status_code, 302)
        self.assertIn("/login", restored.headers["Location"])
        login = self.client.get("/login")
        self.assertIn(
            "Backup wurde wiederhergestellt. Bitte melden Sie sich erneut an.",
            login.get_data(as_text=True),
        )
        row = self.db.fetchone("SELECT description FROM time_entries WHERE id = 1")
        self.assertEqual(row[0], "im-backup")
        sessions = self.db.fetchone("SELECT COUNT(*) FROM sessions")
        self.assertEqual(int(sessions[0]), 0)
        copies = list(self.db.db_path.parent.glob("chronolog.db.pre-restore-*.duckdb"))
        self.assertEqual(len(copies), 1)
        self.assertEqual(self.client.get("/time").status_code, 302)

    def test_only_the_three_newest_pre_restore_backups_remain(self) -> None:
        for _ in range(4):
            uploaded = self._upload(self.backup)
            staging = self._token_from(uploaded.get_data(as_text=True))
            self._step_up(staging)
            restored = self.client.post(
                "/admin/backup/restore",
                data={
                    "csrf_token": self.csrf("/admin/backup"),
                    "staging_token": staging,
                    "confirm_restore": "yes",
                },
            )
            # After the first restore the session is gone, so log in again.
            if restored.status_code != 302 or "/login" not in restored.headers.get("Location", ""):
                self.fail(restored.status_code)
            self.client.post("/login", data={"username": "ada", "password": "secret1"})
        copies = list(self.db.db_path.parent.glob("chronolog.db.pre-restore-*.duckdb"))
        self.assertLessEqual(len(copies), 3)
        self.assertGreaterEqual(len(copies), 1)

    def test_invalid_uploads_are_rejected_without_changing_the_database(self) -> None:
        before = self.db.fetchone("SELECT description FROM time_entries WHERE id = 1")[0]
        cases = {
            "empty": b"",
            "text": b"not a database",
        }
        for payload in cases.values():
            response = self._upload(payload)
            self.assertEqual(response.status_code, 302)
        self.assertEqual(
            self.db.fetchone("SELECT description FROM time_entries WHERE id = 1")[0],
            before,
        )

        self.app.config["RESTORE_MAX_BYTES"] = 16
        too_big = self._upload(self.backup)
        self.assertEqual(too_big.status_code, 302)
        self.app.config["RESTORE_MAX_BYTES"] = restore_service.RESTORE_MAX_BYTES

        foreign = self._duckdb_bytes(admin=True, chronolog=False)
        rejected = self._upload(foreign)
        self.assertEqual(rejected.status_code, 302)
        page = self.client.get("/admin/backup").get_data(as_text=True)
        self.assertIn("ChronoLog-Tabellen", page)

        no_admin = self._duckdb_bytes(admin=False, chronolog=True)
        rejected = self._upload(no_admin)
        self.assertEqual(rejected.status_code, 302)
        page = self.client.get("/admin/backup").get_data(as_text=True)
        self.assertIn("keinen Administrator", page)

        newer = self._with_schema_version(self.backup, 99)
        rejected = self._upload(newer)
        self.assertEqual(rejected.status_code, 302)
        page = self.client.get("/admin/backup").get_data(as_text=True)
        self.assertIn("nicht unterstützt", page)

    def test_older_backup_is_migrated_after_restore(self) -> None:
        older = self._schema_backup(4)
        uploaded = self._upload(older)
        html = uploaded.get_data(as_text=True)
        self.assertIn("Schema-Version", html)
        self.assertIn("Schema-Version: 4", html)
        staging = self._token_from(html)
        self._step_up(staging)
        restored = self.client.post(
            "/admin/backup/restore",
            data={
                "csrf_token": self.csrf("/admin/backup"),
                "staging_token": staging,
                "confirm_restore": "yes",
            },
        )
        self.assertEqual(restored.status_code, 302)
        version = self.db.fetchone("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
        self.assertEqual(int(version[0]), 5)
        user = self.db.fetchone("SELECT username FROM users WHERE username = 'ada'")
        self.assertEqual(user[0], "ada")

    def test_failed_migration_rolls_back_to_the_previous_database(self) -> None:
        self.db.execute(
            "UPDATE time_entries SET description = 'bleibt' WHERE id = 1"
        )
        uploaded = self._upload(self.backup)
        staging = self._token_from(uploaded.get_data(as_text=True))
        self._step_up(staging)

        def boom(_db):
            raise RuntimeError("migration failed")

        original = restore_service.apply_restore

        def wrapped(db, staged, migrate):
            return original(db, staged, boom)

        restore_service.apply_restore = wrapped
        try:
            failed = self.client.post(
                "/admin/backup/restore",
                data={
                    "csrf_token": self.csrf("/admin/backup"),
                    "staging_token": staging,
                    "confirm_restore": "yes",
                },
                follow_redirects=True,
            )
        finally:
            restore_service.apply_restore = original
        self.assertIn("bisherige Stand", failed.get_data(as_text=True))
        row = self.db.fetchone("SELECT description FROM time_entries WHERE id = 1")
        self.assertEqual(row[0], "bleibt")
        self.assertEqual(self.client.get("/time").status_code, 200)

    def test_restore_security_checks(self) -> None:
        bob = self.app.config["USERS"].create(
            "bob", "Bob", "Builder", "bob@example.com", hash_password("secret1")
        )
        other = self.app.test_client()
        other.environ_base["HTTP_ACCEPT_LANGUAGE"] = "de"
        other.post("/login", data={"username": "bob", "password": "secret1"})
        with self.assertLogs("chronolog", level="WARNING") as captured:
            denied = other.post("/admin/backup/upload", data={})
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(any("Denied admin access" in line for line in captured.output))

        self.assertEqual(self.client.post("/admin/backup/upload", data={}).status_code, 400)

        uploaded = self._upload(self.backup)
        staging = self._token_from(uploaded.get_data(as_text=True))
        self._step_up(staging)
        missing_box = self.client.post(
            "/admin/backup/restore",
            data={
                "csrf_token": self.csrf("/admin/backup"),
                "staging_token": staging,
            },
        )
        self.assertEqual(missing_box.status_code, 400)
        foreign = self.client.post(
            "/admin/backup/restore",
            data={
                "csrf_token": self.csrf("/admin/backup"),
                "staging_token": "not-the-token",
                "confirm_restore": "yes",
            },
        )
        self.assertEqual(foreign.status_code, 400)

        item = restore_service.get_for_session(staging, self.user.id, self._session_cookie())
        self.assertIsNotNone(item)
        item.expires_at = item.expires_at.replace(year=2000)
        expired = self.client.post(
            "/admin/backup/restore",
            data={
                "csrf_token": self.csrf("/admin/backup"),
                "staging_token": staging,
                "confirm_restore": "yes",
            },
        )
        self.assertEqual(expired.status_code, 400)

        token = self.csrf("/admin/users")
        started = self.client.post(
            f"/admin/users/{bob.id}/impersonate",
            data={"csrf_token": token},
        )
        self.assertEqual(started.status_code, 302)
        self.assertEqual(self.client.get("/admin/backup").status_code, 403)

    def _session_cookie(self) -> str:
        cookie = self.client.get_cookie("chronolog_session")
        assert cookie is not None
        return cookie.value

    def _duckdb_bytes(self, *, admin: bool, chronolog: bool) -> bytes:
        path = Path(self._tmp.name) / f"probe-{admin}-{chronolog}.duckdb"
        con = duckdb.connect(str(path))
        try:
            if chronolog:
                con.execute(
                    """
                    CREATE TABLE schema_migrations (version INTEGER, description VARCHAR, applied_at TIMESTAMP)
                    """
                )
                con.execute("INSERT INTO schema_migrations VALUES (5, 'x', current_timestamp)")
                con.execute(
                    "CREATE TABLE users (id INTEGER, username VARCHAR, is_admin BOOLEAN)"
                )
                con.execute(
                    "INSERT INTO users VALUES (1, 'ada', ?)",
                    [admin],
                )
                for name in (
                    "sessions",
                    "chronos",
                    "chronos_special_days",
                    "time_entries",
                    "month_closures",
                    "absences",
                ):
                    con.execute(f"CREATE TABLE {name} (id INTEGER)")
            else:
                con.execute("CREATE TABLE something (id INTEGER)")
        finally:
            con.close()
        return path.read_bytes()

    def _with_schema_version(self, payload: bytes, version: int) -> bytes:
        path = Path(self._tmp.name) / "newer.duckdb"
        path.write_bytes(payload)
        con = duckdb.connect(str(path))
        try:
            con.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, 'future')",
                [version],
            )
        finally:
            con.close()
        return path.read_bytes()

    def _schema_backup(self, version: int) -> bytes:
        path = Path(self._tmp.name) / f"schema-{version}.duckdb"
        db = Database(path)
        db.connect()
        try:
            for item_version, description, statements in MIGRATIONS:
                if item_version > version:
                    break
                for sql in statements:
                    db.execute(sql)
                db.execute(
                    "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                    [item_version, description],
                )
            db.execute(
                """
                INSERT INTO users (
                    id, username, first_name, last_name, email, password_hash, is_admin
                ) VALUES (1, 'ada', 'Ada', 'Lovelace', 'ada@example.com', ?, TRUE)
                """,
                [hash_password("secret1")],
            )
        finally:
            db.close()
        return path.read_bytes()
