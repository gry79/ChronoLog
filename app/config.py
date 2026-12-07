"""Application configuration loaded from YAML."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from app.logger import log

_RP_ID_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*$"
)


@dataclass
class AppConfig:
    db_file: str = "chronolog.db"
    allow_user_registration: bool = False
    session_timeout_idle_min: int = 120
    session_timeout_hard_min: int = 600
    web_port: int = 8080
    # Honor X-Forwarded-* only when a reverse proxy is actually in front.
    trust_proxy: bool = False
    # WebAuthn RP ID is a hostname. Origins are the browser-facing URLs.
    webauthn_rp_id: str = "localhost"
    webauthn_origins: tuple[str, ...] = ("http://localhost:8080",)
    config_path: str = "config.yaml"

    @property
    def db_path(self) -> Path:
        return Path(self.db_file).expanduser().resolve()


def load_config(config_path: str | Path) -> AppConfig:
    """Load configuration from a YAML file. Missing keys use defaults."""
    path = Path(config_path).expanduser().resolve()
    cfg = AppConfig(config_path=str(path))

    if not path.is_file():
        log.warning("Config file not found at %s – using defaults", path)
        return cfg

    with path.open("r", encoding="utf-8") as fh:
        data: dict[str, Any] = yaml.safe_load(fh) or {}

    if "db_file" in data:
        cfg.db_file = str(data["db_file"])
    if "allow_user_registration" in data:
        cfg.allow_user_registration = _as_bool(data["allow_user_registration"])
    if "session_timeout_idle_min" in data:
        cfg.session_timeout_idle_min = _as_int(
            data["session_timeout_idle_min"], "session_timeout_idle_min", 1, 100000
        )
    if "session_timeout_hard_min" in data:
        cfg.session_timeout_hard_min = _as_int(
            data["session_timeout_hard_min"], "session_timeout_hard_min", 1, 100000
        )
    if "web_port" in data:
        cfg.web_port = _as_int(data["web_port"], "web_port", 1, 65535)
    if "trust_proxy" in data:
        cfg.trust_proxy = _as_bool(data["trust_proxy"])

    rp_id = cfg.webauthn_rp_id
    origins: list[str] | tuple[str, ...] = cfg.webauthn_origins
    if "webauthn_rp_id" in data:
        rp_id = str(data["webauthn_rp_id"])
    if "webauthn_origins" in data:
        origins = _as_origin_list(data["webauthn_origins"])
    cfg.webauthn_rp_id, cfg.webauthn_origins = _validate_webauthn(rp_id, origins)

    # Resolve relative db_file against config file directory
    db = Path(cfg.db_file)
    if not db.is_absolute():
        cfg.db_file = str((path.parent / db).resolve())

    if cfg.session_timeout_idle_min > cfg.session_timeout_hard_min:
        raise ValueError("session_timeout_idle_min cannot exceed session_timeout_hard_min")

    log.info("Configuration loaded from %s", path)
    return cfg


def _as_bool(value: Any) -> bool:
    """Parse a YAML boolean. The string \"false\" must not become True."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _reject_ip(host: str, name: str) -> None:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return
    raise ValueError(f"{name} must be a domain name, not an IP address")


def _as_origin_list(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError("webauthn_origins must be a non-empty list")
    return [str(item) for item in value]


def _validate_webauthn(rp_id: Any, origins: list[str] | tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
    """RP ID and origins are explicit. They are not taken from the request host."""
    if not isinstance(rp_id, str):
        raise ValueError(f"Invalid webauthn_rp_id: {rp_id!r}")
    normalized_rp = rp_id.strip().lower()
    if not _RP_ID_RE.match(normalized_rp):
        raise ValueError(f"Invalid webauthn_rp_id: {rp_id!r}")
    _reject_ip(normalized_rp, "webauthn_rp_id")

    if not origins:
        raise ValueError("webauthn_origins must be a non-empty list")

    normalized: list[str] = []
    for origin in origins:
        normalized.append(_normalize_origin(str(origin), normalized_rp))
    return normalized_rp, tuple(normalized)


def _normalize_origin(origin: str, rp_id: str) -> str:
    parsed = urlparse(origin.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Invalid webauthn origin: {origin!r}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f"Invalid webauthn origin: {origin!r}")
    if parsed.path not in {"", "/"}:
        raise ValueError(f"Invalid webauthn origin: {origin!r}")
    host = parsed.hostname.lower()
    _reject_ip(host, "webauthn_origins")
    if host != rp_id and not host.endswith("." + rp_id):
        raise ValueError(f"webauthn origin {origin!r} is not hosted on RP ID {rp_id!r}")
    default_port = 443 if parsed.scheme == "https" else 80
    authority = host
    if parsed.port is not None and parsed.port != default_port:
        authority = f"{host}:{parsed.port}"
    return f"{parsed.scheme.lower()}://{authority}"


def _as_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid integer for {name}: {value!r}") from exc
    if not (minimum <= number <= maximum):
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return number
