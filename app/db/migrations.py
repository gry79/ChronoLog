"""Schema migrations – applied on startup, never destructive to user data."""

from __future__ import annotations

from app.db.connection import Database
from app.logger import log

# Each migration is (version, description, list of SQL statements).
# Migrations must be additive/safe. Data-changing migrations copy data carefully.
MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (
        1,
        "Initial schema",
        [
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                description VARCHAR NOT NULL,
                applied_at TIMESTAMP NOT NULL DEFAULT current_timestamp
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username VARCHAR NOT NULL UNIQUE,
                first_name VARCHAR NOT NULL,
                last_name VARCHAR NOT NULL,
                email VARCHAR NOT NULL,
                password_hash VARCHAR NOT NULL,
                is_admin BOOLEAN NOT NULL DEFAULT FALSE,
                is_locked BOOLEAN NOT NULL DEFAULT FALSE,
                chronos_id INTEGER,
                start_year INTEGER,
                start_month INTEGER,
                initial_balance DOUBLE NOT NULL DEFAULT 0.0,
                created_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
                updated_at TIMESTAMP NOT NULL DEFAULT current_timestamp
            )
            """,
            """
            CREATE SEQUENCE IF NOT EXISTS users_id_seq START 1
            """,
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id VARCHAR PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
                last_activity TIMESTAMP NOT NULL DEFAULT current_timestamp,
                expires_hard TIMESTAMP NOT NULL,
                csrf_token VARCHAR NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS chronos (
                id INTEGER PRIMARY KEY,
                name VARCHAR NOT NULL,
                daily_target_hours DOUBLE NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
                updated_at TIMESTAMP NOT NULL DEFAULT current_timestamp
            )
            """,
            """
            CREATE SEQUENCE IF NOT EXISTS chronos_id_seq START 1
            """,
            """
            CREATE TABLE IF NOT EXISTS chronos_special_days (
                id INTEGER PRIMARY KEY,
                chronos_id INTEGER NOT NULL,
                month INTEGER NOT NULL,
                day INTEGER NOT NULL,
                year INTEGER,
                target_hours DOUBLE NOT NULL,
                description VARCHAR NOT NULL DEFAULT ''
            )
            """,
            """
            CREATE SEQUENCE IF NOT EXISTS chronos_special_days_id_seq START 1
            """,
            """
            CREATE TABLE IF NOT EXISTS time_entries (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                entry_date DATE NOT NULL,
                time_from VARCHAR,
                time_to VARCHAR,
                description VARCHAR NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
                updated_at TIMESTAMP NOT NULL DEFAULT current_timestamp
            )
            """,
            """
            CREATE SEQUENCE IF NOT EXISTS time_entries_id_seq START 1
            """,
            """
            CREATE TABLE IF NOT EXISTS month_closures (
                user_id INTEGER NOT NULL,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                is_closed BOOLEAN NOT NULL DEFAULT FALSE,
                PRIMARY KEY (user_id, year, month)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS absences (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                date_from DATE NOT NULL,
                date_to DATE NOT NULL,
                hours DOUBLE,
                description VARCHAR NOT NULL DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
                updated_at TIMESTAMP NOT NULL DEFAULT current_timestamp
            )
            """,
            """
            CREATE SEQUENCE IF NOT EXISTS absences_id_seq START 1
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_time_entries_user_date
                ON time_entries(user_id, entry_date)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_absences_user
                ON absences(user_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_sessions_user
                ON sessions(user_id)
            """,
        ],
    ),
    (
        2,
        "Drop secondary indexes that can break DuckDB DELETE (ART index bug)",
        [
            # DuckDB 1.x can raise FatalException on DELETE with secondary indexes
            # ("Failed to delete all rows from index"). Primary keys remain.
            "DROP INDEX IF EXISTS idx_time_entries_user_date",
            "DROP INDEX IF EXISTS idx_absences_user",
            "DROP INDEX IF EXISTS idx_sessions_user",
        ],
    ),
    (
        3,
        "Passkey credentials, ceremonies, and step-up",
        [
            # No secondary indexes: DuckDB can fatal on DELETE when they exist.
            """
            CREATE TABLE IF NOT EXISTS webauthn_credentials (
                credential_id VARCHAR PRIMARY KEY,
                user_id INTEGER NOT NULL,
                public_key VARCHAR NOT NULL,
                sign_count BIGINT NOT NULL DEFAULT 0,
                transports VARCHAR NOT NULL DEFAULT '',
                aaguid VARCHAR NOT NULL DEFAULT '',
                name VARCHAR NOT NULL DEFAULT '',
                backup_eligible BOOLEAN NOT NULL DEFAULT FALSE,
                backup_state BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
                last_used_at TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS webauthn_challenges (
                id VARCHAR PRIMARY KEY,
                challenge VARCHAR NOT NULL,
                user_id INTEGER,
                purpose VARCHAR NOT NULL,
                client_ip VARCHAR NOT NULL DEFAULT '',
                expires_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT current_timestamp
            )
            """,
            """
            ALTER TABLE users ADD COLUMN IF NOT EXISTS webauthn_user_handle VARCHAR
            """,
            """
            ALTER TABLE sessions ADD COLUMN IF NOT EXISTS step_up_until TIMESTAMP
            """,
        ],
    ),
    (
        4,
        "Per-user UI language (empty means browser language)",
        [
            """
            ALTER TABLE users ADD COLUMN IF NOT EXISTS language VARCHAR
            """,
        ],
    ),
    (
        5,
        "Admin impersonation on the server session",
        [
            # Appended column only. user_id stays the real account.
            """
            ALTER TABLE sessions ADD COLUMN IF NOT EXISTS impersonated_user_id INTEGER
            """,
        ],
    ),
    (
        6,
        "Settings for scheduled database backups",
        [
            # Key/value only. No secondary index and no foreign key.
            """
            CREATE TABLE IF NOT EXISTS backup_settings (
                key VARCHAR PRIMARY KEY,
                value VARCHAR NOT NULL
            )
            """,
        ],
    ),
]


