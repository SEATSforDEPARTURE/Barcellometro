"""Offline runtime routing tests; a real server is tested by bm_postgres_smoke."""
import asyncio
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
from tests.postgres_native.repository import open_test_repository


def test_native_qna_followup_and_greetings_and_status():
    async def run():
        pg = await open_test_repository()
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
            await pg.close()
    asyncio.run(run())


def test_new_archetype_and_member_display_queries():
    async def run():
        pg = await open_test_repository()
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
            await pg.close()
    asyncio.run(run())
