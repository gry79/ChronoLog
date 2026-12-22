"""User settings routes."""

from __future__ import annotations

from flask import (
    Blueprint,
    abort,
    current_app,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from webauthn import options_to_json

from app.i18n import available_languages, negotiate, t
from app.logger import log
from app.security import validate_username
from app.services.time_utils import parse_decimal
from app.services.webauthn_service import (
    PASSKEY_NAME_TOO_LONG,
    STEP_UP_REQUIRED,
    TOO_MANY_CHALLENGES,
    TOO_MANY_PASSKEYS,
)
from app.web.helpers import (
    impersonation_active,
    SESSION_COOKIE,
    WEBAUTHN_COOKIE,
    clear_session_cookie,
    clear_webauthn_cookie,
    flash,
    login_required,
    load_current_user,
    require_csrf,
    set_webauthn_cookie,
)
from app.web.rate_limit import AttemptLimiter

bp = Blueprint("settings", __name__)


def _profile_from_user(user) -> dict:
    return {
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "chronos_id": "" if user.chronos_id is None else str(user.chronos_id),
        "start_year": "" if not user.start_year else str(user.start_year),
        "start_month": "" if not user.start_month else str(user.start_month),
        "initial_balance": f"{user.initial_balance:.1f}",
    }


def _posted_profile() -> dict:
    return {
        "username": request.form.get("username") or "",
        "first_name": request.form.get("first_name") or "",
        "last_name": request.form.get("last_name") or "",
        "chronos_id": request.form.get("chronos_id") or "",
        "start_year": request.form.get("start_year") or "",
        "start_month": request.form.get("start_month") or "",
        "initial_balance": request.form.get("initial_balance") or "",
    }


_TOO_MANY_ATTEMPTS = "Zu viele Anmeldeversuche. Bitte später erneut versuchen."
_STEP_UP_OK = "Bestätigt. Sie können jetzt Passkeys hinzufügen oder entfernen."


def _client_ip() -> str:
    return request.remote_addr or "unknown"


def _attempt_key(kind: str, name: str) -> str:
    return f"{kind}:{(name or '').strip().lower()}"


def _limiter() -> AttemptLimiter:
    return current_app.config["LOGIN_LIMIT"]


def _passkeys():
    return current_app.config["PASSKEYS"]


def _session_id() -> str:
    return request.cookies.get(SESSION_COOKIE) or ""


def _render_settings(user, profile, field_errors=None, password_error=""):
    service = _passkeys()
    return render_template(
        "settings.html",
        user=user,
        profile=profile,
        field_errors=field_errors or {},
        password_error=password_error,
        all_chronos=current_app.config["CHRONOS_REPO"].list_all(),
        csrf_token=g.csrf_token,
        active_nav="settings",
        passkeys=service.summaries(user.id, include_id=True),
        step_up_active=service.step_up_active(user, _session_id()),
    )


@bp.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    users = current_app.config["USERS"]
    chronos_repo = current_app.config["CHRONOS_REPO"]
    auth = current_app.config["AUTH"]
    user = users.get_by_id(g.current_user.id)

    if request.method == "POST":
        action = request.form.get("action", "profile")
        if action == "language":
            err = require_csrf()
            if err:
                flash(err, "error")
                return _render_settings(user, _profile_from_user(user))
            choice = (request.form.get("language") or "").strip()
            if choice and choice not in available_languages():
                flash("Unbekannte Sprache.", "error")
                return _render_settings(user, _profile_from_user(user))
            users.set_language(user.id, choice or None)
            # Flash is translated now and shown on the next request.
            g.lang = choice if choice else negotiate(request.headers.get("Accept-Language"))
            flash("Sprache gespeichert.", "success")
            return redirect(url_for("settings.settings"))

        if action == "password":
            if impersonation_active():
                abort(403)
            err = require_csrf()
            if err:
                flash(err, "error")
                return _render_settings(user, _profile_from_user(user), password_error=err)
            msg = auth.change_password(
                user,
                request.form.get("current_password", ""),
                request.form.get("new_password", ""),
                request.form.get("new_password_repeat", ""),
            )
            if msg:
                flash(msg, "error")
                return _render_settings(user, _profile_from_user(user), password_error=msg)
            flash("Passwort geändert. Bitte melden Sie sich erneut an.", "success")
            resp = make_response(redirect(url_for("auth.login")))
            return clear_session_cookie(resp)

        posted = _posted_profile()

        def fail(message: str, **errors):
            flash(message, "error")
            return _render_settings(user, posted, field_errors=errors)

        err = require_csrf()
        if err:
            return fail(err)

        username = posted["username"].strip()
        first_name = posted["first_name"].strip()
        last_name = posted["last_name"].strip()
        uerr = validate_username(username)
        if uerr:
            return fail(uerr, username=uerr)
        if users.username_exists(username, exclude_id=user.id):
            message = "Benutzername bereits vergeben."
            return fail(message, username=message)
        if not first_name or not last_name:
            message = "Vorname und Nachname sind erforderlich."
            errors = {}
            if not first_name:
                errors["first_name"] = "Vorname ist erforderlich."
            if not last_name:
                errors["last_name"] = "Nachname ist erforderlich."
            return fail(message, **errors)

        field_errors: dict[str, str] = {}
        start_year = None
        start_month = None
        chronos_id = None
        year_raw = posted["start_year"].strip()
        month_raw = posted["start_month"].strip()
        if year_raw:
            try:
                start_year = int(year_raw)
            except ValueError:
                field_errors["start_year"] = "Startjahr ist ungültig."
            else:
                if not (1970 <= start_year <= 2100):
                    field_errors["start_year"] = "Startjahr muss zwischen 1970 und 2100 liegen."
        if month_raw:
            try:
                start_month = int(month_raw)
            except ValueError:
                field_errors["start_month"] = "Startmonat ist ungültig."
            else:
                if not (1 <= start_month <= 12):
                    field_errors["start_month"] = "Startmonat muss zwischen 1 und 12 liegen."
        try:
            initial_balance = parse_decimal(posted["initial_balance"].strip() or "0")
        except ValueError:
            field_errors["initial_balance"] = "Ungültiges Zeitkonto."
            initial_balance = 0.0
        chronos_raw = posted["chronos_id"].strip()
        if chronos_raw:
            try:
                chronos_id = int(chronos_raw)
            except ValueError:
                field_errors["chronos_id"] = "Chronos nicht gefunden."
            else:
                if chronos_repo.get(chronos_id) is None:
                    field_errors["chronos_id"] = "Chronos nicht gefunden."
        if field_errors:
            message = next(iter(field_errors.values()))
            flash(message, "error")
            return _render_settings(user, posted, field_errors=field_errors)

        users.update_profile(
            user.id,
            username=username,
            first_name=first_name,
            last_name=last_name,
            chronos_id=chronos_id,
            start_year=start_year,
            start_month=start_month,
            initial_balance=initial_balance,
        )
        flash("Einstellungen gespeichert.", "success")
        return redirect(url_for("settings.settings"))

    return _render_settings(user, _profile_from_user(user))


def _json_user():
    """Return (user, session_id, error_response). error_response is set when logged out."""
    user, _sess = load_current_user()
    if user is None:
        return None, "", (jsonify({"error": t("Nicht angemeldet")}), 401)
    fresh = current_app.config["USERS"].get_by_id(user.id)
    if fresh is None:
        return None, "", (jsonify({"error": t("Nicht angemeldet")}), 401)
    return fresh, _session_id(), None


def _options_response(ceremony, error: str | None):
    if error or ceremony is None:
        status = 429 if error == TOO_MANY_CHALLENGES else 400
        return jsonify({"error": t(error or "Passkey konnte nicht gestartet werden.")}), status
    resp = current_app.response_class(options_to_json(ceremony.options), mimetype="application/json")
    return set_webauthn_cookie(resp, ceremony.challenge_id)


def _ceremony_body() -> tuple[dict, str]:
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        body = {}
    credential = body.get("credential")
    if not isinstance(credential, dict):
        credential = {}
    return credential, request.cookies.get(WEBAUTHN_COOKIE) or ""


@bp.route("/settings/passkeys/step-up", methods=["POST"])
@login_required
def passkey_step_up_password():
    if impersonation_active():
        abort(403)
    user = current_app.config["USERS"].get_by_id(g.current_user.id)
    err = require_csrf()
    if err:
        flash(err, "error")
        return _render_settings(user, _profile_from_user(user))
    ip = _client_ip()
    key = _attempt_key("stepup", user.username)
    if _limiter().is_blocked(ip, key):
        log.warning("Passkey step-up rate limit reached for username=%s", user.username)
        flash(_TOO_MANY_ATTEMPTS, "error")
        return _render_settings(user, _profile_from_user(user)), 429
    msg = _passkeys().confirm_step_up_password(user, _session_id(), request.form.get("password", ""))
    if msg:
        _limiter().record_failure(ip, key)
        flash(msg, "error")
        return _render_settings(user, _profile_from_user(user), password_error=msg)
    _limiter().record_success(key)
    flash(_STEP_UP_OK, "success")
    return redirect(url_for("settings.settings"))


@bp.route("/settings/passkeys/rename", methods=["POST"])
@login_required
def passkey_rename():
    if impersonation_active():
        abort(403)
    user = current_app.config["USERS"].get_by_id(g.current_user.id)
    err = require_csrf()
    if err:
        flash(err, "error")
        return redirect(url_for("settings.settings"))
    msg = _passkeys().rename(user, request.form.get("credential_id", ""), request.form.get("name", ""))
    flash(msg or "Passkey umbenannt.", "error" if msg else "success")
    return redirect(url_for("settings.settings"))


@bp.route("/settings/passkeys/delete", methods=["POST"])
@login_required
def passkey_delete():
    if impersonation_active():
        abort(403)
    user = current_app.config["USERS"].get_by_id(g.current_user.id)
    err = require_csrf()
    if err:
        flash(err, "error")
        return redirect(url_for("settings.settings"))
    msg = _passkeys().delete(user, _session_id(), request.form.get("credential_id", ""))
    flash(msg or "Passkey entfernt.", "error" if msg else "success")
    return redirect(url_for("settings.settings"))


@bp.route("/settings/passkeys/register/options", methods=["POST"])
def passkey_register_options():
    user, sid, denied = _json_user()
    if denied:
        return denied
    if impersonation_active():
        abort(403)
    err = require_csrf()
    if err:
        return jsonify({"error": t(err)}), 400
    ip = _client_ip()
    if _limiter().is_blocked(ip, _attempt_key("stepup", user.username)):
        log.warning("Passkey step-up rate limit reached for username=%s", user.username)
        return jsonify({"error": t(_TOO_MANY_ATTEMPTS)}), 429
    ceremony, error = _passkeys().begin_registration(user, sid, client_ip=ip)
    return _options_response(ceremony, error)


@bp.route("/settings/passkeys/register/verify", methods=["POST"])
def passkey_register_verify():
    user, sid, denied = _json_user()
    if denied:
        return denied
    if impersonation_active():
        abort(403)
    err = require_csrf()
    if err:
        return jsonify({"error": t(err)}), 400
    credential, challenge_id = _ceremony_body()
    body = request.get_json(silent=True)
    name = body.get("name", "") if isinstance(body, dict) else ""
    ip = _client_ip()
    key = _attempt_key("stepup", user.username)
    if _limiter().is_blocked(ip, key):
        log.warning("Passkey step-up rate limit reached for username=%s", user.username)
        return jsonify({"error": t(_TOO_MANY_ATTEMPTS)}), 429
    _stored, error = _passkeys().finish_registration(
        user, sid, credential, challenge_id=challenge_id, name=name
    )
    if error:
        if error not in {STEP_UP_REQUIRED, PASSKEY_NAME_TOO_LONG, TOO_MANY_PASSKEYS}:
            _limiter().record_failure(ip, key)
        status = 429 if error == TOO_MANY_CHALLENGES else 400
        resp = jsonify({"error": t(error)})
        resp.status_code = status
        return clear_webauthn_cookie(resp)
    _limiter().record_success(key)
    resp = jsonify({"ok": True})
    return clear_webauthn_cookie(resp)


@bp.route("/settings/passkeys/step-up/options", methods=["POST"])
def passkey_step_up_options():
    user, sid, denied = _json_user()
    if denied:
        return denied
    if impersonation_active():
        abort(403)
    err = require_csrf()
    if err:
        return jsonify({"error": t(err)}), 400
    ip = _client_ip()
    if _limiter().is_blocked(ip, _attempt_key("stepup", user.username)):
        log.warning("Passkey step-up rate limit reached for username=%s", user.username)
        return jsonify({"error": t(_TOO_MANY_ATTEMPTS)}), 429
    ceremony, error = _passkeys().begin_step_up(user, sid, client_ip=ip)
    return _options_response(ceremony, error)


@bp.route("/settings/passkeys/step-up/verify", methods=["POST"])
def passkey_step_up_verify():
    user, sid, denied = _json_user()
    if denied:
        return denied
    if impersonation_active():
        abort(403)
    err = require_csrf()
    if err:
        return jsonify({"error": t(err)}), 400
    credential, challenge_id = _ceremony_body()
    ip = _client_ip()
    key = _attempt_key("stepup", user.username)
    if _limiter().is_blocked(ip, key):
        log.warning("Passkey step-up rate limit reached for username=%s", user.username)
        return jsonify({"error": t(_TOO_MANY_ATTEMPTS)}), 429
    error = _passkeys().finish_step_up(user, sid, credential, challenge_id=challenge_id)
    if error:
        _limiter().record_failure(ip, key)
        resp = jsonify({"error": t(error)})
        resp.status_code = 400
        return clear_webauthn_cookie(resp)
    _limiter().record_success(key)
    resp = jsonify({"ok": True})
    return clear_webauthn_cookie(resp)
