"""Offline runtime routing tests; a real server is tested by bm_postgres_smoke."""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.database_config import DatabaseConfig
from app.services.database_runtime import (
    create_repository, create_live_repository, initialize_runtime_database,
    is_database_contention, is_integrity_error, is_postgres, verify_postgres_schema,
)
from app.services.postgres_repository import PostgresRepository
from app.services.postgres_schema_v1 import TABLE_NAMES
from app.services.qna_sessions_repo import QnaSessionsRepo
from app.services.greetings_backfill_service import GreetingsBackfillService
from app.services.status import StatusService
from app.services.scheduled_publications import TABLES, claim, skip_expired, record_summary_sent
from tests.test_postgres_schema_repository import LocalExecutor


def test_backend_factory_and_runtime_guard(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = DatabaseConfig(backend='sqlite')
    with pytest.raises(RuntimeError, match='SQLite startup blocked'):
        create_live_repository(cfg)
    with pytest.raises(RuntimeError, match='SQLite repository creation blocked'):
        create_repository(cfg)
    legacy = SimpleNamespace(initialize_schema=AsyncMock())
    with pytest.raises(RuntimeError, match='Non-PostgreSQL runtime'):
        asyncio.run(initialize_runtime_database(legacy))
    legacy.initialize_schema.assert_not_awaited()
    pgcfg = DatabaseConfig(backend='postgresql', postgres_dsn='not-a-real-dsn')
    pg = create_repository(pgcfg)
    assert is_postgres(pg)
    with pytest.raises(RuntimeError, match='not enabled'):
        create_live_repository(pgcfg)
    with pytest.raises(RuntimeError, match='not enabled'):
        asyncio.run(initialize_runtime_database(pg))
    assert pg._pool is None


@pytest.mark.parametrize('name,version,tables,ok', [
    ('barcellometro_test_smoke', '140024', TABLE_NAMES, True),
    ('overlay_manager', '140024', TABLE_NAMES, False),
    ('barcellometro_test_smoke', '130001', TABLE_NAMES, False),
    ('barcellometro_test_smoke', '140024', TABLE_NAMES[:-1], False),
])
def test_schema_preflight_is_read_only(name, version, tables, ok):
    async def run():
        pg = create_repository(DatabaseConfig(backend='postgresql', postgres_dsn='not-used'))
        pg.fetchone = AsyncMock(return_value={'name': name, 'version': version})
        pg.fetchall = AsyncMock(return_value=[{'tablename': n} for n in tables])
        pg.execute = AsyncMock(side_effect=AssertionError('unexpected write'))
        if ok:
            await verify_postgres_schema(pg, expected_database='barcellometro_test_smoke')
        else:
            with pytest.raises(RuntimeError):
                await verify_postgres_schema(pg, expected_database='barcellometro_test_smoke')
        pg.execute.assert_not_awaited()
        with pytest.raises(ValueError):
            await verify_postgres_schema(pg, expected_database='overlay_manager')
    asyncio.run(run())


def test_database_error_classification_is_narrow():
    class Failure(Exception):
        def __init__(self, state, constraint=None):
            self.sqlstate = state
            self.diag = SimpleNamespace(constraint_name=constraint)
    assert not is_database_contention(sqlite3.OperationalError('database is locked'))
    assert not is_database_contention(sqlite3.OperationalError('no such table'))
    for state in ('55P03', '40001', '40P01'):
        assert is_database_contention(Failure(state))
    for state in ('08006', '42P01', '57014', '23505'):
        assert not is_database_contention(Failure(state))
    assert not is_integrity_error(sqlite3.IntegrityError())
    assert is_integrity_error(Failure('23505', 'uniq_active_voice_session_per_channel'))
    assert is_integrity_error(Failure('23505', 'voice_sessions_voice_session_id_key'))
    assert not is_integrity_error(Failure('23505', 'unrelated_constraint'))
    assert not is_integrity_error(Failure('23503'))


def test_native_qna_followup_and_greetings_and_status():
    async def run():
        pg = LocalExecutor()
        try:
            qna = QnaSessionsRepo(pg)
            history = [{'role': 'user', 'content': 'fixture'}]
            await qna.save_session(anchor_message_id=101, guild_id=1, channel_id=2, user_id=3,
                                   scope='channel_qna', history=history, model_name='test')
            saved = await qna.get_session(101)
            assert saved and saved.session.history == history and saved.user_id == 3
            await pg.execute('UPDATE qna_followup_sessions SET expires_at = %s', ('2000-01-01T00:00:00+00:00',))
            assert await qna.get_session(101) is None
            assert await pg.count_table('qna_followup_sessions') == 0
            greetings = GreetingsBackfillService(pg)
            assert await greetings._count_canonical_records(None) == 0
            assert await greetings._load_moderation_candidates(None) == []
            assert await greetings._load_temp_ban_lookup('1') == {}
            assert await greetings._load_inactivity_state_lookup('1') == {}
            assert await greetings._load_event_fallback_candidates('1', []) == []
            general = await StatusService(pg).general_status()
            assert general['db_path'] == 'PostgreSQL / barcellometro'
            assert general['users_count'] == 0
        finally:
            pg.conn.close()
    asyncio.run(run())


@pytest.mark.parametrize('table', list(TABLES))
def test_scheduler_routes_only_to_native_endpoints(table):
    async def run():
        pg = create_repository(DatabaseConfig(backend='postgresql', postgres_dsn='unused'))
        now = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
        row = {'id': 42, 'next_run_at': (now-timedelta(seconds=30)).isoformat(),
               'repeat_every_value': 1, 'repeat_every_unit': 'days',
               'every_minutes': 1440, 'interval_minutes': 1440, 'updated_at': now.isoformat()}
        pg.publication_candidates = AsyncMock(return_value=[row])
        pg.compare_and_swap_publication = AsyncMock(return_value=True)
        pg.record_summary_publication_sent = AsyncMock()
        pg.execute = pg.fetchall = pg.fetchone = AsyncMock(side_effect=AssertionError('raw query reached service'))
        assert await skip_expired(pg, now, startup=True, tables=[table]) == 1
        pg.publication_candidates.assert_awaited_once_with(table, now.isoformat())
        args = pg.compare_and_swap_publication.await_args.args
        assert args[0] == table and args[1] == row and datetime.fromisoformat(args[2]) > now
        assert await claim(pg, table, row, now)
        if TABLES[table][2]:
            await record_summary_sent(pg, table, 42)
            assert pg.record_summary_publication_sent.await_args.args[:2] == (table,42)
        pg.execute.assert_not_awaited()
    asyncio.run(run())


def test_new_archetype_and_member_display_queries():
    async def run():
        pg = LocalExecutor()
        try:
            start='2026-12-03T08:00:00+00:00'; end='2026-12-03T09:00:00+00:00'
            await pg.upsert_user('3','name',None,'Name',None,False,start,True)
            await pg.upsert_guild_membership('1','3','Nick',None,start)
            await pg.insert_message('10','1','2','3',start,'hello',None,['4'],[],[])
            await pg.insert_aura_ledger_event('1','3','2',start,'mission_completed',5,{})
            assert await pg.list_member_display_names('1') == [{'user_id':'3','display':'Nick'}]
            totals,days,mentions,first,mission=await pg.fetch_archetype_metric_rows('1','3',start,end)
            assert totals['msg_count']==totals['channel_diversity']==totals['active_days']==1
            assert days[0]['day_msgs']==1 and mentions[0]['mentions_json'] == '["4"]'
            assert first['cnt']==mission['completed']==1
        finally:
            pg.conn.close()
    asyncio.run(run())


def test_smoke_cluster_is_private_and_does_not_inherit_postgres_environment(monkeypatch, tmp_path):
    from tools.maintenance.bm_postgres_smoke import clean_pg_env, cluster_options, DB_NAME, DB_USER
    monkeypatch.setenv('PGHOST','production')
    monkeypatch.setenv('PGDATABASE','overlay_manager')
    monkeypatch.setenv('PGPASSWORD','secret')
    assert all(not k.startswith('PG') for k in clean_pg_env())
    options=cluster_options(tmp_path)
    assert 'listen_addresses=' in options
    assert f'unix_socket_directories={tmp_path}' in options
    assert 'unix_socket_permissions=0700' in options
    assert DB_NAME.startswith('barcellometro_test_') and DB_USER=='bm_test'
