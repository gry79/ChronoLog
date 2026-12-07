"""Passkey configuration, migration, and service ceremonies. No HTTP routes yet."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from webauthn.helpers import base64url_to_bytes
from webauthn.helpers.cose import COSEAlgorithmIdentifier
from webauthn.helpers.structs import (
    AttestationConveyancePreference,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.config import load_config
from app.db.connection import Database
from app.db.migrations import MIGRATIONS, run_migrations
from app.db.repositories import PasskeyRepository
from app.security import hash_password, hash_token
from app.services.time_utils import now_local
from app.services.webauthn_service import (
    ACCOUNT_LOCKED,
    MAX_CREDENTIALS,
    MAX_OPEN_CHALLENGES,
    NO_PASSKEY,
    PASSKEY_LOGIN_FAILED,
    PASSKEY_NAME_TOO_LONG,
    PASSKEY_SAVE_FAILED,
    STEP_UP_FAILED,
    STEP_UP_PASSWORD_WRONG,
    STEP_UP_REQUIRED,
    TOO_MANY_CHALLENGES,
    TOO_MANY_PASSKEYS,
)
from tests.support import ChronoTest
from tests.webauthn_virtual import VirtualPasskey


class WebAuthnConfigTests(unittest.TestCase):
    def test_missing_keys_use_localhost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text("web_port: 8080\n", encoding="utf-8")
            cfg = load_config(path)
            self.assertEqual(cfg.webauthn_rp_id, "localhost")
            self.assertEqual(cfg.webauthn_origins, ("http://localhost:8080",))
            self.assertFalse(cfg.trust_proxy)

    def test_shipped_config_keeps_proxy_off_and_local_passkeys(self) -> None:
        cfg = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
        self.assertFalse(cfg.trust_proxy)
        self.assertEqual(cfg.webauthn_rp_id, "localhost")
        self.assertEqual(cfg.webauthn_origins, ("http://localhost:8080",))

    def test_production_origin_and_subdomain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text(
                "webauthn_rp_id: Zeit.Example.ch\n"
                "webauthn_origins:\n"
                "  - https://zeit.example.ch:443\n"
                "  - https://login.zeit.example.ch\n",
                encoding="utf-8",
            )
            cfg = load_config(path)
            self.assertEqual(cfg.webauthn_rp_id, "zeit.example.ch")
            self.assertEqual(
                cfg.webauthn_origins,
                ("https://zeit.example.ch", "https://login.zeit.example.ch"),
            )

    def test_ip_rp_id_and_mismatched_origin_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text("webauthn_rp_id: 127.0.0.1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(path)
            path.write_text(
                "webauthn_rp_id: localhost\n"
                "webauthn_origins:\n"
                "  - http://127.0.0.1:8080\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_config(path)
            path.write_text("webauthn_origins: []\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(path)


class MigrationTests(unittest.TestCase):
    def test_v3_upgrade_keeps_existing_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "chronolog.db")
            db.connect()
            self.addCleanup(db.close)
            for version, description, statements in MIGRATIONS:
                if version >= 3:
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
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [1, "ada", "Ada", "Lovelace", "ada@example.com", "hash", False],
            )
            run_migrations(db)
            version = db.fetchone("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
            self.assertEqual(int(version[0]), 4)
            from app.db.repositories import UserRepository

            user = UserRepository(db).get_by_id(1)
            self.assertIsNotNone(user)
            assert user is not None
            self.assertEqual(user.username, "ada")
            self.assertEqual(user.password_hash, "hash")
            self.assertIsNone(user.webauthn_user_handle)
            self.assertIsNone(user.language)
            db.fetchone("SELECT step_up_until FROM sessions")
            db.fetchone(
                """
                SELECT credential_id, public_key, sign_count, transports, aaguid, name,
                       backup_eligible, backup_state, created_at, last_used_at, user_id
                FROM webauthn_credentials
                """
            )
            db.fetchone(
                """
                SELECT id, challenge, user_id, purpose, client_ip, expires_at
                FROM webauthn_challenges
                """
            )


class PasskeyServiceTests(ChronoTest):
    def setUp(self) -> None:
        super().setUp()
        self.register()
        self.passkeys = self.app.config["PASSKEYS"]
        self.auth = self.app.config["AUTH"]
        self.users = self.app.config["USERS"]
        cookie = self.client.get_cookie("chronolog_session")
        self.assertIsNotNone(cookie)
        assert cookie is not None
        self.session_id = cookie.value
        self.user = self.users.get_by_username("ada")
        self.assertIsNotNone(self.user)
        self.device = VirtualPasskey(rp_id="localhost", origin="http://localhost:8080")

    def test_schema_is_at_v3(self) -> None:
        row = self.db.fetchone("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
        self.assertEqual(int(row[0]), 4)

    def test_registration_options_are_es256_and_discoverable(self) -> None:
        self._step_up()
        ceremony, err = self.passkeys.begin_registration(
            self.user, self.session_id, client_ip="127.0.0.1"
        )
        self.assertIsNone(err)
        assert ceremony is not None
        options = ceremony.options
        self.assertEqual(options.rp.id, "localhost")
        self.assertEqual(options.rp.name, "ChronoLog")
        self.assertEqual(len(options.pub_key_cred_params), 1)
        self.assertEqual(options.pub_key_cred_params[0].alg, COSEAlgorithmIdentifier.ECDSA_SHA_256)
        selection = options.authenticator_selection
        self.assertEqual(selection.resident_key, ResidentKeyRequirement.REQUIRED)
        self.assertTrue(selection.require_resident_key)
        self.assertEqual(selection.user_verification, UserVerificationRequirement.REQUIRED)
        self.assertEqual(options.attestation, AttestationConveyancePreference.NONE)
        self.assertEqual(options.user.name, "ada")

    def test_registration_requires_step_up_and_stores_credential(self) -> None:
        ceremony, err = self.passkeys.begin_registration(
            self.user, self.session_id, client_ip="127.0.0.1"
        )
        self.assertIsNone(ceremony)
        self.assertEqual(err, STEP_UP_REQUIRED)

        stored = self._register("Laptop")
        self.assertEqual(stored.name, "Laptop")
        self.assertEqual(stored.sign_count, 0)
        self.assertTrue(stored.backup_eligible)
        self.assertTrue(stored.backup_state)
        self.assertEqual(stored.transports, "internal")
        self.assertEqual(stored.aaguid, "01020304-0506-0708-090a-0b0c0d0e0f10")
        owner = self.users.get_by_id(self.user.id)
        assert owner is not None
        self.assertEqual(len(base64url_to_bytes(owner.webauthn_user_handle)), 32)

    def test_second_passkey_reuses_handle_and_excludes_the_first(self) -> None:
        first = self._register("Laptop")
        self._step_up()
        ceremony, err = self.passkeys.begin_registration(
            self.user, self.session_id, client_ip="127.0.0.1"
        )
        self.assertIsNone(err)
        assert ceremony is not None
        owner = self.users.get_by_id(self.user.id)
        assert owner is not None
        self.assertEqual(
            ceremony.options.user.id,
            base64url_to_bytes(owner.webauthn_user_handle),
        )
        excluded = [item.id for item in ceremony.options.exclude_credentials]
        self.assertIn(base64url_to_bytes(first.credential_id), excluded)

        other = VirtualPasskey(rp_id="localhost", origin="http://localhost:8080", backup=False)
        created, err = self.passkeys.finish_registration(
            self.user,
            self.session_id,
            other.create(ceremony.options),
            challenge_id=ceremony.challenge_id,
            name="  ",
        )
        self.assertIsNone(err)
        assert created is not None
        self.assertEqual(created.name, "Passkey")
        self.assertFalse(created.backup_eligible)
        self.assertFalse(created.backup_state)
        again = self.users.get_by_id(self.user.id)
        assert again is not None
        self.assertEqual(again.webauthn_user_handle, owner.webauthn_user_handle)

    def test_login_opens_the_same_kind_of_session(self) -> None:
        self._register("Laptop")
        handle = self._handle()
        ceremony, err = self.passkeys.begin_login(client_ip="127.0.0.1")
        self.assertIsNone(err)
        assert ceremony is not None
        self.assertEqual(ceremony.options.allow_credentials, [])
        self.assertEqual(ceremony.options.user_verification, UserVerificationRequirement.REQUIRED)
        session_id, error, logged_in = self.passkeys.finish_login(
            self.device.get(ceremony.options, user_handle=handle),
            challenge_id=ceremony.challenge_id,
        )
        self.assertIsNone(error)
        assert session_id is not None and logged_in is not None
        self.assertEqual(logged_in.username, "ada")
        resolved, sess = self.auth.resolve_session(session_id)
        self.assertIsNotNone(resolved)
        self.assertIsNotNone(sess)
        assert sess is not None
        self.assertTrue(sess.csrf_token)
        row = self.db.fetchone("SELECT id FROM sessions WHERE id = ?", [hash_token(session_id)])
        self.assertIsNotNone(row)
        stored = self.passkeys.credentials.get_by_credential_id(self.device_id())
        assert stored is not None
        self.assertEqual(stored.sign_count, 1)
        self.assertIsNotNone(stored.last_used_at)

        again, error, _user = self.passkeys.finish_login(
            self.device.get(ceremony.options, user_handle=handle, sign_count=1),
            challenge_id=ceremony.challenge_id,
        )
        self.assertIsNone(again)
        self.assertEqual(error, PASSKEY_LOGIN_FAILED)

        fresh, err = self.passkeys.begin_login(client_ip="127.0.0.1")
        self.assertIsNone(err)
        assert fresh is not None
        cloned, error, _user = self.passkeys.finish_login(
            self.device.get(fresh.options, user_handle=handle, sign_count=1),
            challenge_id=fresh.challenge_id,
        )
        self.assertIsNone(cloned)
        self.assertEqual(error, PASSKEY_LOGIN_FAILED)
        stored = self.passkeys.credentials.get_by_credential_id(self.device_id())
        assert stored is not None
        self.assertEqual(stored.sign_count, 1)

    def test_bad_origin_handle_and_uv_fail(self) -> None:
        self._register("Laptop")
        handle = self._handle()

        ceremony, _err = self.passkeys.begin_login(client_ip="127.0.0.1")
        assert ceremony is not None
        _sid, error, _user = self.passkeys.finish_login(
            self.device.get(ceremony.options, user_handle=handle, origin="https://evil.example"),
            challenge_id=ceremony.challenge_id,
        )
        self.assertEqual(error, PASSKEY_LOGIN_FAILED)

        ceremony, _err = self.passkeys.begin_login(client_ip="127.0.0.1")
        assert ceremony is not None
        _sid, error, _user = self.passkeys.finish_login(
            self.device.get(ceremony.options, user_handle=b"other-handle"),
            challenge_id=ceremony.challenge_id,
        )
        self.assertEqual(error, PASSKEY_LOGIN_FAILED)
        stored = self.passkeys.credentials.get_by_credential_id(self.device_id())
        assert stored is not None
        self.assertEqual(stored.sign_count, 0)

        ceremony, _err = self.passkeys.begin_login(client_ip="127.0.0.1")
        assert ceremony is not None
        _sid, error, _user = self.passkeys.finish_login(
            self.device.get(ceremony.options, user_handle=handle, uv=False),
            challenge_id=ceremony.challenge_id,
        )
        self.assertEqual(error, PASSKEY_LOGIN_FAILED)

    def test_omitted_user_handle_still_signs_in(self) -> None:
        self._register("Laptop")
        ceremony, _err = self.passkeys.begin_login(client_ip="127.0.0.1")
        assert ceremony is not None
        session_id, error, _user = self.passkeys.finish_login(
            self.device.get(ceremony.options, user_handle=None),
            challenge_id=ceremony.challenge_id,
        )
        self.assertIsNone(error)
        self.assertIsNotNone(session_id)

    def test_expired_challenge_and_purpose_mismatch(self) -> None:
        self._step_up()
        ceremony, err = self.passkeys.begin_registration(
            self.user, self.session_id, client_ip="127.0.0.1"
        )
        self.assertIsNone(err)
        assert ceremony is not None
        self.db.execute(
            "UPDATE webauthn_challenges SET expires_at = ? WHERE id = ?",
            [now_local() - timedelta(minutes=1), ceremony.challenge_id],
        )
        stored, err = self.passkeys.finish_registration(
            self.user,
            self.session_id,
            self.device.create(ceremony.options),
            challenge_id=ceremony.challenge_id,
            name="Laptop",
        )
        self.assertIsNone(stored)
        self.assertEqual(err, PASSKEY_SAVE_FAILED)
        self.assertIsNone(self.passkeys.credentials.get_challenge(ceremony.challenge_id))

        login, _err = self.passkeys.begin_login(client_ip="127.0.0.1")
        assert login is not None
        stored, err = self.passkeys.finish_registration(
            self.user,
            self.session_id,
            {},
            challenge_id=login.challenge_id,
            name="Laptop",
        )
        self.assertIsNone(stored)
        self.assertEqual(self.passkeys.credentials.count_for_user(self.user.id), 0)

    def test_locked_user_gets_no_session(self) -> None:
        self._register("Laptop")
        self.users.update_profile(
            self.user.id,
            self.user.username,
            self.user.first_name,
            self.user.last_name,
            is_locked=True,
        )
        before = int(self.db.fetchone("SELECT COUNT(*) FROM sessions")[0])
        _sid, error, user = self._login(self._handle())
        self.assertEqual(error, ACCOUNT_LOCKED)
        self.assertIsNone(_sid)
        self.assertIsNotNone(user)
        assert user is not None
        self.assertEqual(user.username, "ada")
        after = int(self.db.fetchone("SELECT COUNT(*) FROM sessions")[0])
        self.assertEqual(before, after)

    def test_step_up_passkey_and_foreign_credential(self) -> None:
        self._register("Laptop")
        ada_count = self.passkeys.credentials.get_by_credential_id(self.device_id())
        assert ada_count is not None
        self.db.execute("UPDATE sessions SET step_up_until = NULL WHERE user_id = ?", [self.user.id])
        self.assertFalse(self.passkeys.step_up_active(self.user, self.session_id))

        ceremony, err = self.passkeys.begin_step_up(
            self.user, self.session_id, client_ip="127.0.0.1"
        )
        self.assertIsNone(err)
        assert ceremony is not None
        self.assertEqual(len(ceremony.options.allow_credentials), 1)
        error = self.passkeys.finish_step_up(
            self.user,
            self.session_id,
            self.device.get(ceremony.options, user_handle=self._handle()),
            challenge_id=ceremony.challenge_id,
        )
        self.assertIsNone(error)
        self.assertTrue(self.passkeys.step_up_active(self.user, self.session_id))

        bob = self.users.create(
            username="bob",
            first_name="Bob",
            last_name="Builder",
            email="bob@example.com",
            password_hash=hash_password("secret1"),
        )
        bob_session = self.auth._open_session(bob)
        bob_device = VirtualPasskey(rp_id="localhost", origin="http://localhost:8080")
        self.assertIsNone(self.passkeys.confirm_step_up_password(bob, bob_session, "secret1"))
        reg, err = self.passkeys.begin_registration(bob, bob_session, client_ip="10.0.0.8")
        self.assertIsNone(err)
        assert reg is not None
        _stored, err = self.passkeys.finish_registration(
            bob,
            bob_session,
            bob_device.create(reg.options),
            challenge_id=reg.challenge_id,
            name="Bob",
        )
        self.assertIsNone(err)
        self.db.execute("UPDATE sessions SET step_up_until = NULL WHERE user_id = ?", [bob.id])
        step, err = self.passkeys.begin_step_up(bob, bob_session, client_ip="10.0.0.8")
        self.assertIsNone(err)
        assert step is not None
        before = self.passkeys.credentials.get_by_credential_id(self.device_id())
        assert before is not None
        error = self.passkeys.finish_step_up(
            bob,
            bob_session,
            self.device.get(step.options, user_handle=self._handle()),
            challenge_id=step.challenge_id,
        )
        self.assertEqual(error, STEP_UP_FAILED)
        self.assertFalse(self.passkeys.step_up_active(bob, bob_session))
        after = self.passkeys.credentials.get_by_credential_id(self.device_id())
        assert after is not None
        self.assertEqual(after.sign_count, before.sign_count)

    def test_unknown_user_step_up_and_password(self) -> None:
        error = self.passkeys.confirm_step_up_password(self.user, self.session_id, "wrong1")
        self.assertEqual(error, STEP_UP_PASSWORD_WRONG)
        self.assertFalse(self.passkeys.step_up_active(self.user, self.session_id))
        ceremony, err = self.passkeys.begin_step_up(
            self.user, self.session_id, client_ip="127.0.0.1"
        )
        self.assertIsNone(ceremony)
        self.assertEqual(err, NO_PASSKEY)
        error = self.passkeys.confirm_step_up_password(self.user, "not-a-session", "secret1")
        self.assertEqual(error, "Nicht angemeldet")

    def test_name_limit_duplicate_and_caps(self) -> None:
        self._step_up()
        ceremony, err = self.passkeys.begin_registration(
            self.user, self.session_id, client_ip="127.0.0.1"
        )
        assert ceremony is not None and err is None
        stored, err = self.passkeys.finish_registration(
            self.user,
            self.session_id,
            self.device.create(ceremony.options),
            challenge_id=ceremony.challenge_id,
            name="x" * 65,
        )
        self.assertIsNone(stored)
        self.assertEqual(err, PASSKEY_NAME_TOO_LONG)
        self.assertIsNotNone(self.passkeys.credentials.get_challenge(ceremony.challenge_id))

        stored, err = self.passkeys.finish_registration(
            self.user,
            self.session_id,
            self.device.create(ceremony.options),
            challenge_id=ceremony.challenge_id,
            name="Laptop",
        )
        self.assertIsNone(err)
        assert stored is not None

        self._step_up()
        again, err = self.passkeys.begin_registration(
            self.user, self.session_id, client_ip="127.0.0.1"
        )
        assert again is not None and err is None
        duplicate, err = self.passkeys.finish_registration(
            self.user,
            self.session_id,
            self.device.create(again.options),
            challenge_id=again.challenge_id,
            name="Laptop",
        )
        self.assertIsNone(duplicate)
        self.assertEqual(err, PASSKEY_SAVE_FAILED)
        self.assertEqual(self.passkeys.credentials.count_for_user(self.user.id), 1)

        repo = PasskeyRepository(self.db)
        for index in range(MAX_CREDENTIALS - 1):
            repo.insert(
                credential_id=f"extra-{index}",
                user_id=self.user.id,
                public_key="aa",
                sign_count=0,
                transports="",
                aaguid="",
                name="extra",
                backup_eligible=False,
                backup_state=False,
            )
        blocked, err = self.passkeys.begin_registration(
            self.user, self.session_id, client_ip="127.0.0.1"
        )
        self.assertIsNone(blocked)
        self.assertEqual(err, TOO_MANY_PASSKEYS)

        for _ in range(MAX_OPEN_CHALLENGES):
            created, err = self.passkeys.begin_login(client_ip="198.51.100.10")
            self.assertIsNone(err)
            self.assertIsNotNone(created)
        overflow, err = self.passkeys.begin_login(client_ip="198.51.100.10")
        self.assertIsNone(overflow)
        self.assertEqual(err, TOO_MANY_CHALLENGES)
        other, err = self.passkeys.begin_login(client_ip="198.51.100.11")
        self.assertIsNone(err)
        self.assertIsNotNone(other)

        self.db.execute(
            "UPDATE webauthn_challenges SET expires_at = ?",
            [now_local() - timedelta(minutes=1)],
        )
        recovered, err = self.passkeys.begin_login(client_ip="198.51.100.10")
        self.assertIsNone(err)
        self.assertIsNotNone(recovered)

    def test_step_up_window_is_about_five_minutes(self) -> None:
        before = now_local()
        self.assertIsNone(self.passkeys.confirm_step_up_password(self.user, self.session_id, "secret1"))
        sess = self.auth.sessions.get(self.session_id)
        assert sess is not None and sess.step_up_until is not None
        self.assertGreaterEqual(sess.step_up_until, before + timedelta(minutes=5) - timedelta(seconds=2))
        self.assertLessEqual(sess.step_up_until, now_local() + timedelta(minutes=5) + timedelta(seconds=2))

    def _step_up(self) -> None:
        err = self.passkeys.confirm_step_up_password(self.user, self.session_id, "secret1")
        self.assertIsNone(err)

    def _register(self, name: str):
        self._step_up()
        ceremony, err = self.passkeys.begin_registration(
            self.user, self.session_id, client_ip="127.0.0.1"
        )
        self.assertIsNone(err)
        assert ceremony is not None
        stored, err = self.passkeys.finish_registration(
            self.user,
            self.session_id,
            self.device.create(ceremony.options),
            challenge_id=ceremony.challenge_id,
            name=name,
        )
        self.assertIsNone(err)
        assert stored is not None
        return stored

    def _handle(self) -> bytes:
        owner = self.users.get_by_id(self.user.id)
        assert owner is not None and owner.webauthn_user_handle
        return base64url_to_bytes(owner.webauthn_user_handle)

    def device_id(self) -> str:
        from webauthn.helpers import bytes_to_base64url

        return bytes_to_base64url(self.device.credential_id)

    def _login(self, handle: bytes):
        ceremony, err = self.passkeys.begin_login(client_ip="127.0.0.1")
        self.assertIsNone(err)
        assert ceremony is not None
        return self.passkeys.finish_login(
            self.device.get(ceremony.options, user_handle=handle),
            challenge_id=ceremony.challenge_id,
        )
