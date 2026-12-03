from __future__ import annotations

import asyncio
import sys
import types
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

if "aiosqlite" not in sys.modules:
    sys.modules["aiosqlite"] = types.SimpleNamespace(Row=dict)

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


def test_state_int_handles_row_dict_and_missing_values() -> None:
    row = _FakeRow({"reminder_count": "2"})
    assert _state_int(row, "reminder_count", 0) == 2
    assert _state_int(row, "missing", 7) == 7
    assert _state_int({"reminder_count": None}, "reminder_count", 3) == 3
    assert _state_int({"reminder_count": "x"}, "reminder_count", 5) == 5
    assert _state_int(None, "reminder_count", 4) == 4


def test_execute_kick_pipeline_uses_operation_id_and_hides_inactive_kick_when_tempban_exists() -> None:
    async def _run() -> None:
        sys.modules["discord"].Object = lambda id: SimpleNamespace(id=id)
        member = SimpleNamespace(
            id=42,
            mention="<@42>",
            display_name="Dormiente",
            send=AsyncMock(),
            kick=AsyncMock(),
        )
        candidate = InactiveCandidate(
            member=member,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=40,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        guild = SimpleNamespace(id=1, name="Barcellometro", ban=AsyncMock())
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value={"last_reminder_at": None, "reminder_count": 0}),
            add_temp_ban=AsyncMock(),
            mark_user_kicked=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        member_flow_notifications = SimpleNamespace(
            log_action=AsyncMock(
                side_effect=[
                    {"canonical_written": True, "canonical_visible": False},
                    {"canonical_written": True, "canonical_visible": True},
                ]
            ),
            send_notification=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=member_flow_notifications)
        service.scan_inactive_members = AsyncMock(
            return_value=(
                [candidate],
                1,
                {
                    "grace_days_after_reminder": 7,
                    "ban_days": 3,
                    "dm_kick_template": "Kick {user}",
                    "invite_url": "https://example.test/invite",
                },
            )
        )

        result = await service.execute_kick_pipeline("1", require_grace=False)

        assert result["kick_ok"] == 1
        assert result["ban_ok"] == 1
        assert member_flow_notifications.log_action.await_count == 2
        first_metadata = member_flow_notifications.log_action.await_args_list[0].kwargs["metadata"]
        second_metadata = member_flow_notifications.log_action.await_args_list[1].kwargs["metadata"]
        assert member_flow_notifications.log_action.await_args_list[0].kwargs["action_type"] == "inactive_kick"
        assert member_flow_notifications.log_action.await_args_list[1].kwargs["action_type"] == "inactive_tempban"
        assert first_metadata["visible_in_greetings"] is False
        assert first_metadata["operation_id"] == second_metadata["operation_id"]
        assert member_flow_notifications.log_action.await_args_list[0].kwargs["reason"] != "Via per inattività: è stato inattivo per 40 giorni"
        assert member_flow_notifications.send_notification.await_count == 1
        assert member_flow_notifications.send_notification.await_args.kwargs["action_type"] == "inactive_tempban"

    asyncio.run(_run())


