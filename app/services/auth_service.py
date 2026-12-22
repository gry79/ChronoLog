"""Authentication and session management."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from app.config import AppConfig
from app.db.repositories import SessionRepository, SessionRow, User, UserRepository
from app.logger import log
from app.security import (
    generate_csrf_token,
    generate_token,
    hash_password,
    validate_password,
    validate_username,
    verify_password,
)
from app.services.time_utils import now_local

# Valid bcrypt hash so a missing user takes about as long as a real check.
_DUMMY_PASSWORD_HASH = hash_password("chronolog-dummy-password")


class AuthService:
    def __init__(
        self,
        users: UserRepository,
        sessions: SessionRepository,
        config: AppConfig,
    ) -> None:
        self.users = users
        self.sessions = sessions
        self.config = config

    def registration_allowed(self) -> bool:
        # First user may always register (becomes admin)
        if self.users.count() == 0:
            return True
        return bool(self.config.allow_user_registration)

    def register(
        self,
        username: str,
        first_name: str,
        last_name: str,
        email: str,
        password: str,
        password_repeat: str,
    ) -> tuple[Optional[User], Optional[str]]:
        if not self.registration_allowed():
            return None, "Registrierung ist deaktiviert"

        username = (username or "").strip()
        first_name = (first_name or "").strip()
        last_name = (last_name or "").strip()
        email = (email or "").strip()

        err = validate_username(username)
        if err:
            return None, err
        if not first_name or not last_name:
            return None, "Vorname und Nachname sind erforderlich"
        if not email:
            return None, "E-Mail ist erforderlich"
        if password != password_repeat:
            return None, "Passwörter stimmen nicht überein"
        pw_err = validate_password(password)
        if pw_err:
            return None, pw_err
        if self.users.username_exists(username):
            return None, "Benutzername ist bereits vergeben"

        is_first = self.users.count() == 0
        user = self.users.create(
            username=username,
            first_name=first_name,
            last_name=last_name,
            email=email,
            password_hash=hash_password(password),
            is_admin=is_first,
        )
        if is_first:
            log.info("First user created as administrator: %s", username)
        else:
            log.info("User registered: %s", username)
        return user, None

    def login(self, username: str, password: str) -> tuple[Optional[str], Optional[str], Optional[User]]:
        """
        Returns (session_id, error_message, user).
        Generic error for invalid credentials (OWASP).
        """
        username = (username or "").strip()
        self._purge_expired_sessions()
        user = self.users.get_by_username(username)
        if user is None:
            verify_password(password or "", _DUMMY_PASSWORD_HASH)
            log.warning("Failed login attempt for username=%s", username)
            return None, "Ungültige Login Daten", None
        if not verify_password(password, user.password_hash):
            log.warning("Failed login attempt for username=%s", username)
            return None, "Ungültige Login Daten", None
        if user.is_locked:
            log.warning("Locked user login attempt: %s", username)
            return None, "Ihr Benutzerkonto ist gesperrt. Bitte kontaktieren Sie einen Administrator.", None

        session_id = self._open_session(user)
        log.info("User logged in: %s", username)
        return session_id, None, user

    def _open_session(self, user: User) -> str:
        """Create a server-side session. Callers log why the user signed in."""
        session_id = generate_token(32)
        csrf = generate_csrf_token()
        hard = now_local() + timedelta(minutes=self.config.session_timeout_hard_min)
        self.sessions.create(session_id, user.id, hard, csrf)
        return session_id

    def logout(self, session_id: Optional[str]) -> None:
        if session_id:
            self.sessions.delete(session_id)
            log.info("Session invalidated")

    @staticmethod
    def _as_datetime(value) -> datetime:
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        return value

    def peek_session_status(self, session_id: Optional[str]) -> dict:
        """
        Check whether a session is still valid without updating last_activity.
        Used by the session watchdog so polling/SSE does not reset the idle timer.
        Invalidates the session when either timeout is exceeded.
        """
        if not session_id:
            return {"active": False, "reason": "none"}

        sess = self.sessions.get(session_id)
        if not sess:
            return {"active": False, "reason": "invalid"}

        now = now_local()
        idle_limit = timedelta(minutes=self.config.session_timeout_idle_min)
        last = self._as_datetime(sess.last_activity)
        hard = self._as_datetime(sess.expires_hard)

        if hard < now:
            self.sessions.delete(session_id)
            log.info("Session expired (hard timeout)")
            return {"active": False, "reason": "hard_timeout"}

        if last < now - idle_limit:
            self.sessions.delete(session_id)
            log.info("Session expired (idle timeout)")
            return {"active": False, "reason": "idle_timeout"}

        user = self.users.get_by_id(sess.user_id)
        if not user or user.is_locked:
            self.sessions.delete(session_id)
            return {"active": False, "reason": "locked"}

        remaining_idle = max(0.0, (last + idle_limit - now).total_seconds())
        remaining_hard = max(0.0, (hard - now).total_seconds())
        remaining = min(remaining_idle, remaining_hard)
        return {
            "active": True,
            "reason": None,
            "seconds_remaining": int(remaining),
            "seconds_idle": int(remaining_idle),
            "seconds_hard": int(remaining_hard),
        }

    def resolve_session(
        self, session_id: Optional[str], *, touch: bool = True
    ) -> tuple[Optional[User], Optional[SessionRow]]:
        status = self.peek_session_status(session_id)
        if not status.get("active"):
            return None, None

        sess = self.sessions.get(session_id)
        if not sess:
            return None, None
        user = self.users.get_by_id(sess.user_id)
        if not user:
            return None, None

        if sess.impersonated_user_id is not None:
            target = self.users.get_by_id(sess.impersonated_user_id)
            if user.is_admin and target is not None:
                user = target
            else:
                self.sessions.set_impersonation(session_id, None)
                log.info(
                    "Impersonation cleared admin_id=%s target_id=%s reason=invalid",
                    sess.user_id,
                    sess.impersonated_user_id,
                )
                sess = self.sessions.get(session_id) or sess

        if touch:
            self.sessions.touch(session_id)
        return user, sess

    def change_password(
        self, user: User, current: str, new_pw: str, new_repeat: str
    ) -> Optional[str]:
        if not verify_password(current, user.password_hash):
            return "Aktuelles Passwort ist falsch"
        if new_pw != new_repeat:
            return "Passwörter stimmen nicht überein"
        err = validate_password(new_pw)
        if err:
            return err
        self.users.update_password(user.id, hash_password(new_pw))
        self.sessions.delete_for_user(user.id)
        log.info("Password changed for user id=%s", user.id)
        return None

    def _purge_expired_sessions(self) -> None:
        cutoff = now_local() - timedelta(minutes=self.config.session_timeout_idle_min)
        self.sessions.delete_expired(cutoff)

    def admin_reset_password(self, user_id: int, new_pw: str) -> Optional[str]:
        err = validate_password(new_pw)
        if err:
            return err
        self.users.update_password(user_id, hash_password(new_pw))
        self.sessions.delete_for_user(user_id)
        log.info("Admin reset password for user id=%s", user_id)
        return None
