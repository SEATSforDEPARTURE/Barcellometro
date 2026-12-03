from __future__ import annotations

import asyncio
import sys
import types
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch


if "discord" not in sys.modules:
    discord_stub = types.ModuleType("discord")
    class _FakeColour:
        @staticmethod
        def blue():
            return 0x3498DB

        @staticmethod
        def blurple():
            return 0x5865F2

        @staticmethod
        def orange():
            return 0xFAA61A

    class _FakeEmbed:
        def __init__(self, *, title=None, color=None, colour=None, description=None):
            self.title = title
            self.color = color if color is not None else colour
            self.description = description
            self.author = SimpleNamespace(name=None)
            self.footer = SimpleNamespace(text=None)
            self.image = SimpleNamespace(url=None)
            self.thumbnail = SimpleNamespace(url=None)
            self.fields: list[SimpleNamespace] = []

        def add_field(self, *, name, value, inline=True):
            self.fields.append(SimpleNamespace(name=name, value=value, inline=inline))

        def set_author(self, *, name=None, icon_url=None):
            _ = icon_url
            self.author = SimpleNamespace(name=name)

        def set_footer(self, *, text=None, icon_url=None):
            _ = icon_url
            self.footer = SimpleNamespace(text=text)

        def set_image(self, *, url=None):
            self.image = SimpleNamespace(url=url)

        def set_thumbnail(self, *, url=None):
            self.thumbnail = SimpleNamespace(url=url)

    discord_stub.File = lambda fp, *, filename: SimpleNamespace(fp=fp, filename=filename)
    discord_stub.Colour = _FakeColour
    discord_stub.Embed = _FakeEmbed
    discord_stub.Member = object
    discord_stub.Client = object
    discord_stub.Guild = object
    discord_stub.Object = object
    discord_stub.Interaction = object
    discord_stub.Message = object
    discord_stub.ButtonStyle = types.SimpleNamespace(primary=1, danger=2, secondary=3)
    discord_stub.abc = types.SimpleNamespace(Messageable=object)
    discord_stub.ui = types.SimpleNamespace(
        View=object,
        Button=object,
        button=lambda *args, **kwargs: (lambda fn: fn),
    )
    sys.modules["discord"] = discord_stub

from app.services.inactive_members_moderation import _state_int
from app.services.inactive_members_moderation import InactiveCandidate, InactiveMembersModerationService
from app.shared.discord.embed_body import format_standard_field_name


class _FakeRow:
    def __init__(self, data: dict[str, object]) -> None:
        self._data = data

    def keys(self):
        return self._data.keys()

    def __getitem__(self, key: str):
        return self._data[key]


def test_offline_activity_is_used_by_real_moderation_scan_and_grace(tmp_path) -> None:
    from tests.postgres_native.pg_inactivity_activity_recovery import setup_db, message

    async def run():
        db, bot, recovery = await setup_db(tmp_path, (10,))
        try:
            now = datetime.now(timezone.utc)
            def member(uid):
                return SimpleNamespace(id=uid, bot=False, roles=[], mention=f'<@{uid}>', name=f'user{uid}',
                                       display_name=f'user{uid}', kick=AsyncMock(), send=AsyncMock())
            active = member(42)
            stale_grace = member(43)
            returned_but_below_minimum = member(44)
            bot.guild.members = [active, stale_grace, returned_but_below_minimum]
            bot.guild.name = 'Guild'
            bot.guild.ban = AsyncMock()
            bot.channels[10].messages = [message(100, 42, now - timedelta(days=2)),
                                        message(101, 42, now - timedelta(days=3)),
                                        message(102, 44, now - timedelta(days=2))]
            await db.upsert_inactivity_config('1', enabled=1, auto_enabled=1, ban_days=7,
                grace_days_after_reminder=7,
                default_policy_json='{"inactive_days":30,"window_days":30,"min_messages":2,"mode":"OR"}')
            await db.mark_user_reminded('1', '43', (now - timedelta(days=90)).isoformat())
            await db.mark_user_reminded('1', '44', (now - timedelta(days=10)).isoformat())
            service = InactiveMembersModerationService(db, bot, activity_recovery=recovery)
            candidates, considered, cfg = await service.scan_inactive_members('1')
            assert considered == 3
            assert {c.member.id for c in candidates} == {43, 44}
            assert next(c for c in candidates if c.member.id == 44).count_in_window == 1
            result = await service.execute_kick_pipeline('1', require_grace=True)
            assert result['kick_ok'] == 0
            assert result['ban_ok'] == 0
            for user in bot.guild.members:
                user.kick.assert_not_awaited()
                user.send.assert_not_awaited()
            bot.guild.ban.assert_not_awaited()
            assert not await service._collect_expired_grace_users('1', candidates, cfg)
        finally:
            await db.close()
    asyncio.run(run())