def test_run_due_unbans_applies_auto_tempban_after_manual_grace() -> None:
    async def _run() -> None:
        sys.modules["discord"].Object = lambda id: SimpleNamespace(id=id)
        guild = SimpleNamespace(id=1, unban=AsyncMock(), ban=AsyncMock())
        database = SimpleNamespace(
            list_due_temp_unbans=AsyncMock(return_value=[]),
            list_due_manual_grace=AsyncMock(return_value=[{"id": "g1", "guild_id": "1", "user_id": "42"}]),
            get_setting=AsyncMock(return_value="7200"),
            log_moderation_action=AsyncMock(),
            add_temp_ban=AsyncMock(),
            clear_user_ban_state=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        await service._run_due_unbans()

        guild.ban.assert_awaited_once()
        database.add_temp_ban.assert_awaited_once()
        assert database.log_moderation_action.await_count == 2
        assert database.log_moderation_action.await_args_list[0].kwargs["action_type"] == "ungrace"
        assert database.log_moderation_action.await_args_list[1].kwargs["action_type"] == "tempban"
        assert database.log_moderation_action.await_args_list[1].kwargs["duration_seconds"] == 7200

    asyncio.run(_run())


def test_run_due_unbans_skips_auto_tempban_after_reset_to_zero() -> None:
    async def _run() -> None:
        guild = SimpleNamespace(id=1, unban=AsyncMock(), ban=AsyncMock())
        database = SimpleNamespace(
            list_due_temp_unbans=AsyncMock(return_value=[]),
            list_due_manual_grace=AsyncMock(return_value=[{"id": "g1", "guild_id": "1", "user_id": "42"}]),
            get_setting=AsyncMock(return_value="0"),
            log_moderation_action=AsyncMock(),
            add_temp_ban=AsyncMock(),
            clear_user_ban_state=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        await service._run_due_unbans()

        guild.ban.assert_not_awaited()
        database.add_temp_ban.assert_not_awaited()
        assert database.log_moderation_action.await_count == 1
        assert database.log_moderation_action.await_args.kwargs["action_type"] == "ungrace"

    asyncio.run(_run())


def test_run_due_unbans_uses_member_flow_audit_for_manual_grace_auto_actions() -> None:
    async def _run() -> None:
        sys.modules["discord"].Object = lambda id: SimpleNamespace(id=id)
        guild = SimpleNamespace(id=1, unban=AsyncMock(), ban=AsyncMock())
        database = SimpleNamespace(
            list_due_temp_unbans=AsyncMock(return_value=[]),
            list_due_manual_grace=AsyncMock(return_value=[{"id": "g1", "guild_id": "1", "user_id": "42"}]),
            get_setting=AsyncMock(return_value="1800"),
            log_moderation_action=AsyncMock(),
            add_temp_ban=AsyncMock(),
            clear_user_ban_state=AsyncMock(),
        )
        member_flow_notifications = SimpleNamespace(
            log_action=AsyncMock(
                side_effect=[
                    {"canonical_written": True, "canonical_visible": False},
                    {"canonical_written": True, "canonical_visible": True, "canonical_event": {"event_type_key": "tempban", "visible_in_greetings": True}},
                ]
            ),
            send_notification=AsyncMock(),
            remember_departure_action=Mock(),
        )
        service = InactiveMembersModerationService(
            database,
            SimpleNamespace(get_guild=lambda guild_id: guild),
            member_flow_notifications=member_flow_notifications,
        )

        await service._run_due_unbans()

        assert member_flow_notifications.log_action.await_count == 2
        assert member_flow_notifications.log_action.await_args_list[0].kwargs["action_type"] == "ungrace"
        assert member_flow_notifications.log_action.await_args_list[0].kwargs["metadata"]["source"] == "users_grace_auto_expiry"
        assert member_flow_notifications.log_action.await_args_list[1].kwargs["action_type"] == "tempban"
        assert member_flow_notifications.log_action.await_args_list[1].kwargs["metadata"]["source"] == "users_grace_auto_tempban"
        assert member_flow_notifications.log_action.await_args_list[1].kwargs["metadata"]["greetings_origin"] == "manual_grace_expired_auto_tempban"
        assert member_flow_notifications.remember_departure_action.call_count == 1
        assert member_flow_notifications.send_notification.await_count == 1
        assert member_flow_notifications.send_notification.await_args.kwargs["action_type"] == "tempban"
        assert member_flow_notifications.send_notification.await_args.kwargs["reason"] is None
        database.log_moderation_action.assert_not_awaited()

    asyncio.run(_run())


def test_execute_reminders_respects_dm_toggle_and_skips_sending() -> None:
    async def _run() -> None:
        guild = SimpleNamespace(id=1, name="Barcellometro")
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value=None),
            mark_user_reminded=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        service.scan_inactive_members = AsyncMock(return_value=([], 0, {"dm_reminders_enabled": 0}))

        result = await service.execute_reminders("1")

        assert result["disabled"] is True
        database.mark_user_reminded.assert_not_awaited()
        database.log_inactivity_dm_delivery.assert_not_awaited()

    asyncio.run(_run())


def test_execute_reminders_skips_members_already_role_regressed() -> None:
    async def _run() -> None:
        member = SimpleNamespace(id=42, mention="<@42>", display_name="Dormiente", send=AsyncMock())
        candidate = InactiveCandidate(
            member=member,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=40,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        guild = SimpleNamespace(id=1, name="Barcellometro")
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value=None),
            mark_user_reminded=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        service.execute_role_regress = AsyncMock(return_value={"processed_user_ids": {42}, "applied": 1, "failed": 0, "skipped": 0})
        service.scan_inactive_members = AsyncMock(
            return_value=(
                [candidate],
                1,
                {"dm_reminders_enabled": 1, "grace_days_after_reminder": 7, "template_grace": "Grace {mention} ({user})"},
            )
        )

        result = await service.execute_reminders("1")

        assert result["dm_ok"] == 0
        assert result["role_regress"]["applied"] == 1
        member.send.assert_not_awaited()

    asyncio.run(_run())


def test_execute_reminders_exposes_role_regress_and_dm_breakdown_stats() -> None:
    async def _run() -> None:
        guild = SimpleNamespace(id=1, name="Barcellometro")
        database = SimpleNamespace()
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        service.execute_role_regress = AsyncMock(return_value={"processed_user_ids": set(), "applied": 2, "failed": 1, "dm_ok": 3, "dm_fail": 2})
        service.scan_inactive_members = AsyncMock(return_value=([], 0, {"dm_reminders_enabled": 1, "grace_days_after_reminder": 7}))

        result = await service.execute_reminders("1")

        assert result["dm_reminder_ok"] == 0
        assert result["dm_reminder_fail"] == 0
        assert result["dm_role_regress_ok"] == 3
        assert result["dm_role_regress_fail"] == 2
        assert result["role_regress_ok"] == 2
        assert result["role_regress_fail"] == 1

    asyncio.run(_run())


def test_apply_role_regress_removes_old_role_and_adds_new_role() -> None:
    async def _run() -> None:
        old_role = SimpleNamespace(id=10, name="CRICETINE")
        new_role = SimpleNamespace(id=11, name="POLLE")
        member = SimpleNamespace(id=42, roles=[old_role], edit=AsyncMock(), mention="<@42>")
        guild = SimpleNamespace(
            id=1,
            get_role=lambda role_id: old_role if role_id == 10 else new_role if role_id == 11 else None,
        )
        service = InactiveMembersModerationService(SimpleNamespace(), SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        ok, error, dm_ok, dm_fail = await service.apply_role_regress(
            guild,
            member,
            {"role_to_regress": "10", "role_after_regress": "11"},
            {"template_roleregress": "Regress {old_role} -> {new_role}", "template_roleregress_embed_color": "#112233"},
            days_inactive=8,
            message_count=0,
        )

        assert ok is True
        assert error is None
        assert dm_ok >= 0
        assert dm_fail >= 0
        edited_roles = member.edit.await_args.kwargs["roles"]
        assert old_role not in edited_roles
        assert new_role in edited_roles

    asyncio.run(_run())


def test_apply_role_regress_sends_custom_inactivity_dm_template() -> None:
    async def _run() -> None:
        old_role = SimpleNamespace(id=10, name="CRICETINE")
        new_role = SimpleNamespace(id=11, name="POLLE")
        member = SimpleNamespace(id=42, name="Dormiente", display_name="Dormiente", roles=[old_role], edit=AsyncMock(), mention="<@42>", send=AsyncMock())
        guild = SimpleNamespace(
            id=1,
            name="Barcellometro",
            get_role=lambda role_id: old_role if role_id == 10 else new_role if role_id == 11 else None,
        )
        database = SimpleNamespace(log_inactivity_dm_delivery=AsyncMock())
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)

        ok, error, dm_ok, dm_fail = await service.apply_role_regress(
            guild,
            member,
            {"role_to_regress": "10", "role_after_regress": "11", "window_days": 21, "min_messages": 2},
            {"template_roleregress": "Regress {old_role}->{new_role} per {days_inactive} giorni", "template_roleregress_embed_color": "#334455"},
            days_inactive=14,
            message_count=0,
        )

        assert ok is True
        assert error is None
        assert dm_ok >= 0
        assert dm_fail >= 0
        first_send_call = member.send.await_args_list[0]
        sent_payload = first_send_call.kwargs.get("embed") or first_send_call.args[0]
        if isinstance(sent_payload, str):
            assert "Regress ***CRICETINE***->***POLLE*** per ***14*** giorni" in sent_payload
        else:
            assert "Regress ***CRICETINE***->***POLLE*** per ***14*** giorni" in str(sent_payload.description)
            assert sent_payload.title == "↘️ __**REGRESSIONE RUOLO**__"
            assert sent_payload.author.name == "servizio INACTIVITY"
        assert database.log_inactivity_dm_delivery.await_args.kwargs["event_type"] == "inactive_role_regress"
        assert database.log_inactivity_dm_delivery.await_args.kwargs["outcome"] == "success"

    asyncio.run(_run())


def test_apply_role_regress_uses_default_template_when_custom_missing() -> None:
    async def _run() -> None:
        old_role = SimpleNamespace(id=10, name="CRICETINE")
        new_role = SimpleNamespace(id=11, name="POLLE")
        member = SimpleNamespace(id=42, name="Dormiente", display_name="Dormiente", roles=[old_role], edit=AsyncMock(), mention="<@42>", send=AsyncMock())
        guild = SimpleNamespace(
            id=1,
            name="Barcellometro",
            get_role=lambda role_id: old_role if role_id == 10 else new_role if role_id == 11 else None,
        )
        database = SimpleNamespace(log_inactivity_dm_delivery=AsyncMock())
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)

        ok, error, dm_ok, dm_fail = await service.apply_role_regress(
            guild,
            member,
            {"role_to_regress": "10", "role_after_regress": "11", "window_days": 30, "min_messages": 1},
            {},
            days_inactive=9,
            message_count=0,
        )

        assert ok is True
        assert error is None
        assert dm_ok >= 0
        assert dm_fail >= 0
        first_send_call = member.send.await_args_list[0]
        sent_embed = first_send_call.kwargs.get("embed") or first_send_call.args[0]
        assert "CRICETINE" in str(sent_embed.description)
        assert "POLLE" in str(sent_embed.description)
        assert "finestra ***30***g" in str(sent_embed.description)
        assert database.log_inactivity_dm_delivery.await_args.kwargs["event_type"] == "inactive_role_regress"

    asyncio.run(_run())


