from __future__ import annotations

import asyncio
import importlib
import logging
import sys
import types
from pathlib import Path

import pytest


from tests.postgres_native.repository import NativeTestRepository as DatabaseService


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


def test_member_flow_log_action_writes_raw_and_canonical_join_leave_and_manual_departures(member_flow_module, tmp_path) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        service = member_flow_module.MemberFlowNotificationsService(db, object())

        join_result = await service.log_action(
            guild_id="1",
            user_id="42",
            action_type="join",
            reason="Ingresso nel server",
            metadata={"source": "discord_adapter"},
        )
        leave_result = await service.log_action(
            guild_id="1",
            user_id="42",
            action_type="leave",
            reason="Uscita naturale",
            metadata={"source": "discord_adapter"},
        )
        kick_result = await service.log_action(
            guild_id="1",
            user_id="77",
            action_type="kick",
            reason="Kick manuale",
            moderator_id="9",
            metadata={"source": "moderazione_utenti"},
        )
        ban_result = await service.log_action(
            guild_id="1",
            user_id="78",
            action_type="ban",
            reason="Ban manuale",
            moderator_id="9",
            metadata={"source": "moderazione_utenti"},
        )
        tempban_result = await service.log_action(
            guild_id="1",
            user_id="79",
            action_type="tempban",
            reason="Tempban manuale",
            moderator_id="9",
            duration_seconds=86400,
            expires_at="2026-03-22T00:00:00+00:00",
            metadata={"source": "moderazione_utenti"},
        )

        raw_counts = {
            row["action_type"]: row["total"]
            for row in await db.fetchall(
                """
                SELECT action_type, COUNT(*) AS total
                FROM moderation_actions
                GROUP BY action_type
                """,
            )
        }
        canonical_rows = await db.fetchall(
            """
            SELECT event_type_key, visible_in_greetings, source, reason, metadata_json
            FROM member_flow_events
            ORDER BY occurred_at ASC
            """,
        )
        raw_rows = await db.fetchall(
            """
            SELECT action_type, reason, metadata_json
            FROM moderation_actions
            WHERE action_type IN ('kick', 'ban')
            ORDER BY created_at ASC
            """,
        )

        assert join_result["canonical_written"] is True
        assert leave_result["canonical_written"] is True
        assert kick_result["canonical_written"] is True
        assert ban_result["canonical_written"] is True
        assert tempban_result["canonical_written"] is True
        assert raw_counts == {
            "join": 1,
            "leave": 1,
            "kick": 1,
            "ban": 1,
            "tempban": 1,
        }
        assert [(row["event_type_key"], int(row["visible_in_greetings"]), row["source"]) for row in canonical_rows] == [
            ("join", 1, "discord_adapter"),
            ("leave", 1, "discord_adapter"),
            ("kick", 1, "moderazione_utenti"),
            ("ban", 1, "moderazione_utenti"),
            ("tempban", 1, "moderazione_utenti"),
        ]
        assert [(row["action_type"], row["reason"]) for row in raw_rows] == [
            ("kick", "Kick manuale"),
            ("ban", "Ban manuale"),
        ]
        kick_canonical = canonical_rows[2]
        ban_canonical = canonical_rows[3]
        assert kick_canonical["reason"] == "Kick manuale"
        assert ban_canonical["reason"] == "Ban manuale"
        assert '"raw_action_id"' in kick_canonical["metadata_json"]
        assert '"raw_action_id"' in ban_canonical["metadata_json"]

        await db.close()

    asyncio.run(_run())