def test_all_moderation_entrypoints_block_when_history_unavailable(tmp_path) -> None:
    from tests.postgres_native.pg_inactivity_activity_recovery import setup_db
    from app.services.inactivity_activity_recovery import ActivityRecoveryPending

    async def run():
        db, bot, recovery = await setup_db(tmp_path, (10,))
        try:
            await db.upsert_inactivity_config('1', enabled=1, auto_enabled=1)
            bot.guild.members = [SimpleNamespace(id=42, bot=False, roles=[], kick=AsyncMock(), send=AsyncMock(), edit=AsyncMock())]
            bot.channels[10].readable = False
            service = InactiveMembersModerationService(db, bot, activity_recovery=recovery)
            service.execute_role_regress = AsyncMock(side_effect=AssertionError('role regress must not start'))
            auto = await service.run_auto_inactivity_enforcement('1')
            assert auto['status'] == 'activity_recovery_pending'
            assert '1' not in service._auto_last_run_at
            for result in (await service.execute_kick_pipeline('1', require_grace=False), await service.execute_reminders('1')):
                assert result['status'] == 'activity_recovery_pending'
                assert result['kick_ok'] == 0
            try:
                await service.scan_inactive_members('1')
            except ActivityRecoveryPending:
                pass
            else:
                raise AssertionError('incomplete history returned an inactivity list')
            embeds, attachment, view = await service.build_serverwide_inactive_embeds('1', '10')
            assert len(embeds) == 1 and 'non verificabile' in embeds[0].description
            assert attachment is None and view is None
            service.execute_role_regress.assert_not_awaited()
            for user in bot.guild.members:
                user.kick.assert_not_awaited()
                user.send.assert_not_awaited()
                user.edit.assert_not_awaited()
        finally:
            await db.close()
    asyncio.run(run())


def test_recovery_does_not_disable_valid_kick_and_blocks_mid_action_activity(tmp_path) -> None:
    from tests.postgres_native.pg_inactivity_activity_recovery import setup_db

    async def run():
        db, bot, recovery = await setup_db(tmp_path, (10,))
        try:
            now = datetime.now(timezone.utc)
            bot.guild.name = 'Guild'
            member = SimpleNamespace(id=42, bot=False, roles=[], mention='<@42>', name='Inactive',
                                     display_name='Inactive', kick=AsyncMock(), send=AsyncMock())
            new_active = SimpleNamespace(id=43, bot=False, roles=[], mention='<@43>', name='Active',
                                         display_name='Active', kick=AsyncMock(), send=AsyncMock())
            bot.guild.members = [member, new_active]
            await db.upsert_inactivity_config('1', enabled=1, auto_enabled=1, ban_days=0,
                                              grace_days_after_reminder=7)
            await db.mark_user_reminded('1', '42', (now-timedelta(days=10)).isoformat())
            await db.mark_user_reminded('1', '43', (now-timedelta(days=10)).isoformat())
            service = InactiveMembersModerationService(db, bot, activity_recovery=recovery)
            # A member writes while the pre-kick message is being sent.
            async def write(*args, **kwargs):
                await db.insert_message('999', '1', '10', '43', datetime.now(timezone.utc).isoformat(), '', None, [], [], [])
            new_active.send.side_effect = write
            result = await service.execute_kick_pipeline('1', require_grace=True)
            assert result['kick_ok'] == 1
            member.kick.assert_awaited_once()
            new_active.kick.assert_not_awaited()
        finally:
            await db.close()
    asyncio.run(run())
