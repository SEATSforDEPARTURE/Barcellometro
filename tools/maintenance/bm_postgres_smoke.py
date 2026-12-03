#!/usr/bin/env python3
"""Exercise native PostgreSQL against a disposable local cluster.

No production DSN, config files, sudo, systemd, Discord or AI. A private Unix
socket is the only listener. The test data is synthetic and destroyed on exit.
Run manually as the normal project user, outside the offline deploy pytest.
"""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from app.core.database_config import DatabaseConfig
from app.core.database_cutover import RECEIPT_DDL, RECEIPT_QUERY, validate_receipt
from app.services.database_runtime import create_repository, is_database_contention, is_integrity_error, verify_postgres_schema
from app.services.postgres_schema_v1 import initialize_empty_schema, TABLE_NAMES, IDENTITY_TABLES
from tools.maintenance import bm_deploy as backup
from app.services.qna_sessions_repo import QnaSessionsRepo
from app.services.greetings_backfill_service import GreetingsBackfillService
from app.services.scheduled_publications import TABLES, claim, skip_expired, record_summary_sent
from app.services.status import StatusService
from tools.maintenance.bm_postgres_functional import run_functional_contracts

DB_NAME = 'barcellometro_test_smoke'
DB_USER = 'bm_test'
PORT = 55432


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def clean_pg_env():
    # Never inherit PGHOST, PGSERVICE, PGDATABASE, PGPASSWORD, PGOPTIONS etc.
    return {k: v for k, v in os.environ.items() if not k.startswith('PG')}


def cluster_options(socket_dir):
    return ['-p', str(PORT), '-c', 'listen_addresses=', '-c', f'unix_socket_directories={socket_dir}',
            '-c', 'unix_socket_permissions=0700', '-c', 'max_connections=12',
            '-c', 'shared_buffers=32MB', '-c', 'work_mem=2MB', '-c', 'maintenance_work_mem=32MB']


def preflight(bin_dir):
    if os.geteuid() == 0:
        raise RuntimeError('Run without sudo, as the normal project user')
    for binary in ('initdb', 'pg_ctl', 'createdb', 'pg_dump', 'pg_restore', 'psql'):
        if not (bin_dir / binary).is_file() or not os.access(bin_dir / binary, os.X_OK):
            raise RuntimeError(f'Missing executable: {bin_dir / binary}')
    if shutil.disk_usage('/tmp').free < 5 * 1024**3:
        raise RuntimeError('At least 5 GiB free disk space is required for the isolated smoke/restore test (including reserve)')
    with open('/proc/meminfo') as f:
        available = next(int(line.split()[1]) for line in f if line.startswith('MemAvailable:'))
    if available < 1536 * 1024:
        raise RuntimeError('At least 1536 MiB available RAM is required for the isolated smoke test')


@contextmanager
def private_cluster(bin_dir):
    """Never uses an existing cluster; all commands target a new private path."""
    from psycopg.conninfo import make_conninfo
    env = clean_pg_env()
    root = Path(tempfile.mkdtemp(prefix='bm-pg-', dir='/tmp'))
    socket_dir = root / 'socket'
    data = root / 'data'
    log = root / 'postgres.log'
    attempted_start = False
    try:
        socket_dir.mkdir(mode=0o700)
        subprocess.run([str(bin_dir / 'initdb'), '-D', str(data), '-U', DB_USER,
                        '--auth-local=trust', '--auth-host=reject', '--no-locale', '--encoding=UTF8'],
                       env=env, check=True, timeout=120)
        attempted_start = True
        subprocess.run([str(bin_dir / 'pg_ctl'), '-D', str(data), '-l', str(log), '-o',
                        shlex.join(cluster_options(socket_dir)), '-w', '-t', '30', 'start'],
                       env=env, check=True, timeout=45)
        subprocess.run([str(bin_dir / 'createdb'), '--host', str(socket_dir), '--port', str(PORT),
                        '--username', DB_USER, '--maintenance-db=postgres', DB_NAME],
                       env=env, check=True, timeout=30)
        yield make_conninfo(host=str(socket_dir), port=PORT, dbname=DB_NAME, user=DB_USER, sslmode='disable')
    finally:
        # Do not remove the data directory until the server has stopped. If
        # startup/stop is interrupted, keep the private path for manual cleanup.
        if attempted_start:
            try:
                subprocess.run([str(bin_dir / 'pg_ctl'), '-D', str(data), '-m', 'fast', '-w', '-t', '30', 'stop'],
                               env=env, check=True, timeout=45)
            except BaseException:
                print(f'Private cluster cleanup not confirmed; inspect {root} (never the production cluster).', flush=True)
                raise
        shutil.rmtree(root)


