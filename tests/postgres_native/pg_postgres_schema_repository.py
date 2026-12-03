"""Repository API and schema regression checks."""
import asyncio
import inspect
import re
from psycopg import IntegrityError
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest

from tests.postgres_native.repository import open_test_repository
from app.services.postgres_repository import PostgresRepository
from app.services.postgres_schema_v1 import (
    TABLE_DDL, INDEX_DDL, TABLE_NAMES, IDENTITY_TABLES, NULLABLE_UNIQUE_TABLES,
    initialize_empty_schema,
)


def test_frozen_schema_matches_migration_contract():
    import json
    from pathlib import Path
    async def run():
        db = await open_test_repository()
        try:
            contract = json.loads(Path('tools/maintenance/bm_sqlite_schema_v1.json').read_text())
            rows = await db.fetchall("""SELECT table_name,column_name,data_type,is_nullable,is_identity
                FROM information_schema.columns WHERE table_schema='public'""")
            actual = {(r['table_name'],r['column_name']): (r['data_type'],r['is_nullable'],r['is_identity']) for r in rows}
            expected = {}
            for table, spec in contract['tables'].items():
                for _, name, typ, notnull, _, pk, _ in spec['columns']:
                    identity = table in IDENTITY_TABLES and pk == 1 and typ == 'INTEGER'
                    expected[table,name] = ('bigint' if typ == 'INTEGER' else 'text', 'NO' if identity or notnull else 'YES', 'YES' if identity else 'NO')
            assert actual == expected
            assert len(TABLE_NAMES) == len(TABLE_DDL) == 67
            assert len(actual) == 548
            assert len(IDENTITY_TABLES) == 11
            assert len(NULLABLE_UNIQUE_TABLES) == 26
            assert len(INDEX_DDL) == 23
            # Compare actual unique index keys and explicit index names, including nullable keys.
            keys = await db.fetchall("""SELECT t.relname AS tab, i.relname AS name, ix.indisunique AS uniq,
                array_agg(a.attname::text ORDER BY k.ord) AS cols
                FROM pg_index ix JOIN pg_class t ON t.oid=ix.indrelid
                JOIN pg_namespace n ON n.oid=t.relnamespace JOIN pg_class i ON i.oid=ix.indexrelid
                CROSS JOIN LATERAL unnest(ix.indkey::smallint[]) WITH ORDINALITY AS k(num,ord)
                JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=k.num
                WHERE n.nspname='public' GROUP BY t.relname,i.relname,ix.indisunique""")
            for table,spec in contract['tables'].items():
                old = {tuple(c[2] for c in idx['columns'] if c[-1]) for idx in spec['indexes'] if idx['metadata'][2]}
                if table in IDENTITY_TABLES:
                    old.add(tuple(c[1] for c in spec['columns'] if c[5]))
                assert old == {tuple(k['cols']) for k in keys if k['tab']==table and k['uniq']}, table
                for idx in spec['indexes']:
                    if idx['metadata'][3]=='c':
                        assert any(k['tab']==table and k['name']==idx['metadata'][1] and tuple(k['cols'])==tuple(c[2] for c in idx['columns'] if c[-1]) for k in keys), table
            fks = await db.fetchall("""SELECT tc.table_name, kcu.column_name, ccu.table_name AS foreign_table,
                ccu.column_name AS foreign_column, rc.delete_rule, rc.update_rule
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu USING (constraint_catalog,constraint_schema,constraint_name)
                JOIN information_schema.constraint_column_usage ccu USING (constraint_catalog,constraint_schema,constraint_name)
                JOIN information_schema.referential_constraints rc USING (constraint_catalog,constraint_schema,constraint_name)
                WHERE tc.table_schema='public' AND tc.constraint_type='FOREIGN KEY'""")
            expected_fk = {(t,f[3],f[2],f[4],f[6],f[5]) for t,spec in contract['tables'].items() for f in spec['foreign_keys']}
            assert {(r['table_name'],r['column_name'],r['foreign_table'],r['foreign_column'],r['delete_rule'],r['update_rule']) for r in fks} == expected_fk
            values = ('g','u',None,'start','end',1,0,1,'{}','now')
            for _ in range(2):
                await db.execute('INSERT INTO aura_results VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)', values)
            assert await db.count_table('aura_results') == 2
        finally:
            await db.close()
    asyncio.run(run())


