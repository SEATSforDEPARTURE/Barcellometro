import asyncio
import pytest
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord


if "openai" not in sys.modules:
    sys.modules["openai"] = SimpleNamespace(AsyncOpenAI=object)

from app.core.service_registry import ServiceRegistry
from app.plugins.discord_adapter import setup as setup_discord_adapter
from tests.postgres_native.repository import NativeTestRepository as DatabaseService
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


class _PostgresFailure(Exception):
    def __init__(self, sqlstate):
        super().__init__('synthetic database failure')
        self.sqlstate = sqlstate


def test_retention_prunes_in_batches() -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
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