def _current_version(db: Database) -> int:
    try:
        row = db.fetchone(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        )
        return int(row[0]) if row else 0
    except Exception:
        # Table does not exist yet
        return 0


def run_migrations(db: Database) -> None:
    """Apply all pending migrations in order without data loss."""
    current = _current_version(db)
    pending = [m for m in MIGRATIONS if m[0] > current]

    if not pending:
        log.info("Database schema is up to date (version %s)", current)
        # Still try to drop known-bad indexes if a prior fatal left them broken
        _ensure_safe_indexes(db)
        _sync_sequences(db)
        return

    for version, description, statements in pending:
        log.info("Applying migration v%s: %s", version, description)
        for sql in statements:
            try:
                db.execute(sql)
            except Exception as exc:
                log.error("Migration v%s failed: %s – %s", version, sql, exc)
                try:
                    db.reconnect()
                except Exception:
                    pass
                raise RuntimeError(
                    f"Migration v{version} ({description}) failed"
                ) from exc
        # Ensure migrations table exists before insert (v1 creates it first)
        db.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (?, ?)
            """,
            [version, description],
        )
        log.info("Migration v%s applied successfully", version)

    log.info("All migrations complete (now at version %s)", pending[-1][0])
    _ensure_safe_indexes(db)
    _sync_sequences(db)


def _ensure_safe_indexes(db: Database) -> None:
    """Idempotent cleanup for DuckDB ART index DELETE issues."""
    for idx in (
        "idx_time_entries_user_date",
        "idx_absences_user",
        "idx_sessions_user",
    ):
        try:
            db.execute(f"DROP INDEX IF EXISTS {idx}")
        except Exception as exc:
            log.warning("Could not drop index %s: %s", idx, exc)
            try:
                db.reconnect()
            except Exception:
                pass


# table -> sequence (must stay in sync with Database.allocate_id)
_TABLE_SEQUENCES: tuple[tuple[str, str], ...] = (
    ("users", "users_id_seq"),
    ("chronos", "chronos_id_seq"),
    ("chronos_special_days", "chronos_special_days_id_seq"),
    ("time_entries", "time_entries_id_seq"),
    ("absences", "absences_id_seq"),
)


def _sync_sequences(db: Database) -> None:
    """
    Recreate sequences so nextval() starts after MAX(id).

    DuckDB has no setval(); sequences can lag behind existing rows (e.g. after
    restores or interrupted writes), causing duplicate primary key errors.
    """
    for table, sequence in _TABLE_SEQUENCES:
        try:
            row = db.fetchone(f"SELECT COALESCE(MAX(id), 0) FROM {table}")
            max_id = int(row[0]) if row else 0
            start = max(max_id + 1, 1)
            db.execute(f"DROP SEQUENCE IF EXISTS {sequence}")
            db.execute(f"CREATE SEQUENCE {sequence} START {start}")
            log.info("Synced sequence %s to start at %s (max %s.id=%s)", sequence, start, table, max_id)
        except Exception as exc:
            # Table may not exist yet on brand-new DBs mid-migration
            log.warning("Could not sync sequence %s: %s", sequence, exc)
            try:
                db.reconnect()
            except Exception:
                pass
