#!/usr/bin/env python3
"""Explicit, two-step production cutover. Never starts Discord or deletes data.

prepare: stop all three instances, backup SQLite/envs, COPY/verify, dump PG,
         replace instance database settings while startup is fenced.
activate: recheck the receipt/backups/config, then permit PostgreSQL startup.
abort: before activate ONLY, restore original instance files; leave services
       stopped and retain both databases and all backups for inspection.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import stat
import tempfile
from datetime import datetime, timezone
import uuid
from urllib.parse import quote as urlquote

from app.core.database_cutover import (DATABASE, ROLE, STATE_FILE, SCHEMA_VERSION,
    RECEIPT_DDL, RECEIPT_QUERY, dsn_fingerprint, read_state, validate_production_dsn,
    validate_receipt)
from tools.maintenance import bm_deploy as deploy
from tools.maintenance import bm_postgres_migrate as migration

INSTANCES = ('main.env', 'worker1.env', 'worker2.env')
PG_PARENT = Path('/var/lib/postgresql')
DB_SETTINGS = re.compile(r'^\s*(?:export\s+)?(?:BM_DB_BACKEND|BM_POSTGRES_DSN)\s*=')
require = migration.require


def sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, data):
    """Private atomic replacement; never truncate an existing config."""
    fd, filename = tempfile.mkstemp(prefix='.bm-cutover-', suffix='.tmp', dir=path.parent)
    temp = Path(filename)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        sync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def write_json(path, value):
    atomic_write(path, (json.dumps(value, indent=2, sort_keys=True) + '\n').encode())


def private_file(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid(),
            f'Expected an owned regular file: {path.name}')
    return path


def read_private_json(path):
    private_file(path)
    require(path.stat().st_mode & 0o077 == 0, 'Private backup metadata permissions invalid')
    return json.loads(path.read_text(encoding='utf-8'))


def backup_directory(root, state):
    folder = root / 'BM_snapshots' / ('cutover-' + state['id'])
    info = folder.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and info.st_mode & 0o077 == 0, 'Invalid private cutover directory')
    return folder


def edited_env(raw, dsn):
    require(validate_production_dsn(dsn), 'Invalid dedicated PostgreSQL DSN')
    # Retain every other setting byte-for-byte, including comments and tokens.
    # Only complete single-line assignments are supported for database fields.
    lines = raw.decode('utf-8').splitlines(keepends=True)
    kept = ''.join(line for line in lines if not DB_SETTINGS.match(line))
    if kept and not kept.endswith('\n'):
        kept += '\n'
    return (kept + '\n# Barcellometro verified PostgreSQL cutover\nBM_DB_BACKEND=postgresql\n'
            + 'BM_POSTGRES_DSN=' + dsn + '\n').encode('utf-8')


def ensure_stopped():
    require(not any(deploy.active(unit) for unit in (*deploy.UNITS, deploy.LEGACY_UNIT)),
            'All Barcellometro services must remain stopped')


def stop_instances():
    require(not deploy.active(deploy.LEGACY_UNIT), 'Legacy Barcellometro service is active')
    deploy.service('stop', deploy.UNITS)
    ensure_stopped()


def file_signature(source):
    # Detect external writes/checkpoints after prepare. A false positive is
    # deliberately a block, not permission to discard untransferred writes.
    result = {}
    for suffix in ('', '-wal', '-journal'):
        path = Path(str(source) + suffix)
        if path.exists() or path.is_symlink():
            info = private_file(path).stat()
            result[suffix] = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
    return result


def connection(target):
    from psycopg import connect
    return connect(host=target.host, hostaddr=target.host, port=target.port,
                   dbname=target.database, user=target.user, password=target.password,
                   sslmode='disable', connect_timeout=10, autocommit=False,
                   application_name='barcellometro-cutover',
                   options='-c timezone=UTC -c search_path=public,pg_catalog -c statement_timeout=1800000 -c lock_timeout=5000')


def target_preflight(conn, *, empty, exclusive=True):
    """No administrative changes; verify an explicitly provisioned dedicated DB."""
    with conn.cursor() as cur:
        cur.execute("""SELECT current_database(), current_user, current_setting('server_version_num'),
            inet_server_addr()::text, inet_server_port(), pg_encoding_to_char(d.encoding),
            d.datcollate, d.datctype, pg_get_userbyid(d.datdba),
            r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolreplication, r.rolbypassrls
            FROM pg_database d JOIN pg_roles r ON r.rolname=current_user
            WHERE d.datname=current_database()""")
        row = cur.fetchone()
        require(row is not None and tuple(row[:2]) == (DATABASE, ROLE)
                and 140000 <= int(row[2]) < 150000
                and row[3] in ('127.0.0.1', '127.0.0.1/32') and row[4] == 5432
                and tuple(row[5:9]) == ('UTF8', 'C', 'C', ROLE)
                and not any(row[9:]), 'Dedicated PostgreSQL target, ownership, locale or role mismatch')
        if exclusive:
            cur.execute("SELECT COUNT(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()")
            require(cur.fetchone()[0] == 0, 'Other sessions are connected to the dedicated database')
        if empty:
            cur.execute("""SELECT COUNT(*) FROM pg_namespace WHERE nspname NOT IN
                        ('public','information_schema','pg_catalog') AND nspname NOT LIKE 'pg_%'""")
            require(cur.fetchone()[0] == 0, 'Target has an unexpected schema; no overwrite allowed')
            cur.execute("""SELECT COUNT(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                        WHERE n.nspname='public'""")
            require(cur.fetchone()[0] == 0, 'Target database not empty; no overwrite allowed')


def create_receipt(conn, state, result, source_sha):
    with conn.cursor() as cur:
        for statement in RECEIPT_DDL:
            cur.execute(statement)
        cur.execute('''INSERT INTO bm_control.migration_receipt
                    (id,schema_version,source_sha256,table_count,row_count,identity_count)
                    VALUES (%s,%s,%s,%s,%s,%s)''',
                    (state['id'], SCHEMA_VERSION, source_sha, result['tables'], result['rows'], result['identities']))


def verify_receipt(conn, state):
    from psycopg.rows import dict_row
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(RECEIPT_QUERY)
        row = validate_receipt(cur.fetchall(), state)
        cur.execute("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname='public'")
        require({r['tablename'] for r in cur.fetchall()} == set(migration.TABLE_NAMES), 'Target table inventory mismatch')
        return row


def prepare(root, password):
    require(read_state(root) is None, 'Existing cutover state: inspect or abort before retrying')
    require(password and all(32 <= ord(c) != 127 for c in password), 'Invalid database password')
    dsn = f'postgresql://{ROLE}:{urlquote(password, safe="")}@127.0.0.1:5432/{DATABASE}'
    require(validate_production_dsn(dsn), 'Invalid dedicated PostgreSQL DSN')
    target = deploy.production_pg_target(dsn)
    # Reject duplicate/unparseable database assignments before changing files.
    originals = {name: private_file(root / name).read_bytes() for name in INSTANCES}
    for name in INSTANCES:
        deploy.pg_config_values(root / name)
    changed = {name: edited_env(raw, dsn) for name, raw in originals.items()}
    source, required = migration.preflight_source(root, root / 'BM_snapshots')
    require(shutil.disk_usage(PG_PARENT).free >= required, 'Insufficient space on PostgreSQL filesystem')
    # Credentials, role, locale and empty target are checked before downtime.
    with connection(target) as conn:
        target_preflight(conn, empty=True)
    state = {'version': 1, 'phase': 'pending', 'id': uuid.uuid4().hex,
             'dsn_sha256': dsn_fingerprint(dsn)}
    folder = root / 'BM_snapshots' / ('cutover-' + state['id'])
    folder.mkdir(mode=0o700)
    sync_dir(folder.parent)
    original_hashes = {}
    for name, raw in originals.items():
        atomic_write(folder / name, raw)
        original_hashes[name] = deploy.file_sha256(folder / name)
    write_json(folder / 'originals.json', original_hashes)
    # Fence BOTH backends before stopping/replacing configs. A crash or partial
    # config replacement now cannot result in a split SQLite/PostgreSQL bot.
    write_json(root / STATE_FILE, state)
    print('CUTOVER PENDING: startup fenced; stopping only Barcellometro', flush=True)
    stop_instances()
    require(deploy.test_memory()['MemAvailable'] >= 1536, 'Insufficient RAM after stopping Barcellometro')
    source2, _ = migration.preflight_source(root, folder)
    require(source2 == source, 'SQLite source changed during preflight')
    snapshot = folder / 'source.sqlite'
    dump = folder / 'barcellometro.dump'
    contract = json.loads(migration.CONTRACT.read_text(encoding='utf-8'))
    # Hold a SQLite write reservation on the stopped source until COPY and
    # verification complete. The separate backup connection reads the snapshot.
    with closing(sqlite3.connect(source, timeout=5)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        try:
            ensure_stopped()
            deploy.sqlite_backup(source, snapshot)
            snapshot.chmod(0o600)
            with snapshot.open('rb') as stream:
                os.fsync(stream.fileno())
            sync_dir(folder)
            source_sha = deploy.file_sha256(snapshot)
            actual = migration.inventory(snapshot)
            migration.verify_inventory(actual, contract)
            with closing(sqlite3.connect(snapshot.as_uri()+'?mode=ro', uri=True)) as db:
                db.execute('PRAGMA query_only=ON')
                migration.audit_sqlite(db)
                with connection(target) as conn:
                    target_preflight(conn, empty=True)
                    def guard():
                        migration.reserve_guard(folder)
                        migration.reserve_guard(PG_PARENT)
                    result = migration.copy_and_verify(db, conn, contract, actual['sequences'],
                                guard=guard, expected_identity=(DATABASE, ROLE))
                    create_receipt(conn, state, result, source_sha)
                    with conn.cursor() as cur:
                        for table in migration.TABLE_NAMES:
                            cur.execute('ANALYZE public.' + migration.quote(table))
                    ensure_stopped()
                    # Connection context commits COPY + receipt together.
            print('PASS: final COPY and full content verification committed', flush=True)
            dump_info = deploy.postgres_dump(target, dump)
            with dump.open('rb') as stream:
                os.fsync(stream.fileno())
            sync_dir(folder)
            with connection(target) as conn:
                target_preflight(conn, empty=False)
                receipt = verify_receipt(conn, state)
                require(receipt['source_sha256'] == source_sha and receipt['row_count'] == result['rows'],
                        'Committed receipt differs from final snapshot')
            ensure_stopped()
            for name in INSTANCES:
                require(private_file(root / name).read_bytes() == originals[name], 'Instance file changed during cutover')
            for name in INSTANCES:
                atomic_write(root / name, changed[name])
            require(deploy.postgres_backup_target(root) == target, 'Instance targets not identical')
        finally:
            writer.rollback()
    # Record original file state AFTER SQLite releases its last connection.
    manifest = {'id': state['id'], 'source': source.relative_to(root).as_posix(),
                'source_signature': file_signature(source), 'source_sha256': source_sha,
                'dump_sha256': dump_info['sha256'], 'result': result,
                'env_sha256': {name: deploy.file_sha256(root / name) for name in INSTANCES}}
    write_json(folder / 'manifest.json', manifest)
    ensure_stopped()
    write_json(root / STATE_FILE, dict(state, phase='ready'))
    print(f'POSTGRESQL CUTOVER PREPARED: tables={result["tables"]} rows={result["rows"]} identities={result["identities"]}', flush=True)
    print(f'Private backups: {folder.relative_to(root)} (do not upload)', flush=True)
    print('Services remain stopped. Run activate only after inspecting this result.', flush=True)


def verify_final_contents(snapshot, conn, manifest):
    """Re-read every row and identity before authorization, without writes."""
    contract = json.loads(migration.CONTRACT.read_text(encoding='utf-8'))
    actual = migration.inventory(snapshot)
    migration.verify_inventory(actual, contract)
    total = 0
    with closing(sqlite3.connect(snapshot.as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        for table in migration.TABLE_NAMES:
            cols = migration.columns_for(contract, table)
            names = ','.join(migration.quote(name) for name, _ in cols)
            expected = migration.RowDigest()
            for row in db.execute(f'SELECT {names} FROM {migration.quote(table)}'):
                expected.add(migration.checked_row(row, cols, table, expected.count+1))
            copied = migration.RowDigest()
            with conn.cursor(name='bm_cutover_verify') as cur:
                cur.execute(f'SELECT {names} FROM public.{migration.quote(table)}')
                while True:
                    batch = cur.fetchmany(migration.BATCH)
                    if not batch:
                        break
                    for row in batch:
                        copied.add(migration.checked_row(row, cols, table, copied.count+1))
            require(expected == copied, f'Final target content changed: {table}')
            total += copied.count
            if table in migration.IDENTITY_TABLES:
                highest = db.execute(f'SELECT MAX(id) FROM {migration.quote(table)}').fetchone()[0]
                sequence = migration.sequence_state(actual['sequences'].get(table), highest)
                with conn.cursor() as cur:
                    cur.execute(f'SELECT last_value,is_called FROM public.{migration.quote(table+"_id_seq")}')
                    require(tuple(cur.fetchone()) == sequence, f'Final identity changed: {table}')
            migration.reserve_guard(snapshot.parent)
    require(total == manifest['result']['rows'], 'Final target total differs from prepared copy')
    print(f'PASS: activation re-verification of all 67 tables, {total} rows and 11 identities', flush=True)


def activate(root):
    state = read_state(root)
    require(state is not None and state['phase'] == 'ready', 'Cutover is not ready for activation')
    ensure_stopped()
    folder = backup_directory(root, state)
    manifest = read_private_json(folder / 'manifest.json')
    require(manifest['id'] == state['id'], 'Cutover backup manifest mismatch')
    for name, key in (('source.sqlite','source_sha256'), ('barcellometro.dump','dump_sha256')):
        require(deploy.file_sha256(private_file(folder / name)) == manifest[key], 'Cutover backup checksum mismatch')
    for name in INSTANCES:
        require(deploy.file_sha256(private_file(root / name)) == manifest['env_sha256'][name], 'Instance file changed after prepare')
    source = (root / manifest['source']).resolve()
    require(source.is_relative_to(root) and source.name == 'bot.sqlite'
            and file_signature(source) == manifest['source_signature'], 'SQLite source changed after prepare; activation blocked')
    target = deploy.postgres_backup_target(root)
    require(target is not None, 'No PostgreSQL instance configuration')
    # Verify the exact DSN string from all three instance files, not merely a
    # normalized target (startup compares the same fingerprint).
    for name in INSTANCES:
        config = deploy.pg_config_values(root / name)
        require(config.get('BM_DB_BACKEND') == 'postgresql'
                and dsn_fingerprint(config.get('BM_POSTGRES_DSN','')) == state['dsn_sha256'],
                'Instance database settings differ from prepared receipt')
    with connection(target) as conn:
        with conn.cursor() as cur:
            cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        target_preflight(conn, empty=False)
        receipt = verify_receipt(conn, state)
        require(receipt['source_sha256'] == manifest['source_sha256']
                and receipt['row_count'] == manifest['result']['rows'], 'Receipt does not match verified backup')
        verify_final_contents(folder / 'source.sqlite', conn, manifest)
        target_preflight(conn, empty=False)
    require(file_signature(source) == manifest['source_signature'], 'SQLite source changed during final verification')
    ensure_stopped()
    write_json(root / STATE_FILE, dict(state, phase='postgresql'))
    print('POSTGRESQL CUTOVER ACTIVE: all three instances authorized; services still stopped', flush=True)
    print('Start all three Barcellometro services explicitly. No automatic SQLite rollback is allowed.', flush=True)


def abort(root):
    state = read_state(root)
    require(state is not None and state['phase'] in {'pending','ready'},
            'Abort is only allowed BEFORE activation; PostgreSQL writes may already exist')
    stop_instances()
    folder = backup_directory(root, state)
    hashes = read_private_json(folder / 'originals.json')
    require(set(hashes) == set(INSTANCES), 'Original config manifest incomplete')
    originals = {}
    for name in INSTANCES:
        path = private_file(folder / name)
        require(deploy.file_sha256(path) == hashes[name], 'Original config checksum mismatch')
        originals[name] = path.read_bytes()
    for name, raw in originals.items():
        atomic_write(root / name, raw)
    require(deploy.postgres_backup_target(root, legacy_recovery=True) is None, 'Original SQLite configuration not restored')
    ensure_stopped()
    (root / STATE_FILE).unlink()
    sync_dir(root)
    print('CUTOVER ABORTED before activation; SQLite configuration restored. Services still stopped.', flush=True)
    print('All backups and any PostgreSQL target data retained; never automatically dropped.', flush=True)


def daily_backup(root):
    """Independent online backup; preserve three verified generations."""
    state = read_state(root)
    require(state is not None and state['phase'] == 'postgresql', 'PostgreSQL cutover not active')
    deploy.check_cutover_for_deploy(root)
    target = deploy.postgres_backup_target(root)
    require(target is not None, 'No PostgreSQL instance configuration')
    with connection(target) as conn:
        target_preflight(conn, empty=False, exclusive=False)
        verify_receipt(conn, state)
    folder = root / 'BM_snapshots' / 'postgres_daily'
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and info.st_mode & 0o077 == 0, 'Invalid daily backup directory')
    # Never replace or delete a successful generation until its successor is
    # written, fsynced, and verified. Only exact tool-owned directory names
    # are eligible for pruning; the final cutover backup is never pruned here.
    temp = Path(tempfile.mkdtemp(prefix='.daily-', dir=folder))
    final = folder / ('daily-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '-' + uuid.uuid4().hex[:8])
    try:
        dump = temp / 'barcellometro.dump'
        manifest = deploy.postgres_dump(target, dump)
        require(deploy.file_sha256(dump) == manifest['sha256'], 'Daily backup checksum mismatch')
        with dump.open('rb') as stream:
            os.fsync(stream.fileno())
        manifest.update({'archive': dump.name, 'cutover_id': state['id'], 'schema_version': SCHEMA_VERSION,
                         'created_at': datetime.now(timezone.utc).isoformat()})
        write_json(temp / 'manifest.json', manifest)
        sync_dir(temp)
        temp.rename(final)
        sync_dir(folder)
        generations = sorted((p for p in folder.iterdir()
            if re.fullmatch(r'daily-\d{8}T\d{12}Z-[0-9a-f]{8}', p.name)
            and p.is_dir() and not p.is_symlink()), key=lambda p:p.name, reverse=True)
        for old in generations[3:]:
            # Skip unrecognized contents rather than deleting arbitrary files.
            if set(p.name for p in old.iterdir()) == {'barcellometro.dump','manifest.json'}:
                for name in ('barcellometro.dump','manifest.json'):
                    private_file(old / name)
                (old / 'barcellometro.dump').unlink()
                (old / 'manifest.json').unlink()
                old.rmdir()
        sync_dir(folder)
    finally:
        if temp.exists():
            shutil.rmtree(temp)
    print(f'POSTGRESQL DAILY BACKUP: PASS | {final.relative_to(root)}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare','activate','abort','daily-backup'))
    args = parser.parse_args()
    os.umask(0o077)
    # Clear all external libpq settings before connecting. The DSN/password is
    # read only from the terminal or validated instance files.
    for key in list(os.environ):
        if key.startswith('PG'):
            del os.environ[key]
    def interrupted(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    try:
        root = Path.cwd().resolve()
        require(os.geteuid() != 0, 'Run as the normal project user, not root')
        require(Path(deploy.git(root,'rev-parse','--show-toplevel').strip()) == root,
                'Run from the Barcellometro repository root')
        require(not deploy.git(root,'status','--porcelain').strip(), 'Repository must be clean')
        with migration.rehearsal_lock(root):
            if args.action == 'prepare':
                prepare(root, getpass.getpass('Password for barcellometro_app (hidden): '))
            elif args.action == 'activate':
                activate(root)
            elif args.action == 'abort':
                abort(root)
            else:
                daily_backup(root)
    except KeyboardInterrupt:
        print('CUTOVER INTERRUPTED: inspect state; do not start services manually while pending', flush=True)
        raise SystemExit(130) from None
    except migration.MigrationError as exc:
        raise SystemExit(f'CUTOVER BLOCKED: {exc}') from None
    except Exception as exc:
        raise SystemExit(f'CUTOVER BLOCKED: {migration.safe_error(exc, args.action)}') from None


if __name__ == '__main__':
    main()