async def insert_schedule(repo, table, due, now, recurring=True):
    # Synthetic fixtures only, table names come from the fixed TABLES mapping.
    row = {'guild_id': '1', 'created_at': now, 'updated_at': now, 'next_run_at': due, 'last_sent_at': None}
    if TABLES[table][2]:
        row.update(publish_at=due, repeat_every_value=1 if recurring else None,
                   repeat_every_unit='days' if recurring else None)
        row['type' if table.startswith('channel') else 'schedule_type'] = 'oggi'
        if table.startswith('channel'):
            row['channel_id'] = '2'
    else:
        row.update(channel_id='2')
        if table == 'trigger_barcello_schedules':
            row.update(publish_at=due, every_minutes=1440 if recurring else 0)
        elif table == 'message_campaigns':
            row.update(start_time_local='09:00', interval_minutes=1440 if recurring else 0)
        else:
            row.update(time_local='09:00', service_type='NEWS', interval_minutes=1440 if recurring else 0)
    columns = ', '.join(row)
    binds = ', '.join('%s' for _ in row)
    return await repo.fetchone(f'INSERT INTO {table} ({columns}) VALUES ({binds}) RETURNING *', tuple(row.values()))


async def exercise_automatic_ai(repo, peer, now, recent):
    # Only synthetic fake provider calls; verify durable cross-pool ownership.
    from app.services.automatic_ai import AutomaticProviderGuard, AutomaticAiBlocked, automatic_ai_scope, GUARD_PREFIX
    calls = []
    async def invoke():
        calls.append('provider')
        return 'synthetic result'
    async def attempt(db):
        with automatic_ai_scope('smoke', 'same-slot'):
            try:
                return await AutomaticProviderGuard(db).run('fixture','model','text','prompt',invoke)
            except AutomaticAiBlocked:
                return None
    outcomes = await asyncio.gather(attempt(repo), attempt(peer))
    require(outcomes.count('synthetic result') == 1 and len(calls) == 1, 'durable automatic AI claim')
    require(await attempt(peer) is None and len(calls) == 1, 'automatic AI restart replay blocked')
    key=GUARD_PREFIX+'smoke:result'
    require(await repo.claim_automatic_ai_attempt(key,'owner',60), 'claim before provider')
    require(not await peer.complete_automatic_ai_attempt(key,'other','bad'), 'only owner can complete')
    require(await repo.complete_automatic_ai_attempt(key,'owner','good'), 'persist result')
    require(await peer.get_cache(key)=='good', 'result reusable across pools')
    row=await insert_schedule(repo,'message_campaigns',recent,now.isoformat(),recurring=False)
    results=await asyncio.gather(*(db.compare_and_swap_publication('message_campaigns',row,None,now.isoformat()) for db in (repo,peer)))
    require(sum(results)==1, 'one-shot atomic reservation')
    stored=await peer.get_message_campaign(row['guild_id'],row['id'])
    require(stored['enabled']==0 and stored['last_sent_at'] is None, 'one-shot consumed before external effect')
    require(not await peer.compare_and_swap_publication('message_campaigns',row,None,now.isoformat()), 'no one-shot replay')
    sent_at=(now+timedelta(seconds=1)).isoformat()
    require(await repo.finish_claimed_message_campaign(row,now.isoformat(),sent_at,delete=True), 'record one-shot success')
    stored=await repo.fetchone('SELECT enabled,last_sent_at,deleted_at FROM message_campaigns WHERE id=%s',(row['id'],))
    require(stored=={'enabled':0,'last_sent_at':sent_at,'deleted_at':sent_at}, 'one-shot successful soft delete')
    print('PASS: durable automatic AI cross-pool claims, result reuse and one-shot no-replay', flush=True)


