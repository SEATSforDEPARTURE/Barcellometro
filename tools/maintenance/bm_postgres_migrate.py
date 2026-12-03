#!/usr/bin/env python3
"""Rehearse SQLite -> PostgreSQL COPY on a disposable private cluster.

Only a consistent read-only SQLite backup is consumed. No production PostgreSQL
connection, bot start, scheduler execution, or configuration change is allowed.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import sqlite3
import tempfile
import time

from app.services.postgres_schema_v1 import TABLE_NAMES, IDENTITY_TABLES, TABLE_DDL, INDEX_DDL
from app.services.scheduler_utils import _parse_utc_iso
from app.services.scheduled_publications import TABLES as SCHEDULES
from tools.maintenance import bm_deploy as deploy
from tools.maintenance import bm_postgres_smoke as smoke
from tools.maintenance.bm_sqlite_inventory import inventory, quote

CONTRACT = Path(__file__).with_name('bm_sqlite_schema_v1.json')
GIB = 1024**3
MASK = (1 << 256) - 1
MAX_INT = (1 << 63) - 1
BATCH = 1024


class MigrationError(RuntimeError):
    """Only fixed diagnostics (no row values, credentials, or raw DB errors)."""


def require(condition, message):
    if not condition:
        raise MigrationError(message)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')


def normalize_table(table):
    # PRAGMA index_list order is not part of the schema. Preserve index
    # definitions, indexed columns, unique/partial flags and FK definitions.
    return {'ddl': table['ddl'], 'columns': table['columns'],
            'foreign_keys': sorted(table['foreign_keys']),
            'indexes': sorted([{'metadata': idx['metadata'][1:], 'columns': idx['columns']}
                               for idx in table['indexes']], key=lambda idx: idx['metadata'][0])}


def verify_inventory(actual, expected):
    require(expected['version'] == 1, 'Unsupported SQLite schema contract')
    require(set(actual['tables']) == set(expected['tables']) == set(TABLE_NAMES),
            'SQLite table inventory differs from the 67-table contract')
    for table in TABLE_NAMES:
        require(canonical(normalize_table(actual['tables'][table])) ==
                canonical(normalize_table(expected['tables'][table])),
                f'SQLite schema drift: {table}')
    require(canonical(sorted(actual['objects'])) == canonical(sorted(expected['objects'])),
            'SQLite index/view/trigger inventory differs')
    require(set(actual['sequences']) <= set(IDENTITY_TABLES), 'Unexpected SQLite sequence')


def columns_for(contract, table):
    return [(column[1], column[2]) for column in contract['tables'][table]['columns']]


def checked_row(row, columns, table, number):
    require(len(row) == len(columns), f'{table}: unexpected column count')
    for value, (name, declared) in zip(row, columns):
        if value is None:
            continue
        label = f'{table}.{name}: row ordinal {number}'
        if declared == 'INTEGER':
            require(type(value) is int and -MAX_INT-1 <= value <= MAX_INT,
                    f'{label}: incompatible INTEGER storage class')
        elif declared == 'TEXT':
            require(type(value) is str and '\x00' not in value,
                    f'{label}: incompatible TEXT storage class or NUL')
            try:
                value.encode('utf-8')
            except UnicodeError:
                raise MigrationError(f'{label}: invalid UTF-8') from None
        else:
            raise MigrationError(f'{table}.{name}: unsupported declared type')
    return tuple(row)


@dataclass
class RowDigest:
    """Order-independent streaming multiset check, including duplicates/NULL.

    Compare count and two modular accumulators of SHA-256 row hashes. No sort,
    unbounded set, or per-row hashes stored on disk. Cryptographic integrity
    check, not a mathematical proof of equality against adversarial collisions.
    """
    count: int = 0
    total: int = 0
    squared: int = 0

    def add(self, row):
        value = int.from_bytes(hashlib.sha256(canonical(list(row))).digest(), 'big')
        self.count += 1
        self.total = (self.total + value) & MASK
        self.squared = (self.squared + value * value) & MASK

    def hexdigest(self):
        return hashlib.sha256(canonical([self.count, self.total, self.squared])).hexdigest()


def sequence_state(original, highest):
    # SQLite AUTOINCREMENT never reuses a positive high-water mark, even when
    # the row bearing that id has been deleted. Preserve next allocatable id.
    for value in (original, highest):
        require(value is None or type(value) is int, 'Invalid identity state')
    require(original is None or 0 <= original <= MAX_INT, 'Invalid SQLite sequence high-water mark')
    high = max(original or 0, highest or 0, 0)
    require(high < MAX_INT, 'Identity exhausted; migration cannot allocate a new id')
    return (high, True) if high else (1, False)


def reserve_guard(path):
    require(shutil.disk_usage(path).free >= 5 * GIB, 'Temporary disk reserve below 5 GiB')


def preflight_source(root, tmp):
    require(deploy.postgres_backup_target(root, legacy_recovery=True) is None,
            'Rehearsal requires all configured instances to still use SQLite')
    paths = deploy.db_paths(root)
    require(len(paths) == 1, 'Instances must share one SQLite source')
    source = next(iter(paths))
    require(source.name == 'bot.sqlite', 'Unexpected SQLite source filename')
    size = source.stat().st_size
    wal = source.with_name(source.name + '-wal')
    if wal.exists():
        size += wal.stat().st_size
    # Source copy, target data, indexes, WAL and temporary index build space.
    required = 6 * size + 5 * GIB
    require(shutil.disk_usage(tmp).free >= required,
            f'Insufficient temporary disk: require {required/GIB:.2f} GiB including reserve')
    return source, required


def audit_sqlite(db):
    require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)],
            'SQLite integrity_check failed (private details omitted)')
    orphan = db.execute('PRAGMA foreign_key_check').fetchone()
    if orphan is not None:
        table = orphan[0] if orphan[0] in TABLE_NAMES else 'unknown table'
        raise MigrationError(f'SQLite foreign_key_check failed: {table} (orphan data; no rows removed)')
    # These are the current runtime's explicit timestamp casts. Do not repair
    # values or silently discard invalid historical rows.
    for table, expression, condition in (
        ('messages', 'ts', 'ts IS NOT NULL AND COALESCE(is_deleted,0)=0'),
        ('barcello_feedback', 'created_at', 'created_at IS NOT NULL'),
        *((table, due, active) for table, (active, due, _) in SCHEDULES.items()),
    ):
        bad = 0
        for (value,) in db.execute(f'SELECT {expression} FROM {quote(table)} WHERE {condition}'):
            try:
                parsed = _parse_utc_iso(value)
            except (TypeError, ValueError, OverflowError):
                parsed = None
            bad += int(parsed is None)
        require(bad == 0, f'{table}: {bad} invalid timestamps in runtime-critical fields')


def verify_private_endpoint(dsn):
    from psycopg.conninfo import conninfo_to_dict
    verify_private_config(conninfo_to_dict(dsn))


def verify_private_config(cfg):
    socket = Path(cfg.get('host', ''))
    require(set(cfg) == {'host','port','dbname','user','sslmode'}
            and cfg['dbname'] == smoke.DB_NAME and cfg['user'] == smoke.DB_USER
            and cfg['port'] == str(smoke.PORT) and cfg['sslmode'] == 'disable'
            and socket.parent.parent == Path('/tmp') and socket.parent.name.startswith('bm-pg-')
            and socket.name == 'socket' and socket.is_dir() and not socket.is_symlink()
            and socket.stat().st_uid == os.getuid() and socket.stat().st_mode & 0o077 == 0
            and not socket.parent.is_symlink() and socket.parent.stat().st_uid == os.getuid()
            and socket.parent.stat().st_mode & 0o077 == 0,
            'Only the disposable private cluster is allowed')


def safe_error(exc, phase):
    # psycopg exception detail and SQLite diagnostics can include private rows.
    state = getattr(exc, 'sqlstate', None)
    suffix = f' SQLSTATE={state}' if isinstance(state, str) and len(state) == 5 and state.isalnum() else ''
    return MigrationError(f'{phase}: {type(exc).__name__}{suffix} (private details omitted)')


def copy_and_verify(source, target, contract, sequences, *, guard=lambda: None, expected_identity=(smoke.DB_NAME, smoke.DB_USER)):
    """Both connections are owned by the caller; target is one transaction.

    All identifiers come from the frozen source contract, verified before use.
    No conflict-ignore, deduplication, casts, default filling, or row rewriting.
    """
    require(expected_identity in {(smoke.DB_NAME, smoke.DB_USER), ('barcellometro_test_cutover', smoke.DB_USER),
                                  ('barcellometro', 'barcellometro_app')}, 'Unsupported migration target identity')
    summaries = {}
    identities = {}
    phase = 'target preflight'
    try:
        with target.cursor() as cur:
            cur.execute("SELECT current_database(), current_user, current_setting('server_version_num')")
            name, user, version = cur.fetchone()
            require((name, user) == expected_identity and int(version) >= 140000,
                    'Migration target identity mismatch')
            cur.execute("SET LOCAL lock_timeout TO '5s'")
            cur.execute("SET LOCAL statement_timeout TO '30min'")
            cur.execute('SELECT pg_advisory_xact_lock(68130711001)')
            cur.execute("""SELECT COUNT(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                           WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','S','f')""")
            require(cur.fetchone()[0] == 0, 'Target schema not empty')
            cur.execute('SET LOCAL search_path TO public, pg_catalog')
            cur.execute("SET LOCAL statement_timeout TO '30min'")
            cur.execute("SET LOCAL lock_timeout TO '5s'")
            cur.execute("SET LOCAL timezone TO 'UTC'")
            phase = 'create tables'
            for statement in TABLE_DDL:
                cur.execute(statement)
            phase = 'target column inventory'
            cur.execute("""SELECT table_name,column_name,data_type FROM information_schema.columns
                           WHERE table_schema='public'""")
            target_columns = set(tuple(row) for row in cur.fetchall())
            expected_columns = {(table,name,{'INTEGER':'bigint','TEXT':'text'}[declared])
                                for table in TABLE_NAMES for name,declared in columns_for(contract,table)}
            require(target_columns == expected_columns, 'PostgreSQL column inventory mismatch')
            for table in TABLE_NAMES:
                phase = f'COPY {table}'
                guard()
                cols = columns_for(contract, table)
                names = ','.join(quote(name) for name, _ in cols)
                select = f'SELECT {names} FROM {quote(table)}'
                digest = RowDigest()
                highest = None
                id_pos = next((i for i,(name,_) in enumerate(cols) if name=='id'), None) if table in IDENTITY_TABLES else None
                rows = source.execute(select)
                with cur.copy(f'COPY public.{quote(table)} ({names}) FROM STDIN') as copy:
                    while True:
                        batch = rows.fetchmany(BATCH)
                        if not batch:
                            break
                        for row in batch:
                            row = checked_row(row, cols, table, digest.count+1)
                            digest.add(row)
                            if id_pos is not None:
                                require(row[id_pos] is not None, f'{table}: NULL identity')
                                highest = row[id_pos] if highest is None else max(highest,row[id_pos])
                            copy.write_row(row)
                        if digest.count % (BATCH*16) == 0:
                            guard()
                summaries[table] = digest
                if id_pos is not None:
                    identities[table] = sequence_state(sequences.get(table), highest)
                print(f'COPY {table}: {digest.count} rows', flush=True)
            phase = 'create indexes'
            for statement in INDEX_DDL:
                guard()
                cur.execute(statement)
            phase = 'target index inventory'
            cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname='public'")
            explicit_indexes = {obj[1] for obj in contract['objects'] if obj[0]=='index'}
            require(explicit_indexes <= {row[0] for row in cur.fetchall()}, 'PostgreSQL explicit indexes missing')
            phase = 'identity sequences'
            for table, (value, called) in identities.items():
                cur.execute('SELECT pg_get_serial_sequence(%s,%s)', ('public.'+table,'id'))
                sequence = cur.fetchone()[0]
                require(sequence == f'public.{table}_id_seq', f'{table}: unexpected identity sequence')
                cur.execute('SELECT setval(%s::regclass,%s,%s)', (sequence,value,called))
                cur.fetchone()
                cur.execute(f'SELECT last_value,is_called FROM public.{quote(table+"_id_seq")}')
                require(tuple(cur.fetchone()) == (value,called), f'{table}: identity state mismatch')
            phase = 'runtime timestamp casts'
            for table, expression, condition in (
                ('messages','ts','ts IS NOT NULL AND COALESCE(is_deleted,0)=0'),
                ('barcello_feedback','created_at','created_at IS NOT NULL'),
                *((table,due,active) for table,(active,due,_) in SCHEDULES.items()),
            ):
                phase = f'timestamp cast {table}'
                cur.execute(f'SELECT COUNT(*) FROM public.{quote(table)} WHERE {condition} '
                            f'AND NOT isfinite(CAST({expression} AS timestamptz))')
                require(cur.fetchone()[0]==0, f'{table}: nonfinite timestamps')
        for table in TABLE_NAMES:
            phase = f'VERIFY {table}'
            guard()
            cols = columns_for(contract,table)
            names = ','.join(quote(name) for name,_ in cols)
            actual = RowDigest()
            # Named server-side cursor: never materialize a large table in RAM.
            with target.cursor(name='bm_migration_verify') as cur:
                cur.execute(f'SELECT {names} FROM public.{quote(table)}')
                while True:
                    batch = cur.fetchmany(BATCH)
                    if not batch:
                        break
                    for row in batch:
                        actual.add(checked_row(row,cols,table,actual.count+1))
            expected = summaries[table]
            require(actual == expected, f'{table}: row count or content checksum mismatch')
            print(f'VERIFIED {table}: {actual.count} rows sha256={actual.hexdigest()}',flush=True)
        require(len(identities)==len(IDENTITY_TABLES), 'Missing identity sequence')
        return {'tables':len(summaries), 'rows':sum(d.count for d in summaries.values()),
                'identities':len(identities)}
    except MigrationError:
        raise
    except Exception as exc:
        raise safe_error(exc,phase) from None


@contextmanager
def rehearsal_lock(root):
    # Same lock as deploy: no concurrent update, snapshot or second rehearsal.
    folder = root / 'BM_snapshots'
    require(folder.is_dir() and not folder.is_symlink(), 'BM_snapshots must be a real directory')
    fd = os.open(folder / '.deploy.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode), 'Invalid deploy lock file')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MigrationError('A deploy, backup or rehearsal is already in progress') from None
        yield
    finally:
        os.close(fd)


def rehearse(root, bin_dir):
    from psycopg import connect
    smoke.preflight(bin_dir)
    source, required = preflight_source(root, Path('/tmp'))
    print(f'REHEARSAL ONLY: SQLite source {source.name}; required temporary free space {required/GIB:.2f} GiB',flush=True)
    contract = json.loads(CONTRACT.read_text(encoding='utf-8'))
    started = time.monotonic()
    # mkdtemp has mode 0700. Snapshot and all PostgreSQL files are private.
    with tempfile.TemporaryDirectory(prefix='bm-migration-',dir='/tmp') as tmp:
        snapshot = Path(tmp)/'source.sqlite'
        try:
            deploy.sqlite_backup(source,snapshot)
            snapshot.chmod(0o600)
            actual = inventory(snapshot)
            verify_inventory(actual,contract)
            print('PASS: consistent SQLite backup and exact 67-table schema contract',flush=True)
            with closing(sqlite3.connect(snapshot.as_uri()+'?mode=ro',uri=True)) as db:
                db.execute('PRAGMA query_only=ON')
                audit_sqlite(db)
                print('PASS: SQLite integrity, foreign keys and runtime-critical timestamps',flush=True)
                reserve_guard(Path(tmp))
                with smoke.private_cluster(bin_dir) as dsn:
                    verify_private_endpoint(dsn)
                    with connect(dsn,connect_timeout=10,autocommit=False) as target:
                        result = copy_and_verify(db,target,contract,actual['sequences'],guard=lambda:reserve_guard(Path(tmp)))
                    # No production cutover receipt. This was a disposable DB.
        except MigrationError:
            raise
        except Exception as exc:
            raise safe_error(exc,'rehearsal') from None
    print(f'POSTGRESQL MIGRATION REHEARSAL: PASS | tables={result["tables"]} rows={result["rows"]} identities={result["identities"]} elapsed={time.monotonic()-started:.1f}s',flush=True)
    print('Private data removed; production SQLite and PostgreSQL configuration unchanged.',flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bin-dir',type=Path,default=smoke.backup.PG_BIN)
    args = parser.parse_args()
    # No inherited libpq connection parameters. No production DSN accepted.
    for key in list(os.environ):
        if key.startswith('PG'):
            del os.environ[key]
    os.umask(0o077)
    def interrupted(signum,frame):
        raise KeyboardInterrupt(f'interrupted ({signum})')
    signal.signal(signal.SIGTERM,interrupted)
    signal.signal(signal.SIGHUP,interrupted)
    try:
        root = Path.cwd().resolve()
        with rehearsal_lock(root):
            rehearse(root,args.bin_dir)
    except KeyboardInterrupt:
        print('POSTGRESQL MIGRATION REHEARSAL: INTERRUPTED', flush=True)
        raise SystemExit(130) from None
    except MigrationError as exc:
        raise SystemExit(f'POSTGRESQL MIGRATION REHEARSAL: BLOCKED | {exc}') from None
    except Exception as exc:
        raise SystemExit(f'POSTGRESQL MIGRATION REHEARSAL: BLOCKED | {safe_error(exc,"startup")}') from None


if __name__ == '__main__':
    main()
