from __future__ import annotations

import asyncio
import importlib
import logging
import sys
import types
from pathlib import Path

import pytest


@pytest.fixture
def member_flow_module(monkeypatch):
    discord_stub = types.ModuleType("discord")

    class _Embed:
        def __init__(self, *, title=None, description=None, colour=None, timestamp=None):
            self.title = title
            self.description = description
            self.colour = colour
            self.timestamp = timestamp
            self.fields = []
            self.footer = types.SimpleNamespace(text=None)
            self.author = types.SimpleNamespace(name=None)
            self.thumbnail = types.SimpleNamespace(url=None)

        def add_field(self, *, name, value, inline=True):
            self.fields.append(types.SimpleNamespace(name=name, value=value, inline=inline))

        def set_footer(self, *, text=None):
            self.footer = types.SimpleNamespace(text=text)

        def set_author(self, *, name=None):
            self.author = types.SimpleNamespace(name=name)

        def set_thumbnail(self, *, url=None):
            self.thumbnail = types.SimpleNamespace(url=url)

    discord_stub.File = lambda *args, **kwargs: (args, kwargs)
    discord_stub.Client = object
    discord_stub.Member = object
    discord_stub.Guild = object
    discord_stub.Embed = _Embed
    discord_stub.Colour = types.SimpleNamespace(blurple=lambda: 0)
    discord_stub.ButtonStyle = types.SimpleNamespace(primary=1, danger=2, secondary=3)
    discord_stub.abc = types.SimpleNamespace(User=object, Messageable=object)
    discord_stub.ui = types.SimpleNamespace(View=object, Button=object, button=lambda *args, **kwargs: (lambda fn: fn))
    monkeypatch.setitem(sys.modules, "discord", discord_stub)

    footer_stub = types.ModuleType("app.services.footer")
    footer_stub.attach_footer_meta = lambda embed, **kwargs: embed
    monkeypatch.setitem(sys.modules, "app.services.footer", footer_stub)
    author_stub = types.ModuleType("app.services.author")

    def _attach_author_meta(embed, **kwargs):
        canonical = str(kwargs.get("canonical_top_level_command") or "").strip().upper()
        embed.set_author(name=f"servizio {canonical}" if canonical else "servizio UNKNOWN")
        return embed

    author_stub.attach_author_meta = _attach_author_meta
    monkeypatch.setitem(sys.modules, "app.services.author", author_stub)

    sys.modules.pop("app.services.member_flow_notifications", None)
    return importlib.import_module("app.services.member_flow_notifications")


class _FakeDB:
    async def log_moderation_action(self, **kwargs):
        return "1"

    async def list_recent_visible_departures(self, guild_id: str, user_id: str, since_iso: str):
        return []

    async def get_inactivity_config(self, guild_id: str):
        return {
            "notify_channel_id": "77",
            "atrio_channel_id": "55",
            "invite_url": "https://discord.gg/barcello",
            "notify_card_enabled": False,
            "template_inactivity_reason": "LEGACY DB TEMPLATE {display_name}",
            "atrio_template": "LEGACY ATRIO TEMPLATE {display_name}",
        }


def test_parse_duration_input_supports_days_hours_minutes(member_flow_module) -> None:
    assert member_flow_module.parse_duration_input("7d") == 7 * 86400
    assert member_flow_module.parse_duration_input("12h") == 12 * 3600
    assert member_flow_module.parse_duration_input("30m") == 30 * 60


def test_member_flow_card_fallback_is_safe_without_pillow(member_flow_module, monkeypatch) -> None:
    real_import = __import__

    def _fake_import(name, *args, **kwargs):
        if name == "PIL":
            raise ImportError("missing pillow")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _fake_import)

    class _Asset:
        async def read(self):
            return b"avatar"

    class _Member:
        display_avatar = _Asset()
        display_name = "Example"
        name = "Example"

    out = asyncio.run(member_flow_module.generate_member_flow_card(member=_Member(), guild_name="Guild", event_label="WELCOME"))
    assert out is None


def test_member_flow_service_dedupes_leave_after_explicit_action(member_flow_module) -> None:
    service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())
    service.remember_departure_action("1", "2", "kick")
    assert asyncio.run(service.should_skip_leave_event("1", "2")) is True


def test_source_contains_author_title_mapping_and_footer_service_name() -> None:
    source = Path("app/services/member_flow_notifications.py").read_text(encoding="utf-8")
    assert "embed = discord.Embed(" in source
    assert "title=copy.event_label" in source
    assert "description=copy.narrative[:4096]" in source
    assert '_ENTRY_LIKE_EVENT_TYPES = frozenset({"join", "grace", "inactive_grace", "inactive_role_regress"})' in source
    assert '"inactive_tempban",' in source
    assert 'attach_author_meta(' in source
    assert 'canonical_top_level_command="greetings"' in source
    assert 'embed.set_author(name="🚪 INGRESSI & USCITE")' not in source
    assert 'service_name="member_flow_notifications"' in source
    assert '_GREETINGS_MODERATION_FIELD_NAME = "👇 __**LA MODERAZIONE AGGIUNGE**__"' in source
    assert 'timestamp=created_at' not in source
    assert 'set_footer(' not in source
    assert 'Oggi alle' not in source


