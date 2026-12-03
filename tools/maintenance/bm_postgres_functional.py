"""Synthetic functional contracts for the real, private PostgreSQL release gate.

No CLI, no production connection creation, no Discord/AI. The caller supplies
an already-open isolated repository. The shared scenarios can also run against
an offline executor in pytest, which does not certify PostgreSQL dialect SQL.
"""
from __future__ import annotations

import re

G = '90001'
C = '90002'
U = '90003'
V = '90004'
BOT = '90005'
M = '90006'
N = '90007'
T = '2026-01-02T10:00:00+00:00'
LATER = '2026-01-02T10:01:00+00:00'
START = '2026-01-02T09:00:00+00:00'
END = '2026-01-02T11:00:00+00:00'


def check(value, label):
    if not value:
        raise AssertionError('PostgreSQL functional contract: ' + label)


async def messages_qna(db):
    await db.upsert_channel(C, G, 'fixture', True, 'text', None, False, 0)
    check(await db.is_channel_enabled(C), 'channel enabled')
    await db.set_channel_enabled(C, 0)
    check(not await db.is_channel_enabled(C), 'channel disabled')
    await db.set_channel_enabled(C, 1)
    for user, bot in ((U, False), (V, False), (BOT, True)):
        await db.upsert_user(user, user, None, user, None, bot, T, True)
    await db.upsert_guild_membership(G, U, 'Nickname', None, T)
    await db.insert_message(M, G, C, U, T, 'fixture conversation', None, [V], [], [])
    await db.insert_message(N, G, C, V, LATER, 'fixture answer', M, [], [], [])
    await db.insert_message('90008', G, C, BOT, T, 'fixture bot', None, [], [], [])
    await db.insert_message('90009', G, C, U, T, 'fixture deleted', None, [], [], [])
    await db.mark_message_deleted('90009')
    for mention in (f'<@{V}>', f'<@!{V}>', f'<@{U}> <@{V}>'):
        rows = await db.fetch_qna_conversation_between_users(guild_id=G, user_a_id=U, question=mention, start_ts=START, end_ts=END)
        check([r['message_id'] for r in rows] == [N, M], 'conversation recognizes Discord mentions and excludes deleted rows')
    check(not await db.fetch_qna_conversation_between_users(guild_id=G, user_a_id=U, question=f'<@{U}>', start_ts=START, end_ts=END), 'self mention excluded')
    for rows in (await db.search_guild_messages(guild_id=G, query_text='fixture'), await db.search_channel_messages(C, 'fixture'), await db.fetch_qna_messages(guild_id=G, start_ts=START, end_ts=END, topic='fixture')):
        check({r['message_id'] for r in rows} == {M, N}, 'search filters bots and deleted messages')
    check(await db.fetch_qna_user_stats(guild_id=G, user_id=U, start_ts=START, end_ts=END) == {'messages':1,'channels':1,'active_days':1}, 'QNA statistics')
    check(await db.fetch_user_display_name(guild_id=G, user_id=U) == 'Nickname', 'membership display name')
    check(await db.fetch_message_authors_by_ids([M,N]) == {M:U,N:V}, 'dynamic IN list')
    check(await db.fetch_message_authors_by_ids([]) == {}, 'empty IN list')
    await db.update_message_edit(M, LATER, 'edited fixture')
    row = await db.fetch_message_by_id(channel_id=C, message_id=M)
    check(row['content'] == 'edited fixture', 'message editing')
    history = [{'role':'user','content':'fixture'}]
    await db.upsert_qna_session_history(G,C,U,history,T,END)
    check(await db.get_qna_session_history(G,C,U,LATER) == history, 'QNA history roundtrip')
    check(await db.get_qna_session_history(G,C,U,'2026-01-03T00:00:00+00:00') == [], 'QNA history expiration')
    await db.set_qna_bonus(G,U,5,None)
    check(await db.get_qna_bonus(G,U) == (5,None), 'QNA bonus')
    await db.clear_qna_bonus(G,U)
    await db.upsert_role_policy(G,'90010','fixture',5,10)
    check((await db.fetch_role_policy(G,'90010','fixture'))['usage_limit']==5, 'role policy')
    await db.upsert_user_policy(G,U,'fixture',3,20)
    check((await db.fetch_user_policy(G,U,'fixture'))['cooldown_seconds']==20, 'user policy')
    await db.delete_role_policy(G,'90010','fixture')
    await db.delete_user_policy(G,U,'fixture')