async def exercise(dsn):
    cfg = DatabaseConfig(backend='postgresql', postgres_dsn=dsn, pool_min=1, pool_max=2,
                         application_name='barcellometro-test-smoke')
    repo = create_repository(cfg)
    peer = create_repository(cfg)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ts = now.isoformat()
    old = (now - timedelta(days=200)).isoformat()
    recent = (now - timedelta(seconds=30)).isoformat()
    future = (now + timedelta(hours=1)).isoformat()
    async with repo, peer:
        await initialize_empty_schema(repo, expected_database=DB_NAME)
        await verify_postgres_schema(repo, expected_database=DB_NAME)
        print('PASS: PostgreSQL schema (67 tables), indexes and identity DDL', flush=True)
        await repo.set_setting('voice_ingest.fixture.enabled', 'true')
        require((await repo.list_settings_by_prefix('voice_ingest.'))[0]['value'] == 'true', 'settings prefix')
        try:
            async with repo.transaction() as tx:
                await tx.execute('INSERT INTO settings (key,value) VALUES (%s,%s)', ('rollback.fixture', 'x'))
                raise ValueError('synthetic rollback')
        except ValueError:
            pass
        require(await repo.get_setting('rollback.fixture') is None, 'transaction rollback')
        increments = await asyncio.gather(*(r.increment_usage('1','3','test',now.date().isoformat(),ts)
                                            for r in [repo,peer]*15))
        require(sorted(increments) == list(range(1,31)), 'atomic cross-pool counters')
        print('PASS: transaction rollback and 30 concurrent increments across two pools', flush=True)
        # A real SQLSTATE 55P03, not a string-matching mock. The two pools
        # acquire independent connections; NOWAIT makes the check immediate.
        async with repo.transaction() as holder:
            require(await holder.fetchone("SELECT key FROM settings WHERE key=%s FOR UPDATE", ('voice_ingest.fixture.enabled',)), 'lock fixture exists')
            try:
                async with peer.transaction() as contender:
                    await contender.fetchone("SELECT key FROM settings WHERE key=%s FOR UPDATE NOWAIT", ('voice_ingest.fixture.enabled',))
            except Exception as exc:
                require(getattr(exc, 'sqlstate', None) == '55P03' and is_database_contention(exc), 'native lock contention classification')
            else:
                raise AssertionError('Expected native lock contention')
        require(await peer.get_setting('voice_ingest.fixture.enabled') == 'true', 'pool usable after contention rollback')
        print('PASS: native lock contention and connection recovery', flush=True)

        await repo.upsert_user('3','fixture',None,'Fixture',None,False,recent,True)
        await repo.upsert_guild_membership('1','3','Nick',None,recent)
        await repo.insert_message('10','1','2','3',recent,'fixture',None,['4'],[],[])
        await repo.record_inactivity_history([('10','1','2','3',recent),('11','1','2','3',ts)])
        require(await repo.fetch_message_counts_by_user_since('1',old) == {3:2}, 'inactivity deduplication')
        require(await repo.count_nonbot_channel_messages('2',old,ts) == 1, 'trigger count')
        require((await repo.recent_barcello_activity('2',old,ts))['authors'] == 1, 'Barcello activity')
        require(len(await repo.fetch_trigger_target_messages('2','3',old,ts)) == 1, 'trigger target rows')
        require(await repo.list_member_display_names('1') == [{'user_id':'3','display':'Nick'}], 'QNA display lookup')
        await repo.insert_aura_ledger_event('1','3','2',recent,'mission_completed',5,{})
        totals,days,mentions,first,mission=await repo.fetch_archetype_metric_rows('1','3',old,ts)
        require(totals['msg_count']==days[0]['day_msgs']==first['cnt']==mission['completed']==1 and mentions, 'archetype metrics')
        print('PASS: ingestion, inactivity deduplication, trigger and AURA queries', flush=True)
        qna=QnaSessionsRepo(repo)
        history=[{'role':'user','content':'fixture'}]
        await qna.save_session(anchor_message_id=101,guild_id=1,channel_id=2,user_id=3,
                               scope='channel_qna',history=history,model_name='fixture')
        saved=await qna.get_session(101)
        require(saved is not None and saved.session.history==history, 'QNA persistence')
        await repo.execute('UPDATE qna_followup_sessions SET expires_at = %s', (old,))
        require(await qna.get_session(101) is None, 'QNA expiry')
        await repo.add_temp_ban('1','3',recent,'fixture')
        require(len(await repo.list_due_temp_unbans(ts))==1, 'due tempban')
        await repo.clear_user_ban_state('1','3')
        require(not await repo.list_due_temp_unbans(ts), 'clear tempban')
        await repo.insert_member_flow_event(guild_id='1',user_id='3',event_type_key='join',occurred_at=recent,source='fixture',source_ref='fixture-1')
        require(await GreetingsBackfillService(repo)._count_canonical_records('1')==1, 'member flow')
        require((await StatusService(repo).general_status())['messages_count']==1, 'status service')
        print('PASS: QNA, moderation state, greetings and diagnostics', flush=True)
        result=await asyncio.gather(repo.start_voice_session('v1','1','2',recent,{}),
                                   peer.start_voice_session('v2','1','2',recent,{}),return_exceptions=True)
        require(sum(x is None for x in result)==1 and sum(is_integrity_error(x) for x in result if isinstance(x,BaseException))==1, 'voice uniqueness')
        require(await repo.count_open_voice_sessions()==1, 'active voice count')
        await repo.close_open_voice_sessions(ended_ts=ts,source=None)
        require(await repo.count_open_voice_sessions()==0, 'voice cleanup')
        print('PASS: concurrent voice session uniqueness and cleanup', flush=True)
        for table in TABLES:
            await insert_schedule(repo,table,old,ts)
            await insert_schedule(repo,table,old,ts,recurring=False)
            await insert_schedule(repo,table,future,ts)
        require(await skip_expired(repo,now,startup=True)==10, 'startup missed slots')
        require(await skip_expired(repo,now,startup=True)==0, 'no replay')
        for table in TABLES:
            row=await insert_schedule(repo,table,recent,ts)
            wins=await asyncio.gather(claim(repo,table,row,now),claim(peer,table,row,now))
            require(sum(wins)==1, f'atomic claim {table}')
            if TABLES[table][2]:
                await record_summary_sent(repo,table,row['id'])
        print('PASS: all five scheduler families, skipped stale slots and atomic claims', flush=True)
        await exercise_automatic_ai(repo, peer, now, recent)
        await run_functional_contracts(repo)
        await repo.execute("INSERT INTO events(ts,event_type,channel_id,guild_id) VALUES (%s,'voice.privacy_on','2','1')", (recent,))
        # Retain an identity high-water mark beyond the largest existing id.
        discarded = await repo.fetchone("INSERT INTO events(event_type) VALUES ('fixture-discarded') RETURNING id")
        await repo.execute('DELETE FROM events WHERE id=%s', (discarded['id'],))
        # Two legacy NULL-key records must survive dump/restore unchanged.
        for points in (1, 2):
            await repo.execute("""INSERT INTO aura_results (guild_id,user_id,channel_id,period_start,period_end,
                karma_percent,trend_delta,points_total,metrics_json,computed_at)
                VALUES ('1','3',NULL,%s,%s,0,0,%s,'{}',%s)""", (old,ts,points,ts))


