from app.services.postgres_repository import PostgresRepository
import asyncio
import re
import sys
import types
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import AsyncMock, Mock

import pytest

from tests._embed_test_utils import embed_visible_text, primary_field


if "openai" not in sys.modules:
    openai_stub = types.ModuleType("openai")
    openai_stub.AsyncOpenAI = object
    sys.modules["openai"] = openai_stub

if "httpx" not in sys.modules:
    httpx_stub = types.ModuleType("httpx")
    httpx_stub.AsyncClient = object
    httpx_stub.Client = object
    sys.modules["httpx"] = httpx_stub


from app.plugins.commands_modular.triggers import register_triggers
import app.plugins.commands_modular.triggers as trigger_commands_module
from app.services.ingest import EventEnvelope
from app.services.triggers_service import TriggerEngineService
import app.services.triggers_service as triggers_module


class _FakeRepliedMessage:
    def __init__(self, *, author=None) -> None:
        self.replies: list[object] = []
        self.author = author

    async def reply(self, *, embed=None, **kwargs):
        self.replies.append(embed)


class _FakeTextChannel:
    def __init__(self, *, message_author=None, guild=None) -> None:
        self.target = _FakeRepliedMessage(author=message_author)
        self.sent_embeds: list[object] = []
        self.guild = guild or _FakeGuild(role_ids=[], members={})

    async def fetch_message(self, _message_id: int):
        return self.target

    async def send(self, *, embed=None, **kwargs):
        self.sent_embeds.append(embed)


class _FakeBot:
    def __init__(self, channel: _FakeTextChannel) -> None:
        self._channel = channel

    def get_channel(self, _channel_id: int):
        return self._channel


class _FakeRole:
    def __init__(self, role_id: int) -> None:
        self.id = role_id


class _FakeMember:
    def __init__(self, member_id: int, role_ids: list[int]) -> None:
        self.id = member_id
        self.roles = [_FakeRole(role_id) for role_id in role_ids]
        self.display_name = f"member-{member_id}"
        self.mention = f"<@{member_id}>"


class _FakeGuild:
    def __init__(self, role_ids: list[int], members: dict[int, _FakeMember] | None = None, guild_id: int = 1) -> None:
        self.id = guild_id
        self._roles = {role_id: _FakeRole(role_id) for role_id in role_ids}
        self._members = members or {}

    def get_member(self, member_id: int):
        return self._members.get(member_id)

    def get_role(self, role_id: int):
        return self._roles.get(role_id)


class _FakeDatetime:
    _values: Iterator[datetime] | None = None
    _last_value: datetime | None = None

    @classmethod
    def set_values(cls, values) -> None:
        cls._values = iter(values)
        cls._last_value = None

    @classmethod
    def now(cls, tz=None):
        assert cls._values is not None
        try:
            value = next(cls._values)
            cls._last_value = value
        except StopIteration:
            assert cls._last_value is not None
            value = cls._last_value
        return value if tz is None else value.astimezone(tz)

    @staticmethod
    def fromisoformat(value: str):
        return datetime.fromisoformat(value)


async def _run_phrase_once(
    db: PostgresRepository,
    *,
    phrase_text: str = "il criccy",
    content: str = "oggi dico il criccy",
    author_id: str = "u1",
    trigger_state: dict | None = None,
    message_author: object | None = None,
    guild: object | None = None,
) -> object:
    if trigger_state is not None:
        await db.set_trigger_state_global("g1", "frasi", trigger_state)

    await db.set_trigger_enabled("g1", "101", "frasi", True)
    await db.add_trigger_phrase("g1", "101", phrase_text, "CONTAINS", False, "#FFAA00")

    service = TriggerEngineService(db, Mock(), Mock(), Mock(), community_insights=Mock())
    channel = _FakeTextChannel(message_author=message_author, guild=guild or _FakeGuild(role_ids=[], members={}))
    service._bot = _FakeBot(channel)

    envelope = EventEnvelope(
        event_id="evt-1",
        event_type="message.create",
        platform="discord",
        ts="2026-01-01T10:00:00+00:00",
        guild_id="g1",
        channel_id="102",
        thread_id=None,
        author_id=author_id,
        content=content,
        meta={"message_id": "123"},
    )
    await service._handle_phrases(envelope)
    assert len(channel.target.replies) == 1
    return channel.target.replies[0]


def test_register_triggers_returns_phrases_subgroup_under_triggers() -> None:
    from discord import app_commands

    group = app_commands.Group(name="admin", description="x")
    ctx = SimpleNamespace(
        database=Mock(),
        entitlements=SimpleNamespace(resolve_profile=AsyncMock(return_value="mod")),
        timezone=None,
        message_scheduler=None,
        trigger_engine=None,
    )
    frasi_group = register_triggers(group, app_commands.Group(name="campaigns", description="x"), app_commands.Group(name="qna", description="x"), ctx)

    names = [command.name for command in group.commands]
    assert "frasi" not in names
    assert frasi_group.name == "phrases"


def test_register_triggers_permission_candidates_use_admin_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from discord import app_commands

    seen: list[tuple[str, tuple[str, ...]]] = []

    async def _check_permission(interaction, command_name, ctx):
        seen.append(command_name)
        return True

    monkeypatch.setattr(trigger_commands_module, "check_permission", _check_permission)

    class _Db:
        async def list_message_campaigns(self, guild_id: str, include_disabled: bool = True):
            _ = guild_id, include_disabled
            return []

    admin_group = app_commands.Group(name="admin", description="x")
    campaigns_group = app_commands.Group(name="campaigns", description="x")
    qna_group = app_commands.Group(name="qna", description="x")
    ctx = SimpleNamespace(database=_Db(), footer=None, guard=None, timezone=None, message_scheduler=None, trigger_engine=None)

    register_triggers(admin_group, campaigns_group, qna_group, ctx)
    prompt_group = next(cmd for cmd in campaigns_group.commands if isinstance(cmd, app_commands.Group) and cmd.name == "prompt")
    prompt_show = next(cmd for cmd in prompt_group.commands if cmd.name == "schedule_show")

    async def _get_message_campaign(self, guild_id, id):
        return None

    ctx.database.get_message_campaign = types.MethodType(_get_message_campaign, ctx.database)
    interaction = SimpleNamespace(
        guild_id=1,
        channel_id=2,
        command=SimpleNamespace(qualified_name="admin prompt schedule_show"),
        data={"name": "schedule_show"},
        response=SimpleNamespace(send_message=AsyncMock(), is_done=lambda: False),
    )
    asyncio.run(prompt_show.callback(interaction, "5"))

    assert seen == ["admin.campaigns.prompt.schedule_show"]