async def aura_barcello(db):
    await db.upsert_aura_policy(G, enabled=True, exclude_bots=False, eligible_roles_json=['90010'])
    await db.upsert_aura_policy(G, min_messages=30)
    cfg = await db.get_aura_policy(G)
    check(cfg['enabled'] and not cfg['exclude_bots'] and cfg['min_messages']==30 and cfg['eligible_roles_json']==['90010'], 'AURA partial policy updates')
    await db.upsert_aura_user_profile(guild_id=G,user_id=U,eligible=1,eligibility_reason='fixture',role_tier='role1',last_computed_at=T)
    await db.insert_aura_ledger_event(G,U,C,T,'positive',5,{})
    await db.insert_aura_ledger_event(G,U,C,LATER,'negative',-3,{})
    await db.insert_aura_ledger_event(G,U,None,T,'guild',9,{})
    check(await db.sum_aura_points(G,U,channel_id=C)==2 and await db.sum_aura_points(G,U)==9, 'AURA nullable channel filter')
    check((await db.fetch_aura_ledger_report(G,START,END))['totals']=={'positive':14,'negative':-3,'users_count':1}, 'AURA report numeric aggregates')
    check((await db.fetch_aura_channel_ledger_report(G,C,START,END))['totals']['positive']==5, 'AURA channel report')
    check(await db.fetch_aura_channel_top_users(G,C,START,END)==[{'user_id':U,'total':2}], 'AURA ranking')
    karma = await db.fetch_aura_channel_avg_user_karma_score(G,C,START,END)
    check(karma=={'avg_score':0.25,'participants_count':1}, 'AURA floating-point division')
    check(await db.fetch_aura_channel_users_with_history_before(G,C,END,[U,V])=={U}, 'AURA history lookup')
    check(await db.has_aura_channel_history_before(G,C,END), 'AURA history exists')
    await db.assign_aura_mission(guild_id=G,user_id=U,mission_id='fixture',assigned_at=T,due_date=END,reward_points=10)
    await db.complete_aura_mission(guild_id=G,user_id=U,mission_id='fixture',assigned_at=T,completed_at=LATER)
    check((await db.fetch_aura_mission_stats(G,START,END))['completed_count']==1, 'AURA mission completion')
    await db.upsert_archetype_profile(guild_id=G,user_id=U,period_days=90,archetype_scores_json='{}',metrics_json='{}',computed_at=T)
    check((await db.fetch_latest_archetype_profile(G,U))['period_days']==90, 'archetype persistence')
    for score, ts in ((10,T),(20,LATER)):
        await db.put_barcello_snapshot(guild_id=G,channel_id=C,window_minutes=60,window_end_ts=ts,score=score,reasons_json='[]',metrics_json='{}',computed_ts=ts)
    check((await db.get_barcello_snapshot(G,C,60,T))['score']==10, 'Barcello snapshot')
    check((await db.get_barcello_snapshot_before(G,C,60,LATER))['score']==10, 'Barcello previous snapshot')
    check([r['score'] for r in await db.get_barcello_snapshots_before(G,C,60,END)]==[20,10], 'Barcello history')
    await db.put_barcello_window_analysis(guild_id=G,channel_id=C,window_end_ts=T,window_minutes=60,metrics_json='{}',reasons_json='[]')
    await db.put_barcello_message_classifications(guild_id=G,channel_id=C,window_end_ts=T,items_json='[]')
    check(await db.increment_barcello_daily_color(G,C,'2026-01-02','green',T)==(1,True), 'Barcello initial counter')
    check(await db.increment_barcello_daily_color(G,C,'2026-01-02','green',LATER)==(2,False), 'Barcello increment')
    await db.set_barcello_last_notified(G,C,'green',T)
    check(await db.get_barcello_last_notified(G,C,'green')==T, 'Barcello cooldown')