def performance_smoke(dsn):
    from psycopg import connect
    from psycopg.conninfo import conninfo_to_dict
    from psycopg.rows import dict_row
    from tools.maintenance.bm_postgres_performance import collect, PROBES, READ_ONLY_OPTIONS
    cfg = conninfo_to_dict(dsn)
    socket = Path(cfg.get('host', ''))
    require(socket.parent.parent == Path('/tmp') and socket.parent.name.startswith('bm-pg-')
            and socket.name == 'socket' and socket.is_dir() and cfg.get('dbname') == DB_NAME
            and cfg.get('user') == DB_USER and cfg.get('port') == str(PORT), 'private audit endpoint')
    with connect(dsn, connect_timeout=10, options=READ_ONLY_OPTIONS,
                 autocommit=True, row_factory=dict_row) as conn:
        report = collect(conn, analyze=True)
        require(len(report['tables']) == len(TABLE_NAMES), 'audit table inventory')
        require(set(report['probes']) == set(PROBES), 'audit probe coverage')
        for name, result in report['probes'].items():
            require(result.get('execution_ms') is not None, f'audit query failed: {name}')
        require(all(row['indisvalid'] and row['indisready'] for row in report['indexes']), 'audit indexes')
    print('PASS: read-only performance audit, eight native execution plans and redacted metrics', flush=True)


