import asyncio
from datetime import datetime
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_update_schedule_can_clear_recurrence_and_keep_publish_at() -> None:

    from tests.postgres_native.repository import NativeTestRepository as DatabaseService

    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        try:
            await db.initialize_test_schema()
            schedule_id = await db.create_channel_summary_schedule(
                guild_id="1",
                channel_id="2",
                schedule_type="oggi",
                embed_section=None,
                start_ts="2026-01-01T00:00:00+00:00",
                end_ts="2026-01-01T23:59:59+00:00",
                publish_at="2026-01-02T10:00:00+00:00",
                repeat_every_value=24,
                repeat_every_unit="hours",
                created_by="99",
            )
            ok = await db.update_channel_summary_schedule(
                schedule_id=schedule_id,
                guild_id="1",
                channel_id="2",
                publish_at=None,
                embed_section=None,
                repeat_every_value=None,
                repeat_every_unit=None,
                status="active",
            )
            assert ok is True
            row = await db.get_channel_summary_schedule(schedule_id=schedule_id, guild_id="1", channel_id="2")
            assert row is not None
            assert row["repeat_every_value"] is None
            assert row["repeat_every_unit"] is None
            assert row["publish_at"] == "2026-01-02T10:00:00+00:00"
        finally:
            await db.close()

    asyncio.run(_run())


def test_channel_summary_schedule_persists_embed_section() -> None:

    from tests.postgres_native.repository import NativeTestRepository as DatabaseService

    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        try:
            await db.initialize_test_schema()
            schedule_id = await db.create_channel_summary_schedule(
                guild_id="1",
                channel_id="2",
                schedule_type="oggi",
                embed_section="aura",
                start_ts="2026-01-01T00:00:00+00:00",
                end_ts="2026-01-01T23:59:59+00:00",
                publish_at="2026-01-02T10:00:00+00:00",
                repeat_every_value=None,
                repeat_every_unit=None,
                created_by="99",
            )
            row = await db.get_channel_summary_schedule(schedule_id=schedule_id, guild_id="1", channel_id="2")
            assert row is not None
            assert row["embed_section"] == "aura"

            listed = await db.list_channel_summary_schedules("1", "2")
            assert listed and listed[0]["embed_section"] == "aura"

            ok = await db.update_channel_summary_schedule(
                schedule_id=schedule_id,
                guild_id="1",
                channel_id="2",
                publish_at=None,
                embed_section=None,
                repeat_every_value=None,
                repeat_every_unit=None,
                status="active",
            )
            assert ok is True
            updated = await db.get_channel_summary_schedule(schedule_id=schedule_id, guild_id="1", channel_id="2")
            assert updated is not None
            assert updated["embed_section"] is None

            ok_csv = await db.update_channel_summary_schedule(
                schedule_id=schedule_id,
                guild_id="1",
                channel_id="2",
                publish_at=None,
                embed_section="panoramica,riassunto",
                repeat_every_value=None,
                repeat_every_unit=None,
                status="active",
            )
            assert ok_csv is True
            csv_row = await db.get_channel_summary_schedule(schedule_id=schedule_id, guild_id="1", channel_id="2")
            assert csv_row is not None
            assert csv_row["embed_section"] == "panoramica,riassunto"
        finally:
            await db.close()

    asyncio.run(_run())


def test_schedule_channel_scope_for_status_edit_delete_clear() -> None:

    from tests.postgres_native.repository import NativeTestRepository as DatabaseService

    async def _run() -> None:
        db = DatabaseService()
        await db.connect()
        try:
            await db.initialize_test_schema()
            sid = await db.create_channel_summary_schedule(
                guild_id="1",
                channel_id="10",
                schedule_type="oggi",
                embed_section=None,
                start_ts="2026-01-01T00:00:00+00:00",
                end_ts="2026-01-01T23:59:59+00:00",
                publish_at="2026-01-02T10:00:00+00:00",
                repeat_every_value=None,
                repeat_every_unit=None,
                created_by="99",
            )
            s_same = await db.list_channel_summary_schedules("1", "10")
            s_other = await db.list_channel_summary_schedules("1", "11")
            assert len(s_same) == 1
            assert len(s_other) == 0

            assert await db.get_channel_summary_schedule(schedule_id=sid, guild_id="1", channel_id="11") is None
            assert await db.delete_channel_summary_schedule(schedule_id=sid, guild_id="1", channel_id="11") is False
            assert await db.clear_channel_summary_schedules(guild_id="1", channel_id="11") == 0
            assert await db.delete_channel_summary_schedule(schedule_id=sid, guild_id="1", channel_id="10") is True
        finally:
            await db.close()

    asyncio.run(_run())