def test_send_notification_renders_author_title_description_and_footer_from_canonical_event(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append({"embed": embed, "files": files})

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel if channel_id == 77 else None

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="inactive_tempban",
            canonical_event={
                "event_type_key": "inactive_tempban",
                "reason": "Assenza prolungata",
                "duration_seconds": 7 * 86400,
                "visible_in_greetings": True,
                "metadata": {
                    "inactivity_text": "30 giorni",
                    "occurrence_number": 1,
                },
            },
        )

        payload = channel.sent[0]["embed"]
        assert payload.author.name == "servizio GREETINGS"
        assert payload.title == "⌛ __**INTERDIZIONE TEMPORANEA**__"
        assert payload.description is not None
        assert payload.description == payload.description[:4096]
        assert payload.fields == []
        assert payload.thumbnail.url == "https://example.test/avatar.png"
        assert payload.timestamp is None
        assert 'Stato barcello "Barcellometro"' not in payload.description
        assert "ALLERTA" not in payload.title
        assert "inattività" in payload.description.lower()

    asyncio.run(_run())


def test_send_notification_renders_moderation_reason_in_single_structural_field(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append({"embed": embed, "files": files})

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel if channel_id == 77 else None

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="kick",
            canonical_event={
                "event_type_key": "kick",
                "reason": "Motivo tecnico non editoriale",
                "visible_in_greetings": True,
                "metadata": {
                    "occurrence_number": 1,
                    "greetings_reason": "Spam creativo",
                    "reason_is_human": True,
                },
            },
        )

        payload = channel.sent[0]["embed"]
        assert payload.description is not None
        assert "Spam creativo" not in payload.description
        assert "Motivo tecnico non editoriale" not in payload.description
        assert len(payload.fields) == 1
        assert payload.fields[0].name == "👇 __**LA MODERAZIONE AGGIUNGE**__"
        assert payload.fields[0].value == "Spam creativo"

    asyncio.run(_run())


def test_send_notification_skips_moderation_field_when_greetings_reason_is_missing(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append({"embed": embed, "files": files})

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel if channel_id == 77 else None

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="ban",
            canonical_event={
                "event_type_key": "ban",
                "reason": "Ban tramite moderazione nativa Discord",
                "visible_in_greetings": True,
                "metadata": {
                    "occurrence_number": 1,
                    "greetings_reason": None,
                },
            },
        )

        payload = channel.sent[0]["embed"]
        assert payload.description is not None
        assert "Ban tramite moderazione nativa Discord" not in payload.description
        assert payload.fields == []

    asyncio.run(_run())


def test_send_notification_manual_grace_expired_auto_tempban_uses_tempban_title_and_no_moderation_field(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append({"embed": embed, "files": files})

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel if channel_id == 77 else None

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="tempban",
            canonical_event={
                "event_type_key": "tempban",
                "reason": "Automatic tempban after manual grace expiry",
                "duration_seconds": 2 * 86400,
                "visible_in_greetings": True,
                "metadata": {
                    "occurrence_number": 3,
                    "greetings_origin": "manual_grace_expired_auto_tempban",
                    "greetings_reason": "",
                },
            },
        )

        payload = channel.sent[0]["embed"]
        assert payload.title == "⌛ __**INTERDIZIONE TEMPORANEA**__"
        assert payload.description is not None
        assert "periodo di grazia è scaduto" in payload.description.lower()
        assert payload.fields == []

    asyncio.run(_run())


