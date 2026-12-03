import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import discord


from tests.postgres_native.repository import NativeTestRepository as DatabaseService
from app.services.footer import get_footer_meta
from app.services.message_scheduler import (
    MessageSchedulerService,
    select_round_robin_campaign,
    select_text_for_mood,
    should_skip_for_daily_cap,
    should_skip_for_idle,
    split_embed_pages,
)
from app.services.scheduler_utils import (
    calculate_initial_next_run,
    calculate_next_run_after_send,
    is_in_quiet_hours,
)
from app.plugins.commands_modular.messaggi import validate_campaign_texts


def test_db_crud_campaigns() -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()

        await db.set_message_channel_enabled("guild1", "channel1", True)
        assert await db.get_message_channel_status("guild1", "channel1") is True

        campaign_id = await db.create_message_campaign(
            guild_id="guild1",
            channel_id="channel1",
            campaign_type="CUSTOM",
            name=None,
            text="Hello world",
            text_green=None,
            text_yellow=None,
            text_red=None,
            text_black=None,
            enabled=True,
            start_time_local="10:00",
            interval_minutes=60,
            jitter_seconds=0,
            only_if_idle_minutes=0,
            mood_mode="AUTO",
            next_run_at=datetime.now(timezone.utc).isoformat(),
            created_by="user1",
        )
        campaigns = await db.list_message_campaigns("guild1", include_disabled=True)
        assert len(campaigns) == 1
        assert campaigns[0]["id"] == campaign_id

        await db.set_message_campaign_enabled("guild1", campaign_id, False)
        campaign = await db.get_message_campaign("guild1", campaign_id)
        assert campaign is not None
        assert campaign["enabled"] == 0

        await db.soft_delete_message_campaign("guild1", campaign_id)
        campaigns_after = await db.list_message_campaigns("guild1", include_disabled=True)
        assert campaigns_after == []

        await db.close()

    asyncio.run(_run())


def test_send_campaign_embed_multi_page() -> None:
    class DummyChannel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, **kwargs):
            self.sent.append(kwargs)

    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        scheduler = MessageSchedulerService(db, bot=None)  # type: ignore[arg-type]
        channel = DummyChannel()
        campaign = {"id": 7, "name": "Campagna prova", "embed_color": "#112233"}
        text = ("a" * 3900) + "\n" + ("b" * 30)
        await scheduler.send_campaign_embed(channel, campaign, text)
        assert len(channel.sent) == 1
        embeds = channel.sent[0]["embeds"]
        assert len(embeds) == 2
        assert embeds[0].title == "Campagna prova • PAG 1/2"
        assert embeds[1].title == "Campagna prova • PAG 2/2"
        assert get_footer_meta(embeds[0]) is not None
        assert get_footer_meta(embeds[0]).service_name == "campagne_timer"
        assert embeds[0].colour.value == 0x112233
        await db.close()

    asyncio.run(_run())


def test_send_campaign_embed_ai_prompt_uses_prompt_footer_service() -> None:
    class DummyChannel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, **kwargs):
            self.sent.append(kwargs)

    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        scheduler = MessageSchedulerService(db, bot=None)  # type: ignore[arg-type]
        channel = DummyChannel()
        campaign = {"id": 8, "name": "Prompt test", "type": "AI_PROMPT"}
        await scheduler.send_campaign_embed(channel, campaign, "ciao")

        embeds = channel.sent[0]["embeds"]
        meta = get_footer_meta(embeds[0])
        assert meta is not None
        assert meta.service_name == "campagne_prompt"
        assert meta.contributors == []
        assert meta.used_local_processing is True
        await db.close()

    asyncio.run(_run())


