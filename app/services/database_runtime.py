"""Backend selection and runtime boundary for the staged PostgreSQL migration.

Production requires a completed migration receipt and active local state.
Tools can instantiate an explicit repository for isolated tests.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from app.core.database_config import DatabaseConfig
from app.core.database_cutover import (require_live_backend, validate_receipt, RECEIPT_QUERY, DATABASE, ROLE)
from app.services.postgres_repository import PostgresRepository


def is_postgres(database: Any) -> bool:
    return isinstance(database, PostgresRepository)


def create_repository(config: DatabaseConfig, *, sqlite_path: str | None = None):
    if config.backend == 'postgresql':
        return PostgresRepository(config)
    from app.services.database import DatabaseService
    return DatabaseService(sqlite_path if sqlite_path is not None else config.sqlite_path)


def create_live_repository(config: DatabaseConfig, *, sqlite_path: str | None = None):
    # Keep a second gate for programmatic callers of create_bot, not just env.
    require_live_backend(config)
    return create_repository(config, sqlite_path=sqlite_path)


async def verify_postgres_schema(database: PostgresRepository, *, expected_database: str) -> None:
    """Read-only preflight, not a cutover authorization or a schema migration."""
    import re
    from app.services.postgres_schema_v1 import TABLE_NAMES
    if not re.fullmatch(r'barcellometro(?:_test_[a-z0-9_]+)?', expected_database):
        raise ValueError('Expected a dedicated Barcellometro database')
    row = await database.fetchone("SELECT current_database() AS name, current_setting('server_version_num') AS version")
    if not row or row['name'] != expected_database or int(row['version']) < 140000:
        raise RuntimeError('Unexpected PostgreSQL database or server version')
    rows = await database.fetchall("""SELECT tablename FROM pg_catalog.pg_tables
                                      WHERE schemaname = 'public'""")
    missing = sorted(set(TABLE_NAMES) - {r['tablename'] for r in rows})
    if missing:
        raise RuntimeError('PostgreSQL schema incomplete: ' + ', '.join(missing))
    if expected_database == DATABASE and {r['tablename'] for r in rows} != set(TABLE_NAMES):
        raise RuntimeError('Unexpected public table inventory in PostgreSQL production')


async def initialize_runtime_database(database: Any) -> None:
    if is_postgres(database):
        state = require_live_backend(database._config)
        await verify_postgres_schema(database, expected_database=DATABASE)
        row = await database.fetchone("SELECT current_user AS role")
        if not row or row['role'] != ROLE:
            raise RuntimeError('Unexpected PostgreSQL production role')
        try:
            validate_receipt(await database.fetchall(RECEIPT_QUERY), state)
        except Exception:
            raise RuntimeError('PostgreSQL migration receipt not verified; no SQLite fallback') from None
        return
    await database.initialize_schema()


def is_database_contention(exc: BaseException) -> bool:
    """Classify temporary lock conflicts only; never hide other DB errors."""
    if isinstance(exc, sqlite3.OperationalError):
        return 'database is locked' in str(exc).lower()
    return getattr(exc, 'sqlstate', None) in {'55P03', '40001', '40P01'}


def is_integrity_error(exc: BaseException) -> bool:
    # Voice startup may reconcile an existing active session. Do not mask
    # unrelated PostgreSQL constraints or connection failures.
    if isinstance(exc, sqlite3.IntegrityError):
        return True
    return (getattr(exc, 'sqlstate', None) == '23505'
            and getattr(getattr(exc, 'diag', None), 'constraint_name', None)
            in {'uniq_active_voice_session_per_channel', 'voice_sessions_voice_session_id_key'})