def index_installation_smoke(dsn):
    from psycopg import connect
    from psycopg.conninfo import conninfo_to_dict
    from psycopg.rows import dict_row
    from tools.maintenance.bm_postgres_indexes import INDEXES, OPTIONS, install, inspect_index
    cfg = conninfo_to_dict(dsn)
    socket = Path(cfg.get('host', ''))
    require(socket.parent.parent == Path('/tmp') and socket.parent.name.startswith('bm-pg-')
            and socket.name == 'socket' and socket.is_dir() and cfg.get('dbname') == DB_NAME
            and cfg.get('user') == DB_USER and cfg.get('port') == str(PORT), 'private index endpoint')
    with connect(dsn, connect_timeout=10, options=OPTIONS,
                 autocommit=True, row_factory=dict_row) as conn:
        install(conn, expected_identity=(DB_NAME, DB_USER))
        install(conn, expected_identity=(DB_NAME, DB_USER))
        with conn.cursor() as cur:
            require(all(inspect_index(cur, spec) == 'valid' for spec in INDEXES), 'five valid additive indexes')
    print('PASS: five online indexes, native catalog verification and idempotent installation', flush=True)


def synthetic_state(conn):
    """Complete row/constraint/index/identity comparison for small fixtures."""
    from psycopg import sql
    state = {}
    with conn.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname='public' ORDER BY tablename")
        require({r[0] for r in cur.fetchall()} == set(TABLE_NAMES), 'restore table inventory')
        for table in TABLE_NAMES:
            cur.execute(sql.SQL('SELECT row_to_json(t)::text COLLATE "C" AS payload FROM public.{} t ORDER BY payload').format(sql.Identifier(table)))
            state[table] = cur.fetchall()
        for table in IDENTITY_TABLES:
            cur.execute('SELECT pg_get_serial_sequence(%s, %s)', ('public.'+table,'id'))
            sequence = cur.fetchone()[0]
            require(sequence is not None and sequence.startswith('public.'), 'identity sequence')
            cur.execute(sql.SQL('SELECT last_value, is_called FROM {}').format(sql.Identifier(*sequence.split('.'))))
            state['sequence:'+table] = cur.fetchone()
        cur.execute("""SELECT c.relname, a.attname, pg_catalog.format_type(a.atttypid,a.atttypmod),
                    a.attnotnull, a.attidentity, pg_get_expr(d.adbin,d.adrelid)
                    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    JOIN pg_attribute a ON a.attrelid=c.oid
                    LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
                    WHERE n.nspname='public' AND c.relkind='r' AND a.attnum>0 AND NOT a.attisdropped
                    ORDER BY c.relname,a.attnum""")
        state['columns'] = cur.fetchall()
        cur.execute("""SELECT c.relname, k.conname, pg_get_constraintdef(k.oid)
                       FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
                       JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public'
                       ORDER BY c.relname,k.conname""")
        state['constraints'] = cur.fetchall()
        cur.execute("SELECT tablename,indexname,indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY tablename,indexname")
        state['indexes'] = cur.fetchall()
        cur.execute('SELECT row_to_json(t)::text FROM bm_control.migration_receipt t')
        state['migration_receipt'] = cur.fetchall()
    return state