def test_send_campaign_embed_ai_prompt_supports_model_contributor_footer() -> None:
    class DummyChannel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, **kwargs):
            self.sent.append(kwargs)

    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        scheduler = MessageSchedulerService(db, bot=None)  # type: ignore[arg-type]
        channel = DummyChannel()
        campaign = {"id": 18, "name": "Prompt test", "type": "AI_PROMPT"}
        await scheduler.send_campaign_embed(
            channel,
            campaign,
            "ciao",
            footer_contributors=["qwen2.5"],
            used_local_processing=False,
        )

        embeds = channel.sent[0]["embeds"]
        meta = get_footer_meta(embeds[0])
        assert meta is not None
        assert meta.service_name == "campagne_prompt"
        assert meta.contributors == ["qwen2.5"]
        assert meta.used_local_processing is False
        await db.close()

    asyncio.run(_run())


def test_process_campaign_one_shot_disables_after_successful_send() -> None:
    class DummyChannel(discord.abc.Messageable):
        async def _get_channel(self):
            return self

        async def send(self, **kwargs):
            return None

    class DummyBot:
        def __init__(self) -> None:
            self.channel = DummyChannel()

        def get_channel(self, _channel_id: int):
            return self.channel

        async def fetch_channel(self, _channel_id: int):
            return self.channel

    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        await db.set_setting("messages_quiet_enabled", "false")
        now = datetime.now(timezone.utc)
        campaign_id = await db.create_message_campaign(
            guild_id="1",
            channel_id="123",
            campaign_type="CUSTOM",
            name="oneshot",
            text="hello",
            text_green=None,
            text_yellow=None,
            text_red=None,
            text_black=None,
            enabled=True,
            start_time_local="10:00",
            interval_minutes=0,
            jitter_seconds=0,
            only_if_idle_minutes=0,
            mood_mode="IGNORE_BARCELLO",
            next_run_at=now.isoformat(),
            created_by="u1",
        )
        scheduler = MessageSchedulerService(db, bot=DummyBot())  # type: ignore[arg-type]
        campaign = await db.get_message_campaign("1", campaign_id)
        assert campaign is not None

        await scheduler._process_campaign(dict(campaign), now)

        stored = await db.get_message_campaign("1", campaign_id)
        assert stored is not None
        assert int(stored["enabled"]) == 0
        assert stored["last_sent_at"] is not None
        await db.close()

    asyncio.run(_run())


def test_send_campaign_embed_ai_prompt_defaults_title_when_name_missing() -> None:
    class DummyChannel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, **kwargs):
            self.sent.append(kwargs)

    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        scheduler = MessageSchedulerService(db, bot=None)  # type: ignore[arg-type]
        channel = DummyChannel()
        campaign = {"id": 19, "name": "   ", "type": "AI_PROMPT", "embed_title": None}
        await scheduler.send_campaign_embed(channel, campaign, "ciao")

        embeds = channel.sent[0]["embeds"]
        assert embeds[0].title == "🤔 CURIOSITÀ"
        await db.close()

    asyncio.run(_run())


def test_process_campaign_ai_prompt_one_shot_deletes_after_successful_send() -> None:
    class DummyChannel(discord.abc.Messageable):
        async def _get_channel(self):
            return self

        async def send(self, **kwargs):
            return None

    class DummyBot:
        def __init__(self) -> None:
            self.channel = DummyChannel()

        def get_channel(self, _channel_id: int):
            return self.channel

        async def fetch_channel(self, _channel_id: int):
            return self.channel

        def get_guild(self, _guild_id: int):
            return SimpleNamespace(name="Guild test")

    class DummyAiService:
        def is_enabled(self) -> bool:
            return True

        def client(self):
            return object()

        def get_runtime_model(self, _task: str) -> str:
            return "ollama:qwen2.5"

        def get_model_display_name(self, _task: str) -> str:
            return "qwen2.5"

        def get_model_config(self, _task: str) -> str:
            return "ollama:qwen2.5"

        async def ask_for_task(self, _task: str, _prompt: str, _system: str) -> str:
            return "generated text"

        async def ask_for_task_with_web(self, _task: str, _prompt: str, _system: str) -> str:
            return "generated text"

    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        now = datetime.now(timezone.utc)
        campaign_id = await db.create_message_campaign(
            guild_id="g1",
            channel_id="123",
            campaign_type="AI_PROMPT",
            name="",
            text="hello",
            text_green=None,
            text_yellow=None,
            text_red=None,
            text_black=None,
            enabled=True,
            start_time_local="10:00",
            interval_minutes=0,
            jitter_seconds=0,
            only_if_idle_minutes=0,
            mood_mode="IGNORE_BARCELLO",
            next_run_at=now.isoformat(),
            created_by="u1",
        )
        scheduler = MessageSchedulerService(db, bot=DummyBot(), ai_service=DummyAiService())  # type: ignore[arg-type]
        campaign = await db.get_message_campaign("g1", campaign_id)
        assert campaign is not None

        await scheduler._process_campaign(dict(campaign), now)

        rows = await db.list_message_campaigns("1", include_disabled=True)
        assert all(int(row["id"]) != campaign_id for row in rows)
        await db.close()

    asyncio.run(_run())