def test_member_flow_log_action_supports_unban_without_mirror_warning(member_flow_module, tmp_path, caplog) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        service = member_flow_module.MemberFlowNotificationsService(db, object())

        with caplog.at_level(logging.WARNING):
            result = await service.log_action(
                guild_id="1",
                user_id="88",
                action_type="unban",
                reason="Revoca ban",
                moderator_id="9",
                metadata={"source": "discord_adapter"},
            )

        stored = await db.fetchall(
            """
            SELECT event_type_key, visible_in_greetings, source, reason
            FROM member_flow_events
            ORDER BY occurred_at ASC
            """,
        )

        assert result["canonical_written"] is True
        assert result["canonical_visible"] is False
        assert result["canonical_event"] is not None
        assert result["canonical_event"]["event_type_key"] == "unban"
        assert result["canonical_event"]["visible_in_greetings"] is False
        assert [(row["event_type_key"], int(row["visible_in_greetings"]), row["source"], row["reason"]) for row in stored] == [
            ("unban", 0, "discord_adapter", "Revoca ban"),
        ]
        assert "member flow event mirror failed" not in caplog.text

        await db.close()

    asyncio.run(_run())


def test_member_flow_leave_dedupe_is_restart_safe_and_ignores_non_departures(member_flow_module, tmp_path) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()

        first_service = member_flow_module.MemberFlowNotificationsService(db, object())
        await first_service.log_action(
            guild_id="55",
            user_id="7",
            action_type="kick",
            reason="Kick manuale",
            metadata={"source": "moderazione_utenti"},
        )

        restarted_service = member_flow_module.MemberFlowNotificationsService(db, object())
        assert await restarted_service.should_skip_leave_event("55", "7") is True
        leave_result = await restarted_service.log_action(
            guild_id="55",
            user_id="7",
            action_type="leave",
            reason="Gateway leave dopo kick",
            metadata={"source": "discord_adapter"},
        )

        grace_service = member_flow_module.MemberFlowNotificationsService(db, object())
        await grace_service.log_action(
            guild_id="55",
            user_id="9",
            action_type="grace",
            reason="Grace manuale",
            metadata={"source": "moderazione_utenti"},
        )
        await grace_service.log_action(
            guild_id="55",
            user_id="10",
            action_type="inactive_grace",
            reason="Reminder inattività",
            metadata={"source": "inactive_members_moderation"},
        )
        assert await grace_service.should_skip_leave_event("55", "9") is False
        assert await grace_service.should_skip_leave_event("55", "10") is False
        leave_after_grace = await grace_service.log_action(
            guild_id="55",
            user_id="9",
            action_type="leave",
            reason="Leave dopo grace",
            metadata={"source": "discord_adapter"},
        )

        raw_leave_count = await db.fetchone(
            "SELECT COUNT(*) AS total FROM moderation_actions WHERE guild_id = %s AND user_id = %s AND action_type = 'leave'",
            ("55", "7"),
        )
        canonical_leave_count = await db.fetchone(
            "SELECT COUNT(*) AS total FROM member_flow_events WHERE guild_id = %s AND user_id = %s AND event_type_key = 'leave'",
            ("55", "7"),
        )
        hidden_leave = await db.fetchone(
            """
            SELECT visible_in_greetings
            FROM member_flow_events
            WHERE guild_id = %s AND user_id = %s AND event_type_key = 'leave'
            ORDER BY occurred_at DESC
            LIMIT 1
            """,
            ("55", "7"),
        )

        assert leave_result["canonical_written"] is True
        assert leave_result["canonical_visible"] is False
        assert leave_after_grace["canonical_written"] is True
        assert int(raw_leave_count["total"]) == 1
        assert int(canonical_leave_count["total"]) == 1
        assert int(hidden_leave["visible_in_greetings"]) == 0

        await db.close()

    asyncio.run(_run())