def backup_roundtrip(dsn, bin_dir):
    """Only called on the socket of the private, disposable smoke cluster."""
    from psycopg import connect
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    cfg = conninfo_to_dict(dsn)
    socket = Path(cfg.get('host',''))
    require(socket.parent.parent == Path('/tmp') and socket.parent.name.startswith('bm-pg-')
            and socket.name=='socket' and socket.is_dir() and cfg.get('dbname')==DB_NAME
            and cfg.get('user')==DB_USER and cfg.get('port')==str(PORT), 'private restore endpoint')
    source = backup.PgTarget(str(socket), PORT, DB_NAME, DB_USER)
    restored = backup.PgTarget(str(socket), PORT, 'barcellometro_test_restore', DB_USER)
    # Create a synthetic activation receipt in the private source before the
    # dump; verify both data and metadata survive restore.
    receipt_state = {'id': 'a' * 32}
    from psycopg.rows import dict_row
    with connect(dsn, connect_timeout=10) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            for statement in RECEIPT_DDL:
                cur.execute(statement)
            cur.execute('''INSERT INTO bm_control.migration_receipt
                (id,schema_version,source_sha256,table_count,row_count,identity_count)
                VALUES (%s,1,%s,67,0,11)''', (receipt_state['id'], 'b' * 64))
            cur.execute(RECEIPT_QUERY)
            validate_receipt(cur.fetchall(), receipt_state)
    with tempfile.TemporaryDirectory(prefix='roundtrip-', dir=socket.parent) as tmp:
        directory = Path(tmp)
        dump = directory / 'fixture.dump'
        manifest = backup.postgres_dump(source, dump, bin_dir=bin_dir)
        require(manifest['sha256']==backup.file_sha256(dump), 'archive checksum')
        admin = backup.PgTarget(str(socket), PORT, 'postgres', DB_USER)
        with backup.pg_tool_environment(admin, directory) as env:
            backup.pg_tool(bin_dir,'createdb',['--no-password','--maintenance-db=postgres',restored.database],env,30)
        with backup.pg_tool_environment(restored, directory) as env:
            backup.pg_tool(bin_dir,'pg_restore',['--no-password','--dbname',restored.database,
                '--single-transaction','--exit-on-error','--no-owner','--no-acl',dump],env,120)
        with connect(dsn, connect_timeout=10, options='-c timezone=UTC -c statement_timeout=30000') as left:
            with connect(make_conninfo(dsn,dbname=restored.database),connect_timeout=10,
                         options='-c timezone=UTC -c statement_timeout=30000') as right:
                before, after = synthetic_state(left), synthetic_state(right)
                for name in before:
                    require(before[name]==after[name], f'restore mismatch: {name}')
        print('PASS: pg_dump / pg_restore, all 67 tables, data, constraints, indexes and 11 identity states', flush=True)
        print('PASS: cutover receipt preserved in PostgreSQL backup and restore', flush=True)


