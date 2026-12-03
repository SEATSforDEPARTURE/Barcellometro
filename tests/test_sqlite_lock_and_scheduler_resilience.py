import asyncio
import pytest
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from tests._sqlite_stub import ensure_sqlite_stub

ensure_sqlite_stub()

if "openai" not in sys.modules:
    sys.modules["openai"] = SimpleNamespace(AsyncOpenAI=object)

from app.core.service_registry import ServiceRegistry
from app.plugins.discord_adapter import setup as setup_discord_adapter
from app.services.database import DatabaseService
from app.services.footer import FooterService, attach_footer_meta
from app.services.message_scheduler import MessageSchedulerService


class _FakeBot:
    def __init__(self) -> None:
        self.listeners = {}
        self._channels = {}

    def add_listener(self, fn, name):
        self.listeners[name] = fn

    def event(self, fn):
        self.listeners[fn.__name__] = fn
        return fn

    def get_channel(self, channel_id: int):
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id: int):
        return self._channels[channel_id]

    def get_guild(self, guild_id: int):
        return SimpleNamespace(id=guild_id, name="Guild")


class _FakeChannel(discord.abc.Messageable):
    def __init__(self, channel_id: int = 10) -> None:
        self.id = channel_id
        self.guild = SimpleNamespace(id=99)
        self.name = "general"
        self.type = "text"
        self.category_id = None
        self.slowmode_delay = 0

    def is_nsfw(self):
        return False

    async def _get_channel(self):  # pragma: no cover
        return self


class _FakeMessageChannel(_FakeChannel):
    async def send(self, **kwargs):
        raise RuntimeError("downstream failure")


def _base_registry(database) -> tuple[ServiceRegistry, _FakeBot]:
    registry = ServiceRegistry()
    bot = _FakeBot()
    registry.register("bot", bot)
    registry.register("database", database)
    registry.register("ingest", SimpleNamespace(emit=AsyncMock(), register_consumer=lambda *_: None))
    registry.register("config", SimpleNamespace(ignore_bots=True))
    return registry, bot


def test_ensure_channel_record_skips_unchanged_upsert() -> None:
    async def _run() -> None:
        database = SimpleNamespace(
            is_channel_enabled=AsyncMock(return_value=False),
            upsert_channel=AsyncMock(),
        )
        registry, bot = _base_registry(database)
        setup_discord_adapter(registry)
        on_message = bot.listeners["on_message"]

        channel = _FakeChannel()
        author = SimpleNamespace(bot=False)
        message = SimpleNamespace(author=author, guild=SimpleNamespace(id=99), channel=channel)

        await on_message(message)
        await on_message(message)

        assert database.upsert_channel.await_count == 1

    asyncio.run(_run())


class _PostgresFailure(Exception):
    def __init__(self, sqlstate):
        super().__init__('synthetic database failure')
        self.sqlstate = sqlstate


@pytest.mark.parametrize('error', [_PostgresFailure('55P03'), _PostgresFailure('40001'), _PostgresFailure('40P01')])
def test_ensure_channel_record_lock_does_not_break_event(error) -> None:
    async def _run() -> None:
        database = SimpleNamespace(
            is_channel_enabled=AsyncMock(return_value=False),
            upsert_channel=AsyncMock(side_effect=[error, None]),
        )
        registry, bot = _base_registry(database)
        setup_discord_adapter(registry)
        on_message = bot.listeners["on_message"]

        channel = _FakeChannel()
        author = SimpleNamespace(bot=False)
        message = SimpleNamespace(author=author, guild=SimpleNamespace(id=99), channel=channel)

        await on_message(message)
        await on_message(message)
        await on_message(message)
        # Failed metadata write is not cached; the next event retries it.
        assert database.upsert_channel.await_count == 2

    asyncio.run(_run())


@pytest.mark.parametrize('state', ['42P01', '23505', '08006', '57014'])
def test_channel_non_contention_error_propagates(state):
    async def run():
        database = SimpleNamespace(is_channel_enabled=AsyncMock(return_value=False),
                                   upsert_channel=AsyncMock(side_effect=_PostgresFailure(state)))
        registry, bot = _base_registry(database)
        setup_discord_adapter(registry)
        message = SimpleNamespace(author=SimpleNamespace(bot=False), guild=SimpleNamespace(id=99), channel=_FakeChannel())
        with pytest.raises(_PostgresFailure) as err:
            await bot.listeners['on_message'](message)
        assert err.value.sqlstate == state
    asyncio.run(run())


