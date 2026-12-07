"""WebAuthn registration, login, and passkey management."""

from __future__ import annotations

import base64
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional, Union

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.authentication.verify_authentication_response import VerifiedAuthentication
from webauthn.helpers import (
    base64url_to_bytes,
    bytes_to_base64url,
    parse_authentication_credential_json,
    parse_registration_credential_json,
)
from webauthn.helpers.cose import COSEAlgorithmIdentifier
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AttestationConveyancePreference,
    AuthenticationCredential,
    AuthenticatorSelectionCriteria,
    CredentialDeviceType,
    PublicKeyCredentialCreationOptions,
    PublicKeyCredentialDescriptor,
    PublicKeyCredentialRequestOptions,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.config import AppConfig
from app.db.connection import Database
from app.db.repositories import (
    Passkey,
    PasskeyRepository,
    SessionRepository,
    SessionRow,
    User,
    UserRepository,
)
from app.logger import log
from app.security import constant_time_equals, generate_token, verify_password
from app.services.auth_service import AuthService
from app.services.time_utils import now_local

RP_NAME = "ChronoLog"
CHALLENGE_TTL = timedelta(minutes=5)
STEP_UP_TTL = timedelta(minutes=5)
MAX_CREDENTIALS = 10
MAX_OPEN_CHALLENGES = 20
NAME_MAX_LEN = 64
CEREMONY_TIMEOUT_MS = 60_000

PURPOSE_LOGIN = "login"
PURPOSE_REGISTER = "register"
PURPOSE_STEP_UP = "step_up"

_SUPPORTED_ALGS = [COSEAlgorithmIdentifier.ECDSA_SHA_256]

PASSKEY_LOGIN_FAILED = "Anmeldung mit Passkey fehlgeschlagen."
ACCOUNT_LOCKED = "Ihr Benutzerkonto ist gesperrt. Bitte kontaktieren Sie einen Administrator."
STEP_UP_REQUIRED = "Bitte bestätigen Sie sich erneut, bevor Sie einen Passkey ändern."
STEP_UP_PASSWORD_WRONG = "Aktuelles Passwort ist falsch"
STEP_UP_FAILED = "Bestätigung mit Passkey fehlgeschlagen."
TOO_MANY_PASSKEYS = "Es sind bereits 10 Passkeys hinterlegt."
TOO_MANY_CHALLENGES = "Zu viele offene Passkey-Vorgänge. Bitte kurz warten."
PASSKEY_NAME_TOO_LONG = "Name darf höchstens 64 Zeichen lang sein."
PASSKEY_SAVE_FAILED = "Passkey konnte nicht gespeichert werden."
PASSKEY_NOT_FOUND = "Passkey nicht gefunden."
NO_PASSKEY = "Kein Passkey vorhanden."
NOT_SIGNED_IN = "Nicht angemeldet"

Options = Union[PublicKeyCredentialCreationOptions, PublicKeyCredentialRequestOptions]


@dataclass
class PasskeyCeremony:
    challenge_id: str
    options: Options


class _DuplicateCredential(Exception):
    pass


class _UseRejected(Exception):
    pass