def test_execute_reminders_logs_dm_delivery_outcomes() -> None:
    async def _run() -> None:
        member_ok = SimpleNamespace(id=42, mention="<@42>", display_name="Dormiente", send=AsyncMock())
        member_fail = SimpleNamespace(id=43, mention="<@43>", display_name="Ghost", send=AsyncMock(side_effect=PermissionError("Forbidden")))
        candidate_ok = InactiveCandidate(
            member=member_ok,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=40,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        candidate_fail = InactiveCandidate(
            member=member_fail,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=50)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=50,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        guild = SimpleNamespace(id=1, name="Barcellometro")
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value=None),
            mark_user_reminded=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        service.scan_inactive_members = AsyncMock(
            return_value=(
                [candidate_ok, candidate_fail],
                2,
                {"dm_reminders_enabled": 1, "grace_days_after_reminder": 7, "template_grace": "Grace {mention} ({user})"},
            )
        )

        result = await service.execute_reminders("1")

        assert result["dm_ok"] == 1
        assert result["dm_fail"] == 1
        sent_embed = member_ok.send.await_args.kwargs["embed"]
        assert sent_embed.title == "🕊️ __**GRAZIA**__"
        description = str(sent_embed.description)
        assert description.startswith("_") and description.endswith("_")
        assert "Grace ***<@42>*** (***<@42>***)" in description
        assert sent_embed.author.name == "servizio INACTIVITY"
        assert sent_embed.footer.text
        database.mark_user_reminded.assert_awaited_once()
        assert database.log_inactivity_dm_delivery.await_count == 2
        event_types = [call.kwargs["event_type"] for call in database.log_inactivity_dm_delivery.await_args_list]
        outcomes = [call.kwargs["outcome"] for call in database.log_inactivity_dm_delivery.await_args_list]
        assert event_types == ["grace", "grace"]
        assert outcomes == ["success", "fail"]

    asyncio.run(_run())