def test_native_ingestion_inactivity_and_atomic_counters():
    async def run():
        db=await open_test_repository()
        ts='2026-12-03T10:00:00+00:00'; after='2026-12-03T10:01:00+00:00'
        try:
            await db.set_setting('key','value'); assert await db.get_setting('key')=='value'
            await db.upsert_user('1','user',None,'User',None,False,ts,True)
            await db.upsert_user('1','user',None,'User',None,False,after,True)
            assert (await db.fetchone('SELECT message_count FROM users WHERE user_id = %s',('1',)))['message_count']==2
            await db.insert_message('10','g','c','1',ts,'first',None,[],[],[])
            await db.record_inactivity_history([('10','g','c','1',ts),('11','g','c','1',after)])
            assert await db.fetch_message_counts_by_user_since('g',ts)=={1:2}
            assert (await db.fetch_last_message_info_by_user_guild('g'))[1]['message_id']=='11'
            await db.mark_message_deleted('10')
            assert await db.fetch_message_counts_by_user_since('g',ts)=={1:1}
            await db.save_inactivity_checkpoint('g','c',ts,after)
            await db.prune_inactivity_history('g',after)
            assert (await db.fetch_inactivity_checkpoints('g'))[0]['start_ts']==after
            assert [await db.increment_usage('g','1','cmd','2026-12-03',ts) for _ in range(3)]==[1,2,3]
            assert await db.increment_barcello_daily_color('g','c','2026-12-03','green',ts)==(1,True)
            assert await db.increment_barcello_daily_color('g','c','2026-12-03','green',after)==(2,False)
            await db.execute("INSERT INTO trigger_phrases (guild_id,channel_id,phrase) VALUES (%s,%s,%s)",('g','c','phrase'))
            assert await db.increment_phrase_user_stats(1,'1',ts,'10')==1
            assert await db.increment_phrase_user_stats(1,'1',after,'11')==2
            await db.start_voice_session('v','g','voice',ts,{})
            with pytest.raises(IntegrityError):
                await db.start_voice_session('v2','g','voice',ts,{})
            await db.end_voice_session('v',after)
            await db.start_voice_session('v2','g','voice',after,{})
            assert (await db.get_active_voice_session('g','voice'))['voice_session_id']=='v2'
        finally: await db.close()
    asyncio.run(run())


