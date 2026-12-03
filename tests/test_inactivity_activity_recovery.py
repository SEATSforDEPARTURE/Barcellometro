from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from tests._legacy_sqlite_reference import DatabaseService
from app.services.inactivity_activity_recovery import InactivityActivityRecovery, OVERLAP


class Channel:
    def __init__(self, guild, channel_id, messages=()):
        self.guild = guild
        self.id = channel_id
        self.messages = list(messages)
        self.calls = []
        self.readable = True
        self.fail = False
        self.on_read = None

    def permissions_for(self, member):
        return SimpleNamespace(view_channel=True, read_message_history=self.readable)

    async def history(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_read:
            await self.on_read()
        for message in self.messages:
            if kwargs['after'] < message.created_at < kwargs['before']:
                yield message
        if self.fail:
            raise RuntimeError('history interrupted')


class Bot:
    def __init__(self):
        self.guild = SimpleNamespace(id=1, me=object(), unavailable=False)
        self.channels = {}
        self.ready = True
        self.listeners = {}

    def get_guild(self, guild_id):
        return self.guild if guild_id == 1 else None

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id):
        return self.channels[channel_id]

    def is_ready(self):
        return self.ready

    def add_listener(self, fn, event):
        self.listeners[event] = fn


def message(message_id, user_id, ts, bot=False):
    return SimpleNamespace(id=message_id, author=SimpleNamespace(id=user_id, bot=bot), created_at=ts)


async def setup_db(tmp_path, channel_ids=(10, 20)):
    db = DatabaseService(str(tmp_path / 'recovery.sqlite'))
    await db.connect()
    await db.initialize_schema()
    bot = Bot()
    for cid in channel_ids:
        bot.channels[cid] = Channel(bot.guild, cid)
        await db.upsert_channel(str(cid), '1', f'ch{cid}', 1, 'text', None, 0, 0)
    service = InactivityActivityRecovery(db, bot)
    return db, bot, service


def test_recovery_full_window_deduplicates_live_and_replayed_messages(tmp_path):
    async def run():
        db, bot, service = await setup_db(tmp_path)
        try:
            now = datetime.now(timezone.utc)
            before = now - timedelta(days=3)
            recent = now - timedelta(hours=4)
            bot.channels[10].messages = [message(100, 42, before), message(101, 42, recent), message(102, 99, recent, bot=True)]
            bot.channels[20].messages = [message(103, 43, now - timedelta(days=29))]
            # A new live message (or global event) must not hide an older gap.
            await db.insert_message('101', '1', '10', '42', recent.isoformat(), 'live', None, [], [], [])
            assert await service.ensure('1', 30)
            assert service.is_current('1')
            assert bot.channels[20].calls[0]['after'] <= now - timedelta(days=30)
            counts = await db.fetch_message_counts_by_user_since('1', (now - timedelta(days=30)).isoformat())
            assert counts == {42: 2, 43: 1}
            assert (await db.fetch_last_message_info_by_user_guild('1'))[42]['message_id'] == '101'
            assert await db.count_table('messages') == 1
            assert await db.count_table('events') == 0
            assert await db.count_table('inactivity_activity_history') == 3
            # A process restart resumes from per-channel persisted coverage,
            # not the latest global event or a full rescan.
            old = service.token('1')
            assert await InactivityActivityRecovery(db, bot).ensure('1', 30)
            assert bot.channels[20].calls[-1]['after'] >= old.end - OVERLAP
            assert await db.count_table('inactivity_activity_history') == 3
            # Moderation evidence survives ordinary message retention.
            await db.execute('DELETE FROM messages WHERE message_id = ?', ('101',))
            assert (await db.fetch_message_counts_by_user_since('1', (now - timedelta(days=30)).isoformat()))[42] == 2
        finally:
            await db.close()
    asyncio.run(run())


def test_partial_history_permissions_and_retry_do_not_unlock(tmp_path):
    async def run():
        db, bot, service = await setup_db(tmp_path)
        try:
            bot.channels[20].readable = False
            assert not await service.ensure('1', 30)
            assert not service.is_current('1')
            assert len(bot.channels[10].calls) == 1
            assert len(bot.channels[20].calls) == 0
            bot.channels[20].readable = True
            bot.channels[20].fail = True
            assert not await service.ensure('1', 30)
            assert not service.is_current('1')
            bot.channels[20].fail = False
            assert await service.ensure('1', 30)
            assert bot.channels[10].calls[-1]['after'] > bot.channels[10].calls[0]['after'] + timedelta(days=29)
            assert bot.channels[20].calls[-1]['after'] < datetime.now(timezone.utc) - timedelta(days=29)
        finally:
            await db.close()
    asyncio.run(run())