def test_postgres_channel_metadata_contention_keeps_message_ingestion():
    from app.core.database_config import DatabaseConfig
    from app.services.postgres_repository import PostgresRepository

    async def run():
        database = PostgresRepository(DatabaseConfig(backend='postgresql', postgres_dsn='unused'))
        database.is_channel_enabled = AsyncMock(return_value=True)
        database.upsert_channel = AsyncMock(side_effect=[_PostgresFailure('55P03'), None])
        database.list_settings_by_prefix = AsyncMock(return_value=[])
        for name in ('upsert_user', 'upsert_guild_membership', 'insert_message', 'upsert_channel_activity'):
            setattr(database, name, AsyncMock())
        # Fail if the service accidentally uses the raw SQLite SQL branch.
        database.fetchall = AsyncMock(side_effect=AssertionError('unexpected raw SQL'))
        registry, bot = _base_registry(database)
        setup_discord_adapter(registry)
        message = SimpleNamespace(
            id=101, author=SimpleNamespace(id=12, bot=False, name='fixture', display_avatar=None),
            guild=SimpleNamespace(id=99), channel=_FakeChannel(), created_at=datetime.now(timezone.utc),
            reference=None, embeds=[], content='fixture', mentions=[], attachments=[],
        )
        await bot.listeners['on_message'](message)
        database.insert_message.assert_awaited_once()
        registry.get('ingest').emit.assert_awaited_once()
        message.id = 102
        await bot.listeners['on_message'](message)
        assert database.upsert_channel.await_count == 2
        assert database.insert_message.await_count == 2
        assert registry.get('ingest').emit.await_count == 2
        database.fetchall.assert_not_awaited()
    asyncio.run(run())


def test_retention_prunes_in_batches() -> None:
    async def _run() -> None:
        db = DatabaseService(":memory:")
        await db.connect()
        await db.initialize_schema()
        now = datetime.now(timezone.utc).isoformat()
        for idx in range(2505):
            await db.insert_message(
                message_id=f"m{idx}",
                guild_id="g1",
                channel_id="c1",
                author_id="u1",
                ts="2020-01-01T00:00:00+00:00",
                content="x",
                reply_to_message_id=None,
                mentions=[],
                attachments=[],
                embeds=[],
            )
        deleted = await db.prune_messages(now)
        assert deleted == 2505
        row = await db.fetchone("SELECT COUNT(*) AS c FROM messages", ())
        assert int(row["c"]) == 0
        await db.close()

    asyncio.run(_run())


@pytest.mark.parametrize('error', [_PostgresFailure('55P03'), _PostgresFailure('40P01')])
def test_footer_persistence_lock_is_best_effort(error) -> None:
    async def _run() -> None:
        db = SimpleNamespace(
            get_setting=AsyncMock(return_value=None),
            set_setting=AsyncMock(),
            list_settings_by_prefix=AsyncMock(return_value=[]),
        )
        service = FooterService(db)
        service.record_service_footer_profile = AsyncMock(side_effect=error)

        embed = discord.Embed(title="x")
        attach_footer_meta(embed, service_name="barcello", used_local_processing=True)
        out = await service.apply(embed)

        assert out.footer is not None
        assert "Barcellometro" in (out.footer.text or "")

    asyncio.run(_run())


def test_ai_prompt_slot_claim_avoids_duplicate_openai_calls_after_send_failure() -> None:
    async def _run() -> None:
        async def _get_setting(key: str) -> str | None:
            values = {
                "messages_quiet_hours_enabled": "false",
                "messages_quiet_hours_start": "01:00",
                "messages_quiet_hours_end": "08:30",
                "messages_daily_cap_enabled": "false",
                "messages_daily_cap": "6",
                "messages_ai_prompt_web_enabled": "true",
            }
            return values.get(key)

        db = SimpleNamespace(
            compare_and_swap_publication=AsyncMock(side_effect=[True, False]),
            update_campaign_next_run=AsyncMock(side_effect=AssertionError("non-atomic retry")),
            get_trigger_enabled=AsyncMock(return_value=True),
            insert_send_log=AsyncMock(),
            get_setting=AsyncMock(side_effect=_get_setting),
            set_setting=AsyncMock(),
            count_sent_today=AsyncMock(return_value=0),
        )
        bot = _FakeBot()
        channel = _FakeMessageChannel(123)
        bot._channels[123] = channel

        ai_service = SimpleNamespace(
            is_enabled=lambda: True,
            client=lambda: object(),
            get_model=lambda _name: "gpt-4o-mini",
            get_model_config=lambda _name: "openai:gpt-4o-mini",
            get_runtime_model=lambda _name: "openai:gpt-4o-mini",
            get_model_display_name=lambda _name: "gpt-4o-mini",
            ask_for_task_with_web=AsyncMock(return_value="ciao"),
            ask_for_task=AsyncMock(return_value="ciao"),
        )
        scheduler = MessageSchedulerService(db, bot, ai_service=ai_service)

        campaign = {
            "id": 42,
            "guild_id": "99",
            "channel_id": "123",
            "type": "AI_PROMPT",
            "text": "prompt",
            "interval_minutes": 10,
            "jitter_seconds": 0,
            "only_if_idle_minutes": 0,
            "next_run_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "embed_title": "x",
        }
        now = datetime.now(timezone.utc)

        await scheduler._process_campaign(campaign, now)
        await scheduler._process_campaign(campaign, now)

        assert ai_service.ask_for_task_with_web.await_count == 1
        assert db.compare_and_swap_publication.await_count == 2
        db.update_campaign_next_run.assert_not_awaited()
        statuses = [call.kwargs["status"] for call in db.insert_send_log.await_args_list]
        assert "error" in statuses

    asyncio.run(_run())
