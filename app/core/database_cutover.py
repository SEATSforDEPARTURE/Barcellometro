"""Fail-closed production database selection and migration receipt.

The local state is private, not part of CODE snapshots, and is included in FULL.
Only the cutover tool may publish the active state. A pending/ready state blocks
both backends, including an accidental restart during configuration replacement.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit, unquote

STATE_FILE = '.bm-database-state.json'
DATABASE = 'barcellometro'
ROLE = 'barcellometro_app'
SCHEMA_VERSION = 1
PHASES = {'pending', 'ready', 'postgresql'}


def dsn_fingerprint(dsn):
    return hashlib.sha256(dsn.encode('utf-8')).hexdigest()


def validate_production_dsn(dsn):
    """Return only a boolean; never include connection credentials in errors."""
    try:
        parsed = urlsplit(dsn)
        raw_password = parsed.password or ''
        password = unquote(raw_password, errors='strict')
        return (all(33 <= ord(c) != 127 for c in dsn)
                and parsed.scheme in {'postgres', 'postgresql'}
                and parsed.hostname == '127.0.0.1' and parsed.port == 5432
                and parsed.path == '/' + DATABASE and parsed.username == ROLE
                and not parsed.query and not parsed.fragment
                and bool(re.fullmatch(r'(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+', raw_password))
                and bool(password) and all(32 <= ord(c) != 127 for c in password))
    except (ValueError, UnicodeError, TypeError):
        return False


def read_state(root=None):
    path = (Path.cwd() if root is None else Path(root)) / STATE_FILE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise RuntimeError('Database cutover state inaccessible; startup blocked') from None
    try:
        with os.fdopen(fd, 'r', encoding='utf-8') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > 8192):
                raise ValueError
            data = json.load(stream)
        if (not isinstance(data, dict) or data.get('version') != 1
                or data.get('phase') not in PHASES
                or not re.fullmatch(r'[0-9a-f]{32}', data.get('id', ''))
                or not re.fullmatch(r'[0-9a-f]{64}', data.get('dsn_sha256', ''))):
            raise ValueError
        return data
    except (ValueError, TypeError, OSError):
        raise RuntimeError('Invalid database cutover state; startup blocked') from None


def require_live_backend(config, root=None):
    # PostgreSQL-only runtime: even a missing local marker must never enable SQLite.
    if config.backend != 'postgresql':
        raise RuntimeError('SQLite startup blocked: PostgreSQL is required; no automatic rollback')
    state = read_state(root)
    if (state is None or state['phase'] != 'postgresql'
            or not validate_production_dsn(config.postgres_dsn)
            or state['dsn_sha256'] != dsn_fingerprint(config.postgres_dsn)):
        raise RuntimeError('PostgreSQL runtime is not enabled for this configuration. No SQLite fallback.')
    # libpq can otherwise silently use e.g. PGHOSTADDR or PGSERVICE.
    if any(key.startswith('PG') for key in os.environ):
        raise RuntimeError('Unexpected libpq environment variables; production startup blocked')
    return state


RECEIPT_DDL = (
    'CREATE SCHEMA bm_control',
    'REVOKE ALL ON SCHEMA bm_control FROM PUBLIC',
    '''CREATE TABLE bm_control.migration_receipt (
        id TEXT PRIMARY KEY,
        schema_version INTEGER NOT NULL,
        source_sha256 TEXT NOT NULL,
        table_count INTEGER NOT NULL,
        row_count BIGINT NOT NULL,
        identity_count INTEGER NOT NULL,
        migrated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )''',
)
RECEIPT_QUERY = '''SELECT id, schema_version, source_sha256, table_count, row_count, identity_count
                   FROM bm_control.migration_receipt'''


def validate_receipt(rows, state):
    if len(rows) != 1:
        raise RuntimeError('Missing or ambiguous PostgreSQL migration receipt')
    row = rows[0]
    if (row['id'] != state['id'] or row['schema_version'] != SCHEMA_VERSION
            or row['table_count'] != 67 or row['identity_count'] != 11
            or type(row['row_count']) is not int or row['row_count'] < 0
            or not re.fullmatch(r'[0-9a-f]{64}', row['source_sha256'])):
        raise RuntimeError('Invalid PostgreSQL migration receipt')
    return row
