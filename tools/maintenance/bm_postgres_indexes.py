#!/usr/bin/env python3
"""Explicit, additive online index installation for the dedicated BM database.

No startup migrations, no table rewrites, no cluster-wide settings. The deploy
lock excludes other BM maintenance; normal bot traffic can continue. A failed
concurrent build may leave an invalid index; an explicit --repair-invalid run
can remove and rebuild only a matching invalid index from this fixed list.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from app.core.database_cutover import RECEIPT_QUERY, read_state, validate_receipt
from tools.maintenance import bm_deploy as deploy
from tools.maintenance.bm_postgres_migrate import rehearsal_lock

# Explicit NULL ordering matches the existing repository's ASC NULLS FIRST
# and its reverse DESC NULLS LAST. These are ordinary non-unique B-tree indexes.
INDEXES = (
    ('idx_bm_events_channel_ts', 'events', 'channel_id, ts NULLS FIRST'),
    ('idx_bm_events_channel_type_ts', 'events', 'channel_id, event_type, ts NULLS FIRST'),
    ('idx_bm_messages_channel_ts', 'messages', 'channel_id, ts NULLS FIRST'),
    ('idx_bm_messages_guild_author_ts', 'messages', 'guild_id, author_id, ts NULLS FIRST'),
    ('idx_bm_aura_ledger_guild_ts', 'aura_events_ledger', 'guild_id, ts NULLS FIRST'),
)
OPTIONS = ('-c timezone=UTC -c search_path=public,pg_catalog '
           '-c lock_timeout=5000 -c statement_timeout=120000 '
           '-c maintenance_work_mem=32MB -c max_parallel_maintenance_workers=0')
class IndexInstallError(RuntimeError):
    """Safe, fixed diagnostic; contains no connection details or row data."""


CATALOG = '''SELECT pg_get_indexdef(i.indexrelid) AS definition,
    i.indisvalid, i.indisready, i.indislive
    FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
    JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public' AND c.relname=%s'''


def expected_definition(spec):
    name, table, columns = spec
    return f'CREATE INDEX {name} ON public.{table} USING btree ({columns})'


def inspect_index(cur, spec):
    cur.execute(CATALOG, (spec[0],))
    row = cur.fetchone()
    if row is None:
        return 'missing'
    if row['definition'] != expected_definition(spec) or not row['indislive']:
        raise IndexInstallError(f'Unexpected index definition or state: {spec[0]}')
    return 'valid' if row['indisvalid'] and row['indisready'] else 'invalid'


def install(conn, *, expected_identity, repair_invalid=False):
    """Only called by the validated production CLI or isolated native smoke."""
    if not conn.autocommit:
        raise IndexInstallError('Concurrent index installation requires autocommit')
    with conn.cursor() as cur:
        cur.execute('SELECT current_database() AS database, current_user AS role')
        identity = cur.fetchone()
        if identity != dict(zip(('database', 'role'), expected_identity)):
            raise IndexInstallError('Unexpected index installation database identity')
        # Preflight the entire list before making any change. Never rely on
        # IF NOT EXISTS, which also accepts an invalid or conflicting index.
        states = {spec[0]: inspect_index(cur, spec) for spec in INDEXES}
        if not repair_invalid and 'invalid' in states.values():
            raise IndexInstallError('Matching invalid index found; inspect and rerun with --repair-invalid')
        for spec in INDEXES:
            name, table, columns = spec
            state = inspect_index(cur, spec)
            if state == 'valid':
                print(f'OK (existing): {name}', flush=True)
                continue
            if state == 'invalid':
                if not repair_invalid:
                    raise IndexInstallError(f'Invalid index: {name}')
                cur.execute(f'DROP INDEX CONCURRENTLY public.{name}')
            cur.execute(f'CREATE INDEX CONCURRENTLY {name} ON public.{table} USING btree ({columns})')
            if inspect_index(cur, spec) != 'valid':
                raise IndexInstallError(f'Index not valid after creation: {name}')
            print(f'OK (created): {name}', flush=True)
        for spec in INDEXES:
            if inspect_index(cur, spec) != 'valid':
                raise IndexInstallError(f'Final index verification failed: {spec[0]}')


def production_install(root, *, repair_invalid=False):
    from psycopg import connect
    from psycopg.rows import dict_row
    if os.geteuid() == 0:
        raise IndexInstallError('Run as the normal project user')
    if any(key.startswith('PG') for key in os.environ):
        raise IndexInstallError('Unexpected libpq environment; installation refused')
    if Path(deploy.git(root, 'rev-parse', '--show-toplevel').strip()) != root:
        raise IndexInstallError('Run from the Barcellometro repository root')
    with rehearsal_lock(root):
        deploy.check_cutover_for_deploy(root)
        deploy.disk_guard(root, 1024**3)
        target = deploy.postgres_backup_target(root)
        state = read_state(root)
        if target is None or state is None or state['phase'] != 'postgresql':
            raise IndexInstallError('Active PostgreSQL cutover required')
        with connect(host=target.host, hostaddr=target.host, port=target.port,
                     dbname=target.database, user=target.user, password=target.password,
                     sslmode='disable', connect_timeout=10, autocommit=True,
                     row_factory=dict_row, application_name='barcellometro-index-maintenance',
                     options=OPTIONS) as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT current_database() AS database, current_user AS role')
                if cur.fetchone() != {'database': 'barcellometro', 'role': 'barcellometro_app'}:
                    raise IndexInstallError('Unexpected PostgreSQL identity')
                cur.execute(RECEIPT_QUERY)
                validate_receipt(cur.fetchall(), state)
            install(conn, expected_identity=('barcellometro', 'barcellometro_app'),
                    repair_invalid=repair_invalid)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', required=True)
    parser.add_argument('--repair-invalid', action='store_true',
                        help='Rebuild only a matching invalid index from the fixed BM list')
    args = parser.parse_args()
    try:
        production_install(Path.cwd().resolve(), repair_invalid=args.repair_invalid)
    except KeyboardInterrupt:
        raise SystemExit('INDEX INSTALLATION INTERRUPTED: inspect index status before retrying') from None
    except IndexInstallError as exc:
        raise SystemExit(f"INDEX INSTALLATION BLOCKED: {exc}") from None
    except Exception as exc:
        # Never print a driver exception containing a DSN, parameters or data.
        print(f'INDEX INSTALLATION FAILED: {type(exc).__name__} SQLSTATE={getattr(exc, "sqlstate", None)}', flush=True)
        raise SystemExit('Inspect index validity with the performance audit; retry only after reviewing the failure.') from None
    print('POSTGRESQL INDEX INSTALLATION: PASS (5 valid indexes)', flush=True)


if __name__ == '__main__':
    main()
