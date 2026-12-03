from __future__ import annotations

import asyncio


from tests.postgres_native.repository import NativeTestRepository as DatabaseService
from tests.postgres_native.repository import open_test_repository


def test_member_flow_events_schema_is_created(tmp_path) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()

        columns = await db.fetchall("SELECT column_name AS name FROM information_schema.columns WHERE table_schema='public' AND table_name='member_flow_events' ORDER BY ordinal_position")
        column_names = [row["name"] for row in columns]
        indexes = await db.fetchall("SELECT indexname AS name FROM pg_indexes WHERE schemaname='public' AND tablename='member_flow_events'")
        index_names = {row["name"] for row in indexes}

        assert column_names == [
            "id",
            "guild_id",
            "user_id",
            "event_type_key",
            "occurred_at",
            "moderator_id",
            "reason",
            "duration_seconds",
            "expires_at",
            "source",
            "source_ref",
            "operation_id",
            "visible_in_greetings",
            "metadata_json",
        ]
        assert "uniq_member_flow_events_source_ref" in index_names
        assert "idx_member_flow_events_guild_user_type_occurred" in index_names
        assert "idx_member_flow_events_visible_departures" in index_names
        assert "idx_member_flow_events_operation" in index_names

        await db.close()

    asyncio.run(_run())


def test_member_flow_events_insert_count_visibility_and_idempotency(tmp_path) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()

        first = await db.insert_member_flow_event(
            guild_id="1",
            user_id="42",
            event_type_key="kick",
            occurred_at="2026-03-20T10:00:00+00:00",
            moderator_id="99",
            reason="Kick test",
            source="moderation",
            source_ref="moderation_actions:abc",
            visible_in_greetings=True,
            metadata={"raw_action_id": "abc"},
        )
        duplicate = await db.insert_member_flow_event(
            guild_id="1",
            user_id="42",
            event_type_key="kick",
            occurred_at="2026-03-20T11:00:00+00:00",
            moderator_id="77",
            reason="Duplicate should not win",
            source="moderation",
            source_ref="moderation_actions:abc",
            visible_in_greetings=False,
            metadata={"raw_action_id": "abc", "duplicate": True},
        )
        hidden = await db.insert_member_flow_event(
            guild_id="1",
            user_id="42",
            event_type_key="kick",
            occurred_at="2026-03-20T12:00:00+00:00",
            source="backfill",
            source_ref="backfill:001",
            visible_in_greetings=False,
            metadata={"batch": 1},
        )

        stored = await db.find_member_flow_event_by_source_ref(source="moderation", source_ref="moderation_actions:abc")
        visible_count = await db.count_member_flow_events_for_user("1", "42", "kick")
        all_count = await db.count_member_flow_events_for_user("1", "42", "kick", visible_only=False)
        rows = await db.fetchall("SELECT COUNT(*) AS total FROM member_flow_events")

        assert first["id"] == duplicate["id"]
        assert stored is not None
        assert stored["reason"] == "Kick test"
        assert stored["visible_in_greetings"] is True
        assert stored["metadata"] == {"raw_action_id": "abc"}
        assert hidden["visible_in_greetings"] is False
        assert visible_count == 1
        assert all_count == 2
        assert rows[0]["total"] == 2

        await db.close()

    asyncio.run(_run())


def test_member_flow_events_support_hidden_unban_records(tmp_path) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()

        event = await db.insert_member_flow_event(
            guild_id="1",
            user_id="42",
            event_type_key="unban",
            occurred_at="2026-03-21T10:00:00+00:00",
            source="discord_adapter",
            source_ref="moderation_actions:unban-1",
            visible_in_greetings=False,
            metadata={"raw_action_id": "unban-1"},
        )
        stored = await db.find_member_flow_event_by_source_ref(
            source="discord_adapter",
            source_ref="moderation_actions:unban-1",
        )
        visible_count = await db.count_member_flow_events_for_user("1", "42", "unban")
        all_count = await db.count_member_flow_events_for_user("1", "42", "unban", visible_only=False)

        assert event["event_type_key"] == "unban"
        assert event["visible_in_greetings"] is False
        assert stored is not None
        assert stored["event_type_key"] == "unban"
        assert stored["visible_in_greetings"] is False
        assert visible_count == 0
        assert all_count == 1

        await db.close()

    asyncio.run(_run())