def test_native_schedule_returning_and_compare_and_swap():
    async def run():
        db=await open_test_repository(); ts='2026-12-03T10:00:00+00:00'; following='2026-12-04T10:00:00+00:00'
        try:
            channel_id=await db.create_channel_summary_schedule(guild_id='g',channel_id='c',schedule_type='oggi',embed_section=None,start_ts=None,end_ts=None,publish_at=ts,repeat_every_value=1,repeat_every_unit='days',created_by='u')
            server_id=await db.create_server_summary_schedule(guild_id='g',schedule_type='oggi',start_ts=None,end_ts=None,publish_at=ts,repeat_every_value=1,repeat_every_unit='days',created_by='u')
            barcello_id=await db.create_trigger_barcello_schedule(guild_id='g',channel_id='c',publish_at=ts,next_run_at=ts,every_minutes=1440)
            campaign_id=await db.create_message_campaign(guild_id='g',channel_id='c',campaign_type='CUSTOM',name='name',text='hello',text_green=None,text_yellow=None,text_red=None,text_black=None,enabled=True,start_time_local='10:00',interval_minutes=60,jitter_seconds=0,only_if_idle_minutes=0,mood_mode='AUTO',next_run_at=ts,created_by='u')
            config_id=await db.create_campaign_content_config(guild_id='g',channel_id='c',service_type='NEWS',enabled=True,time_local='10:00',interval_minutes=60,embed_title=None,embed_color=None,sources_json='[]',categories_json=None,extras_json=None,next_run_at=ts)
            assert (channel_id,server_id,barcello_id,campaign_id,config_id)==(1,1,1,1,1)
            for table,ident in [('channel_summary_schedule',channel_id),('server_summary_schedule',server_id),('trigger_barcello_schedules',barcello_id),('message_campaigns',campaign_id),('campaign_content_configs',config_id)]:
                row=await db.fetchone(f'SELECT * FROM {table} WHERE id = %s',(ident,))
                assert await db.compare_and_swap_publication(table,row,following,ts)
                assert not await db.compare_and_swap_publication(table,row,following,ts)
                new=await db.fetchone(f'SELECT * FROM {table} WHERE id = %s',(ident,))
                assert new['next_run_at']==following and new['last_sent_at'] is None
                await db.execute(f'UPDATE {table} SET updated_at = %s WHERE id = %s',('edited',ident))
                assert not await db.compare_and_swap_publication(table,new,None,ts)
                fresh=await db.fetchone(f'SELECT * FROM {table} WHERE id = %s',(ident,))
                assert await db.compare_and_swap_publication(table,fresh,None,ts)
                closed=await db.fetchone(f'SELECT * FROM {table} WHERE id = %s',(ident,))
                assert closed['last_sent_at'] is None
                assert closed.get('status')=='completed' or closed.get('enabled')==0
            with pytest.raises(KeyError): await db.compare_and_swap_publication('settings',{},None,ts)
        finally: await db.close()
    asyncio.run(run())


class SchemaProbe:
    def __init__(self,name='barcellometro_test_schema',count=0):
        self.name=name;self.count=count;self.executed=[];self.state=[]
    @asynccontextmanager
    async def transaction(self):
        self.state.append('begin')
        try: yield self
        except BaseException:
            self.state.append('rollback');raise
        else: self.state.append('commit')
    async def fetchone(self,query,params=()):
        return {'name':self.name} if 'current_database' in query else {'count':self.count}
    async def execute(self,query,params=()): self.executed.append(query);return 0


def test_native_moderation_config_and_partial_updates():
    async def run():
        db = await open_test_repository()
        try:
            await db.upsert_inactivity_config('g', atrio_channel_id='legacy', template_grace='grace', check_interval_minutes=14)
            await db.set_inactivity_auto_enabled('g', True)
            await db.upsert_inactivity_config('g', reminder_cooldown_seconds=1800)
            cfg = await db.get_inactivity_config('g')
            assert cfg['auto_enabled'] == 1 and cfg['notify_channel_id'] == 'legacy'
            assert cfg['template_grace'] == cfg['dm_reminder_template'] == 'grace'
            assert cfg['reminder_cooldown_seconds'] == 1800 and cfg['check_interval_minutes'] == 14
            await db.upsert_users_dm_config('g', grace_template='DM', cooldown_seconds=60)
            await db.set_users_dm_enabled('g', False)
            cfg = await db.get_users_dm_config('g')
            assert cfg['grace_template'] == 'DM' and cfg['cooldown_seconds'] == 60 and cfg['enabled'] == 0
            # No read-modify-write for independent policy edits.
            assert not any('SELECT * FROM inactivity_config' in q or 'SELECT * FROM users_dm_config' in q for q, _ in db.statements[:3])
        finally: await db.close()
    asyncio.run(run())


