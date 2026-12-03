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
from app.services.database_runtime import create_repository, is_integrity_error, verify_postgres_schema
from app.services.postgres_schema_v1 import initialize_empty_schema
from app.services.qna_sessions_repo import QnaSessionsRepo
from app.services.greetings_backfill_service import GreetingsBackfillService
from app.services.scheduled_publications import TABLES, claim, skip_expired, record_summary_sent
from app.services.status import StatusService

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
    for binary in ('initdb', 'pg_ctl', 'createdb'):
        if not (bin_dir / binary).is_file() or not os.access(bin_dir / binary, os.X_OK):
            raise RuntimeError(f'Missing executable: {bin_dir / binary}')
    if shutil.disk_usage('/tmp').free < 1024**3:
        raise RuntimeError('At least 1 GiB free disk space is required for the isolated smoke test')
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
    print('POSTGRESQL SMOKE: ALL CHECKS PASSED (synthetic isolated database)', flush=True)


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
        asyncio.run(exercise(dsn))


if __name__ == '__main__':
    main()