def test_execute_reminders_respects_cooldown_and_skips_without_dm_delivery_log() -> None:
    async def _run() -> None:
        member = SimpleNamespace(id=42, mention="<@42>", display_name="Dormiente", send=AsyncMock())
        candidate = InactiveCandidate(
            member=member,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=40,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        guild = SimpleNamespace(id=1, name="Barcellometro")
        now_iso = datetime.now(timezone.utc).isoformat()
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value=None),
            get_latest_inactivity_dm_delivery=AsyncMock(
                side_effect=[
                    {"sent_at": now_iso, "outcome": "success"},
                    {"sent_at": (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(), "outcome": "success"},
                ]
            ),
            mark_user_reminded=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        service.scan_inactive_members = AsyncMock(
            return_value=(
                [candidate],
                1,
                {"dm_reminders_enabled": 1, "grace_days_after_reminder": 7, "reminder_cooldown_days": 14, "reminder_cooldown_seconds": 14 * 86400},
            )
        )

        result = await service.execute_reminders("1")

        assert result["dm_ok"] == 0
        assert result["dm_fail"] == 0
        assert result["dm_skipped"] == 1
        member.send.assert_not_awaited()
        database.mark_user_reminded.assert_not_awaited()
        database.log_inactivity_dm_delivery.assert_not_awaited()
        assert database.get_latest_inactivity_dm_delivery.await_count == 2

    asyncio.run(_run())


def test_execute_reminders_with_zero_cooldown_does_not_skip() -> None:
    async def _run() -> None:
        member = SimpleNamespace(id=42, mention="<@42>", display_name="Dormiente", send=AsyncMock())
        candidate = InactiveCandidate(
            member=member,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=40,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        guild = SimpleNamespace(id=1, name="Barcellometro")
        now_iso = datetime.now(timezone.utc).isoformat()
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value=None),
            get_latest_inactivity_dm_delivery=AsyncMock(side_effect=[{"sent_at": now_iso, "outcome": "success"}, None]),
            mark_user_reminded=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        service.scan_inactive_members = AsyncMock(
            return_value=(
                [candidate],
                1,
                {"dm_reminders_enabled": 1, "grace_days_after_reminder": 7, "reminder_cooldown_seconds": 0},
            )
        )

        result = await service.execute_reminders("1")

        assert result["dm_ok"] == 1
        assert result["dm_skipped"] == 0
        member.send.assert_awaited()
        database.mark_user_reminded.assert_awaited_once()

    asyncio.run(_run())


def test_execute_kick_pipeline_uses_template_tempban_and_logs_tempban_dm_delivery() -> None:
    async def _run() -> None:
        sys.modules["discord"].Object = lambda id: SimpleNamespace(id=id)
        member = SimpleNamespace(
            id=42,
            mention="<@42>",
            display_name="Dormiente",
            send=AsyncMock(),
            kick=AsyncMock(),
        )
        candidate = InactiveCandidate(
            member=member,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=40,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        guild = SimpleNamespace(id=1, name="Barcellometro", ban=AsyncMock())
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value={"last_reminder_at": None, "reminder_count": 1}),
            add_temp_ban=AsyncMock(),
            mark_user_kicked=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        service.scan_inactive_members = AsyncMock(
            return_value=(
                [candidate],
                1,
                {
                    "grace_days_after_reminder": 7,
                    "ban_days": 3,
                    "template_tempban": "Tempban {mention} ({user}) rientra: {rejoin_link}",
                    "invite_url": "https://example.test/invite",
                },
            )
        )

        result = await service.execute_kick_pipeline("1", require_grace=False)

        assert result["dm_ok"] == 1
        assert result["kick_ok"] == 1
        assert result["ban_ok"] == 1
        sent_embed = member.send.await_args.kwargs["embed"]
        assert sent_embed.title == "⌛ __**INTERDIZIONE TEMPORANEA**__"
        description = str(sent_embed.description)
        assert description.startswith("_") and description.endswith("_")
        assert "Tempban ***<@42>*** (***<@42>***)" in description
        assert "***https://example.test/invite***" in description
        assert sent_embed.author.name == "servizio INACTIVITY"
        database.log_inactivity_dm_delivery.assert_awaited_once()
        assert database.log_inactivity_dm_delivery.await_args.kwargs["event_type"] == "tempban"
        assert database.log_inactivity_dm_delivery.await_args.kwargs["outcome"] == "success"

    asyncio.run(_run())


def test_inactivity_template_render_drops_unresolved_placeholders_and_supports_reason_line() -> None:
    service = InactiveMembersModerationService(SimpleNamespace(), SimpleNamespace(), member_flow_notifications=None)
    member = SimpleNamespace(id=42, mention="<@42>", name="user-42", display_name="Dormiente")
    guild = SimpleNamespace(id=1, name="Barcellometro")
    rendered = service._render_template(
        "DM {mention} {event_type} {reason_line}{invite_line}{missing_token}",
        member=member,
        guild=guild,
        event_type="tempban",
        days_inactive=30,
        policy={"window_days": 30, "min_messages": 1},
        cfg={"invite_url": "https://discord.gg/rejoin", "grace_days_after_reminder": 7, "ban_days": 7},
        reason="Inattività prolungata",
        reasoning="inactivity_grace_expired_tempban",
        duration_seconds=3600,
    )

    assert "{missing_token}" not in rendered
    assert rendered.startswith("_") and rendered.endswith("_")
    assert "periodo di grazia per inattività scaduto" in rendered
    assert "Reason:" not in rendered
    assert "Invite: ***https://discord.gg/rejoin***" in rendered
    assert "***<@42>***" in rendered
    assert "***tempban***" in rendered
    assert rendered.count("*") % 2 == 0


def test_build_serverwide_inactive_embeds_uses_intro_description_and_chunked_fields() -> None:
    async def _run() -> None:
        members = [
            SimpleNamespace(id=100 + idx, mention=f"<@{100 + idx}>", display_name=f"Dormiente {idx}", name=f"user{idx}")
            for idx in range(1, 41)
        ]
        inactive = [
            InactiveCandidate(
                member=member,
                last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
                last_channel_id=None,
                last_message_id=None,
                count_in_window=0,
                days_inactive=40,
                policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
            )
            for member in members
        ]
        guild = SimpleNamespace(id=1, name="Barcellometro")
        database = SimpleNamespace(
            list_inactivity_role_policies=AsyncMock(return_value=[]),
            fetch_inactivity_user_states=AsyncMock(return_value={}),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)

        embeds, txt_file, _ = await service.build_serverwide_inactive_embeds(
            "1",
            "2",
            inactive=inactive,
            cfg={"default_policy": {}, "grace_days_after_reminder": 7},
            considered=120,
            include_actions_view=False,
        )

        assert embeds
        assert txt_file is not None
        assert txt_file.filename.startswith("inattivi_serverwide_")
        assert b"POLICY E IMPOSTAZIONI" in txt_file.fp.getvalue()
        first = embeds[0]
        assert first.title == "🗣️ __**RESOCONTO SERVER · INATTIVI**__"
        assert "#" not in first.title
        assert "Barcellometro" not in first.title
        assert "PAG." not in first.title
        assert "“" not in first.title
        assert first.description.startswith("*") and first.description.endswith("*")
        assert "Panoramica dei membri inattivi" in first.description
        first_names = [field.name for field in first.fields]
        assert format_standard_field_name("MEMBRI ANALIZZATI") in first_names
        assert format_standard_field_name("INATTIVI TROVATI") in first_names
        assert format_standard_field_name("STATO REMINDER") in first_names
        assert format_standard_field_name("INATTIVI", emoji="✏️") in first_names
        assert all("Dormiente" not in (embed.description or "") for embed in embeds)
        merged_field_names = [field.name for embed in embeds for field in embed.fields]
        assert format_standard_field_name("INATTIVI (CONT.)", emoji="✏️") in merged_field_names

    asyncio.run(_run())


def test_build_action_embed_moves_main_content_to_dedicated_details_field() -> None:
    service = InactiveMembersModerationService(SimpleNamespace(), SimpleNamespace(), member_flow_notifications=None)
    embed = service.build_action_embed(
        "🤖 Auto inattivi completata",
        {
            "dm_ok": 2,
            "dm_fail": 1,
            "dm_reminder_ok": 2,
            "dm_reminder_fail": 1,
            "dm_role_regress_ok": 5,
            "dm_role_regress_fail": 2,
            "role_regress_ok": 4,
            "role_regress_fail": 1,
            "kick_ok": 3,
            "kick_fail": 0,
            "ban_ok": 1,
            "ban_fail": 0,
            "notify_ok": 4,
            "errors": ["timeout"],
        },
    )

    assert embed.title == "🗣️ __**RESOCONTO SERVER · INATTIVI CHECK**__"
    assert embed.description.startswith("*") and embed.description.endswith("*")
    assert "riepilogo finale" in embed.description.lower()
    assert "DM reminder/grace success/fail" not in embed.description
    detail_field = next(field for field in embed.fields if field.name == format_standard_field_name("DETTAGLI", emoji="📌"))
    assert "• DM reminder/grace success/fail: **2/1**" in detail_field.value
    assert "• DM role regress success/fail: **5/2**" in detail_field.value
    assert "• Regress role success/fail: **4/1**" in detail_field.value
    assert "• Kick success/fail: **3/0**" in detail_field.value
    assert "• Ban success/fail: **1/0**" in detail_field.value
    assert "• Errori: timeout" in detail_field.value


def test_execute_reminders_skips_already_graced_members_and_does_not_reset_timer() -> None:
    async def _run() -> None:
        member = SimpleNamespace(id=42, mention="<@42>", display_name="Dormiente", send=AsyncMock())
        candidate = InactiveCandidate(
            member=member,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=40,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        guild = SimpleNamespace(id=1, name="Barcellometro")
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value={"last_reminder_at": (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()}),
            mark_user_reminded=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        service.scan_inactive_members = AsyncMock(
            return_value=(
                [candidate],
                1,
                {"dm_reminders_enabled": 1, "grace_days_after_reminder": 7},
            )
        )

        result = await service.execute_reminders("1")

        assert result["dm_ok"] == 0
        assert result["dm_skipped"] == 1
        member.send.assert_not_awaited()
        database.mark_user_reminded.assert_not_awaited()
        database.log_inactivity_dm_delivery.assert_not_awaited()

    asyncio.run(_run())


def test_execute_reminders_logs_only_binary_outcomes() -> None:
    async def _run() -> None:
        member_ok = SimpleNamespace(id=42, mention="<@42>", display_name="Dormiente", send=AsyncMock())
        member_fail = SimpleNamespace(id=43, mention="<@43>", display_name="Ghost", send=AsyncMock(side_effect=PermissionError("Forbidden")))
        candidate_ok = InactiveCandidate(
            member=member_ok,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=40,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        candidate_fail = InactiveCandidate(
            member=member_fail,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=50)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=50,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        guild = SimpleNamespace(id=1, name="Barcellometro")
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value=None),
            mark_user_reminded=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        service.scan_inactive_members = AsyncMock(
            return_value=(
                [candidate_ok, candidate_fail],
                2,
                {"dm_reminders_enabled": 1, "grace_days_after_reminder": 7},
            )
        )

        await service.execute_reminders("1")

        outcomes = {call.kwargs["outcome"] for call in database.log_inactivity_dm_delivery.await_args_list}
        assert outcomes <= {"success", "fail"}

    asyncio.run(_run())


def test_execute_reminders_publishes_inactive_grace_notification_when_canonical_visible() -> None:
    async def _run() -> None:
        member = SimpleNamespace(id=42, mention="<@42>", display_name="Dormiente", send=AsyncMock())
        candidate = InactiveCandidate(
            member=member,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=40,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        guild = SimpleNamespace(id=1, name="Barcellometro")
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value=None),
            mark_user_reminded=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        member_flow_notifications = SimpleNamespace(
            log_action=AsyncMock(return_value={"canonical_written": True, "canonical_visible": True, "canonical_event": {"event_type_key": "inactive_grace"}}),
            send_notification=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=member_flow_notifications)
        service.scan_inactive_members = AsyncMock(
            return_value=(
                [candidate],
                1,
                {"dm_reminders_enabled": 1, "grace_days_after_reminder": 7},
            )
        )

        result = await service.execute_reminders("1")

        assert result["dm_ok"] == 1
        member_flow_notifications.log_action.assert_awaited_once()
        member_flow_notifications.send_notification.assert_awaited_once()
        assert member_flow_notifications.send_notification.await_args.kwargs["action_type"] == "inactive_grace"

    asyncio.run(_run())


def test_handle_post_activity_report_auto_runs_kick_before_reminders_and_reminder_logging_does_not_crash() -> None:
    async def _run() -> None:
        member = SimpleNamespace(id=42, mention="<@42>", display_name="Dormiente", send=AsyncMock())
        candidate = InactiveCandidate(
            member=member,
            last_message_ts=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
            last_channel_id=None,
            last_message_id=None,
            count_in_window=0,
            days_inactive=40,
            policy={"inactive_days": 30, "window_days": 30, "min_messages": 1, "mode": "OR"},
        )
        send_mock = AsyncMock()
        database = SimpleNamespace(
            get_inactivity_user_state=AsyncMock(return_value=None),
            get_latest_inactivity_dm_delivery=AsyncMock(return_value=None),
            mark_user_reminded=AsyncMock(),
            log_inactivity_dm_delivery=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(), member_flow_notifications=None)
        service._get_config = AsyncMock(return_value={"enabled": True, "auto_enabled": True, "grace_days_after_reminder": 7})
        service.scan_inactive_members = AsyncMock(return_value=([candidate], 1, {"enabled": True}))
        service.post_manual_panel = AsyncMock()
        service.run_auto_inactivity_enforcement = AsyncMock(
            return_value={"status": "executed", "reminder_stats": {"dm_ok": 1}, "kick_stats": {"kick_ok": 1}}
        )
        service.build_auto_inactive_completed_embed = Mock(return_value=SimpleNamespace())
        service._bot = SimpleNamespace(get_guild=lambda guild_id: SimpleNamespace(id=guild_id), get_channel=lambda channel_id: SimpleNamespace(send=send_mock))

        with patch("app.services.inactive_members_moderation.discord.abc.Messageable", object):
            await service.handle_post_activity_report("1", "2")

        service.run_auto_inactivity_enforcement.assert_awaited_once_with("1")
        send_mock.assert_awaited_once()

    asyncio.run(_run())


def test_run_auto_inactivity_enforcement_grace_off_runs_only_direct_kick_pipeline() -> None:
    async def _run() -> None:
        service = InactiveMembersModerationService(SimpleNamespace(), SimpleNamespace(), member_flow_notifications=None)
        service._get_config = AsyncMock(return_value={"enabled": True, "auto_enabled": True, "grace_days_after_reminder": 0, "ban_days": 0})
        service.execute_kick_pipeline = AsyncMock(return_value={"kick_ok": 2})
        service.execute_reminders = AsyncMock(return_value={"dm_ok": 1})

        result = await service.run_auto_inactivity_enforcement("1", ignore_cooldown=True)

        assert result["status"] == "executed"
        service.execute_kick_pipeline.assert_awaited_once_with("1", require_grace=False)
        service.execute_reminders.assert_not_awaited()

    asyncio.run(_run())


def test_run_auto_inactivity_enforcement_grace_on_runs_kick_then_reminders() -> None:
    async def _run() -> None:
        service = InactiveMembersModerationService(SimpleNamespace(), SimpleNamespace(), member_flow_notifications=None)
        service._get_config = AsyncMock(return_value={"enabled": True, "auto_enabled": True, "grace_days_after_reminder": 7, "ban_days": 7})
        order: list[str] = []

        async def _kick(_guild_id: str, *, require_grace: bool) -> dict[str, int]:
            order.append(f"kick:{require_grace}")
            return {"kick_ok": 1}

        async def _reminders(_guild_id: str) -> dict[str, int]:
            order.append("reminders")
            return {"dm_ok": 1}

        service.execute_kick_pipeline = AsyncMock(side_effect=_kick)
        service.execute_reminders = AsyncMock(side_effect=_reminders)

        result = await service.run_auto_inactivity_enforcement("1", ignore_cooldown=True)

        assert result["status"] == "executed"
        assert order == ["kick:True", "reminders"]

    asyncio.run(_run())


def test_run_auto_inactivity_tick_invokes_enforcement_without_daily_report_dependency() -> None:
    async def _run() -> None:
        guild = SimpleNamespace(id=123)
        bot = SimpleNamespace(guilds=[guild])
        service = InactiveMembersModerationService(SimpleNamespace(), bot, member_flow_notifications=None)
        service.run_auto_inactivity_enforcement = AsyncMock(return_value={"status": "executed", "reminder_stats": {}, "kick_stats": {}})

        await service._auto_inactivity_tick()

        service.run_auto_inactivity_enforcement.assert_awaited_once_with("123")

    asyncio.run(_run())


def test_run_auto_inactivity_enforcement_reports_tempban_flag_from_config() -> None:
    async def _run() -> None:
        service = InactiveMembersModerationService(SimpleNamespace(), SimpleNamespace(), member_flow_notifications=None)
        service.execute_kick_pipeline = AsyncMock(return_value={"kick_ok": 1, "ban_ok": 1})
        service.execute_reminders = AsyncMock(return_value={"dm_ok": 0})

        service._get_config = AsyncMock(return_value={"enabled": True, "auto_enabled": True, "grace_days_after_reminder": 7, "ban_days": 7})
        with_tempban = await service.run_auto_inactivity_enforcement("1", ignore_cooldown=True)
        assert with_tempban["tempban_enabled"] is True

        service._get_config = AsyncMock(return_value={"enabled": True, "auto_enabled": True, "grace_days_after_reminder": 7, "ban_days": 0})
        no_tempban = await service.run_auto_inactivity_enforcement("2", ignore_cooldown=True)
        assert no_tempban["tempban_enabled"] is False

    asyncio.run(_run())


def test_get_config_defaults_check_interval_minutes_to_sixty_without_persisting() -> None:
    async def _run() -> None:
        row = {
            "enabled": 1,
            "auto_enabled": 1,
            "excluded_role_ids_json": "[]",
            "default_policy_json": '{"inactive_days":30,"window_days":30,"min_messages":1,"mode":"OR"}',
        }
        database = SimpleNamespace(get_inactivity_config=AsyncMock(return_value=row))
        service = InactiveMembersModerationService(database, SimpleNamespace(), member_flow_notifications=None)

        cfg = await service._get_config("1")

        assert cfg is not None
        assert cfg["check_interval_minutes"] == 60
        database.get_inactivity_config.assert_awaited_once_with("1")

    asyncio.run(_run())


def test_auto_inactivity_loop_uses_default_interval_when_config_missing() -> None:
    async def _run() -> None:
        guild = SimpleNamespace(id=1)
        bot = SimpleNamespace(guilds=[guild], wait_until_ready=AsyncMock())
        service = InactiveMembersModerationService(SimpleNamespace(), bot, member_flow_notifications=None)
        service._get_config = AsyncMock(return_value={"enabled": True, "auto_enabled": True})
        service._auto_inactivity_tick = AsyncMock()
        slept: list[int] = []

        async def _sleep(seconds: int) -> None:
            slept.append(seconds)
            raise asyncio.CancelledError()

        with patch("app.services.inactive_members_moderation.asyncio.sleep", side_effect=_sleep):
            try:
                await service._auto_inactivity_loop()
            except asyncio.CancelledError:
                pass

        assert slept == [3600]

    asyncio.run(_run())


def test_auto_inactivity_loop_uses_custom_interval_minutes_from_config() -> None:
    async def _run() -> None:
        guild = SimpleNamespace(id=1)
        bot = SimpleNamespace(guilds=[guild], wait_until_ready=AsyncMock())
        service = InactiveMembersModerationService(SimpleNamespace(), bot, member_flow_notifications=None)
        service._get_config = AsyncMock(return_value={"enabled": True, "auto_enabled": True, "check_interval_minutes": 5})
        service._auto_inactivity_tick = AsyncMock()
        slept: list[int] = []

        async def _sleep(seconds: int) -> None:
            slept.append(seconds)
            raise asyncio.CancelledError()

        with patch("app.services.inactive_members_moderation.asyncio.sleep", side_effect=_sleep):
            try:
                await service._auto_inactivity_loop()
            except asyncio.CancelledError:
                pass

        assert slept == [300]

    asyncio.run(_run())


def test_offline_activity_is_used_by_real_moderation_scan_and_grace(tmp_path) -> None:
    from tests.test_inactivity_activity_recovery import setup_db, message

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
    from tests.test_inactivity_activity_recovery import setup_db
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


def test_recovery_horizon_uses_all_moderation_policies_and_grace() -> None:
    async def run():
        recovery = SimpleNamespace(ensure=AsyncMock(return_value=True))
        database = SimpleNamespace(list_inactivity_role_policies=AsyncMock(return_value=[
            {'policy_json': '{"inactive_days":60,"window_days":90}'}]))
        service = InactiveMembersModerationService(database, SimpleNamespace(), activity_recovery=recovery)
        service._list_role_regress_policies = AsyncMock(return_value=[{'inactive_days':120, 'window_days':10}])
        cfg = {'default_policy': {'inactive_days':30, 'window_days':30}, 'role_regress_enabled':1,
               'grace_days_after_reminder': 150}
        assert await service._ensure_activity_ready('1', cfg)
        recovery.ensure.assert_awaited_once_with('1', 150)
    asyncio.run(run())


def test_recovery_does_not_disable_valid_kick_and_blocks_mid_action_activity(tmp_path) -> None:
    from tests.test_inactivity_activity_recovery import setup_db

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


def test_old_manual_grace_does_not_ban_after_restart_but_due_unban_still_runs() -> None:
    async def _run() -> None:
        sys.modules['discord'].Object = lambda id: SimpleNamespace(id=id)
        guild = SimpleNamespace(id=1, unban=AsyncMock(), ban=AsyncMock())
        database = SimpleNamespace(
            list_due_temp_unbans=AsyncMock(return_value=[{'guild_id':'1','user_id':'43'}]),
            list_due_manual_grace=AsyncMock(return_value=[{'id':'g1','guild_id':'1','user_id':'42',
                'expires_at':(datetime.now(timezone.utc)-timedelta(days=90)).isoformat()}]),
            get_setting=AsyncMock(return_value='7200'),
            log_moderation_action=AsyncMock(), add_temp_ban=AsyncMock(), clear_user_ban_state=AsyncMock(),
        )
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda guild_id: guild), member_flow_notifications=None)
        await service._run_due_unbans()
        guild.unban.assert_awaited_once()
        database.clear_user_ban_state.assert_awaited_once()
        guild.ban.assert_not_awaited()
        database.add_temp_ban.assert_not_awaited()
        assert database.log_moderation_action.await_args.kwargs['action_type'] == 'ungrace'
    asyncio.run(_run())



