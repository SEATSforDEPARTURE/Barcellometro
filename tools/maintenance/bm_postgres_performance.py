#!/usr/bin/env python3
"""One-off, read-only PostgreSQL performance audit; no Discord/AI or data export.

Run as the project user from its root. Only aggregate stats and redacted plan
metrics are printed. No index is created and no statistics are reset.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

from app.core.database_cutover import RECEIPT_QUERY, read_state, validate_receipt
from tools.maintenance import bm_deploy as deploy

# These statements mirror existing PostgresRepository methods. Samples are
# bound parameters, not interpolated into SQL or printed in the report.
PROBES = {
    'messages_channel_window': ('messages', '''SELECT * FROM messages
        WHERE channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
        ORDER BY ts ASC NULLS FIRST LIMIT %s'''),
    'messages_user_window': ('messages', '''SELECT COUNT(*) AS total FROM messages
        WHERE guild_id = %s AND author_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0'''),
    'messages_channel_coverage': ('messages', '''SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts FROM messages
        WHERE channel_id = %s AND COALESCE(is_deleted, 0) = 0'''),
    'events_channel_window': ('events', '''SELECT * FROM events WHERE channel_id = %s AND ts >= %s AND ts <= %s
        ORDER BY ts ASC NULLS FIRST LIMIT %s'''),
    'events_latest_privacy': ('events', '''SELECT ts, event_type, actor_id, meta_json FROM events
        WHERE channel_id = %s AND ts <= %s AND event_type IN (%s, %s)
        ORDER BY ts DESC NULLS LAST LIMIT 1'''),
    'aura_guild_window': ('aura_events_ledger', '''SELECT * FROM aura_events_ledger
        WHERE guild_id = %s AND ts >= %s AND ts <= %s ORDER BY ts ASC NULLS FIRST'''),
    'barcello_history': ('barcello_snapshots', '''SELECT window_end_ts, score FROM barcello_snapshots
        WHERE guild_id = %s AND channel_id = %s AND window_minutes = %s AND window_end_ts < %s
        ORDER BY window_end_ts DESC NULLS FIRST LIMIT %s'''),
    'aura_covering_window': ('aura_results', '''SELECT * FROM aura_results
        WHERE guild_id = %s AND user_id = %s AND period_start <= %s AND period_end >= %s
        AND channel_id IS NOT DISTINCT FROM %s ORDER BY computed_at DESC NULLS LAST LIMIT 1'''),
}
SAMPLES = {
    'messages': '''SELECT guild_id, channel_id, author_id, ts FROM messages
        WHERE guild_id IS NOT NULL AND channel_id IS NOT NULL AND author_id IS NOT NULL AND ts IS NOT NULL
        AND COALESCE(is_deleted, 0) = 0 ORDER BY ts DESC NULLS LAST LIMIT 1''',
    'events': '''SELECT channel_id, ts FROM events WHERE channel_id IS NOT NULL AND ts IS NOT NULL
        ORDER BY ts DESC NULLS LAST LIMIT 1''',
    'aura_events_ledger': '''SELECT guild_id, ts FROM aura_events_ledger WHERE guild_id IS NOT NULL AND ts IS NOT NULL
        ORDER BY ts DESC NULLS LAST LIMIT 1''',
    'barcello_snapshots': '''SELECT guild_id, channel_id, window_minutes, window_end_ts FROM barcello_snapshots
        ORDER BY window_end_ts DESC NULLS LAST LIMIT 1''',
    'aura_results': '''SELECT guild_id, user_id, channel_id, period_start, period_end FROM aura_results
        ORDER BY computed_at DESC NULLS LAST LIMIT 1''',
}
TABLE_STATS = '''SELECT relname, pg_total_relation_size(relid) AS total_bytes,
    pg_table_size(relid) AS table_bytes, pg_indexes_size(relid) AS index_bytes,
    n_live_tup, n_dead_tup, seq_scan, seq_tup_read, idx_scan, idx_tup_fetch,
    last_analyze, last_autoanalyze, last_autovacuum
    FROM pg_stat_user_tables WHERE schemaname = 'public' ORDER BY total_bytes DESC'''
INDEX_STATS = '''SELECT s.relname, s.indexrelname, pg_relation_size(s.indexrelid) AS bytes,
    s.idx_scan, s.idx_tup_read, s.idx_tup_fetch, i.indisvalid, i.indisready,
    i.indisunique, i.indisprimary
    FROM pg_stat_user_indexes s JOIN pg_index i ON i.indexrelid = s.indexrelid
    WHERE s.schemaname = 'public' ORDER BY s.relname, s.indexrelname'''
DB_STATS = '''SELECT stats_reset, xact_commit, xact_rollback, blks_read, blks_hit,
    temp_files, temp_bytes, deadlocks, pg_database_size(datname) AS database_bytes
    FROM pg_stat_database WHERE datname = current_database()'''


def start_of_window(ts, days):
    value = datetime.fromisoformat(ts.replace('Z', '+00:00'))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return (value - timedelta(days=days)).isoformat()


def probe_params(name, row, days):
    if name == 'barcello_history':
        return (row['guild_id'], row['channel_id'], row['window_minutes'], row['window_end_ts'], 48)
    if name == 'aura_covering_window':
        return (row['guild_id'], row['user_id'], row['period_start'], row['period_end'], row['channel_id'])
    if name == 'messages_channel_coverage':
        return (row['channel_id'],)
    if name == 'events_latest_privacy':
        return (row['channel_id'], row['ts'], 'voice.privacy_on', 'voice.privacy_off')
    start, end = start_of_window(row['ts'], days), row['ts']
    if name == 'messages_user_window':
        return (row['guild_id'], row['author_id'], start, end)
    if name == 'aura_guild_window':
        return (row['guild_id'], start, end)
    return (row['channel_id'], start, end, 1000)


def plan_metrics(document):
    """Strict allowlist: never output Filter, Index Cond, Output or parameters."""
    if isinstance(document, str):
        document = json.loads(document)
    plan = document[0]
    nodes = []
    def walk(node):
        keys = ('Node Type', 'Relation Name', 'Index Name', 'Actual Rows', 'Actual Loops',
                'Plan Rows', 'Rows Removed by Filter', 'Rows Removed by Index Recheck')
        nodes.append({k: node[k] for k in keys if k in node})
        for child in node.get('Plans', []):
            walk(child)
    walk(plan['Plan'])
    root = plan['Plan']
    return {'planning_ms': plan.get('Planning Time'), 'execution_ms': plan.get('Execution Time'),
            'shared_hit_blocks': root.get('Shared Hit Blocks'),
            'shared_read_blocks': root.get('Shared Read Blocks'),
            'temp_read_blocks': root.get('Temp Read Blocks'),
            'temp_written_blocks': root.get('Temp Written Blocks'), 'nodes': nodes}


def safe_error(exc):
    return {'error_type': type(exc).__name__, 'sqlstate': getattr(exc, 'sqlstate', None)}


def collect(conn, *, days=7, analyze=False):
    if not 1 <= days <= 30 or not conn.autocommit:
        raise ValueError('Audit requires autocommit and a 1–30 day window')
    with conn.cursor() as cur:
        cur.execute("SHOW transaction_read_only")
        if next(iter(cur.fetchone().values())) != 'on':
            raise RuntimeError('Audit refused: read-only session required')
        report = {'window_days': days, 'analyze': analyze, 'database': {}, 'tables': [], 'indexes': [], 'probes': {}}
        for key, query in [('database', DB_STATS), ('tables', TABLE_STATS), ('indexes', INDEX_STATS)]:
            cur.execute(query)
            report[key] = cur.fetchone() if key == 'database' else cur.fetchall()
        samples = {}
        for table, query in SAMPLES.items():
            try:
                cur.execute(query)
                samples[table] = cur.fetchone()
            except Exception as exc:
                samples[table] = safe_error(exc)
        explain = 'EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) ' if analyze else 'EXPLAIN (FORMAT JSON) '
        for name, (table, sql) in PROBES.items():
            sample = samples[table]
            if sample is None:
                report['probes'][name] = {'skipped': 'no suitable row'}
                continue
            if 'error_type' in sample:
                report['probes'][name] = sample
                continue
            try:
                cur.execute(explain + sql, probe_params(name, sample, days))
                report['probes'][name] = plan_metrics(next(iter(cur.fetchone().values())))
            except Exception as exc:
                report['probes'][name] = safe_error(exc)
        return report


READ_ONLY_OPTIONS = '-c default_transaction_read_only=on -c statement_timeout=3000 -c lock_timeout=1000 -c timezone=UTC -c search_path=public,pg_catalog -c work_mem=2MB -c max_parallel_workers_per_gather=0'


def production_report(root, *, days=7, analyze=False):
    from psycopg import connect
    from psycopg.rows import dict_row
    if any(key.startswith('PG') for key in os.environ):
        raise RuntimeError('Unexpected libpq environment; audit refused')
    deploy.check_cutover_for_deploy(root)
    target = deploy.postgres_backup_target(root)
    state = read_state(root)
    if target is None or state is None or state['phase'] != 'postgresql':
        raise RuntimeError('Active PostgreSQL cutover required')
    with connect(host=target.host, hostaddr=target.host, port=target.port, dbname=target.database,
                 user=target.user, password=target.password, sslmode='disable', connect_timeout=10,
                 autocommit=True, row_factory=dict_row, application_name='barcellometro-performance-audit',
                 options=READ_ONLY_OPTIONS) as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT current_database() AS database, current_user AS role')
            if cur.fetchone() != {'database': 'barcellometro', 'role': 'barcellometro_app'}:
                raise RuntimeError('Unexpected PostgreSQL identity')
            cur.execute(RECEIPT_QUERY)
            validate_receipt(cur.fetchall(), state)
        return collect(conn, days=days, analyze=analyze)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--days', type=int, choices=range(1,31), default=7)
    parser.add_argument('--analyze', action='store_true', help='Execute bounded read-only probes for actual timings')
    args = parser.parse_args()
    try:
        report = production_report(Path.cwd(), days=args.days, analyze=args.analyze)
    except Exception as exc:
        # Never print a DSN, sampled data or an exception containing query parameters.
        print(json.dumps({'audit_failed': safe_error(exc)}))
        return 1
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