def test_member_flow_explicit_departure_hides_recent_visible_leave_but_keeps_backend_history(member_flow_module, tmp_path) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        service = member_flow_module.MemberFlowNotificationsService(db, object())

        leave_result = await service.log_action(
            guild_id="77",
            user_id="42",
            action_type="leave",
            reason="Gateway remove iniziale",
            metadata={"source": "discord_adapter"},
        )
        kick_result = await service.log_action(
            guild_id="77",
            user_id="42",
            action_type="kick",
            reason="Kick manuale definitivo",
            metadata={"source": "moderazione_utenti"},
        )

        raw_rows = await db.fetchall(
            """
            SELECT action_type
            FROM moderation_actions
            WHERE guild_id = %s AND user_id = %s
            ORDER BY created_at ASC
            """,
            ("77", "42"),
        )
        canonical_rows = await db.fetchall(
            """
            SELECT event_type_key, visible_in_greetings
            FROM member_flow_events
            WHERE guild_id = %s AND user_id = %s
            ORDER BY occurred_at ASC, id ASC
            """,
            ("77", "42"),
        )

        assert leave_result["canonical_written"] is True
        assert leave_result["canonical_visible"] is True
        assert kick_result["canonical_written"] is True
        assert kick_result["canonical_visible"] is True
        assert [row["action_type"] for row in raw_rows] == ["leave", "kick"]
        assert [(row["event_type_key"], int(row["visible_in_greetings"])) for row in canonical_rows] == [
            ("leave", 0),
            ("kick", 1),
        ]

        await db.close()

    asyncio.run(_run())


def test_member_flow_inactive_tempban_hides_inactive_kick_in_same_operation(member_flow_module, tmp_path) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        service = member_flow_module.MemberFlowNotificationsService(db, object())

        operation_id = "inactive-op-1"
        inactive_kick = await service.log_action(
            guild_id="91",
            user_id="12",
            action_type="inactive_kick",
            reason="Kick per inattività",
            metadata={
                "source": "inactive_members_moderation",
                "operation_id": operation_id,
                "visible_in_greetings": False,
            },
        )
        inactive_tempban = await service.log_action(
            guild_id="91",
            user_id="12",
            action_type="inactive_tempban",
            reason="Tempban per inattività",
            duration_seconds=7 * 86400,
            expires_at="2026-03-28T00:00:00+00:00",
            metadata={
                "source": "inactive_members_moderation",
                "operation_id": operation_id,
            },
        )

        rows = await db.list_member_flow_events_by_operation_id("91", operation_id)

        assert inactive_kick["canonical_written"] is True
        assert inactive_tempban["canonical_written"] is True
        assert [(row["event_type_key"], row["visible_in_greetings"]) for row in rows] == [
            ("inactive_kick", False),
            ("inactive_tempban", True),
        ]

        await db.close()

    asyncio.run(_run())


def test_member_flow_operation_duplicate_keeps_backend_audit_but_hides_second_feed_event(member_flow_module, tmp_path) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        service = member_flow_module.MemberFlowNotificationsService(db, object())

        first = await service.log_action(
            guild_id="88",
            user_id="55",
            action_type="ban",
            reason="Ban audit 1",
            metadata={
                "source": "discord_adapter",
                "operation_id": "discord_native:88:ban:entry-1",
            },
        )
        second = await service.log_action(
            guild_id="88",
            user_id="55",
            action_type="ban",
            reason="Ban audit 2",
            metadata={
                "source": "discord_adapter",
                "operation_id": "discord_native:88:ban:entry-1",
            },
        )

        raw_rows = await db.fetchall(
            """
            SELECT action_type, reason
            FROM moderation_actions
            WHERE guild_id = %s AND user_id = %s
            ORDER BY created_at ASC, id ASC
            """,
            ("88", "55"),
        )
        canonical_rows = await db.fetchall(
            """
            SELECT event_type_key, visible_in_greetings, reason, operation_id
            FROM member_flow_events
            WHERE guild_id = %s AND user_id = %s
            ORDER BY occurred_at ASC, id ASC
            """,
            ("88", "55"),
        )

        assert first["canonical_visible"] is True
        assert second["canonical_visible"] is False
        assert [row["reason"] for row in raw_rows] == ["Ban audit 1", "Ban audit 2"]
        assert [(row["event_type_key"], int(row["visible_in_greetings"]), row["operation_id"]) for row in canonical_rows] == [
            ("ban", 1, "discord_native:88:ban:entry-1"),
            ("ban", 0, "discord_native:88:ban:entry-1"),
        ]

        await db.close()

    asyncio.run(_run())