def test_send_notification_auto_tempban_after_grace_variants_share_ui_contract(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append({"embed": embed, "files": files})

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel if channel_id == 77 else None

        def get_member(self, member_id: int):
            if member_id != 42:
                return None
            return types.SimpleNamespace(
                id=42,
                mention="<@42>",
                name="new_user",
                display_name="New User",
                display_avatar=types.SimpleNamespace(url="https://example.test/avatar-from-guild.png"),
            )

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user_without_avatar = types.SimpleNamespace(id=42, mention="<@42>", name="new_user", display_name="New User")
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user_without_avatar,
            action_type="tempban",
            canonical_event={
                "event_type_key": "tempban",
                "reason": "Automatic tempban after manual grace expiry",
                "duration_seconds": 2 * 86400,
                "visible_in_greetings": True,
                "metadata": {
                    "occurrence_number": 10,
                    "greetings_origin": "manual_grace_expired_auto_tempban",
                    "greetings_reason": "",
                },
            },
        )

        await service.send_notification(
            guild=guild,
            user=user_without_avatar,
            action_type="inactive_tempban",
            canonical_event={
                "event_type_key": "inactive_tempban",
                "reason": "Inattività prolungata",
                "duration_seconds": 2 * 86400,
                "visible_in_greetings": True,
                "metadata": {
                    "occurrence_number": 10,
                    "greetings_origin": "inactive_grace_expired_auto_tempban",
                    "greetings_reason": "",
                },
            },
        )

        manual_embed = channel.sent[0]["embed"]
        inactivity_embed = channel.sent[1]["embed"]

        for payload in (manual_embed, inactivity_embed):
            assert payload.title == "⌛ __**INTERDIZIONE TEMPORANEA**__"
            assert payload.thumbnail.url == "https://example.test/avatar-from-guild.png"
            assert payload.fields == []
            assert payload.description is not None
            normalized_end = payload.description.rstrip("*_~` \n\t")
            assert normalized_end.endswith(".")
            assert ".." not in payload.description
            assert "periodo di grazia è scaduto" in payload.description.lower()

        assert manual_embed.description == inactivity_embed.description

    asyncio.run(_run())

def test_member_flow_renderer_source_mentions_final_author_title_layout() -> None:
    source = Path("app/services/member_flow_notifications.py").read_text(encoding="utf-8")

    assert "derivato dal top-level canonico (non hardcoded)" in source
    assert "attach_author_meta(" in source
    assert "embed.set_thumbnail(url=avatar_url)" in source
    assert 'title=copy.event_label' in source
    assert 'description=copy.narrative[:4096]' in source
    assert '_GREETINGS_MODERATION_FIELD_NAME' in source
    assert 'Stato barcello "' not in source
    assert 'Oggi alle' not in source


def test_send_notification_uses_copy_service_values_and_join_copy(member_flow_module, monkeypatch) -> None:
    attached = {}

    def _attach_footer(embed, **kwargs):
        attached["service_name"] = kwargs.get("service_name")
        embed.set_footer(text="Barcellometro dev")
        return embed

    monkeypatch.setattr(member_flow_module, "attach_footer_meta", _attach_footer)

    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append(embed)

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="join",
            canonical_event={
                "event_type_key": "join",
                "reason": "Ingresso nel server",
                "visible_in_greetings": True,
                "metadata": {
                    "occurrence_number": 1,
                },
            },
        )

        embed = channel.sent[0]
        assert embed.author.name == "servizio GREETINGS"
        assert embed.title == "🤝 __**ENTRATA**__"
        assert "entra" in embed.description.lower()
        assert "<@42>" in embed.description
        assert embed.footer.text == "Barcellometro dev"
        assert attached["service_name"] == "member_flow_notifications"

    asyncio.run(_run())


def test_send_notification_kick_without_reason_still_publishes_without_moderation_field(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append({"embed": embed, "files": files})

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel if channel_id == 77 else None

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="kick",
            canonical_event={
                "event_type_key": "kick",
                "reason": "None",
                "visible_in_greetings": True,
                "metadata": {
                    "occurrence_number": 2,
                    "greetings_reason": "   ",
                },
            },
        )

        assert len(channel.sent) == 1
        payload = channel.sent[0]["embed"]
        assert payload.title == "👢 __**ESPULSIONE**__"
        assert payload.fields == []

    asyncio.run(_run())


def test_send_notification_ban_without_reason_does_not_render_none_field(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append({"embed": embed, "files": files})

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel if channel_id == 77 else None

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="ban",
            canonical_event={
                "event_type_key": "ban",
                "reason": "None",
                "visible_in_greetings": True,
                "metadata": {
                    "occurrence_number": 1,
                    "greetings_reason": "None",
                },
            },
        )

        assert len(channel.sent) == 1
        payload = channel.sent[0]["embed"]
        assert payload.title == "⛔ __**INTERDIZIONE PERENNE**__"
        assert payload.fields == []

    asyncio.run(_run())