class WebAuthnService:
    def __init__(
        self,
        users: UserRepository,
        sessions: SessionRepository,
        auth: AuthService,
        config: AppConfig,
        db: Database,
    ) -> None:
        self.users = users
        self.sessions = sessions
        self.auth = auth
        self.config = config
        self.db = db
        self.credentials = PasskeyRepository(db)

    def begin_registration(
        self, user: User, session_id: str, *, client_ip: str
    ) -> tuple[Optional[PasskeyCeremony], Optional[str]]:
        if not self.step_up_active(user, session_id):
            return None, STEP_UP_REQUIRED
        if self.credentials.count_for_user(user.id) >= MAX_CREDENTIALS:
            return None, TOO_MANY_PASSKEYS
        handle = self._ensure_user_handle(user)
        descriptors = self._descriptors_for(user.id)

        def build(challenge: bytes) -> PublicKeyCredentialCreationOptions:
            return generate_registration_options(
                rp_id=self.config.webauthn_rp_id,
                rp_name=RP_NAME,
                user_name=user.username,
                user_id=handle,
                user_display_name=f"{user.first_name} {user.last_name}".strip() or user.username,
                challenge=challenge,
                timeout=CEREMONY_TIMEOUT_MS,
                attestation=AttestationConveyancePreference.NONE,
                authenticator_selection=AuthenticatorSelectionCriteria(
                    resident_key=ResidentKeyRequirement.REQUIRED,
                    user_verification=UserVerificationRequirement.REQUIRED,
                ),
                exclude_credentials=descriptors,
                supported_pub_key_algs=_SUPPORTED_ALGS,
            )

        return self._issue_challenge(
            purpose=PURPOSE_REGISTER,
            user_id=user.id,
            client_ip=client_ip,
            build=build,
        )

    def finish_registration(
        self,
        user: User,
        session_id: str,
        credential: dict,
        *,
        challenge_id: str,
        name: str,
    ) -> tuple[Optional[Passkey], Optional[str]]:
        cleaned, name_error = _normalize_name(name)
        if name_error:
            return None, name_error
        if not self.step_up_active(user, session_id):
            return None, STEP_UP_REQUIRED
        if self.credentials.count_for_user(user.id) >= MAX_CREDENTIALS:
            return None, TOO_MANY_PASSKEYS
        challenge = self._consume_challenge(
            challenge_id, purpose=PURPOSE_REGISTER, user_id=user.id
        )
        if challenge is None:
            return None, PASSKEY_SAVE_FAILED
        try:
            parsed = parse_registration_credential_json(credential)
            verified = verify_registration_response(
                credential=parsed,
                expected_challenge=challenge,
                expected_rp_id=self.config.webauthn_rp_id,
                expected_origin=list(self.config.webauthn_origins),
                require_user_presence=True,
                require_user_verification=True,
                supported_pub_key_algs=_SUPPORTED_ALGS,
            )
        except WebAuthnException as exc:
            log.warning("Failed passkey registration for user id=%s: %s", user.id, exc)
            return None, PASSKEY_SAVE_FAILED

        credential_id = bytes_to_base64url(verified.credential_id)
        try:
            with self.db.transaction():
                if self.credentials.get_by_credential_id(credential_id) is not None:
                    raise _DuplicateCredential()
                stored = self.credentials.insert(
                    credential_id=credential_id,
                    user_id=user.id,
                    public_key=base64.b64encode(verified.credential_public_key).decode("ascii"),
                    sign_count=verified.sign_count,
                    transports=_transports(parsed),
                    aaguid=verified.aaguid,
                    name=cleaned,
                    backup_eligible=(
                        verified.credential_device_type == CredentialDeviceType.MULTI_DEVICE
                    ),
                    backup_state=bool(verified.credential_backed_up),
                )
        except _DuplicateCredential:
            log.warning("Passkey credential id already stored for user id=%s", user.id)
            return None, PASSKEY_SAVE_FAILED
        log.info("Passkey registered for user id=%s", user.id)
        return stored, None

    def begin_login(self, *, client_ip: str) -> tuple[Optional[PasskeyCeremony], Optional[str]]:
        def build(challenge: bytes) -> PublicKeyCredentialRequestOptions:
            return generate_authentication_options(
                rp_id=self.config.webauthn_rp_id,
                challenge=challenge,
                timeout=CEREMONY_TIMEOUT_MS,
                allow_credentials=[],
                user_verification=UserVerificationRequirement.REQUIRED,
            )

        return self._issue_challenge(
            purpose=PURPOSE_LOGIN,
            user_id=None,
            client_ip=client_ip,
            build=build,
        )

    def finish_login(
        self, credential: dict, *, challenge_id: str
    ) -> tuple[Optional[str], Optional[str], Optional[User]]:
        """Returns (session_id, error, user), same shape as AuthService.login."""
        challenge = self._consume_challenge(challenge_id, purpose=PURPOSE_LOGIN, user_id=None)
        if challenge is None:
            log.warning("Failed passkey login")
            return None, PASSKEY_LOGIN_FAILED, None
        parsed = _parse_assertion(credential)
        if parsed is None:
            log.warning("Failed passkey login")
            return None, PASSKEY_LOGIN_FAILED, None

        stored = self.credentials.get_by_credential_id(bytes_to_base64url(parsed.raw_id))
        owner = self.users.get_by_id(stored.user_id) if stored is not None else None
        if stored is None or owner is None:
            log.warning("Failed passkey login")
            return None, PASSKEY_LOGIN_FAILED, None
        verified = self._verify_assertion(parsed, stored, challenge, owner)
        if verified is None:
            log.warning("Failed passkey login for username=%s", owner.username)
            return None, PASSKEY_LOGIN_FAILED, owner
        if owner.is_locked:
            log.warning("Locked user passkey login attempt: %s", owner.username)
            return None, ACCOUNT_LOCKED, owner

        try:
            with self.db.transaction():
                self._store_use(stored.credential_id, verified)
                session_id = self.auth._open_session(owner)
        except _UseRejected:
            log.warning("Failed passkey login for username=%s", owner.username)
            return None, PASSKEY_LOGIN_FAILED, owner
        log.info("User logged in with passkey: %s", owner.username)
        return session_id, None, owner

    def begin_step_up(
        self, user: User, session_id: str, *, client_ip: str
    ) -> tuple[Optional[PasskeyCeremony], Optional[str]]:
        if self._session_for(user, session_id) is None:
            return None, NOT_SIGNED_IN
        descriptors = self._descriptors_for(user.id)
        if not descriptors:
            return None, NO_PASSKEY

        def build(challenge: bytes) -> PublicKeyCredentialRequestOptions:
            return generate_authentication_options(
                rp_id=self.config.webauthn_rp_id,
                challenge=challenge,
                timeout=CEREMONY_TIMEOUT_MS,
                allow_credentials=descriptors,
                user_verification=UserVerificationRequirement.REQUIRED,
            )

        return self._issue_challenge(
            purpose=PURPOSE_STEP_UP,
            user_id=user.id,
            client_ip=client_ip,
            build=build,
        )

    def finish_step_up(
        self,
        user: User,
        session_id: str,
        credential: dict,
        *,
        challenge_id: str,
    ) -> Optional[str]:
        if self._session_for(user, session_id) is None:
            return NOT_SIGNED_IN
        challenge = self._consume_challenge(
            challenge_id, purpose=PURPOSE_STEP_UP, user_id=user.id
        )
        if challenge is None:
            log.warning("Failed passkey step-up for user id=%s", user.id)
            return STEP_UP_FAILED
        parsed = _parse_assertion(credential)
        if parsed is None:
            log.warning("Failed passkey step-up for user id=%s", user.id)
            return STEP_UP_FAILED
        stored = self.credentials.get_by_credential_id(bytes_to_base64url(parsed.raw_id))
        owner = self.users.get_by_id(user.id)
        if stored is None or owner is None or stored.user_id != owner.id:
            log.warning("Failed passkey step-up for user id=%s", user.id)
            return STEP_UP_FAILED
        verified = self._verify_assertion(parsed, stored, challenge, owner)
        if verified is None:
            log.warning("Failed passkey step-up for user id=%s", user.id)
            return STEP_UP_FAILED
        try:
            with self.db.transaction():
                self._store_use(stored.credential_id, verified)
                self.sessions.set_step_up_until(session_id, now_local() + STEP_UP_TTL)
        except _UseRejected:
            log.warning("Failed passkey step-up for user id=%s", user.id)
            return STEP_UP_FAILED
        log.info("Passkey step-up succeeded for user id=%s", user.id)
        return None

    def confirm_step_up_password(self, user: User, session_id: str, password: str) -> Optional[str]:
        if self._session_for(user, session_id) is None:
            return NOT_SIGNED_IN
        if not verify_password(password or "", user.password_hash):
            log.warning("Failed passkey step-up for user id=%s", user.id)
            return STEP_UP_PASSWORD_WRONG
        self.sessions.set_step_up_until(session_id, now_local() + STEP_UP_TTL)
        return None

    def rename(self, user: User, credential_id: str, name: str) -> Optional[str]:
        cleaned, name_error = _normalize_name(name)
        if name_error:
            return name_error
        stored = self.credentials.get_by_credential_id(credential_id)
        if stored is None or stored.user_id != user.id:
            return PASSKEY_NOT_FOUND
        self.credentials.rename(credential_id, user.id, cleaned)
        log.info("Passkey renamed for user id=%s", user.id)
        return None

    def delete(self, user: User, session_id: str, credential_id: str) -> Optional[str]:
        if not self.step_up_active(user, session_id):
            return STEP_UP_REQUIRED
        stored = self.credentials.get_by_credential_id(credential_id)
        if stored is None or stored.user_id != user.id:
            return PASSKEY_NOT_FOUND
        self.credentials.delete(credential_id, user.id)
        log.info("Passkey deleted for user id=%s", user.id)
        return None

    def delete_all_for_user(self, user_id: int) -> int:
        count = self.credentials.count_for_user(user_id)
        if count:
            self.credentials.delete_for_user(user_id)
        return count

    def summaries(self, user_id: int, *, include_id: bool) -> list[dict]:
        rows = []
        for cred in self.credentials.list_for_user(user_id):
            row = {
                "name": cred.name,
                "kind": "synchronisiert" if cred.backup_eligible else "nur dieses Gerät",
                "created": _format_ts(cred.created_at),
                "last_used": _format_ts(cred.last_used_at) if cred.last_used_at else "—",
            }
            if include_id:
                row["credential_id"] = cred.credential_id
            rows.append(row)
        return rows

    def step_up_active(self, user: User, session_id: str) -> bool:
        sess = self._session_for(user, session_id)
        if sess is None or sess.step_up_until is None:
            return False
        return sess.step_up_until >= now_local()

    def _issue_challenge(
        self,
        *,
        purpose: str,
        user_id: Optional[int],
        client_ip: str,
        build: Callable[[bytes], Options],
    ) -> tuple[Optional[PasskeyCeremony], Optional[str]]:
        now = now_local()
        ip = (client_ip or "")[:64]
        self.credentials.delete_expired_challenges(now)
        if self.credentials.count_open_challenges(ip, now) >= MAX_OPEN_CHALLENGES:
            log.warning("Passkey challenge cap reached")
            return None, TOO_MANY_CHALLENGES
        challenge = secrets.token_bytes(32)
        options = build(challenge)
        challenge_id = generate_token(32)
        self.credentials.insert_challenge(
            challenge_id=challenge_id,
            challenge=bytes_to_base64url(challenge),
            user_id=user_id,
            purpose=purpose,
            client_ip=ip,
            expires_at=now + CHALLENGE_TTL,
        )
        return PasskeyCeremony(challenge_id=challenge_id, options=options), None

    def _consume_challenge(
        self, challenge_id: str, *, purpose: str, user_id: Optional[int]
    ) -> Optional[bytes]:
        """Delete the challenge on any use so the same assertion cannot be replayed."""
        with self.db.transaction():
            row = self.credentials.get_challenge(challenge_id)
            if row is None:
                return None
            self.credentials.delete_challenge(challenge_id)
            if row.purpose != purpose:
                return None
            if purpose != PURPOSE_LOGIN and row.user_id != user_id:
                return None
            if row.expires_at < now_local():
                return None
            try:
                return base64url_to_bytes(row.challenge)
            except Exception:
                log.warning("Passkey challenge could not be decoded")
                return None

    def _verify_assertion(
        self,
        parsed: AuthenticationCredential,
        stored: Passkey,
        challenge: bytes,
        owner: User,
    ) -> Optional[VerifiedAuthentication]:
        try:
            public_key = base64.b64decode(stored.public_key)
            verified = verify_authentication_response(
                credential=parsed,
                expected_challenge=challenge,
                expected_rp_id=self.config.webauthn_rp_id,
                expected_origin=list(self.config.webauthn_origins),
                credential_public_key=public_key,
                credential_current_sign_count=stored.sign_count,
                require_user_verification=True,
            )
        except WebAuthnException as exc:
            log.warning("Passkey assertion rejected for user id=%s: %s", owner.id, exc)
            return None
        handle = parsed.response.user_handle
        if handle is not None:
            expected = owner.webauthn_user_handle or ""
            if not constant_time_equals(bytes_to_base64url(handle), expected):
                log.warning("Passkey user handle mismatch for user id=%s", owner.id)
                return None
        return verified

    def _store_use(self, credential_id: str, verified: VerifiedAuthentication) -> None:
        current = self.credentials.get_by_credential_id(credential_id)
        if current is None or not _counter_ok(verified.new_sign_count, current.sign_count):
            raise _UseRejected()
        self.credentials.update_after_use(
            credential_id,
            verified.new_sign_count,
            bool(verified.credential_backed_up),
            now_local(),
        )

    def _session_for(self, user: User, session_id: str) -> Optional[SessionRow]:
        sess = self.sessions.get(session_id)
        if sess is None or sess.user_id != user.id:
            return None
        return sess

    def _ensure_user_handle(self, user: User) -> bytes:
        fresh = self.users.get_by_id(user.id)
        if fresh and fresh.webauthn_user_handle:
            return base64url_to_bytes(fresh.webauthn_user_handle)
        encoded = bytes_to_base64url(secrets.token_bytes(32))
        self.users.set_webauthn_user_handle(user.id, encoded)
        fresh = self.users.get_by_id(user.id)
        assert fresh is not None and fresh.webauthn_user_handle
        return base64url_to_bytes(fresh.webauthn_user_handle)

    def _descriptors_for(self, user_id: int) -> list[PublicKeyCredentialDescriptor]:
        descriptors: list[PublicKeyCredentialDescriptor] = []
        for cred in self.credentials.list_for_user(user_id):
            try:
                descriptors.append(
                    PublicKeyCredentialDescriptor(id=base64url_to_bytes(cred.credential_id))
                )
            except Exception:
                log.warning("Skipping unreadable passkey id for user id=%s", user_id)
        return descriptors


def _counter_ok(new_count: int, current: int) -> bool:
    """Same rule as py_webauthn: a non-zero counter must move forward."""
    if (new_count > 0 or current > 0) and new_count <= current:
        return False
    return True


def _format_ts(value) -> str:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y %H:%M")
    return "—"


def _normalize_name(name: str) -> tuple[str, Optional[str]]:
    cleaned = (name or "").strip()
    if len(cleaned) > NAME_MAX_LEN:
        return "", PASSKEY_NAME_TOO_LONG
    return cleaned or "Passkey", None


def _transports(parsed) -> str:
    transports = parsed.response.transports or []
    return ",".join(item.value for item in transports)


def _parse_assertion(credential: dict) -> Optional[AuthenticationCredential]:
    try:
        return parse_authentication_credential_json(credential)
    except WebAuthnException as exc:
        log.warning("Passkey assertion could not be parsed: %s", exc)
        return None
