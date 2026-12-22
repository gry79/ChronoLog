"""Admin impersonation: session state, access rules, and audit trail."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from app.db.connection import Database
from app.db.migrations import MIGRATIONS, run_migrations
from app.db.repositories import SessionRepository, UserRepository
from app.security import hash_password
from tests.support import ChronoTest


class ImpersonationTests(ChronoTest):
    def setUp(self) -> None:
        super().setUp()
        self.register()
        self.users = self.app.config["USERS"]
        self.admin = self.users.get_by_username("ada")
        assert self.admin is not None
        self.bob = self.users.create(
            "bob",
            "Bob",
            "Builder",
            "bob@example.com",
            hash_password("secret1"),
        )

    def _csrf(self, path: str = "/admin/users") -> str:
        return self.csrf(path)

    def _start(self, user_id: int):
        return self.client.post(
            f"/admin/users/{user_id}/impersonate",
            data={"csrf_token": self._csrf()},
        )

    def test_admin_sees_the_target_users_data_and_banner(self) -> None:
        today = date.today()
        from app.db.repositories import TimeEntryRepository

        TimeEntryRepository(self.db).insert_batch(
            [
                {
                    "user_id": self.bob.id,
                    "entry_date": today,
                    "time_from": "08:00",
                    "time_to": "09:30",
                    "description": "nur-bob",
                    "sort_order": 0,
                }
            ]
        )
        started = self._start(self.bob.id)
        self.assertEqual(started.status_code, 302)
        self.assertTrue(started.headers["Location"].endswith("/time") or "/time" in started.headers["Location"])
        page = self.client.get(f"/time?year={today.year}&month={today.month}")
        text = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("nur-bob", text)
        self.assertIn("Bob Builder", text)
        self.assertIn("Sie sind als bob angemeldet", text)
        self.assertIn("Ihr Admin-Konto ist ada", text)
        self.assertIn("Impersonation beenden", text)
        self.assertNotIn("Admin ▾", text)
        settings = self.client.get("/settings").get_data(as_text=True)
        self.assertIn("Passwort und Passkeys können während der Impersonation nicht geändert werden.", settings)
        self.assertNotIn("Passwort ändern", settings)
        self.assertNotIn("Passkey hinzufügen", settings)

    def test_non_admin_is_denied_and_logged(self) -> None:
        bob = self.app.test_client()
        bob.environ_base["HTTP_ACCEPT_LANGUAGE"] = "de"
        bob.post("/login", data={"username": "bob", "password": "secret1"})
        token_page = bob.get("/time").get_data(as_text=True)
        import re

        token = re.search(r'name="csrf_token" value="([^"]+)"', token_page)
        assert token is not None
        with self.assertLogs("chronolog", level="WARNING") as captured:
            denied = bob.post(
                f"/admin/users/{self.admin.id}/impersonate",
                data={"csrf_token": token.group(1)},
            )
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(any("Denied admin access" in line for line in captured.output))

    def test_self_and_unknown_user_are_rejected(self) -> None:
        self.assertEqual(self._start(self.admin.id).status_code, 400)
        self.assertEqual(self._start(9999).status_code, 400)
        page = self.client.get("/admin/users")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("Impersonation beenden", page.get_data(as_text=True))

    def test_admin_routes_are_blocked_while_impersonating(self) -> None:
        other_admin = self.users.create(
            "cara",
            "Cara",
            "Admin",
            "cara@example.com",
            hash_password("secret1"),
            is_admin=True,
        )
        self.assertEqual(self._start(other_admin.id).status_code, 302)
        page = self.client.get("/time").get_data(as_text=True)
        self.assertNotIn("Admin ▾", page)
        self.assertEqual(self.client.get("/admin/users").status_code, 403)
        self.assertEqual(self.client.get("/admin/chronos").status_code, 403)
        nested = self.client.post(
            f"/admin/users/{self.bob.id}/impersonate",
            data={"csrf_token": "irrelevant"},
        )
        self.assertEqual(nested.status_code, 403)

    def test_password_and_passkey_actions_are_blocked(self) -> None:
        self.assertEqual(self._start(self.bob.id).status_code, 302)
        token = self.csrf("/settings")
        password = self.client.post(
            "/settings",
            data={
                "csrf_token": token,
                "action": "password",
                "current_password": "secret1",
                "new_password": "secret2",
                "new_password_repeat": "secret2",
            },
        )
        self.assertEqual(password.status_code, 403)
        for path in (
            "/settings/passkeys/step-up",
            "/settings/passkeys/rename",
            "/settings/passkeys/delete",
            "/settings/passkeys/register/options",
            "/settings/passkeys/register/verify",
            "/settings/passkeys/step-up/options",
            "/settings/passkeys/step-up/verify",
        ):
            response = self.client.post(path, data={"csrf_token": token})
            self.assertEqual(response.status_code, 403, path)
        fresh = self.users.get_by_username("bob")
        assert fresh is not None
        self.assertEqual(fresh.password_hash, self.bob.password_hash)

    def test_stop_restores_the_admin_session(self) -> None:
        self.assertEqual(self._start(self.bob.id).status_code, 302)
        token = self.csrf("/time")
        stopped = self.client.post(
            "/admin/impersonate/stop",
            data={"csrf_token": token},
        )
        self.assertEqual(stopped.status_code, 302)
        self.assertIn("/admin/users", stopped.headers["Location"])
        page = self.client.get("/admin/users")
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        self.assertIn("Ada Lovelace", text)
        self.assertNotIn("Impersonation beenden", text)
        self.assertIn("Wechseln", text)

    def test_impersonation_ends_when_admin_rights_are_removed(self) -> None:
        self.assertEqual(self._start(self.bob.id).status_code, 302)
        self.users.update_profile(
            self.admin.id,
            username=self.admin.username,
            first_name=self.admin.first_name,
            last_name=self.admin.last_name,
            is_admin=False,
        )
        page = self.client.get("/time")
        text = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Ada Lovelace", text)
        self.assertNotIn("Impersonation beenden", text)
        self.assertEqual(self.client.get("/admin/users").status_code, 403)

    def test_impersonation_ends_when_the_target_is_deleted(self) -> None:
        self.assertEqual(self._start(self.bob.id).status_code, 302)
        self.db.execute("DELETE FROM users WHERE id = ?", [self.bob.id])
        page = self.client.get("/time")
        text = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Ada Lovelace", text)
        self.assertNotIn("Impersonation beenden", text)
        self.assertEqual(self.client.get("/admin/users").status_code, 200)


class ImpersonationMigrationTests(ChronoTest):
    def test_v5_appends_impersonated_user_id(self) -> None:
        with TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "chronolog.db")
            db.connect()
            self.addCleanup(db.close)
            for version, description, statements in MIGRATIONS:
                if version >= 5:
                    break
                for sql in statements:
                    db.execute(sql)
                db.execute(
                    "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                    [version, description],
                )
            db.execute(
                """
                INSERT INTO users (
                    id, username, first_name, last_name, email, password_hash, is_admin
                ) VALUES (1, 'ada', 'Ada', 'Lovelace', 'ada@example.com', 'hash', TRUE)
                """
            )
            db.execute(
                """
                INSERT INTO sessions (
                    id, user_id, expires_hard, csrf_token
                ) VALUES ('sess', 1, current_timestamp, 'csrf')
                """
            )
            run_migrations(db)
            row = db.fetchone("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
            self.assertEqual(int(row[0]), 5)
            session = SessionRepository(db).get("sess")
            assert session is not None
            self.assertEqual(session.user_id, 1)
            self.assertIsNone(session.impersonated_user_id)
            user = UserRepository(db).get_by_id(1)
            assert user is not None
            self.assertEqual(user.username, "ada")