def test_send_notification_ignores_legacy_db_template_values(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append(embed)

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="inactive_kick",
            canonical_event={
                "event_type_key": "inactive_kick",
                "reason": "Inattività prolungata",
                "visible_in_greetings": True,
                "metadata": {
                    "inactivity_text": "30 giorni",
                    "occurrence_number": 1,
                },
            },
        )

        narrative = channel.sent[0].description
        assert "LEGACY DB TEMPLATE" not in narrative
        assert "LEGACY ATRIO TEMPLATE" not in narrative
        assert "30 giorni" in narrative

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("event_type", "expected_colour"),
    [
        ("join", 0xC58C5C),
        ("grace", 0xC58C5C),
        ("inactive_grace", 0xC58C5C),
        ("leave", 0x6B4423),
        ("kick", 0x6B4423),
        ("ban", 0x6B4423),
        ("tempban", 0x6B4423),
        ("inactive_kick", 0x6B4423),
        ("inactive_tempban", 0x6B4423),
    ],
)
def test_send_notification_uses_canonical_greetings_palette_by_event_type(member_flow_module, event_type: str, expected_colour: int) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append(embed)

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type=event_type,
            canonical_event={
                "event_type_key": event_type,
                "reason": f"Evento {event_type}",
                "visible_in_greetings": True,
                "metadata": {"occurrence_number": 1, "reason_is_human": True},
            },
        )

        embed = channel.sent[0]
        assert embed.colour == expected_colour
        assert embed.author.name == "servizio GREETINGS"
        if event_type in {"grace", "inactive_grace", "kick", "ban", "tempban", "inactive_kick"}:
            assert len(embed.fields) == 1
            assert embed.fields[0].name == "👇 __**LA MODERAZIONE AGGIUNGE**__"
            assert embed.fields[0].value == f"Evento {event_type}"
        else:
            assert embed.fields == []

    asyncio.run(_run())


def test_send_notification_uses_copy_service_as_single_source_for_title_and_description(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append(embed)

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())
        service._copy_service.render_canonical_event_copy = types.MethodType(
            lambda self, **kwargs: asyncio.sleep(
                0,
                result=types.SimpleNamespace(
                    event_label="COPY EVENT LABEL",
                    narrative="COPY NARRATIVE",
                ),
            ),
            service._copy_service,
        )

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="leave",
            canonical_event={
                "event_type_key": "leave",
                "reason": "Uscita dal server",
                "visible_in_greetings": True,
                "metadata": {},
            },
        )

        embed = channel.sent[0]
        assert embed.author.name == "servizio GREETINGS"
        assert embed.title == "COPY EVENT LABEL"
        assert embed.description == "COPY NARRATIVE"
        assert embed.fields == []

    asyncio.run(_run())


def test_send_notification_reads_runtime_values_only_from_canonical_timeline(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append(embed)

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=types.SimpleNamespace(url="https://example.test/avatar.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())
        service._copy_service.render_event_copy = types.MethodType(  # type: ignore[method-assign]
            lambda self, **kwargs: (_ for _ in ()).throw(AssertionError("live runtime must use canonical timeline copy")),
            service._copy_service,
        )
        service._copy_service.render_canonical_event_copy = types.MethodType(
            lambda self, **kwargs: asyncio.sleep(
                0,
                result=types.SimpleNamespace(
                    event_label="CANONICAL EVENT",
                    narrative="CANONICAL NARRATIVE",
                ),
            ),
            service._copy_service,
        )

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="leave",
            canonical_event={
                "event_type_key": "leave",
                "reason": "Uscita dal server",
                "visible_in_greetings": True,
                "metadata": {"occurrence_number": 2},
            },
        )

        embed = channel.sent[0]
        assert embed.author.name == "servizio GREETINGS"
        assert embed.title == "CANONICAL EVENT"
        assert embed.description == "CANONICAL NARRATIVE"
        assert embed.fields == []

    asyncio.run(_run())


def test_send_notification_uses_avatar_fallback_when_display_avatar_is_missing(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append(embed)

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=None,
            avatar=types.SimpleNamespace(url="https://example.test/avatar-fallback.png"),
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="leave",
            canonical_event={
                "event_type_key": "leave",
                "reason": "Uscita dal server",
                "visible_in_greetings": True,
                "metadata": {"occurrence_number": 1},
            },
        )

        embed = channel.sent[0]
        assert embed.thumbnail.url == "https://example.test/avatar-fallback.png"

    asyncio.run(_run())


def test_send_notification_keeps_thumbnail_empty_when_no_avatar_is_available(member_flow_module) -> None:
    class _Channel:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, *, embed=None, files=None):
            self.sent.append(embed)

    class _Guild:
        id = 1
        name = "Barcellometro"

        def __init__(self, channel) -> None:
            self._channel = channel

        def get_channel(self, channel_id: int):
            return self._channel

    async def _run() -> None:
        channel = _Channel()
        guild = _Guild(channel)
        user = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            name="new_user",
            display_name="New User",
            display_avatar=None,
            avatar=None,
            default_avatar=None,
        )
        service = member_flow_module.MemberFlowNotificationsService(_FakeDB(), object())

        await service.send_notification(
            guild=guild,
            user=user,
            action_type="leave",
            canonical_event={
                "event_type_key": "leave",
                "reason": "Uscita dal server",
                "visible_in_greetings": True,
                "metadata": {"occurrence_number": 1},
            },
        )

        embed = channel.sent[0]
        assert embed.thumbnail.url is None

    asyncio.run(_run())