async def triggers(db):
    await db.set_trigger_enabled(G,C,'frasi',True)
    check(await db.get_trigger_enabled_any_channel(G,'frasi'), 'trigger enabled')
    await db.add_trigger_phrase(G,C,'fixture','CONTAINS',False,allowed_role_ids=['90010','90010'])
    phrase = (await db.list_trigger_phrases(G,C))[0]
    ident = phrase['id']
    check(phrase['allowed_role_ids']==['90010'], 'trigger role serialization')
    check(await db.increment_phrase_user_stats(ident,U,T,M)==1, 'phrase counter initial')
    check(await db.increment_phrase_user_stats(ident,U,LATER,N)==2, 'phrase counter update')
    stats = await db.get_trigger_phrase_stats_summary(G,ident)
    check(type(stats['total_uses']) is int and stats['total_uses']==2 and stats['unique_users']==1, 'phrase aggregate contract')
    await db.upsert_trigger_phrase_milestone(ident,5,'fixture')
    check(len(await db.list_trigger_phrase_milestones(ident))==1, 'phrase milestone')
    check(await db.delete_trigger_phrase_milestone(ident,5) and not await db.delete_trigger_phrase_milestone(ident,5), 'phrase milestone deletion rowcount')
    await db.set_trigger_phrase_global_milestone(G,10,'fixture')
    check(len(await db.list_trigger_phrase_global_milestones(G))==1, 'global milestone')
    await db.set_trigger_state(G,C,'fixture',{'x':1})
    check(await db.get_trigger_state(G,C,'fixture')=={'x':1}, 'trigger state JSON')
    await db.remove_trigger_phrase_by_id(G,ident)
    check(not await db.list_trigger_phrases(G,C), 'phrase deletion')
    check(not await db.get_phrase_user_stats(ident,U), 'phrase foreign-key cascade')


async def moderation(db):
    await db.upsert_inactivity_config(G,enabled=True,check_interval_minutes=30,template_grace='fixture')
    await db.upsert_inactivity_config(G,ban_days=3)
    cfg = await db.get_inactivity_config(G)
    check(cfg['enabled']==1 and cfg['ban_days']==3 and cfg['check_interval_minutes']==30 and cfg['template_grace']=='fixture', 'inactivity partial config')
    await db.upsert_users_dm_config(G,enabled=False,grace_template='fixture')
    await db.upsert_users_dm_config(G,cooldown_seconds=90)
    cfg = await db.get_users_dm_config(G)
    check(cfg['enabled']==0 and cfg['grace_template']=='fixture' and cfg['cooldown_seconds']==90, 'moderation DM partial config')
    await db.log_inactivity_dm_delivery(guild_id=G,user_id=U,event_type='grace',outcome='success',sent_at=T)
    await db.log_users_dm_delivery(guild_id=G,user_id=U,event_type='grace',outcome='success',sent_at=T)
    check(len(await db.list_inactivity_dm_delivery_events(G))==1, 'inactivity DM delivery log')
    check(len(await db.list_users_dm_delivery_events(G))==1, 'moderation DM delivery log')
    await db.mark_user_reminded(G,U,T)
    await db.mark_user_reminded(G,U,LATER)
    check((await db.get_inactivity_user_state(G,U))['reminder_count']==2, 'inactivity reminder counter')
    await db.add_temp_ban(G,U,END,'fixture')
    await db.log_moderation_action(guild_id=G,user_id=U,moderator_id=None,action_type='tempban',reason='fixture',expires_at=END)
    check(len(await db.list_active_tempbans(G,now_iso=T))==1, 'tempban optional NULL filters')
    check(not await db.list_active_tempbans(G,now_iso=T,created_to_iso='2000-01-01T00:00:00+00:00'), 'tempban date filter')
    await db.clear_user_ban_state(G,U)
    check(not await db.list_active_tempbans(G,now_iso=T), 'tempban cleared')
    await db.log_moderation_action(guild_id=G,user_id=V,moderator_id=None,action_type='grace',reason='fixture',expires_at=END)
    check(len(await db.list_active_grace_users(G,now_iso=T))==1, 'grace optional NULL filters')
    check(not await db.list_active_bans(G), 'empty active ban report')