def test_native_moderation_actions_and_atomic_clear():
    async def run():
        db = await open_test_repository()
        start = '2026-12-03T10:00:00+00:00'; end = '2026-12-04T10:00:00+00:00'
        try:
            await db.add_temp_ban('g','u',end,'test')
            await db.mark_user_kicked('g','u',start)
            assert [r['user_id'] for r in await db.list_active_tempbans('g',now_iso=start)] == ['u']
            assert not await db.list_active_tempbans('g',now_iso=end)
            await db.clear_user_ban_state('g','u')
            assert not await db.list_inactivity_banned_states('g')
            assert not await db.list_due_temp_unbans(end)
            await db.mark_user_reminded('g','u',start)
            await db.log_moderation_action(guild_id='g',user_id='u',moderator_id='m',action_type='grace',reason='test',expires_at=end,metadata={})
            assert await db.list_active_grace_users('g',now_iso=start)
            await db.revoke_user_grace_state('g','u',now_iso=start)
            assert not await db.list_active_grace_users('g',now_iso=start)
            assert (await db.get_inactivity_user_state('g','u'))['last_reminder_at'] is None
        finally: await db.close()
    asyncio.run(run())


def test_native_member_flow_deduplication_and_visibility():
    async def run():
        db = await open_test_repository(); ts = '2026-12-03T10:00:00+00:00'
        try:
            args = dict(guild_id='g',user_id='u',event_type_key='kick',occurred_at=ts,source='test',source_ref='same',metadata={'x':1})
            a = await db.insert_member_flow_event(**args)
            b = await db.insert_member_flow_event(**args)
            assert a['id']==b['id'] and a['metadata']=={'x':1}
            assert await db.count_member_flow_events_for_user('g','u','kick')==1
            assert await db.hide_member_flow_events('g','u',['kick'])==1
            assert await db.hide_member_flow_events('g','u',['kick'])==0
            assert await db.count_member_flow_events_for_user('g','u','kick')==0
            assert await db.count_member_flow_events_for_user('g','u','kick',visible_only=False)==1
        finally: await db.close()
    asyncio.run(run())


def test_native_aura_policy_ledger_and_report():
    async def run():
        db=await open_test_repository(); start='2026-12-03T10:00:00+00:00'; end='2026-12-04T10:00:00+00:00'
        try:
            await db.upsert_aura_policy('g',enabled=True,exclude_bots=False,eligible_roles_json=['r'])
            await db.upsert_aura_policy('g',min_messages=30)
            cfg=await db.get_aura_policy('g'); assert cfg['enabled'] and not cfg['exclude_bots'] and cfg['eligible_roles_json']==['r'] and cfg['min_messages']==30
            await db.upsert_aura_user_profile(guild_id='g',user_id='u',eligible=1,eligibility_reason='ok',role_tier='role1',last_computed_at=start)
            await db.insert_aura_ledger_event('g','u','c',start,'positive',5,{'message_id':'1','source_event':'message'})
            await db.insert_aura_ledger_event('g','u','c',start,'negative',-3,{})
            await db.insert_aura_ledger_event('g','u',None,start,'guild',9,{})
            assert await db.sum_aura_points('g','u',channel_id='c')==2
            assert await db.sum_aura_points('g','u')==9
            assert await db.aura_ledger_event_already_recorded(guild_id='g',user_id='u',reason_code='positive',message_id='1',source_event='message')
            result=await db.fetch_aura_channel_ledger_report('g','c',start,end)
            assert result['totals']=={'positive':5,'negative':-3,'users_count':1}
            assert await db.fetch_aura_channel_top_users('g','c',start,end)==[{'user_id':'u','total':2}]
            assert await db.fetch_aura_channel_users_with_history_before('g','c',end,['u','x'])=={'u'}
            assert await db.has_aura_channel_history_before('g','c',end)
            assert (await db.fetch_aura_ledger_report('g',start,end))['totals']['positive']==14
        finally: await db.close()
    asyncio.run(run())


