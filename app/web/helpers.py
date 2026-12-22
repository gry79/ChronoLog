"""Shared request helpers for routes."""

from __future__ import annotations

from functools import wraps
from typing import Callable, Optional

from flask import (
    current_app,
    g,
    redirect,
    request,
    url_for,
    abort,
)

from app.db.repositories import SessionRow, User
from app.i18n import t
from app.logger import log
from app.security import constant_time_equals


SESSION_COOKIE = "chronolog_session"
WEBAUTHN_COOKIE = "chronolog_webauthn"
WEBAUTHN_COOKIE_MAX_AGE = 300


def get_auth():
    return current_app.config["AUTH"]


def get_config():
    return current_app.config["APP_CONFIG"]


def load_current_user() -> tuple[Optional[User], Optional[SessionRow]]:
    sid = request.cookies.get(SESSION_COOKIE)
    user, sess = get_auth().resolve_session(sid)
    g.current_user = user
    g.user = user
    g.session_row = sess
    g.csrf_token = sess.csrf_token if sess else None
    g.impersonator = None
    if user is not None and sess is not None and sess.impersonated_user_id is not None:
        real = current_app.config["USERS"].get_by_id(sess.user_id)
        if real is not None and real.id != user.id:
            g.impersonator = real
    return user, sess


def login_required(view: Callable):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user, _ = load_current_user()
        if not user:
            return redirect(url_for("auth.login"))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view: Callable):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user, _ = load_current_user()
        if not user:
            return redirect(url_for("auth.login"))
        if getattr(g, "impersonator", None) is not None:
            log.warning(
                "Denied admin access during impersonation admin id=%s path=%s",
                g.impersonator.id,
                request.path,
            )
            abort(403)
        if not user.is_admin:
            log.warning("Denied admin access for user id=%s path=%s", user.id, request.path)
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def flash(message, category: str = "message"):
    """Flash a message after translating a German source string."""
    from flask import flash as flask_flash

    flask_flash(t(message) if isinstance(message, str) else message, category)


def impersonation_active() -> bool:
    return getattr(g, "impersonator", None) is not None


def require_csrf() -> Optional[str]:
    """Validate CSRF token from form or header. Returns a translated error or None."""
    sess: Optional[SessionRow] = getattr(g, "session_row", None)
    if not sess:
        return t("Nicht angemeldet")
    token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
    if not token or not constant_time_equals(token, sess.csrf_token):
        return t("Ungültiges CSRF-Token")
    return None


def set_session_cookie(response, session_id: str):
    cfg = get_config()
    max_age = cfg.session_timeout_hard_min * 60
    response.set_cookie(
        SESSION_COOKIE,
        session_id,
        max_age=max_age,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
        path="/",
    )
    return response


def set_webauthn_cookie(response, challenge_id: str):
    """Bind a ceremony to this browser. The value is the challenge row id, not the challenge."""
    response.set_cookie(
        WEBAUTHN_COOKIE,
        challenge_id,
        max_age=WEBAUTHN_COOKIE_MAX_AGE,
        httponly=True,
        samesite="Strict",
        secure=request.is_secure,
        path="/",
    )
    return response


def clear_webauthn_cookie(response):
    response.set_cookie(
        WEBAUTHN_COOKIE,
        "",
        max_age=0,
        httponly=True,
        samesite="Strict",
        secure=request.is_secure,
        path="/",
    )
    return response


def clear_session_cookie(response):
    response.set_cookie(
        SESSION_COOKIE,
        "",
        max_age=0,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
        path="/",
    )
    return response