def test_reconnect_invalidates_old_proof_and_rechecks_gap(tmp_path):
    async def run():
        db, bot, service = await setup_db(tmp_path, (10,))
        try:
            service.register_listeners()
            assert await service.ensure('1', 30)
            old = service.token('1')
            await bot.listeners['on_disconnect']()
            assert not service.is_current('1', old)
            assert not await service.ensure('1', 30)
            await bot.listeners['on_resumed']()
            assert not service.is_current('1')
            assert await service.ensure('1', 30)
            assert not service.is_current('1', old)
            assert not await service.allows_action('1', 42, old)
            assert bot.channels[10].calls[-1]['after'] >= old.end - OVERLAP
        finally:
            await db.close()
    asyncio.run(run())


def test_policy_expansion_rescans_and_missing_channel_blocks(tmp_path):
    async def run():
        db, bot, service = await setup_db(tmp_path, (10,))
        try:
            now = datetime.now(timezone.utc)
            bot.channels[10].messages = [message(123, 42, now - timedelta(days=45))]
            assert await service.ensure('1', 30)
            assert not await db.fetch_last_message_info_by_user_guild('1')
            assert await service.ensure('1', 60)
            assert (await db.fetch_last_message_info_by_user_guild('1'))[42]['message_id'] == '123'
            await db.upsert_channel('20', '1', 'missing', 1, 'text', None, 0, 0)
            assert not await service.ensure('1', 60)
            assert not service.is_current('1')
        finally:
            await db.close()
    asyncio.run(run())


def test_disconnect_during_history_never_unlocks(tmp_path):
    async def run():
        db, bot, service = await setup_db(tmp_path, (10,))
        try:
            bot.channels[10].on_read = service._disconnected
            assert not await service.ensure('1', 30)
            assert not service.is_current('1')
            assert not service._coverage.get('1', {})
        finally:
            await db.close()
    asyncio.run(run())


def test_recent_live_activity_and_known_deletion(tmp_path):
    async def run():
        db, bot, service = await setup_db(tmp_path, (10,))
        try:
            now = datetime.now(timezone.utc)
            bot.channels[10].messages = [message(100, 42, now - timedelta(days=1))]
            assert await service.ensure('1', 30)
            token = service.token('1')
            assert await service.allows_action('1', 42, token)
            ts = (token.end + timedelta(seconds=1)).isoformat()
            await db.insert_message('101', '1', '10', '42', ts, 'new', None, [], [], [])
            assert not await service.allows_action('1', 42, token)
            await db.mark_message_deleted('100')
            await db.mark_message_deleted('101')
            assert not await db.fetch_last_message_info_by_user_guild('1')
        finally:
            await db.close()
    asyncio.run(run())


def test_no_enabled_channels_fails_closed(tmp_path):
    async def run():
        db, bot, service = await setup_db(tmp_path, ())
        try:
            assert not await service.ensure('1', 30)
            assert not service.is_current('1')
        finally:
            await db.close()
    asyncio.run(run())


def test_restart_recovers_missing_gap_per_channel(tmp_path):
    async def run():
        db, bot, service = await setup_db(tmp_path)
        try:
            now = datetime.now(timezone.utc)
            # Simulate the last successful verification before a long outage.
            for cid, gap_days in [('10', 10), ('20', 20)]:
                await db.save_inactivity_checkpoint('1', cid, (now - timedelta(days=60)).isoformat(),
                                                    (now - timedelta(days=gap_days)).isoformat())
            bot.channels[10].messages = [message(100, 42, now - timedelta(days=3))]
            bot.channels[20].messages = [message(101, 43, now - timedelta(days=15))]
            # A recent live DB row cannot hide the older channel gap.
            await db.insert_message('102', '1', '10', '44', (now - timedelta(minutes=1)).isoformat(), '', None, [], [], [])
            assert await service.ensure('1', 30)
            assert bot.channels[10].calls[0]['after'] == now - timedelta(days=10) - OVERLAP
            assert bot.channels[20].calls[0]['after'] == now - timedelta(days=20) - OVERLAP
            assert await db.fetch_message_counts_by_user_since('1', (now-timedelta(days=30)).isoformat()) == {42:1, 43:1, 44:1}
        finally:
            await db.close()
    asyncio.run(run())


def test_pruning_narrows_persisted_checkpoint(tmp_path):
    async def run():
        db, bot, service = await setup_db(tmp_path, (10,))
        try:
            now = datetime.now(timezone.utc)
            await db.save_inactivity_checkpoint('1', '10', (now-timedelta(days=60)).isoformat(), now.isoformat())
            await db.record_inactivity_history([('100','1','10','42',(now-timedelta(days=45)).isoformat())])
            cutoff = (now-timedelta(days=30)).isoformat()
            await db.prune_inactivity_history('1', cutoff)
            assert (await db.fetch_inactivity_checkpoints('1'))[0]['start_ts'] == cutoff
            assert await db.count_table('inactivity_activity_history') == 0
            bot.channels[10].messages = [message(100, 42, now-timedelta(days=45))]
            assert await service.ensure('1', 60)
            assert await db.count_table('inactivity_activity_history') == 1
        finally:
            await db.close()
    asyncio.run(run())
