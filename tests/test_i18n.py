"""Language negotiation, per-user override, and catalog parity."""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.i18n import available_languages, negotiate
from app.db.migrations import MIGRATIONS, run_migrations
from app.db.connection import Database
from app.db.repositories import UserRepository
from tests.support import ChronoTest

_ROOT = Path(__file__).resolve().parents[1]
_QUOTED_CALL = re.compile(
    r"""(?:\b(?:t|tr|flash))\(\s*(['"])((?:\\.|(?!\1).)*)\1"""
)
_CONFIRM = re.compile(r"""data-confirm=(['"])(.*?)\1""")


def _used_message_keys() -> set[str]:
    """Literal catalog keys referenced from templates, Python, and scripts."""
    keys: set[str] = set()
    files = list((_ROOT / "templates").rglob("*.html"))
    files += list((_ROOT / "app").rglob("*.py"))
    files += list((_ROOT / "static" / "js").rglob("*.js"))
    for path in files:
        text = path.read_text(encoding="utf-8")
        for pattern in (_QUOTED_CALL, _CONFIRM):
            for match in pattern.finditer(text):
                key = match.group(2)
                if key and key != "lang.":
                    keys.add(key)
    return keys


class NegotiationTests(ChronoTest):
    def test_catalogs_share_keys_and_cover_known_languages(self) -> None:
        folder = Path(__file__).resolve().parents[1] / "app" / "translations"
        files = sorted(folder.glob("*.json"))
        self.assertGreaterEqual(len(files), 2)
        key_sets = []
        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(data)
            key_sets.append(set(data))
        self.assertEqual(key_sets[0], set.intersection(*key_sets))
        self.assertEqual(available_languages(), ["de", "en"])

    def test_used_keys_are_translated_and_language_names_are_endonyms(self) -> None:
        folder = _ROOT / "app" / "translations"
        catalogs = {
            path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(folder.glob("*.json"))
        }
        self.assertIn("de", catalogs)
        used = _used_message_keys()
        for code in catalogs:
            used.add(f"lang.{code}")
        missing = [
            f"{name}: {key}"
            for key in sorted(used)
            for name, data in catalogs.items()
            if not str(data.get(key, "")).strip()
        ]
        self.assertEqual(missing, [])
        for code in catalogs:
            key = f"lang.{code}"
            labels = {data[key] for data in catalogs.values()}
            self.assertEqual(labels, {catalogs["de"][key]}, key)
            self.assertNotEqual(catalogs["de"][key], key)
            self.assertFalse(catalogs["de"][key].startswith("lang."))

    def test_german_menu_shows_endonyms_and_flash_uses_the_new_language(self) -> None:
        self.register()
        browser = self.client.get("/settings")
        browser_text = browser.get_data(as_text=True)
        self.assertIn(">Deutsch<", browser_text)
        self.assertIn(">English<", browser_text)
        self.assertIn('id="language" name="language" class="field"', browser_text)
        self.assertIn('name="chronos_id" class="field"', browser_text)
        self.assertIn('name="username"', browser_text)
        self.assertIn('class="field"', browser_text)
        self.assertNotIn(">lang.de<", browser_text)
        self.assertNotIn(">lang.en<", browser_text)

        user = self.app.config["USERS"].get_by_username("ada")
        assert user is not None
        self.app.config["USERS"].set_language(user.id, "de")
        fixed = self.client.get("/settings", headers={"Accept-Language": "en"})
        fixed_text = fixed.get_data(as_text=True)
        self.assertIn('lang="de"', fixed_text)
        self.assertIn(">Einstellungen<", fixed_text)
        self.assertIn(">Deutsch<", fixed_text)
        self.assertIn(">English<", fixed_text)

        token = self.csrf("/settings")
        switched = self.client.post(
            "/settings",
            data={"csrf_token": token, "action": "language", "language": "en"},
            headers={"Accept-Language": "de"},
            follow_redirects=True,
        )
        switched_text = switched.get_data(as_text=True)
        self.assertIn("Language saved.", switched_text)
        self.assertNotIn("Sprache gespeichert.", switched_text)
        self.assertIn('lang="en"', switched_text)

        token = self.csrf("/settings")
        back = self.client.post(
            "/settings",
            data={"csrf_token": token, "action": "language", "language": "de"},
            headers={"Accept-Language": "en"},
            follow_redirects=True,
        )
        back_text = back.get_data(as_text=True)
        self.assertIn("Sprache gespeichert.", back_text)
        self.assertNotIn("Language saved.", back_text)
        self.assertIn('lang="de"', back_text)

    def test_accept_language_matches_base_and_falls_back_to_english(self) -> None:
        self.assertEqual(negotiate("de-CH,en;q=0.5"), "de")
        self.assertEqual(negotiate("fr-CH,de;q=0.2"), "de")
        self.assertEqual(negotiate("en-US,en;q=0.8"), "en")
        self.assertEqual(negotiate("fr,it;q=0.5"), "en")
        self.assertEqual(negotiate("de;q=0,en;q=0.4"), "en")
        self.assertEqual(negotiate(""), "en")
        self.assertEqual(negotiate(None), "en")

    def test_anonymous_pages_follow_the_browser(self) -> None:
        english = self.app.test_client()
        english.environ_base["HTTP_ACCEPT_LANGUAGE"] = "en-GB,en;q=0.8"
        page = english.get("/login")
        text = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn('lang="en"', text)
        self.assertIn("Sign in with a passkey", text)
        self.assertIn("Accept-Language", page.headers["Vary"])
        self.assertEqual(page.headers["Cache-Control"], "no-store")

        unknown = self.app.test_client()
        unknown.environ_base["HTTP_ACCEPT_LANGUAGE"] = "fr-CH,it;q=0.3"
        fallback = unknown.get("/login")
        self.assertIn('lang="en"', fallback.get_data(as_text=True))
        self.assertIn("Sign in with a passkey", fallback.get_data(as_text=True))

    def test_user_language_overrides_the_browser(self) -> None:
        self.register()
        user = self.app.config["USERS"].get_by_username("ada")
        assert user is not None
        self.assertIsNone(user.language)
        token = self.csrf("/settings")
        saved = self.client.post(
            "/settings",
            data={"csrf_token": token, "action": "language", "language": "en"},
            headers={"Accept-Language": "de"},
        )
        self.assertEqual(saved.status_code, 302)
        stored = self.app.config["USERS"].get_by_username("ada")
        assert stored is not None
        self.assertEqual(stored.language, "en")
        page = self.client.get("/settings", headers={"Accept-Language": "de"})
        text = page.get_data(as_text=True)
        self.assertIn('lang="en"', text)
        self.assertIn("Settings", text)
        self.assertNotIn(">Einstellungen<", text)

        token = self.csrf("/settings")
        cleared = self.client.post(
            "/settings",
            data={"csrf_token": token, "action": "language", "language": ""},
        )
        self.assertEqual(cleared.status_code, 302)
        again = self.app.config["USERS"].get_by_username("ada")
        assert again is not None
        self.assertIsNone(again.language)
        german = self.client.get("/settings")
        self.assertIn('lang="de"', german.get_data(as_text=True))
        self.assertIn("Einstellungen", german.get_data(as_text=True))


class LanguageMigrationTests(ChronoTest):
    def test_v4_appends_language_without_dropping_users(self) -> None:
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "chronolog.db")
            db.connect()
            self.addCleanup(db.close)
            for version, description, statements in MIGRATIONS:
                if version >= 4:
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
                ) VALUES (1, 'ada', 'Ada', 'Lovelace', 'ada@example.com', 'hash', FALSE)
                """
            )
            run_migrations(db)
            row = db.fetchone("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
            self.assertEqual(int(row[0]), 4)
            user = UserRepository(db).get_by_id(1)
            assert user is not None
            self.assertEqual(user.username, "ada")
            self.assertIsNone(user.language)