def test_native_campaign_claims_before_generation_and_never_replays_after_send_failure():
    from unittest.mock import AsyncMock
    from tests.postgres_native.repository import open_test_repository

    async def run(fail_at):
        db = await open_test_repository()
        class Channel(discord.abc.Messageable):
            async def _get_channel(self):
                return self
        try:
            now = datetime.now(timezone.utc)
            ident = await db.create_message_campaign(guild_id='1',channel_id='2',campaign_type='AI_PROMPT',
                name='test',text='prompt',text_green=None,text_yellow=None,text_red=None,text_black=None,
                enabled=True,start_time_local='10:00',interval_minutes=0,jitter_seconds=0,
                only_if_idle_minutes=0,mood_mode='IGNORE_BARCELLO',next_run_at=now.isoformat(),created_by='1')
            row=await db.get_message_campaign('1',ident)
            channel=Channel()
            scheduler=MessageSchedulerService(db,SimpleNamespace(get_channel=lambda _:channel))
            db.get_trigger_enabled=AsyncMock(return_value=True)
            scheduler._skip_for_quiet_hours=AsyncMock(return_value=None)
            scheduler._skip_for_daily_cap=AsyncMock(return_value=None)
            scheduler._skip_for_idle=AsyncMock(return_value=None)
            debug={'mood_mode':'AI_PROMPT','barcello_color':None,'barcello_score':None,'selected_source':'ai','cache_status':'miss'}
            async def resolve(*args,**kwargs):
                stored=await db.get_message_campaign('1',ident)
                assert stored['enabled']==0
                return 'text','ai_prompt',debug
            scheduler._resolve_campaign_text=AsyncMock(side_effect=resolve)
            scheduler.send_campaign_embed=AsyncMock()
            if fail_at=='before':
                db.compare_and_swap_publication=AsyncMock(side_effect=RuntimeError('claim failed'))
            elif fail_at=='send':
                scheduler.send_campaign_embed.side_effect=RuntimeError('send failed')
            elif fail_at=='after':
                db.finish_claimed_message_campaign=AsyncMock(side_effect=RuntimeError('persist failed'))
            if fail_at in ('before','after'):
                try:
                    await scheduler._process_campaign(row,now)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError('expected failure')
            else:
                await scheduler._process_campaign(row,now)
            if fail_at=='before':
                scheduler._resolve_campaign_text.assert_not_awaited()
                scheduler.send_campaign_embed.assert_not_awaited()
                return
            # Even a stale in-memory row is not authorized to generate/send again.
            await scheduler._process_campaign(row,now)
            assert scheduler._resolve_campaign_text.await_count==1
            assert scheduler.send_campaign_embed.await_count==1
            assert not await db.due_message_campaigns((now+timedelta(days=1)).isoformat())
        finally:
            await db.close()
    for failure in ('before','send','after',None):
        asyncio.run(run(failure))