def cutover_verification_smoke(dsn, bin_dir):
    """Real COPY and final read-only verification in a third private database."""
    from contextlib import closing
    import json
    import sqlite3
    from psycopg import connect
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from tools.maintenance import bm_postgres_cutover as cutover
    from tools.maintenance import bm_postgres_migrate as migration
    migration.verify_private_endpoint(dsn)
    cfg = conninfo_to_dict(dsn)
    socket = Path(cfg['host'])
    name = 'barcellometro_test_cutover'
    admin = backup.PgTarget(str(socket), PORT, 'postgres', DB_USER)
    with tempfile.TemporaryDirectory(prefix='cutover-fixture-', dir=socket.parent) as tmp:
        directory = Path(tmp)
        snapshot = directory / 'fixture.sqlite'
        contract = json.loads(migration.CONTRACT.read_text(encoding='utf-8'))
        with closing(sqlite3.connect(snapshot)) as db:
            for table in TABLE_NAMES:
                db.execute(contract['tables'][table]['ddl'])
            for _, _, _, ddl in contract['objects']:
                db.execute(ddl)
            db.execute("INSERT INTO settings (key,value) VALUES ('fixture','test')")
            db.execute('INSERT INTO events(id) VALUES (10)')
            db.execute('DELETE FROM events')
            db.execute('INSERT INTO events(id) VALUES (2)')
            db.commit()
        inventory = migration.inventory(snapshot)
        migration.verify_inventory(inventory, contract)
        with backup.pg_tool_environment(admin, directory) as env:
            backup.pg_tool(bin_dir,'createdb',['--no-password','--maintenance-db=postgres',name],env,30)
        target_dsn = make_conninfo(dsn, dbname=name)
        with closing(sqlite3.connect(snapshot.as_uri()+'?mode=ro', uri=True)) as source:
            with connect(target_dsn,connect_timeout=10) as target:
                result = migration.copy_and_verify(source,target,contract,inventory['sequences'],
                                                   expected_identity=(name,DB_USER))
                sha = backup.file_sha256(snapshot)
                state = {'id':'c'*32}
                cutover.create_receipt(target,state,result,sha)
        with connect(target_dsn,connect_timeout=10) as target:
            with target.cursor() as cur:
                cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            verified = cutover.verify_receipt(target,state)
            require(verified['source_sha256']==sha and verified['row_count']==2, 'cutover receipt contents')
            cutover.verify_final_contents(snapshot,target,{'result':result})
        print('PASS: isolated cutover COPY, committed receipt and final read-only verification',flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bin-dir', type=Path, default=Path('/usr/lib/postgresql/14/bin'))
    args = parser.parse_args()
    preflight(args.bin_dir)
    # Fail before creating any temporary cluster if optional driver is absent.
    try:
        import psycopg  # noqa: F401
        import psycopg_pool  # noqa: F401
    except ImportError:
        raise SystemExit('Install tools/maintenance/requirements_postgres.txt first') from None
    # psycopg/libpq also uses process environment, not only subprocess env.
    for key in list(os.environ):
        if key.startswith('PG'):
            del os.environ[key]
    def interrupted(signum, frame):
        raise KeyboardInterrupt(f'interrupted ({signum})')
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    with private_cluster(args.bin_dir) as dsn:
        asyncio.run(asyncio.wait_for(exercise(dsn), timeout=180))
        index_installation_smoke(dsn)
        performance_smoke(dsn)
        backup_roundtrip(dsn, args.bin_dir)
        cutover_verification_smoke(dsn, args.bin_dir)
        from tools.maintenance.bm_postgres_native_tests import run_native_tests
        run_native_tests(dsn)
    print('POSTGRESQL SMOKE: ALL CHECKS PASSED (synthetic isolated database)', flush=True)


if __name__ == '__main__':
    main()