def test_native_schema_preserves_historical_ban_and_accepts_unban(tmp_path) -> None:
    async def _run() -> None:
        db = await open_test_repository()
        await db.execute(
            """
            INSERT INTO member_flow_events (
                id, guild_id, user_id, event_type_key, occurred_at, source, source_ref, visible_in_greetings, metadata_json
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            ("evt-1", "1", "42", "ban", "2026-03-20T10:00:00+00:00", "legacy", "legacy:ban-1", 1, "{}"),
        )

        migrated = await db.insert_member_flow_event(
            guild_id="1",
            user_id="42",
            event_type_key="unban",
            occurred_at="2026-03-21T10:00:00+00:00",
            source="legacy",
            source_ref="legacy:unban-1",
            visible_in_greetings=False,
            metadata={"raw_action_id": "legacy-unban"},
        )
        rows = await db.fetchall("SELECT event_type_key, source_ref FROM member_flow_events ORDER BY occurred_at ASC")

        assert migrated["event_type_key"] == "unban"
        assert [(row["event_type_key"], row["source_ref"]) for row in rows] == [
            ("ban", "legacy:ban-1"),
            ("unban", "legacy:unban-1"),
        ]

        await db.close()

    asyncio.run(_run())


def test_member_flow_events_recent_visible_departures_and_operation_id(tmp_path) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()

        operation_id = "inactive-op-123"
        await db.insert_member_flow_event(
            guild_id="55",
            user_id="7",
            event_type_key="inactive_grace",
            occurred_at="2026-03-18T08:00:00+00:00",
            source="inactivity",
            source_ref="moderation_actions:grace-1",
            operation_id=operation_id,
            visible_in_greetings=False,
            metadata={"step": "grace"},
        )
        visible_departure = await db.insert_member_flow_event(
            guild_id="55",
            user_id="7",
            event_type_key="inactive_tempban",
            occurred_at="2026-03-19T08:00:00+00:00",
            source="inactivity",
            source_ref="moderation_actions:tempban-1",
            operation_id=operation_id,
            visible_in_greetings=True,
            metadata={"step": "tempban"},
        )
        await db.insert_member_flow_event(
            guild_id="55",
            user_id="7",
            event_type_key="join",
            occurred_at="2026-03-20T08:00:00+00:00",
            source="discord",
            source_ref="events:join-1",
            visible_in_greetings=True,
            metadata={"step": "join"},
        )

        recent_departures = await db.list_recent_visible_departures("55", "7", "2026-03-18T00:00:00+00:00")
        operation_rows = await db.list_member_flow_events_by_operation_id("55", operation_id)

        assert [row["event_type_key"] for row in recent_departures] == ["inactive_tempban"]
        assert recent_departures[0]["id"] == visible_departure["id"]
        assert [row["event_type_key"] for row in operation_rows] == ["inactive_grace", "inactive_tempban"]
        assert all(row["operation_id"] == operation_id for row in operation_rows)

        await db.close()

    asyncio.run(_run())


def test_member_flow_events_can_be_hidden_without_deleting_backend_timeline(tmp_path) -> None:
    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()

        await db.insert_member_flow_event(
            guild_id="91",
            user_id="12",
            event_type_key="leave",
            occurred_at="2026-03-20T10:00:00+00:00",
            source="discord_adapter",
            source_ref="moderation_actions:leave-1",
            visible_in_greetings=True,
            metadata={"raw_action_id": "leave-1"},
        )
        await db.insert_member_flow_event(
            guild_id="91",
            user_id="12",
            event_type_key="kick",
            occurred_at="2026-03-20T10:01:00+00:00",
            source="moderazione_utenti",
            source_ref="moderation_actions:kick-1",
            visible_in_greetings=True,
            metadata={"raw_action_id": "kick-1"},
        )

        updated = await db.hide_member_flow_events("91", "12", ["leave"], since_iso="2026-03-20T09:59:00+00:00")
        rows = await db.fetchall(
            """
            SELECT event_type_key, visible_in_greetings
            FROM member_flow_events
            WHERE guild_id = %s AND user_id = %s
            ORDER BY occurred_at ASC
            """,
            ("91", "12"),
        )

        assert updated == 1
        assert [(row["event_type_key"], int(row["visible_in_greetings"])) for row in rows] == [
            ("leave", 0),
            ("kick", 1),
        ]

        await db.close()

    asyncio.run(_run())