def test_due_unban_reconciles_only_unknown_ban_and_does_not_repeat() -> None:
    class FakeNotFound(Exception):
        def __init__(self, code):
            self.code = code

    async def _run():
        discord = sys.modules["discord"]
        pending = [{"guild_id": "1", "user_id": "42"}]
        guild = SimpleNamespace(id=1, unban=AsyncMock(side_effect=FakeNotFound(10026)))

        async def clear(guild_id, user_id):
            pending.clear()

        database = SimpleNamespace(
            list_due_temp_unbans=AsyncMock(side_effect=lambda now: list(pending)),
            clear_user_ban_state=AsyncMock(side_effect=clear),
        )
        notifications = SimpleNamespace(log_action=AsyncMock())
        service = InactiveMembersModerationService(database, SimpleNamespace(get_guild=lambda _: guild), member_flow_notifications=notifications)
        service._run_due_manual_grace_tempbans = AsyncMock()
        with patch.object(discord, "NotFound", FakeNotFound, create=True), patch.object(discord, "Object", lambda id: SimpleNamespace(id=id)):
            await service._run_due_unbans()
            await service._run_due_unbans()
            guild.unban.assert_awaited_once()
            database.clear_user_ban_state.assert_awaited_once_with("1", "42")
            notifications.log_action.assert_not_awaited()
            # Unrelated NotFound or generic failure must preserve the pending row.
            pending.append({"guild_id": "1", "user_id": "43"})
            for exc in (FakeNotFound(10004), RuntimeError("network")):
                guild.unban.side_effect = exc
                await service._run_due_unbans()
                assert pending
                database.clear_user_ban_state.assert_awaited_once()
            # A real successful unban still clears the state and emits its audit.
            guild.unban.side_effect = None
            await service._run_due_unbans()
            assert not pending
            notifications.log_action.assert_awaited_once()

    asyncio.run(_run())
