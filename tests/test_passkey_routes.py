"""HTTP ceremonies for passkey login, settings, and admin removal."""

from __future__ import annotations

from types import SimpleNamespace

from webauthn.helpers import base64url_to_bytes

from app.db.repositories import PasskeyRepository
from app.security import hash_token
from app.web.rate_limit import AttemptLimiter
from tests.support import ChronoTest
from tests.webauthn_virtual import VirtualPasskey


def _options_from_json(data: dict, kind: str):
    challenge = base64url_to_bytes(data["challenge"])
    if kind == "create":
        return SimpleNamespace(challenge=challenge, rp=SimpleNamespace(id=data["rp"]["id"]))
    return SimpleNamespace(challenge=challenge, rp_id=data.get("rpId"))


class PasskeyRouteTests(ChronoTest):
    def setUp(self) -> None:
        super().setUp()
        self.register()
        self.device = VirtualPasskey(rp_id="localhost", origin="http://localhost:8080")

    def test_login_page_loads_local_passkey_script(self) -> None:
        token = self.csrf()
        self.client.post("/logout", data={"csrf_token": token})
        page = self.client.get("/login")
        html = page.get_data(as_text=True)
        self.assertIn("Mit Passkey anmelden", html)
        self.assertIn("/static/js/passkeys.js", html)
        self.assertNotIn("simplewebauthn", html)
        self.assertIn("publickey-credentials-get=(self)", page.headers["Permissions-Policy"])
        self.assertIn(
            "script-src 'self' https://cdn.jsdelivr.net https://cdn.tailwindcss.com 'unsafe-inline'",
            page.headers["Content-Security-Policy"],
        )

    def test_register_login_rename_and_delete(self) -> None:
        page = self.client.get("/settings")
        self.assertIn("Noch kein Passkey", page.get_data(as_text=True))
        self._register_passkey("Laptop")
        listed = self.client.get("/settings").get_data(as_text=True)
        self.assertIn("Laptop", listed)
        self.assertIn("synchronisiert", listed)

        token = self.csrf("/settings")
        renamed = self.client.post(
            "/settings/passkeys/rename",
            data={"csrf_token": token, "credential_id": self._credential_id(), "name": "Arbeit"},
            follow_redirects=True,
        )
        self.assertIn("Arbeit", renamed.get_data(as_text=True))

        self.db.execute("UPDATE sessions SET step_up_until = NULL")
        blocked = self.client.post(
            "/settings/passkeys/delete",
            data={"csrf_token": self.csrf("/settings"), "credential_id": self._credential_id()},
            follow_redirects=True,
        )
        self.assertIn("bestätigen", blocked.get_data(as_text=True))
        self.assertEqual(self._count(), 1)

        self._step_up()
        removed = self.client.post(
            "/settings/passkeys/delete",
            data={"csrf_token": self.csrf("/settings"), "credential_id": self._credential_id()},
            follow_redirects=True,
        )
        self.assertIn("Passkey entfernt", removed.get_data(as_text=True))
        self.assertEqual(self._count(), 0)

    def test_passkey_login_sets_session_and_rejects_replay(self) -> None:
        self._register_passkey("Laptop")
        handle = self._handle()
        token = self.csrf()
        self.client.post("/logout", data={"csrf_token": token})

        options, cred = self._login_assertion(handle)
        first = self.client.post("/login/passkey/verify", json={"credential": cred})
        self.assertEqual(first.status_code, 200)
        self.assertIn("/time", first.get_json()["redirect"])
        cookie_headers = " ".join(first.headers.getlist("Set-Cookie"))
        self.assertIn("chronolog_session", cookie_headers)
        self.assertIn("HttpOnly", cookie_headers)
        session = self.client.get_cookie("chronolog_session")
        assert session is not None
        row = self.db.fetchone("SELECT id FROM sessions WHERE id = ?", [hash_token(session.value)])
        self.assertIsNotNone(row)
        self.assertEqual(self.client.get("/time").status_code, 200)

        self.client.post("/logout", data={"csrf_token": self.csrf()})
        replay_options = self.client.post("/login/passkey/options")
        self.assertEqual(replay_options.status_code, 200)
        replay = self.client.post("/login/passkey/verify", json={"credential": cred})
        self.assertEqual(replay.status_code, 400)
        self.assertIn("fehlgeschlagen", replay.get_json()["error"])
        self.assertEqual(self.client.get("/time", follow_redirects=False).status_code, 302)
        self.assertIsNotNone(options)

    def test_step_up_with_existing_passkey(self) -> None:
        self._register_passkey("Laptop")
        self.db.execute("UPDATE sessions SET step_up_until = NULL")
        token = self.csrf("/settings")
        options = self.client.post(
            "/settings/passkeys/step-up/options",
            headers={"X-CSRF-Token": token},
        )
        self.assertEqual(options.status_code, 200, options.get_data(as_text=True))
        cred = self.device.get(
            _options_from_json(options.get_json(), "get"),
            user_handle=self._handle(),
        )
        done = self.client.post(
            "/settings/passkeys/step-up/verify",
            json={"credential": cred},
            headers={"X-CSRF-Token": token},
        )
        self.assertEqual(done.status_code, 200, done.get_data(as_text=True))
        self.assertIn("Passkey hinzufügen", self.client.get("/settings").get_data(as_text=True))

    def test_options_cookie_is_strict_and_csrf_protects_registration(self) -> None:
        self._step_up()
        missing = self.client.post("/settings/passkeys/register/options")
        self.assertEqual(missing.status_code, 400)
        self.assertIn("CSRF", missing.get_json()["error"])

        token = self.csrf("/settings")
        options = self.client.post(
            "/settings/passkeys/register/options",
            headers={"X-CSRF-Token": token},
        )
        self.assertEqual(options.status_code, 200)
        header = " ".join(options.headers.getlist("Set-Cookie"))
        self.assertIn("chronolog_webauthn", header)
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=Strict", header)
        self.assertNotIn("Secure", header)

    def test_failed_passkey_shares_the_login_limit(self) -> None:
        self._register_passkey("Laptop")
        handle = self._handle()
        self.client.post("/logout", data={"csrf_token": self.csrf()})
        self.app.config["LOGIN_LIMIT"] = AttemptLimiter(per_name=2, per_ip=30, window_seconds=900)
        for _ in range(2):
            _options, cred = self._login_assertion(handle, origin="https://evil.example")
            failed = self.client.post("/login/passkey/verify", json={"credential": cred})
            self.assertEqual(failed.status_code, 400)
        blocked = self.client.post("/login", data={"username": "ada", "password": "secret1"})
        self.assertEqual(blocked.status_code, 429)

    def test_unknown_passkey_counts_against_ip_only(self) -> None:
        self.client.post("/logout", data={"csrf_token": self.csrf()})
        self.app.config["LOGIN_LIMIT"] = AttemptLimiter(per_name=2, per_ip=2, window_seconds=900)
        stranger = VirtualPasskey(rp_id="localhost", origin="http://localhost:8080")
        for _ in range(2):
            options = self.client.post("/login/passkey/options")
            self.assertEqual(options.status_code, 200)
            cred = stranger.get(_options_from_json(options.get_json(), "get"), user_handle=b"nope")
            failed = self.client.post("/login/passkey/verify", json={"credential": cred})
            self.assertEqual(failed.status_code, 400)
        blocked = self.client.post("/login", data={"username": "ada", "password": "secret1"})
        self.assertEqual(blocked.status_code, 429)

    def test_step_up_limit_is_separate_by_name_and_shared_by_ip(self) -> None:
        self.app.config["LOGIN_LIMIT"] = AttemptLimiter(per_name=2, per_ip=30, window_seconds=900)
        token = self.csrf("/settings")
        for _ in range(2):
            wrong = self.client.post(
                "/settings/passkeys/step-up",
                data={"csrf_token": token, "password": "wrong1"},
            )
            self.assertIn("falsch", wrong.get_data(as_text=True))
        third = self.client.post(
            "/settings/passkeys/step-up",
            data={"csrf_token": token, "password": "wrong1"},
        )
        self.assertEqual(third.status_code, 429)
        self.client.post("/logout", data={"csrf_token": self.csrf()})
        still = self.client.post("/login", data={"username": "ada", "password": "secret1"})
        self.assertEqual(still.status_code, 302)

        self.client.post("/logout", data={"csrf_token": self.csrf()})
        self.app.config["LOGIN_LIMIT"] = AttemptLimiter(per_name=10, per_ip=2, window_seconds=900)
        self.client.post("/login", data={"username": "ada", "password": "secret1"})
        token = self.csrf("/settings")
        for _ in range(2):
            self.client.post(
                "/settings/passkeys/step-up",
                data={"csrf_token": token, "password": "wrong1"},
            )
        self.client.post("/logout", data={"csrf_token": self.csrf()})
        blocked = self.client.post("/login", data={"username": "ada", "password": "secret1"})
        self.assertEqual(blocked.status_code, 429)

    def test_passkey_does_not_bypass_an_existing_name_lockout(self) -> None:
        self._register_passkey("Laptop")
        handle = self._handle()
        self.client.post("/logout", data={"csrf_token": self.csrf()})
        self.app.config["LOGIN_LIMIT"] = AttemptLimiter(per_name=1, per_ip=30, window_seconds=900)
        _options, bad = self._login_assertion(handle, origin="https://evil.example")
        self.assertEqual(
            self.client.post("/login/passkey/verify", json={"credential": bad}).status_code,
            400,
        )
        _options, good = self._login_assertion(handle)
        blocked = self.client.post("/login/passkey/verify", json={"credential": good})
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(self.client.get("/time", follow_redirects=False).status_code, 302)

    def test_cannot_delete_someone_elses_passkey(self) -> None:
        self._register_passkey("Laptop")
        credential_id = self._credential_id()
        bob = self.app.test_client()
        bob.environ_base["HTTP_ACCEPT_LANGUAGE"] = "de"
        created = bob.post(
            "/register",
            data={
                "username": "bob",
                "first_name": "Bob",
                "last_name": "Builder",
                "email": "bob@example.com",
                "password": "secret1",
                "password_repeat": "secret1",
            },
        )
        self.assertEqual(created.status_code, 302)
        bob_token = self._csrf_from(bob, "/settings")
        bob.post(
            "/settings/passkeys/step-up",
            data={"csrf_token": bob_token, "password": "secret1"},
        )
        denied = bob.post(
            "/settings/passkeys/delete",
            data={"csrf_token": bob_token, "credential_id": credential_id},
            follow_redirects=True,
        )
        self.assertIn("nicht gefunden", denied.get_data(as_text=True))
        self.assertEqual(self._count(), 1)

    def test_admin_lists_and_removes_passkeys_without_key_material(self) -> None:
        bob = self.app.test_client()
        bob.environ_base["HTTP_ACCEPT_LANGUAGE"] = "de"
        bob.post(
            "/register",
            data={
                "username": "bob",
                "first_name": "Bob",
                "last_name": "Builder",
                "email": "bob@example.com",
                "password": "secret1",
                "password_repeat": "secret1",
            },
        )
        device = VirtualPasskey(rp_id="localhost", origin="http://localhost:8080")
        self._register_passkey_as(bob, device, "Handy")
        bob_user = self.app.config["USERS"].get_by_username("bob")
        assert bob_user is not None
        stored = PasskeyRepository(self.db).list_for_user(bob_user.id)[0]
        page = self.client.get(f"/admin/users/edit/{bob_user.id}")
        html = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Handy", html)
        self.assertIn("Alle Passkeys entfernen", html)
        self.assertNotIn(stored.public_key, html)
        self.assertNotIn(stored.credential_id, html)

        removed = self.client.post(
            "/admin/users/passkeys/delete",
            data={"csrf_token": self.csrf(f"/admin/users/edit/{bob_user.id}"), "user_id": str(bob_user.id)},
            follow_redirects=True,
        )
        self.assertIn("Passkeys entfernt", removed.get_data(as_text=True))
        self.assertEqual(PasskeyRepository(self.db).count_for_user(bob_user.id), 0)
        self.assertEqual(bob.get("/time").status_code, 200)
        self.assertEqual(bob.post("/admin/users/passkeys/delete", data={"user_id": "1"}).status_code, 403)

    def test_eleventh_passkey_is_rejected(self) -> None:
        self._step_up()
        user = self.app.config["USERS"].get_by_username("ada")
        assert user is not None
        repo = PasskeyRepository(self.db)
        for index in range(10):
            repo.insert(
                credential_id=f"pad-{index}",
                user_id=user.id,
                public_key="aa",
                sign_count=0,
                transports="",
                aaguid="",
                name="extra",
                backup_eligible=False,
                backup_state=False,
            )
        options = self.client.post(
            "/settings/passkeys/register/options",
            headers={"X-CSRF-Token": self.csrf("/settings")},
        )
        self.assertEqual(options.status_code, 400)
        self.assertIn("10 Passkeys", options.get_json()["error"])

    def _step_up(self, client=None) -> None:
        client = client or self.client
        token = self._csrf_from(client, "/settings")
        response = client.post(
            "/settings/passkeys/step-up",
            data={"csrf_token": token, "password": "secret1"},
        )
        self.assertEqual(response.status_code, 302)

    def _register_passkey(self, name: str) -> None:
        self._register_passkey_as(self.client, self.device, name)

    def _register_passkey_as(self, client, device, name: str) -> None:
        self._step_up(client)
        token = self._csrf_from(client, "/settings")
        options = client.post(
            "/settings/passkeys/register/options",
            headers={"X-CSRF-Token": token},
        )
        self.assertEqual(options.status_code, 200, options.get_data(as_text=True))
        cred = device.create(_options_from_json(options.get_json(), "create"))
        done = client.post(
            "/settings/passkeys/register/verify",
            json={"name": name, "credential": cred},
            headers={"X-CSRF-Token": token},
        )
        self.assertEqual(done.status_code, 200, done.get_data(as_text=True))

    def _login_assertion(self, handle: bytes, origin: str | None = None):
        options = self.client.post("/login/passkey/options")
        self.assertEqual(options.status_code, 200, options.get_data(as_text=True))
        cred = self.device.get(
            _options_from_json(options.get_json(), "get"),
            user_handle=handle,
            origin=origin,
        )
        return options, cred

    def _handle(self) -> bytes:
        user = self.app.config["USERS"].get_by_username("ada")
        assert user is not None and user.webauthn_user_handle
        return base64url_to_bytes(user.webauthn_user_handle)

    def _credential_id(self) -> str:
        user = self.app.config["USERS"].get_by_username("ada")
        assert user is not None
        rows = PasskeyRepository(self.db).list_for_user(user.id)
        self.assertTrue(rows)
        return rows[0].credential_id

    def _count(self) -> int:
        user = self.app.config["USERS"].get_by_username("ada")
        assert user is not None
        return PasskeyRepository(self.db).count_for_user(user.id)

    def _csrf_from(self, client, path: str) -> str:
        import re

        html = client.get(path).get_data(as_text=True)
        match = re.search(r'name="csrf_token" value="([^"]+)"', html)
        self.assertIsNotNone(match, html[:400])
        assert match is not None
        return match.group(1)