async def campaigns(db):
    ident = await db.create_message_campaign(guild_id=G,channel_id=C,campaign_type='CUSTOM',name='fixture',text='message',text_green=None,text_yellow=None,text_red=None,text_black=None,enabled=True,start_time_local='10:00',interval_minutes=60,jitter_seconds=0,only_if_idle_minutes=0,mood_mode='AUTO',next_run_at=T,created_by=U)
    check(type(ident) is int and (await db.get_message_campaign(G,ident))['name']=='fixture', 'campaign RETURNING id')
    await db.insert_send_log(campaign_id=ident,guild_id=G,channel_id=C,sent_at=T,status='sent',reason=None,error=None)
    check(await db.count_message_send_log_since(G,C,START)==1, 'campaign send log')
    check(await db.count_sent_today(G,C,'2026-01-02')==1, 'campaign local day count')
    await db.set_rotation_state(G,ident)
    check(await db.get_rotation_state(G)==ident, 'campaign rotation state')
    await db.set_message_campaign_enabled(G,ident,False)
    check(not await db.list_message_campaigns(G,include_disabled=False), 'campaign disabling')
    conf = await db.create_campaign_content_config(guild_id=G,channel_id=C,service_type='NEWS',enabled=True,time_local='10:00',interval_minutes=60,embed_title=None,embed_color=None,sources_json='[]',categories_json=None,extras_json=None,next_run_at=T)
    check(type(conf) is int, 'content configuration RETURNING id')
    rows = await db.list_campaign_content_recurring_schedule_runs(guild_id=G,channel_id=C,service_type='NEWS',after_iso=LATER)
    check(len(rows)==1 and rows[0]['next_effective_run_at']==END, 'recurring content next run')
    await db.soft_delete_campaign_content_config(G,conf)
    check(not await db.list_campaign_content_configs(G), 'content soft deletion')
    await db.soft_delete_message_campaign(G,ident)
    check(not await db.list_message_campaigns(G), 'campaign soft deletion')


async def postgres_specific(db):
    # Native timestamp, ctid, escaped SQL percent and nullable filter paths.
    await db.upsert_trigger_phrase_global_user_custom_text(G,U,'fixture')
    await db.upsert_trigger_phrase_global_user_custom_text(G,U,'updated')
    check(await db.get_trigger_phrase_global_user_custom_text(G,U)=='updated', 'custom phrase timestamp upsert')
    check(await db.fetch_nearest_message_id(channel_id=C,ts=LATER)==N, 'nearest timestamp')
    check(await db.fetch_nearest_message_id_in_range(channel_id=C,start_ts=START,end_ts=END,ts=T) in {M,'90008'}, 'nearest within range')
    await db.set_setting('voice_ingest.90011.target_voice_channel_id','90012')
    check('90011' in await db.find_voice_ingest_bots_for_voice_channel('90012'), 'voice settings LIKE binding')
    await db.insert_message('90013',G,C,U,T,'transcript',None,[],[],[{'source':'audio_note_stt'}])
    check(await db.count_audio_notes_for_user_in_range(guild_id=G,author_id=U,start_ts=START,end_ts=END)==1, 'audio notes count')
    await db.start_voice_session('audit-v1',G,'90012',T,{'source':'audit'})
    await db.start_voice_session('audit-v2',G,'90014',T,{'source':'other'})
    check(await db.close_open_voice_sessions(ended_ts=LATER,source='audit')==1, 'source-specific ctid cleanup')
    check((await db.get_active_voice_session(G,'90014'))['voice_session_id']=='audit-v2', 'unrelated voice preserved')
    await db.end_voice_session('audit-v2',LATER)
    # Timestamp older than any other smoke fixture, scoped by unique ID before pruning.
    await db.insert_message('90015',G,C,U,'2000-01-01T00:00:00+00:00','retention fixture',None,[],[],[])
    check(await db.prune_messages('2001-01-01T00:00:00+00:00')==1, 'native retention ctid batch')
    check(not await db.message_exists('90015'), 'retention removal')


SHARED_SCENARIOS = (messages_qna, aura_barcello, triggers, moderation, campaigns)


async def run_functional_contracts(db):
    # Check the server identity before the first write. This suite includes
    # retention and moderation fixtures and must never run on production.
    row = await db.fetchone("""SELECT current_database() AS database_name,
        current_user AS role_name, inet_server_addr() IS NULL AS local_socket,
        current_setting('unix_socket_directories') AS socket_directory""")
    check(row and row['database_name'] == 'barcellometro_test_smoke'
          and row['role_name'] == 'bm_test' and row['local_socket'] is True
          and re.fullmatch(r'/tmp/bm-pg-[a-zA-Z0-9_]+/socket', row['socket_directory']),
          'refusing non-isolated functional test target')
    for scenario in (*SHARED_SCENARIOS, postgres_specific):
        await scenario(db)
        print(f'PASS: PostgreSQL functional / {scenario.__name__}',flush=True)