def test_native_trigger_milestones_and_qna_search():
    async def run():
        db=await open_test_repository(); start='2026-12-03T10:00:00+00:00'; end='2026-12-04T10:00:00+00:00'
        try:
            await db.upsert_channel('c','g','channel',1,'text',None,0,0)
            assert await db.is_channel_enabled('c')
            await db.set_trigger_enabled('g','c','frasi',True)
            assert await db.get_trigger_enabled_any_channel('g','frasi')
            await db.add_trigger_phrase('g','c','hello','CONTAINS',False,allowed_role_ids=['r','r'])
            phrase=(await db.list_trigger_phrases('g','c'))[0]; assert phrase['allowed_role_ids']==['r']
            await db.upsert_trigger_phrase_milestone(phrase['id'],5,'yay')
            assert await db.delete_trigger_phrase_milestone(phrase['id'],5)
            assert not await db.delete_trigger_phrase_milestone(phrase['id'],5)
            await db.upsert_user('u','user',None,'User',None,False,start,True)
            await db.insert_message('1','g','c','u',start,'hello world',None,[],[],[])
            assert (await db.search_guild_messages(guild_id='g',query_text='hello'))[0]['message_id']=='1'
            assert (await db.search_channel_messages('c','hello'))[0]['author_name']=='User'
            await db.upsert_qna_session_history('g','c','u',[{'role':'user','content':'hello'}],start,end)
            assert await db.get_qna_session_history('g','c','u',start)==[{'role':'user','content':'hello'}]
            assert await db.get_qna_session_history('g','c','u','2026-12-05T00:00:00+00:00')==[]
            with pytest.raises(ValueError): await db.count_table('messages; DROP TABLE users')
        finally: await db.close()
    asyncio.run(run())


def test_native_external_query_endpoints():
    async def run():
        db = await open_test_repository(); start='2026-12-03T10:00:00+00:00'; end='2026-12-04T10:00:00+00:00'
        try:
            await db.set_setting('voice_ingest.x','1'); await db.set_setting('other','2')
            assert await db.list_settings_by_prefix('voice_ingest.')==[{'key':'voice_ingest.x','value':'1'}]
            await db.upsert_channel('c','g','channel',1,'text',None,0,0)
            assert await db.get_channel_enabled_value('c') == 1 and await db.get_channel_enabled_value('missing') is None
            await db.upsert_user('u','user',None,'User',None,False,start,True)
            await db.upsert_user('b','bot',None,'Bot',None,True,start,True)
            await db.insert_message('1','g','c','u',start,'hello',None,[],[],[])
            await db.insert_message('2','g','c','b',start,'bot',None,[],[],[])
            assert await db.count_nonbot_channel_messages('c',start,end)==1
            assert (await db.recent_barcello_activity('c',start,end))['authors']==2
            assert len(await db.fetch_trigger_target_messages('c','u',start,end))==1
            assert await db.fetch_trigger_target_messages('c','b',start,end)==[]
            await db.upsert_qna_followup(anchor_message_id='1',guild_id='g',channel_id='c',user_id=None,scope='general_llm',history_json='[]',model_name=None,created_at=start,updated_at=start,expires_at=end)
            assert (await db.fetch_qna_followup('1',start))['user_id'] is None
            assert await db.fetch_qna_followup('1',end) is None
            assert await db.delete_expired_qna_followups(end)==1
            await db.add_temp_ban('g','u',end,None)
            await db.mark_user_kicked('g','u',start)
            assert len(await db.list_temp_ban_backfill_rows('g'))==1
            assert len(await db.list_inactivity_backfill_rows('g'))==1
            assert await db.list_moderation_backfill_rows(None,())==[]
            assert await db.list_member_join_leave_events('g')==[]
            assert await db.count_canonical_member_flow(None)==0
            assert await db.count_open_voice_sessions()==0
            with pytest.raises(ValueError): await db.record_summary_publication_sent('settings',1,start)
        finally: await db.close()
    asyncio.run(run())
