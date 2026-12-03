"""Native PostgreSQL application repository.

Native repository used by the activated PostgreSQL runtime.
Statements are explicitly authored with Psycopg bind parameters; no runtime
SQLite translation or automatic fallback.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.services.postgres_database import PostgresDatabase
from app.services.scheduler_utils import calculate_next_summary_schedule_run_utc

logger = logging.getLogger(__name__)


_MEMBER_FLOW_EVENT_TYPES = (
    "join",
    "leave",
    "kick",
    "ban",
    "unban",
    "tempban",
    "grace",
    "inactive_kick",
    "inactive_tempban",
    "inactive_grace",
    "inactive_role_regress",
)


_MEMBER_FLOW_VISIBLE_DEPARTURE_TYPES = (
    "leave",
    "kick",
    "ban",
    "tempban",
    "inactive_kick",
    "inactive_tempban",
)


class PostgresRepository(PostgresDatabase):
    async def get_setting(self, key: str) -> Optional[str]:
        row = await self.fetchone("SELECT value FROM settings WHERE key = %s", (key,))
        if row:
            return row["value"]
        return None

    async def set_setting(self, key: str, value: str) -> None:
        await self.execute(
            "INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    async def delete_setting(self, key: str) -> None:
        await self.execute("DELETE FROM settings WHERE key = %s", (key,))

    async def get_aura_policy(self, guild_id: str) -> Optional[dict[str, Any]]:
        row = await self.fetchone("SELECT * FROM aura_policy WHERE guild_id = %s", (guild_id,))
        if row is None:
            return None
        data = dict(row)
        for key in ("eligible_roles_json", "excluded_roles_json"):
            raw = str(data.get(key) or "[]")
            try:
                parsed = json.loads(raw)
                data[key] = [str(item) for item in parsed] if isinstance(parsed, list) else []
            except json.JSONDecodeError:
                data[key] = []
        data["enabled"] = bool(int(data.get("enabled", 0) or 0))
        data["exclude_bots"] = bool(int(data["exclude_bots"] if data.get("exclude_bots") is not None else 1))
        data["days_account"] = max(0, int(data.get("days_account", 0) or 0))
        data["min_messages"] = max(0, int(data.get("min_messages", 0) or 0))
        return data

    async def fetch_messages_in_range(
        self,
        *,
        channel_id: str,
        start_ts: str,
        end_ts: str,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT * FROM messages
            WHERE channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            ORDER BY ts ASC NULLS FIRST
            LIMIT %s
            """,
            (channel_id, start_ts, end_ts, limit),
        )

    async def fetch_message_authors_by_ids(self, message_ids: list[str]) -> dict[str, str]:
        clean_ids = [str(item).strip() for item in message_ids if str(item).strip()]
        if not clean_ids:
            return {}
        chunk_size = 500
        mapping: dict[str, str] = {}
        for offset in range(0, len(clean_ids), chunk_size):
            chunk = clean_ids[offset : offset + chunk_size]
            placeholders = ",".join("%s" for _ in chunk)
            rows = await self.fetchall(
                f"""
                SELECT message_id, author_id
                FROM messages
                WHERE message_id IN ({placeholders})
                """,
                tuple(chunk),
            )
            for row in rows:
                message_id = str(row["message_id"] or "").strip()
                author_id = str(row["author_id"] or "").strip()
                if message_id and author_id:
                    mapping[message_id] = author_id
        return mapping

    async def get_channel_coverage(self, channel_id: str) -> tuple[Optional[str], Optional[str]]:
        row = await self.fetchone(
            """
            SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts
            FROM messages
            WHERE channel_id = %s AND COALESCE(is_deleted, 0) = 0
            """,
            (channel_id,),
        )
        if not row:
            return None, None
        return row["min_ts"], row["max_ts"]

    async def fetch_voice_sessions_in_range(
        self,
        *,
        guild_id: str,
        voice_channel_id: str,
        start_ts: str,
        end_ts: str,
    ) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT voice_session_id, started_ts, ended_ts, meta_json
            FROM voice_sessions
            WHERE guild_id = %s AND voice_channel_id = %s
              AND started_ts <= %s
              AND (ended_ts IS NULL OR ended_ts >= %s)
            ORDER BY started_ts ASC NULLS FIRST
            """,
            (guild_id, voice_channel_id, end_ts, start_ts),
        )

    async def insert_voice_participant_event(
        self,
        *,
        event_id: str,
        guild_id: str,
        voice_channel_id: str,
        user_id: str,
        username: str | None,
        event_type: str,
        ts: str,
        from_channel_id: str | None = None,
        to_channel_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        await self.execute(
            """
            INSERT INTO voice_participant_events (
                event_id, guild_id, voice_channel_id, user_id, username,
                event_type, ts, from_channel_id, to_channel_id, meta_json
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                event_id,
                guild_id,
                voice_channel_id,
                user_id,
                username,
                event_type,
                ts,
                from_channel_id,
                to_channel_id,
                json.dumps(meta) if meta is not None else None,
            ),
        )

    async def fetch_voice_participant_events_in_range(
        self,
        guild_id: str,
        voice_channel_id: str,
        start_ts: str,
        end_ts: str,
    ) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT event_id, guild_id, voice_channel_id, user_id, username, event_type, ts,
                   from_channel_id, to_channel_id, meta_json
            FROM voice_participant_events
            WHERE guild_id = %s AND voice_channel_id = %s
              AND ts >= %s AND ts <= %s
            ORDER BY ts ASC NULLS FIRST
            """,
            (guild_id, voice_channel_id, start_ts, end_ts),
        )
        return [dict(row) for row in rows]

    async def fetch_latest_voice_participant_join(
        self,
        *,
        guild_id: str,
        voice_channel_id: str,
        user_id: str,
        before_ts: str,
    ) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT event_id, ts, meta_json
            FROM voice_participant_events
            WHERE guild_id = %s
              AND voice_channel_id = %s
              AND user_id = %s
              AND event_type = 'join'
              AND ts <= %s
            ORDER BY ts DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id, voice_channel_id, user_id, before_ts),
        )

    async def fetch_last_privacy_event_before(
        self,
        *,
        channel_id: str,
        ts: str,
    ) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT ts, event_type, actor_id, meta_json
            FROM events
            WHERE channel_id = %s AND ts <= %s AND event_type IN (%s, %s)
            ORDER BY ts DESC NULLS LAST
            LIMIT 1
            """,
            (channel_id, ts, "voice.privacy_on", "voice.privacy_off"),
        )

    async def fetch_enabled_channels(self) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT channel_id, guild_id, name, type FROM channels WHERE enabled = 1"
        )

    async def count_table(self, table_name: str) -> int:
        from app.services.postgres_schema_v1 import TABLE_NAMES
        if table_name not in TABLE_NAMES:
            raise ValueError("Unknown application table")
        row = await self.fetchone(f"SELECT COUNT(*) as count FROM {table_name}")
        return int(row["count"]) if row else 0

    async def latest_event_ts(self) -> Optional[str]:
        row = await self.fetchone("SELECT ts FROM events ORDER BY ts DESC NULLS LAST LIMIT 1")
        return row["ts"] if row else None

    async def get_trigger_enabled(self, guild_id: str, channel_id: str, trigger_key: str) -> bool:
        row = await self.fetchone(
            "SELECT enabled FROM trigger_channels WHERE guild_id = %s AND channel_id = %s AND trigger_key = %s",
            (guild_id, channel_id, trigger_key),
        )
        return bool(row["enabled"]) if row else False

    async def get_barcello_daily_color_stats(
        self,
        guild_id: str,
        channel_id: str,
        day_date: str,
        color: str,
    ) -> dict[str, Any]:
        row = await self.fetchone(
            """
            SELECT count, first_seen_ts, last_seen_ts
            FROM trigger_barcello_daily_state_stats
            WHERE guild_id = %s AND channel_id = %s AND day_date = %s AND color = %s
            """,
            (guild_id, channel_id, day_date, color),
        )
        if not row:
            return {"count": 0, "first_seen_ts": None, "last_seen_ts": None}
        return {
            "count": int(row["count"] or 0),
            "first_seen_ts": row["first_seen_ts"],
            "last_seen_ts": row["last_seen_ts"],
        }

    async def get_barcello_last_notified(self, guild_id: str, channel_id: str, color: str) -> Optional[str]:
        row = await self.fetchone(
            """
            SELECT last_notified_ts
            FROM trigger_barcello_notify_cooldown
            WHERE guild_id = %s AND channel_id = %s AND color = %s
            """,
            (guild_id, channel_id, color),
        )
        return str(row["last_notified_ts"]) if row and row["last_notified_ts"] else None

    async def set_barcello_last_notified(self, guild_id: str, channel_id: str, color: str, ts: str) -> None:
        await self.execute(
            """
            INSERT INTO trigger_barcello_notify_cooldown (guild_id, channel_id, color, last_notified_ts)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id, color) DO UPDATE SET
                last_notified_ts = excluded.last_notified_ts
            """,
            (guild_id, channel_id, color, ts),
        )

    async def create_trigger_barcello_schedule(
        self,
        *,
        guild_id: str,
        channel_id: str,
        publish_at: str,
        next_run_at: str,
        every_minutes: int = 0,
        enabled: bool = True,
        embed_title: str | None = None,
    ) -> int:
        now = datetime.now(timezone.utc).isoformat()
        cursor = await self.fetchone(
            """
            INSERT INTO trigger_barcello_schedules (
                guild_id, channel_id, enabled, publish_at, next_run_at, every_minutes, embed_title,
                created_at, updated_at, last_run_at, last_sent_at, deleted_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL, NULL)
                RETURNING id
            """,
            (
                guild_id,
                channel_id,
                1 if enabled else 0,
                publish_at,
                next_run_at,
                int(every_minutes),
                embed_title,
                now,
                now,
            ),
        )
        return int(cursor["id"])

    async def get_trigger_barcello_schedule(self, schedule_id: int) -> Optional[dict[str, Any]]:
        row = await self.fetchone(
            "SELECT * FROM trigger_barcello_schedules WHERE id = %s AND deleted_at IS NULL LIMIT 1",
            (int(schedule_id),),
        )
        return dict(row) if row else None

    async def list_trigger_barcello_schedules(
        self,
        guild_id: str,
        channel_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if channel_id is None:
            return await self.fetchall(
                """
                SELECT *
                FROM trigger_barcello_schedules
                WHERE guild_id = %s AND deleted_at IS NULL
                ORDER BY id ASC NULLS FIRST
                """,
                (guild_id,),
            )
        return await self.fetchall(
            """
            SELECT *
            FROM trigger_barcello_schedules
            WHERE guild_id = %s AND channel_id = %s AND deleted_at IS NULL
            ORDER BY id ASC NULLS FIRST
            """,
            (guild_id, channel_id),
        )

    async def update_trigger_barcello_schedule(
        self,
        schedule_id: int,
        *,
        enabled: bool | None = None,
        publish_at: str | None = None,
        next_run_at: str | None = None,
        every_minutes: int | None = None,
        embed_title: str | None = None,
        clear_embed_title: bool = False,
    ) -> bool:
        updates: list[str] = []
        params: list[Any] = []
        if enabled is not None:
            updates.append("enabled = %s")
            params.append(1 if enabled else 0)
        if publish_at is not None:
            updates.append("publish_at = %s")
            params.append(publish_at)
        if next_run_at is not None:
            updates.append("next_run_at = %s")
            params.append(next_run_at)
        if every_minutes is not None:
            updates.append("every_minutes = %s")
            params.append(int(every_minutes))
        if clear_embed_title:
            updates.append("embed_title = NULL")
        elif embed_title is not None:
            updates.append("embed_title = %s")
            params.append(embed_title)
        updates.append("updated_at = %s")
        params.append(datetime.now(timezone.utc).isoformat())
        params.append(int(schedule_id))
        if not updates:
            return False
        cursor = await self.execute(
            f"""
            UPDATE trigger_barcello_schedules
            SET {", ".join(updates)}
            WHERE id = %s AND deleted_at IS NULL
            """,
            tuple(params),
        )
        return int(cursor or 0) > 0

    async def delete_trigger_barcello_schedule(self, schedule_id: int) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        cursor = await self.execute(
            """
            UPDATE trigger_barcello_schedules
            SET deleted_at = %s, enabled = 0, updated_at = %s
            WHERE id = %s AND deleted_at IS NULL
            """,
            (now, now, int(schedule_id)),
        )
        return int(cursor or 0) > 0

    async def list_due_trigger_barcello_schedules(self, now_iso: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT *
            FROM trigger_barcello_schedules
            WHERE enabled = 1
              AND deleted_at IS NULL
              AND next_run_at <= %s
            ORDER BY next_run_at ASC NULLS FIRST, id ASC NULLS FIRST
            """,
            (now_iso,),
        )

    async def mark_trigger_barcello_schedule_run(
        self,
        schedule_id: int,
        *,
        run_at: str,
        sent: bool,
        next_run_at: str,
        keep_enabled: bool = True,
    ) -> bool:
        cursor = await self.execute(
            """
            UPDATE trigger_barcello_schedules
            SET
                enabled = %s,
                next_run_at = %s,
                last_run_at = %s,
                last_sent_at = CASE WHEN %s::bigint = 1 THEN %s ELSE last_sent_at END,
                updated_at = %s
            WHERE id = %s AND deleted_at IS NULL
            """,
            (
                1 if keep_enabled else 0,
                next_run_at,
                run_at,
                1 if sent else 0,
                run_at,
                run_at,
                int(schedule_id),
            ),
        )
        return int(cursor or 0) > 0

    async def get_trigger_barcello_publish_anchor(self, guild_id: str, channel_id: str) -> Optional[dict[str, Any]]:
        row = await self.fetchone(
            """
            SELECT guild_id, channel_id, last_color, last_score, last_ts, last_kind
            FROM trigger_barcello_publish_anchor
            WHERE guild_id = %s AND channel_id = %s
            LIMIT 1
            """,
            (guild_id, channel_id),
        )
        return dict(row) if row else None

    async def upsert_trigger_barcello_publish_anchor(
        self,
        *,
        guild_id: str,
        channel_id: str,
        last_color: str,
        last_score: int,
        last_ts: str,
        last_kind: str,
    ) -> None:
        await self.execute(
            """
            INSERT INTO trigger_barcello_publish_anchor (
                guild_id, channel_id, last_color, last_score, last_ts, last_kind
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                last_color = excluded.last_color,
                last_score = excluded.last_score,
                last_ts = excluded.last_ts,
                last_kind = excluded.last_kind
            """,
            (guild_id, channel_id, last_color, int(last_score), last_ts, last_kind),
        )

    async def get_trigger_barcello_quiet_hours(self, guild_id: str, channel_id: str) -> Optional[dict[str, Any]]:
        row = await self.fetchone(
            """
            SELECT guild_id, channel_id, quiet_start, quiet_end, updated_at
            FROM trigger_barcello_quiet_hours
            WHERE guild_id = %s AND channel_id = %s
            LIMIT 1
            """,
            (guild_id, channel_id),
        )
        return dict(row) if row else None

    async def upsert_trigger_barcello_quiet_hours(
        self,
        *,
        guild_id: str,
        channel_id: str,
        quiet_start: str,
        quiet_end: str,
    ) -> None:
        updated_at = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO trigger_barcello_quiet_hours (
                guild_id, channel_id, quiet_start, quiet_end, updated_at
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                quiet_start = excluded.quiet_start,
                quiet_end = excluded.quiet_end,
                updated_at = excluded.updated_at
            """,
            (guild_id, channel_id, quiet_start, quiet_end, updated_at),
        )

    async def delete_trigger_barcello_quiet_hours(self, guild_id: str, channel_id: str) -> bool:
        cursor = await self.execute(
            """
            DELETE FROM trigger_barcello_quiet_hours
            WHERE guild_id = %s AND channel_id = %s
            """,
            (guild_id, channel_id),
        )
        return int(cursor or 0) > 0

    async def get_qna_bonus(self, guild_id: str, user_id: str) -> tuple[int, Optional[str]]:
        row = await self.fetchone(
            "SELECT bonus, expires_at FROM qna_user_bonus WHERE guild_id = %s AND user_id = %s",
            (guild_id, user_id),
        )
        if not row:
            return 0, None
        expires_at = row["expires_at"]
        if expires_at:
            try:
                if datetime.fromisoformat(str(expires_at)) <= datetime.now(timezone.utc):
                    await self.clear_qna_bonus(guild_id, user_id)
                    return 0, None
            except ValueError:
                await self.clear_qna_bonus(guild_id, user_id)
                return 0, None
        return int(row["bonus"] or 0), str(expires_at) if expires_at else None

    async def set_qna_bonus(self, guild_id: str, user_id: str, bonus: int, expires_at: Optional[str]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO qna_user_bonus (guild_id, user_id, bonus, expires_at, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                bonus = excluded.bonus,
                expires_at = excluded.expires_at,
                updated_at = excluded.updated_at
            """,
            (guild_id, user_id, bonus, expires_at, now),
        )

    async def clear_qna_bonus(self, guild_id: str, user_id: str) -> None:
        await self.execute(
            "DELETE FROM qna_user_bonus WHERE guild_id = %s AND user_id = %s",
            (guild_id, user_id),
        )

    async def get_usage(self, guild_id: str, user_id: str, command: str, window_date: str) -> int:
        row = await self.fetch_usage_counter(guild_id, user_id, command, window_date)
        if not row:
            return 0
        return int(row["used_count"])

    async def earliest_event_ts(self) -> Optional[str]:
        row = await self.fetchone("SELECT ts FROM events ORDER BY ts ASC NULLS FIRST LIMIT 1")
        return row["ts"] if row else None

    async def message_exists(self, message_id: str) -> bool:
        row = await self.fetchone("SELECT 1 FROM messages WHERE message_id = %s LIMIT 1", (message_id,))
        return row is not None

    async def upsert_role_policy(self, guild_id: str, role_id: str, command: str, usage_limit: Optional[int], cooldown_seconds: Optional[int]) -> None:
        await self.execute(
            """
            INSERT INTO role_policies (guild_id, role_id, command, usage_limit, cooldown_seconds)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, role_id, command) DO UPDATE SET
                usage_limit = excluded.usage_limit,
                cooldown_seconds = excluded.cooldown_seconds
            """,
            (guild_id, role_id, command, usage_limit, cooldown_seconds),
        )

    async def upsert_user_policy(self, guild_id: str, user_id: str, command: str, usage_limit: Optional[int], cooldown_seconds: Optional[int]) -> None:
        await self.execute(
            """
            INSERT INTO user_policies (guild_id, user_id, command, usage_limit, cooldown_seconds)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, user_id, command) DO UPDATE SET
                usage_limit = excluded.usage_limit,
                cooldown_seconds = excluded.cooldown_seconds
            """,
            (guild_id, user_id, command, usage_limit, cooldown_seconds),
        )

    async def delete_role_policy(self, guild_id: str, role_id: str, command: str) -> None:
        await self.execute(
            "DELETE FROM role_policies WHERE guild_id = %s AND role_id = %s AND command = %s",
            (guild_id, role_id, command),
        )

    async def delete_user_policy(self, guild_id: str, user_id: str, command: str) -> None:
        await self.execute(
            "DELETE FROM user_policies WHERE guild_id = %s AND user_id = %s AND command = %s",
            (guild_id, user_id, command),
        )

    async def delete_role_policies(self, guild_id: str, role_id: str) -> None:
        await self.execute(
            "DELETE FROM role_policies WHERE guild_id = %s AND role_id = %s",
            (guild_id, role_id),
        )

    async def delete_user_policies(self, guild_id: str, user_id: str) -> None:
        await self.execute(
            "DELETE FROM user_policies WHERE guild_id = %s AND user_id = %s",
            (guild_id, user_id),
        )

    async def fetch_role_policies(self, guild_id: str, role_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT command, usage_limit, cooldown_seconds FROM role_policies WHERE guild_id = %s AND role_id = %s",
            (guild_id, role_id),
        )

    async def fetch_user_policies(self, guild_id: str, user_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT command, usage_limit, cooldown_seconds FROM user_policies WHERE guild_id = %s AND user_id = %s",
            (guild_id, user_id),
        )

    async def list_role_policies(self, guild_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT role_id, command, usage_limit, cooldown_seconds FROM role_policies WHERE guild_id = %s ORDER BY role_id ASC NULLS FIRST, command ASC NULLS FIRST",
            (guild_id,),
        )

    async def list_user_policies(self, guild_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT user_id, command, usage_limit, cooldown_seconds FROM user_policies WHERE guild_id = %s ORDER BY user_id ASC NULLS FIRST, command ASC NULLS FIRST",
            (guild_id,),
        )

    async def fetch_role_policy(self, guild_id: str, role_id: str, command: str) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            "SELECT usage_limit, cooldown_seconds FROM role_policies WHERE guild_id = %s AND role_id = %s AND command = %s",
            (guild_id, role_id, command),
        )

    async def fetch_user_policy(self, guild_id: str, user_id: str, command: str) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            "SELECT usage_limit, cooldown_seconds FROM user_policies WHERE guild_id = %s AND user_id = %s AND command = %s",
            (guild_id, user_id, command),
        )

    async def fetch_usage_counter(self, guild_id: str, user_id: str, command: str, window_date: str) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            "SELECT used_count, last_used_ts FROM usage_counters WHERE guild_id = %s AND user_id = %s AND command = %s AND window_date = %s",
            (guild_id, user_id, command, window_date),
        )

    async def upsert_usage_counter(self, guild_id: str, user_id: str, command: str, window_date: str, used_count: int, last_used_ts: str) -> None:
        await self.execute(
            """
            INSERT INTO usage_counters (guild_id, user_id, command, window_date, used_count, last_used_ts)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, user_id, command, window_date) DO UPDATE SET
                used_count = excluded.used_count,
                last_used_ts = excluded.last_used_ts
            """,
            (guild_id, user_id, command, window_date, used_count, last_used_ts),
        )

    async def start_voice_session(self, voice_session_id: str, guild_id: str, voice_channel_id: str, started_ts: str, meta: dict[str, Any]) -> None:
        await self.execute(
            """
            INSERT INTO voice_sessions (voice_session_id, guild_id, voice_channel_id, started_ts, ended_ts, meta_json)
            VALUES (%s, %s, %s, %s, NULL, %s)
            """,
            (voice_session_id, guild_id, voice_channel_id, started_ts, json.dumps(meta)),
        )

    async def end_voice_session(self, voice_session_id: str, ended_ts: str) -> None:
        await self.execute(
            "UPDATE voice_sessions SET ended_ts = %s WHERE voice_session_id = %s",
            (ended_ts, voice_session_id),
        )

    async def get_active_voice_session(self, guild_id: str, voice_channel_id: str) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT voice_session_id, started_ts, meta_json
            FROM voice_sessions
            WHERE guild_id = %s AND voice_channel_id = %s AND ended_ts IS NULL
            ORDER BY started_ts DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id, voice_channel_id),
        )

    async def upsert_user(self, user_id: str, username: str, global_name: Optional[str], display_name: str, avatar_url: Optional[str], is_bot: bool, ts: str, increment_message: bool) -> None:
        await self.execute(
            """
            INSERT INTO users (user_id, username, global_name, display_name, avatar_url, is_bot, first_seen_ts, last_seen_ts, message_count)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                global_name = excluded.global_name,
                display_name = excluded.display_name,
                avatar_url = excluded.avatar_url,
                is_bot = excluded.is_bot,
                last_seen_ts = excluded.last_seen_ts,
                message_count = COALESCE(users.message_count, 0) + %s
            """,
            (
                user_id,
                username,
                global_name,
                display_name,
                avatar_url,
                int(is_bot),
                ts,
                ts,
                1 if increment_message else 0,
                1 if increment_message else 0,
            ),
        )

    async def upsert_guild_membership(self, guild_id: str, user_id: str, nickname: Optional[str], joined_at: Optional[str], last_seen_ts: str) -> None:
        await self.execute(
            """
            INSERT INTO guild_memberships (guild_id, user_id, nickname, joined_at, last_seen_ts)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                nickname = excluded.nickname,
                joined_at = COALESCE(guild_memberships.joined_at, excluded.joined_at),
                last_seen_ts = excluded.last_seen_ts
            """,
            (guild_id, user_id, nickname, joined_at, last_seen_ts),
        )

    async def insert_message(self, message_id: str, guild_id: str, channel_id: str, author_id: str, ts: str, content: Optional[str], reply_to_message_id: Optional[str], mentions: list[str], attachments: list[dict[str, Any]], embeds: list[dict[str, Any]]) -> None:
        await self.execute(
            """
            INSERT INTO messages (message_id, guild_id, channel_id, author_id, ts, content, reply_to_message_id, mentions_json, attachments_json, embeds_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(message_id) DO UPDATE SET
                content = excluded.content,
                reply_to_message_id = excluded.reply_to_message_id,
                mentions_json = excluded.mentions_json,
                attachments_json = excluded.attachments_json,
                embeds_json = excluded.embeds_json
            """,
            (
                message_id,
                guild_id,
                channel_id,
                author_id,
                ts,
                content,
                reply_to_message_id,
                json.dumps(mentions),
                json.dumps(attachments),
                json.dumps(embeds),
            ),
        )

    async def update_message_edit(self, message_id: str, edited_ts: str, content: Optional[str]) -> None:
        await self.execute(
            "UPDATE messages SET edited_ts = %s, content = %s WHERE message_id = %s",
            (edited_ts, content, message_id),
        )

    async def insert_reaction(self, message_id: str, user_id: str, emoji: str, ts: str) -> None:
        await self.execute(
            "INSERT INTO reactions (message_id, user_id, emoji, ts) VALUES (%s, %s, %s, %s)",
            (message_id, user_id, emoji, ts),
        )

    async def delete_reaction(self, message_id: str, user_id: str, emoji: str) -> None:
        await self.execute(
            "DELETE FROM reactions WHERE message_id = %s AND user_id = %s AND emoji = %s",
            (message_id, user_id, emoji),
        )

    async def insert_event(self, ts: str, event_type: str, platform: str, guild_id: Optional[str], channel_id: Optional[str], actor_id: Optional[str], target_id: Optional[str], meta: dict[str, Any]) -> None:
        await self.execute(
            "INSERT INTO events (ts, event_type, platform, guild_id, channel_id, actor_id, target_id, meta_json) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (ts, event_type, platform, guild_id, channel_id, actor_id, target_id, json.dumps(meta)),
        )

    async def find_voice_ingest_bots_for_voice_channel(self, voice_channel_id: str) -> list[str]:
        rows = await self.fetchall(
            "SELECT key FROM settings WHERE key LIKE 'voice_ingest.%%' AND key LIKE '%%.target_voice_channel_id' AND value = %s",
            (voice_channel_id,),
        )
        bot_ids: set[str] = set()
        for row in rows:
            key = row["key"]
            parts = key.split(".")
            if len(parts) == 3:
                _, bot_id, _ = parts
                bot_ids.add(bot_id)
        return sorted(bot_ids)

    async def get_last_privacy_event(self, voice_channel_id: str) -> Optional[dict[str, Any]]:
        row = await self.fetchone(
            "SELECT ts, event_type, actor_id, meta_json FROM events WHERE channel_id = %s AND event_type IN (%s, %s) ORDER BY ts DESC NULLS LAST LIMIT 1",
            (voice_channel_id, "voice.privacy_on", "voice.privacy_off"),
        )
        if row is None:
            return None
        meta = json.loads(row["meta_json"]) if row["meta_json"] else {}
        return {
            "ts": row["ts"],
            "event_type": row["event_type"],
            "actor_id": row["actor_id"],
            "meta": meta,
        }

    async def prune_events(self, cutoff_ts: str) -> int:
        total_deleted = 0
        batch_size = 1000
        while True:
            cursor = await self.execute(
                "DELETE FROM events WHERE id IN (SELECT id FROM events WHERE ts < %s LIMIT %s)",
                (cutoff_ts, batch_size),
            )
            deleted = cursor
            if deleted <= 0:
                break
            total_deleted += deleted
            logger.info("Retention prune events batch deleted=%s total=%s", deleted, total_deleted)
            if deleted < batch_size:
                break
        return total_deleted

    def _validate_hhmm(self, value: str) -> str:
        parsed = datetime.strptime(value, "%H:%M")
        return parsed.strftime("%H:%M")

    async def upsert_daily_report_channel(self, guild_id: str, channel_id: str, enabled: bool | int, send_time_local: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        safe_time = self._validate_hhmm(send_time_local)
        await self.execute(
            """
            INSERT INTO daily_reports (guild_id, channel_id, enabled, send_time_local, last_sent_local_date, created_at, updated_at)
            VALUES (%s, %s, %s, %s, NULL, %s, %s)
            ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                enabled = excluded.enabled,
                send_time_local = excluded.send_time_local,
                updated_at = excluded.updated_at
            """,
            (guild_id, channel_id, 1 if bool(enabled) else 0, safe_time, now, now),
        )

    async def set_daily_report_enabled(self, guild_id: str, channel_id: str, enabled: bool) -> None:
        row = await self.get_daily_report_config(guild_id, channel_id)
        send_time = str(row["send_time_local"]) if row else "00:00"
        await self.upsert_daily_report_channel(guild_id, channel_id, enabled, send_time)

    async def set_daily_report_time(self, guild_id: str, channel_id: str, send_time_local: str) -> None:
        row = await self.get_daily_report_config(guild_id, channel_id)
        enabled = bool(row["enabled"]) if row else False
        await self.upsert_daily_report_channel(guild_id, channel_id, enabled, send_time_local)

    async def get_daily_report_config(self, guild_id: str, channel_id: str) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            "SELECT guild_id, channel_id, enabled, send_time_local, last_sent_local_date, last_sent_time_local, last_sent_kind FROM daily_reports WHERE guild_id = %s AND channel_id = %s",
            (guild_id, channel_id),
        )

    async def list_enabled_daily_report_channels(self, guild_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT channel_id, send_time_local, last_sent_local_date, last_sent_time_local, last_sent_kind FROM daily_reports WHERE guild_id = %s AND enabled = 1",
            (guild_id,),
        )

    async def mark_daily_report_sent(
        self,
        guild_id: str,
        channel_id: str,
        local_date_str: str,
        *,
        local_time_str: str,
        sent_kind: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        safe_time = self._validate_hhmm(local_time_str)
        kind = sent_kind if sent_kind in {"scheduled", "manual"} else "scheduled"
        await self.execute(
            """
            UPDATE daily_reports
            SET last_sent_local_date = %s, last_sent_time_local = %s, last_sent_kind = %s, updated_at = %s
            WHERE guild_id = %s AND channel_id = %s
            """,
            (local_date_str, safe_time, kind, now, guild_id, channel_id),
        )

    async def upsert_daily_report_pagination_state(
        self,
        *,
        message_id: str,
        channel_id: str,
        guild_id: str,
        report_type: str,
        embeds_json: str,
        metadata_json: str,
        current_index: int,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO daily_report_pagination_state (
                message_id,
                channel_id,
                guild_id,
                report_type,
                embeds_json,
                metadata_json,
                current_index,
                updated_at,
                created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(message_id) DO UPDATE SET
                channel_id = excluded.channel_id,
                guild_id = excluded.guild_id,
                report_type = excluded.report_type,
                embeds_json = excluded.embeds_json,
                metadata_json = excluded.metadata_json,
                current_index = excluded.current_index,
                updated_at = excluded.updated_at
            """,
            (message_id, channel_id, guild_id, report_type, embeds_json, metadata_json, int(current_index), now, now),
        )

    async def get_daily_report_pagination_state(self, *, message_id: str) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT message_id, channel_id, guild_id, report_type, embeds_json, metadata_json, current_index
            FROM daily_report_pagination_state
            WHERE message_id = %s
            """,
            (message_id,),
        )

    async def update_daily_report_pagination_current_index(self, *, message_id: str, current_index: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            "UPDATE daily_report_pagination_state SET current_index = %s, updated_at = %s WHERE message_id = %s",
            (int(current_index), now, message_id),
        )

    async def create_channel_summary_schedule(
        self,
        *,
        guild_id: str,
        channel_id: str,
        schedule_type: str,
        embed_section: str | None,
        start_ts: str | None,
        end_ts: str | None,
        publish_at: str,
        repeat_every_value: int | None,
        repeat_every_unit: str | None,
        created_by: str,
    ) -> int:
        now = datetime.now(timezone.utc).isoformat()
        cur = await self.fetchone(
            """
            INSERT INTO channel_summary_schedule (
                guild_id, channel_id, type, embed_section, start_ts, end_ts, publish_at,
                repeat_every_value, repeat_every_unit, created_by, status,
                last_run_at, next_run_at, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', NULL, %s, %s, %s)
                RETURNING id
            """,
            (
                guild_id,
                channel_id,
                schedule_type,
                embed_section,
                start_ts,
                end_ts,
                publish_at,
                repeat_every_value,
                repeat_every_unit,
                created_by,
                publish_at,
                now,
                now,
            ),
        )
        return int(cur["id"])

    async def list_due_channel_summary_schedules(self, guild_id: str, now_iso: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT * FROM channel_summary_schedule
            WHERE guild_id = %s AND status = 'active' AND COALESCE(next_run_at, publish_at) <= %s
            ORDER BY COALESCE(next_run_at, publish_at) ASC NULLS FIRST
            """,
            (guild_id, now_iso),
        )

    async def mark_channel_summary_schedule_sent(self, schedule_id: int) -> None:
        row = await self.fetchone(
            "SELECT publish_at, next_run_at, repeat_every_value, repeat_every_unit FROM channel_summary_schedule WHERE id = %s",
            (schedule_id,),
        )
        if row is None:
            return
        now = datetime.now(timezone.utc)
        next_publish_at: str | None = None
        rep_val = row["repeat_every_value"]
        rep_unit = str(row["repeat_every_unit"] or "").strip().lower()
        if rep_val:
            next_run = calculate_next_summary_schedule_run_utc(
                base_iso=str(row["next_run_at"] or row["publish_at"] or ""),
                repeat_every_value=int(rep_val),
                repeat_every_unit=rep_unit,
            )
            if next_run is not None:
                next_publish_at = next_run.isoformat()
        if next_publish_at:
            await self.execute(
                "UPDATE channel_summary_schedule SET last_run_at = %s, last_sent_at = %s, next_run_at = %s, updated_at = %s WHERE id = %s",
                (now.isoformat(), now.isoformat(), next_publish_at, now.isoformat(), schedule_id),
            )
        else:
            await self.execute(
                "UPDATE channel_summary_schedule SET status = 'completed', last_run_at = %s, last_sent_at = %s, next_run_at = NULL, updated_at = %s WHERE id = %s",
                (now.isoformat(), now.isoformat(), now.isoformat(), schedule_id),
            )

    async def set_channel_summary_auto_enabled(self, guild_id: str, channel_id: str, enabled: bool) -> None:
        await self.set_setting(f"channel_summary.auto.{guild_id}.{channel_id}", "1" if enabled else "0")

    async def get_channel_summary_auto_enabled(self, guild_id: str, channel_id: str) -> bool:
        raw = await self.get_setting(f"channel_summary.auto.{guild_id}.{channel_id}")
        return str(raw or "0").strip() == "1"

    async def list_channel_summary_schedules(self, guild_id: str, channel_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT id, type, embed_section, start_ts, end_ts, publish_at, repeat_every_value, repeat_every_unit, status, last_run_at, next_run_at
            FROM channel_summary_schedule
            WHERE guild_id = %s AND channel_id = %s
            ORDER BY COALESCE(next_run_at, publish_at) ASC NULLS FIRST
            """,
            (guild_id, channel_id),
        )

    async def get_channel_summary_schedule(self, *, schedule_id: int, guild_id: str, channel_id: str) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT id, guild_id, channel_id, type, embed_section, start_ts, end_ts, publish_at,
                   repeat_every_value, repeat_every_unit, status, last_run_at, next_run_at
            FROM channel_summary_schedule
            WHERE id = %s AND guild_id = %s AND channel_id = %s
            """,
            (schedule_id, guild_id, channel_id),
        )

    async def update_channel_summary_schedule(
        self,
        *,
        schedule_id: int,
        guild_id: str,
        channel_id: str,
        publish_at: str | None,
        embed_section: str | None,
        repeat_every_value: int | None,
        repeat_every_unit: str | None,
        status: str | None,
    ) -> bool:
        row = await self.fetchone(
            "SELECT id, status FROM channel_summary_schedule WHERE id = %s AND guild_id = %s AND channel_id = %s",
            (schedule_id, guild_id, channel_id),
        )
        if row is None:
            return False
        safe_status = str(status or row["status"] or "active").strip().lower()
        if safe_status not in {"active", "disabled", "completed"}:
            safe_status = "active"
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            UPDATE channel_summary_schedule
            SET publish_at = COALESCE(%s, publish_at),
                next_run_at = COALESCE(%s, next_run_at, publish_at),
                embed_section = %s,
                repeat_every_value = %s,
                repeat_every_unit = %s,
                status = %s,
                updated_at = %s
            WHERE id = %s AND guild_id = %s AND channel_id = %s
            """,
            (
                publish_at,
                publish_at,
                embed_section,
                repeat_every_value,
                repeat_every_unit,
                safe_status,
                now,
                schedule_id,
                guild_id,
                channel_id,
            ),
        )
        return True

    async def delete_channel_summary_schedule(self, *, schedule_id: int, guild_id: str, channel_id: str) -> bool:
        cursor = await self.execute(
            "DELETE FROM channel_summary_schedule WHERE id = %s AND guild_id = %s AND channel_id = %s",
            (schedule_id, guild_id, channel_id),
        )
        return int(cursor or 0) > 0

    async def clear_channel_summary_schedules(self, *, guild_id: str, channel_id: str) -> int:
        cursor = await self.execute(
            "DELETE FROM channel_summary_schedule WHERE guild_id = %s AND channel_id = %s",
            (guild_id, channel_id),
        )
        return int(cursor or 0)

    async def create_server_summary_schedule(
        self,
        *,
        guild_id: str,
        schedule_type: str,
        start_ts: str | None,
        end_ts: str | None,
        publish_at: str,
        repeat_every_value: int | None,
        repeat_every_unit: str | None,
        created_by: str,
        enabled: bool = True,
    ) -> int:
        now = datetime.now(timezone.utc).isoformat()
        cur = await self.fetchone(
            """
            INSERT INTO server_summary_schedule (
                guild_id, schedule_type, start_ts, end_ts, publish_at,
                repeat_every_value, repeat_every_unit, enabled, created_by, status,
                last_run_at, next_run_at, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', NULL, %s, %s, %s)
                RETURNING id
            """,
            (
                guild_id,
                schedule_type,
                start_ts,
                end_ts,
                publish_at,
                repeat_every_value,
                repeat_every_unit,
                1 if enabled else 0,
                created_by,
                publish_at,
                now,
                now,
            ),
        )
        return int(cur["id"])

    async def list_due_server_summary_schedules(self, guild_id: str, now_iso: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT * FROM server_summary_schedule
            WHERE guild_id = %s AND enabled = 1 AND status = 'active' AND COALESCE(next_run_at, publish_at) <= %s
            ORDER BY COALESCE(next_run_at, publish_at) ASC NULLS FIRST
            """,
            (guild_id, now_iso),
        )

    async def mark_server_summary_schedule_sent(self, schedule_id: int) -> None:
        row = await self.fetchone(
            "SELECT publish_at, next_run_at, repeat_every_value, repeat_every_unit FROM server_summary_schedule WHERE id = %s",
            (schedule_id,),
        )
        if row is None:
            return
        now = datetime.now(timezone.utc)
        next_publish_at: str | None = None
        rep_val = row["repeat_every_value"]
        rep_unit = str(row["repeat_every_unit"] or "").strip().lower()
        if rep_val:
            next_run = calculate_next_summary_schedule_run_utc(
                base_iso=str(row["next_run_at"] or row["publish_at"] or ""),
                repeat_every_value=int(rep_val),
                repeat_every_unit=rep_unit,
            )
            if next_run is not None:
                next_publish_at = next_run.isoformat()
        if next_publish_at:
            await self.execute(
                "UPDATE server_summary_schedule SET last_run_at = %s, last_sent_at = %s, next_run_at = %s, updated_at = %s WHERE id = %s",
                (now.isoformat(), now.isoformat(), next_publish_at, now.isoformat(), schedule_id),
            )
        else:
            await self.execute(
                "UPDATE server_summary_schedule SET status = 'completed', last_run_at = %s, last_sent_at = %s, next_run_at = NULL, updated_at = %s WHERE id = %s",
                (now.isoformat(), now.isoformat(), now.isoformat(), schedule_id),
            )

    async def list_server_summary_schedules(self, guild_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT id, schedule_type, start_ts, end_ts, publish_at, repeat_every_value, repeat_every_unit, enabled, status, last_run_at, next_run_at
            FROM server_summary_schedule
            WHERE guild_id = %s
            ORDER BY COALESCE(next_run_at, publish_at) ASC NULLS FIRST
            """,
            (guild_id,),
        )

    async def get_server_summary_schedule(self, *, schedule_id: int, guild_id: str) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT id, guild_id, schedule_type, start_ts, end_ts, publish_at,
                   repeat_every_value, repeat_every_unit, enabled, status, last_run_at, next_run_at
            FROM server_summary_schedule
            WHERE id = %s AND guild_id = %s
            """,
            (schedule_id, guild_id),
        )

    async def update_server_summary_schedule(
        self,
        *,
        schedule_id: int,
        guild_id: str,
        publish_at: str | None,
        repeat_every_value: int | None,
        repeat_every_unit: str | None,
        enabled: bool | None = None,
        status: str | None = None,
    ) -> bool:
        row = await self.fetchone(
            "SELECT id, enabled, status FROM server_summary_schedule WHERE id = %s AND guild_id = %s",
            (schedule_id, guild_id),
        )
        if row is None:
            return False
        safe_status = str(status or row["status"] or "active").strip().lower()
        if safe_status not in {"active", "disabled", "completed"}:
            safe_status = "active"
        enabled_value = int(enabled) if enabled is not None else int(row["enabled"] or 0)
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            UPDATE server_summary_schedule
            SET publish_at = COALESCE(%s, publish_at),
                next_run_at = COALESCE(%s, next_run_at, publish_at),
                repeat_every_value = %s,
                repeat_every_unit = %s,
                enabled = %s,
                status = %s,
                updated_at = %s
            WHERE id = %s AND guild_id = %s
            """,
            (
                publish_at,
                publish_at,
                repeat_every_value,
                repeat_every_unit,
                enabled_value,
                safe_status,
                now,
                schedule_id,
                guild_id,
            ),
        )
        return True

    async def delete_server_summary_schedule(self, *, schedule_id: int, guild_id: str) -> bool:
        cursor = await self.execute(
            "DELETE FROM server_summary_schedule WHERE id = %s AND guild_id = %s",
            (schedule_id, guild_id),
        )
        return int(cursor or 0) > 0

    async def clear_server_summary_schedules(self, *, guild_id: str) -> int:
        cursor = await self.execute(
            "DELETE FROM server_summary_schedule WHERE guild_id = %s",
            (guild_id,),
        )
        return int(cursor or 0)

    async def set_server_summary_auto_enabled(self, guild_id: str, enabled: bool) -> None:
        await self.set_setting(f"server_summary.auto.{guild_id}", "1" if enabled else "0")

    async def get_server_summary_auto_enabled(self, guild_id: str) -> bool:
        raw = await self.get_setting(f"server_summary.auto.{guild_id}")
        return str(raw or "0").strip() == "1"

    async def set_server_summary_target_channel(self, guild_id: str, channel_id: str) -> None:
        await self.set_setting(f"server_summary.target_channel.{guild_id}", channel_id)

    async def get_server_summary_target_channel(self, guild_id: str) -> str | None:
        raw = await self.get_setting(f"server_summary.target_channel.{guild_id}")
        value = str(raw or "").strip()
        return value or None

    async def create_message_campaign(
        self,
        *,
        guild_id: str,
        channel_id: str,
        campaign_type: str,
        name: Optional[str],
        text: Optional[str],
        text_green: Optional[str],
        text_yellow: Optional[str],
        text_red: Optional[str],
        text_black: Optional[str],
        enabled: bool,
        start_time_local: str,
        interval_minutes: int,
        jitter_seconds: int,
        only_if_idle_minutes: int,
        mood_mode: str,
        next_run_at: str,
        created_by: Optional[str],
        embed_title: Optional[str] = None,
        embed_color: Optional[str] = None,
    ) -> int:
        now = datetime.now(timezone.utc).isoformat()
        cursor = await self.fetchone(
            """
            INSERT INTO message_campaigns (
                guild_id, channel_id, type, name, text, text_green, text_yellow, text_red, text_black, enabled, start_time_local, interval_minutes,
                jitter_seconds, only_if_idle_minutes, mood_mode, last_sent_at, next_run_at, created_by,
                created_at, updated_at, deleted_at, embed_title, embed_color
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, %s, %s, %s, NULL, %s, %s)
                RETURNING id
            """,
            (
                guild_id,
                channel_id,
                campaign_type,
                name,
                text,
                text_green,
                text_yellow,
                text_red,
                text_black,
                1 if enabled else 0,
                start_time_local,
                interval_minutes,
                jitter_seconds,
                only_if_idle_minutes,
                mood_mode,
                next_run_at,
                created_by,
                now,
                now,
                embed_title,
                embed_color,
            ),
        )
        return int(cursor["id"])

    async def list_message_campaigns(self, guild_id: str, *, include_disabled: bool = True) -> list[dict[str, Any]]:
        conditions = ["guild_id = %s", "deleted_at IS NULL"]
        params: list[Any] = [guild_id]
        if not include_disabled:
            conditions.append("enabled = 1")
        query = f"SELECT * FROM message_campaigns WHERE {' AND '.join(conditions)} ORDER BY id ASC NULLS FIRST"
        return await self.fetchall(query, tuple(params))

    async def get_message_campaign(self, guild_id: str, campaign_id: int) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT * FROM message_campaigns
            WHERE guild_id = %s AND id = %s AND deleted_at IS NULL
            """,
            (guild_id, campaign_id),
        )

    async def update_message_campaign(
        self,
        guild_id: str,
        campaign_id: int,
        *,
        name: Optional[str] = None,
        channel_id: Optional[str] = None,
        text: Optional[str] = None,
        text_green: Optional[str] = None,
        text_yellow: Optional[str] = None,
        text_red: Optional[str] = None,
        text_black: Optional[str] = None,
        start_time_local: Optional[str] = None,
        interval_minutes: Optional[int] = None,
        jitter_seconds: Optional[int] = None,
        only_if_idle_minutes: Optional[int] = None,
        mood_mode: Optional[str] = None,
        next_run_at: Optional[str] = None,
        embed_title: Optional[str] = None,
        embed_color: Optional[str] = None,
        set_name: bool = False,
        set_channel_id: bool = False,
        set_text: bool = False,
        set_text_green: bool = False,
        set_text_yellow: bool = False,
        set_text_red: bool = False,
        set_text_black: bool = False,
        set_start_time_local: bool = False,
        set_interval_minutes: bool = False,
        set_jitter_seconds: bool = False,
        set_only_if_idle_minutes: bool = False,
        set_mood_mode: bool = False,
        set_next_run_at: bool = False,
        set_embed_title: bool = False,
        set_embed_color: bool = False,
    ) -> bool:
        updates: list[str] = []
        params: list[Any] = []

        def _push(column: str, value: Any, enabled: bool) -> None:
            if enabled:
                updates.append(f"{column} = %s")
                params.append(value)

        _push("name", name, set_name)
        _push("channel_id", channel_id, set_channel_id)
        _push("text", text, set_text)
        _push("text_green", text_green, set_text_green)
        _push("text_yellow", text_yellow, set_text_yellow)
        _push("text_red", text_red, set_text_red)
        _push("text_black", text_black, set_text_black)
        _push("start_time_local", start_time_local, set_start_time_local)
        _push("interval_minutes", interval_minutes, set_interval_minutes)
        _push("jitter_seconds", jitter_seconds, set_jitter_seconds)
        _push("only_if_idle_minutes", only_if_idle_minutes, set_only_if_idle_minutes)
        _push("mood_mode", mood_mode, set_mood_mode)
        _push("next_run_at", next_run_at, set_next_run_at)
        _push("embed_title", embed_title, set_embed_title)
        _push("embed_color", embed_color, set_embed_color)

        if not updates:
            return False

        now = datetime.now(timezone.utc).isoformat()
        updates.append("updated_at = %s")
        params.append(now)
        params.extend([guild_id, campaign_id])
        await self.execute(
            f"""
            UPDATE message_campaigns
            SET {", ".join(updates)}
            WHERE guild_id = %s AND id = %s AND deleted_at IS NULL
            """,
            tuple(params),
        )
        return True

    async def set_message_campaign_enabled(self, guild_id: str, campaign_id: int, enabled: bool) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            UPDATE message_campaigns
            SET enabled = %s, updated_at = %s
            WHERE guild_id = %s AND id = %s AND deleted_at IS NULL
            """,
            (1 if enabled else 0, now, guild_id, campaign_id),
        )

    async def soft_delete_message_campaign(self, guild_id: str, campaign_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            UPDATE message_campaigns
            SET enabled = 0, deleted_at = %s, updated_at = %s
            WHERE guild_id = %s AND id = %s
            """,
            (now, now, guild_id, campaign_id),
        )

    async def update_campaign_next_run(self, guild_id: str, campaign_id: int, next_run_at: str, last_sent_at: Optional[str]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            UPDATE message_campaigns
            SET next_run_at = %s, last_sent_at = %s, updated_at = %s
            WHERE guild_id = %s AND id = %s AND deleted_at IS NULL
            """,
            (next_run_at, last_sent_at, now, guild_id, campaign_id),
        )

    async def due_message_campaigns(self, now_iso: str) -> list[dict[str, object]]:
        rows = await self.fetchall(
            """
            SELECT *
            FROM message_campaigns
            WHERE enabled = 1 AND deleted_at IS NULL AND next_run_at <= %s
            ORDER BY next_run_at ASC NULLS FIRST
            """,
            (now_iso,),
        )
        return [dict(row) for row in rows]

    async def get_channel_last_activity(self, guild_id: str, channel_id: str) -> Optional[str]:
        row = await self.fetchone(
            """
            SELECT last_message_at
            FROM channel_activity
            WHERE guild_id = %s AND channel_id = %s
            """,
            (guild_id, channel_id),
        )
        return row["last_message_at"] if row else None

    async def upsert_channel_activity(self, guild_id: str, channel_id: str, last_message_at: str) -> None:
        await self.execute(
            """
            INSERT INTO channel_activity (guild_id, channel_id, last_message_at)
            VALUES (%s, %s, %s)
            ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                last_message_at = excluded.last_message_at
            """,
            (guild_id, channel_id, last_message_at),
        )

    async def insert_send_log(
        self,
        *,
        campaign_id: int,
        guild_id: str,
        channel_id: str,
        sent_at: str,
        status: str,
        reason: Optional[str],
        error: Optional[str],
    ) -> None:
        await self.execute(
            """
            INSERT INTO message_send_log (
                campaign_id, guild_id, channel_id, sent_at, status, reason, error
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (campaign_id, guild_id, channel_id, sent_at, status, reason, error),
        )

    async def count_message_send_log_since(self, guild_id: str, channel_id: str, since_iso: str) -> int:
        row = await self.fetchone(
            """
            SELECT COUNT(*) AS count
            FROM message_send_log
            WHERE guild_id = %s AND channel_id = %s AND status = 'sent' AND sent_at >= %s
            """,
            (guild_id, channel_id, since_iso),
        )
        return int(row["count"]) if row else 0

    async def count_sent_today(self, guild_id: str, channel_id: str, day_yyyymmdd: str) -> int:
        tz = ZoneInfo("Europe/Rome")
        day = datetime.fromisoformat(day_yyyymmdd).date()
        start_local = datetime.combine(day, time.min, tzinfo=tz)
        end_local = start_local + timedelta(days=1)
        start_utc = start_local.astimezone(timezone.utc).isoformat()
        end_utc = end_local.astimezone(timezone.utc).isoformat()
        row = await self.fetchone(
            """
            SELECT COUNT(*) AS count
            FROM message_send_log
            WHERE guild_id = %s AND channel_id = %s AND status = 'sent' AND sent_at >= %s AND sent_at < %s
            """,
            (guild_id, channel_id, start_utc, end_utc),
        )
        return int(row["count"]) if row else 0

    async def get_rotation_state(self, guild_id: str) -> Optional[int]:
        row = await self.fetchone(
            "SELECT last_campaign_id FROM message_rotation_state WHERE guild_id = %s",
            (guild_id,),
        )
        if row is None:
            return None
        return row["last_campaign_id"]

    async def set_rotation_state(self, guild_id: str, last_campaign_id: Optional[int]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO message_rotation_state (guild_id, last_campaign_id, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT(guild_id) DO UPDATE SET
                last_campaign_id = excluded.last_campaign_id,
                updated_at = excluded.updated_at
            """,
            (guild_id, last_campaign_id, now),
        )

    async def create_campaign_content_config(
        self,
        *,
        guild_id: str,
        channel_id: str,
        service_type: str,
        enabled: bool,
        time_local: str,
        interval_minutes: int,
        embed_title: Optional[str],
        embed_color: Optional[str],
        sources_json: str,
        categories_json: Optional[str],
        extras_json: Optional[str],
        next_run_at: str,
    ) -> int:
        now = datetime.now(timezone.utc).isoformat()
        cursor = await self.fetchone(
            """
            INSERT INTO campaign_content_configs (
                guild_id, channel_id, service_type, enabled, time_local, interval_minutes,
                embed_title, embed_color, sources_json, categories_json, extras_json,
                last_sent_at, next_run_at, created_at, updated_at, deleted_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, %s, %s, NULL)
                RETURNING id
            """,
            (
                guild_id,
                channel_id,
                service_type,
                1 if enabled else 0,
                time_local,
                interval_minutes,
                embed_title,
                embed_color,
                sources_json,
                categories_json,
                extras_json,
                next_run_at,
                now,
                now,
            ),
        )
        return int(cursor["id"])

    async def list_campaign_content_configs(self, guild_id: str, *, include_disabled: bool = True) -> list[dict[str, Any]]:
        conditions = ["guild_id = %s", "deleted_at IS NULL"]
        params: list[Any] = [guild_id]
        if not include_disabled:
            conditions.append("enabled = 1")
        query = f"SELECT * FROM campaign_content_configs WHERE {' AND '.join(conditions)} ORDER BY id ASC NULLS FIRST"
        return await self.fetchall(query, tuple(params))

    async def get_campaign_content_config(self, guild_id: str, config_id: int) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT * FROM campaign_content_configs
            WHERE guild_id = %s AND id = %s AND deleted_at IS NULL
            """,
            (guild_id, config_id),
        )

    async def get_campaign_content_config_by_service(
        self,
        guild_id: str,
        channel_id: str,
        service_type: str,
    ) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT *
            FROM campaign_content_configs
            WHERE guild_id = %s AND channel_id = %s AND service_type = %s AND deleted_at IS NULL
            ORDER BY id DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id, channel_id, service_type),
        )

    async def list_campaign_content_configs_by_service(
        self,
        guild_id: str,
        *,
        service_type: str,
        channel_id: Optional[str] = None,
        include_disabled: bool = True,
    ) -> list[dict[str, Any]]:
        conditions = ["guild_id = %s", "service_type = %s", "deleted_at IS NULL"]
        params: list[Any] = [guild_id, service_type]
        if channel_id is not None:
            conditions.append("channel_id = %s")
            params.append(channel_id)
        if not include_disabled:
            conditions.append("enabled = 1")
        query = f"SELECT * FROM campaign_content_configs WHERE {' AND '.join(conditions)} ORDER BY id ASC NULLS FIRST"
        return await self.fetchall(query, tuple(params))

    async def update_campaign_content_config(
        self,
        guild_id: str,
        config_id: int,
        *,
        channel_id: Optional[str] = None,
        time_local: Optional[str] = None,
        interval_minutes: Optional[int] = None,
        embed_title: Optional[str] = None,
        embed_color: Optional[str] = None,
        sources_json: Optional[str] = None,
        categories_json: Optional[str] = None,
        extras_json: Optional[str] = None,
        next_run_at: Optional[str] = None,
        set_channel_id: bool = False,
        set_time_local: bool = False,
        set_interval_minutes: bool = False,
        set_embed_title: bool = False,
        set_embed_color: bool = False,
        set_sources_json: bool = False,
        set_categories_json: bool = False,
        set_extras_json: bool = False,
        set_next_run_at: bool = False,
    ) -> bool:
        updates: list[str] = []
        params: list[Any] = []

        def _push(column: str, value: Any, enabled: bool) -> None:
            if enabled:
                updates.append(f"{column} = %s")
                params.append(value)

        _push("channel_id", channel_id, set_channel_id)
        _push("time_local", time_local, set_time_local)
        _push("interval_minutes", interval_minutes, set_interval_minutes)
        _push("embed_title", embed_title, set_embed_title)
        _push("embed_color", embed_color, set_embed_color)
        _push("sources_json", sources_json, set_sources_json)
        _push("categories_json", categories_json, set_categories_json)
        _push("extras_json", extras_json, set_extras_json)
        _push("next_run_at", next_run_at, set_next_run_at)

        if not updates:
            return False

        now = datetime.now(timezone.utc).isoformat()
        updates.append("updated_at = %s")
        params.append(now)
        params.extend([guild_id, config_id])
        await self.execute(
            f"""
            UPDATE campaign_content_configs
            SET {", ".join(updates)}
            WHERE guild_id = %s AND id = %s AND deleted_at IS NULL
            """,
            tuple(params),
        )
        return True

    async def set_campaign_content_enabled(self, guild_id: str, config_id: int, enabled: bool) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            UPDATE campaign_content_configs
            SET enabled = %s, updated_at = %s
            WHERE guild_id = %s AND id = %s AND deleted_at IS NULL
            """,
            (1 if enabled else 0, now, guild_id, config_id),
        )

    async def soft_delete_campaign_content_config(self, guild_id: str, config_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            UPDATE campaign_content_configs
            SET enabled = 0, deleted_at = %s, updated_at = %s
            WHERE guild_id = %s AND id = %s
            """,
            (now, now, guild_id, config_id),
        )

    async def due_campaign_content_configs(self, now_iso: str) -> list[dict[str, object]]:
        rows = await self.fetchall(
            """
            SELECT *
            FROM campaign_content_configs
            WHERE enabled = 1 AND deleted_at IS NULL AND next_run_at <= %s
            ORDER BY next_run_at ASC NULLS FIRST
            """,
            (now_iso,),
        )
        return [dict(row) for row in rows]

    async def update_campaign_content_next_run(self, *, guild_id: str, config_id: int, next_run_at: str, last_sent_at: Optional[str]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            UPDATE campaign_content_configs
            SET next_run_at = %s, last_sent_at = %s, updated_at = %s
            WHERE guild_id = %s AND id = %s AND deleted_at IS NULL
            """,
            (next_run_at, last_sent_at, now, guild_id, config_id),
        )

    async def list_campaign_content_recurring_schedule_runs(
        self,
        *,
        guild_id: str,
        channel_id: str,
        service_type: str,
        after_iso: str,
    ) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT id, next_run_at, interval_minutes
            FROM campaign_content_configs
            WHERE guild_id = %s
              AND channel_id = %s
              AND service_type = %s
              AND enabled = 1
              AND deleted_at IS NULL
              AND interval_minutes > 0
            ORDER BY id ASC NULLS FIRST
            """,
            (guild_id, channel_id, service_type),
        )
        try:
            after_dt_raw = datetime.fromisoformat(str(after_iso).replace("Z", "+00:00"))
            after_dt = after_dt_raw if after_dt_raw.tzinfo else after_dt_raw.replace(tzinfo=timezone.utc)
        except ValueError:
            after_dt = datetime.now(timezone.utc)
        scheduled: list[dict[str, Any]] = []
        for row in rows:
            next_run_at = str(row["next_run_at"] or "").strip()
            if not next_run_at:
                continue
            interval_minutes = int(row["interval_minutes"] or 0)
            if interval_minutes <= 0:
                continue
            try:
                next_run_raw = datetime.fromisoformat(next_run_at.replace("Z", "+00:00"))
            except ValueError:
                continue
            next_run = next_run_raw if next_run_raw.tzinfo else next_run_raw.replace(tzinfo=timezone.utc)
            effective = next_run
            while effective <= after_dt:
                effective = effective + timedelta(minutes=interval_minutes)
            if effective <= after_dt:
                continue
            scheduled.append(
                {
                    "id": int(row["id"]),
                    "next_run_at": next_run.isoformat(),
                    "next_effective_run_at": effective.isoformat(),
                    "interval_minutes": interval_minutes,
                }
            )
        scheduled.sort(key=lambda item: str(item["next_effective_run_at"]))
        return scheduled

    async def fetch_last_message_ts_by_user_guild(self, guild_id: str) -> dict[int, str]:
        rows = await self.fetchall(
            """
            SELECT author_id, MAX(ts) AS last_ts
            FROM messages
            WHERE guild_id = %s AND COALESCE(is_deleted, 0) = 0
            GROUP BY author_id
            """,
            (guild_id,),
        )
        result: dict[int, str] = {}
        for row in rows:
            aid = row["author_id"]
            ts = row["last_ts"]
            if not aid or not ts:
                continue
            try:
                result[int(str(aid))] = str(ts)
            except Exception:
                continue
        return result

    async def record_inactivity_history(self, rows: list[tuple[str, str, str, str, str]]) -> None:
        """Persist metadata, not content; insert-only and safe to replay.

        Use at most 100 records per SQL statement (500 bind parameters), so
        SQLite versions with the original 999-parameter limit also work.
        """
        for start in range(0, len(rows), 100):
            batch = rows[start:start + 100]
            placeholders = ",".join("(%s,%s,%s,%s,%s)" for _ in batch)
            await self.execute(
                "INSERT INTO inactivity_activity_history (message_id,guild_id,channel_id,author_id,ts) "
                f"VALUES {placeholders} ON CONFLICT(message_id) DO NOTHING",
                tuple(value for row in batch for value in row),
            )

    async def has_inactivity_activity_after(self, guild_id: str, user_id: str, since_ts: str) -> bool:
        row = await self.fetchone(
            "SELECT 1 FROM messages WHERE guild_id = %s AND author_id = %s AND ts >= %s "
            "AND COALESCE(is_deleted, 0) = 0 LIMIT 1",
            (guild_id, user_id, since_ts),
        )
        return row is not None

    async def fetch_inactivity_checkpoints(self, guild_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT channel_id, start_ts, end_ts FROM inactivity_activity_checkpoints WHERE guild_id = %s",
            (guild_id,),
        )

    async def save_inactivity_checkpoint(self, guild_id: str, channel_id: str, start_ts: str, end_ts: str) -> None:
        await self.execute(
            "INSERT INTO inactivity_activity_checkpoints (guild_id, channel_id, start_ts, end_ts) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT(guild_id, channel_id) DO UPDATE SET "
            "start_ts = excluded.start_ts, end_ts = excluded.end_ts",
            (guild_id, channel_id, start_ts, end_ts),
        )

    async def remove_inactivity_checkpoint(self, guild_id: str, channel_id: str) -> None:
        await self.execute(
            "DELETE FROM inactivity_activity_checkpoints WHERE guild_id = %s AND channel_id = %s",
            (guild_id, channel_id),
        )

    async def fetch_last_message_info_by_user_guild(self, guild_id: str) -> dict[int, dict[str, str]]:
        rows = await self.fetchall(
            """
            WITH live_latest AS (
                SELECT author_id, MAX(ts) AS last_ts FROM messages
                WHERE guild_id = %s AND COALESCE(is_deleted, 0) = 0
                GROUP BY author_id
            ), recovered_latest AS (
                SELECT r.author_id, MAX(r.ts) AS last_ts
                FROM inactivity_activity_history AS r
                WHERE r.guild_id = %s AND NOT EXISTS (
                    SELECT 1 FROM messages AS m WHERE m.message_id = r.message_id
                )
                GROUP BY r.author_id
            ), candidates AS (
                SELECT m.author_id, m.ts AS last_ts, m.channel_id AS last_channel_id, m.message_id AS last_message_id
                FROM messages AS m JOIN live_latest AS l ON l.author_id = m.author_id AND l.last_ts = m.ts
                WHERE m.guild_id = %s AND COALESCE(m.is_deleted, 0) = 0
                UNION ALL
                SELECT r.author_id, r.ts, r.channel_id, r.message_id
                FROM inactivity_activity_history AS r JOIN recovered_latest AS l ON l.author_id = r.author_id AND l.last_ts = r.ts
                WHERE r.guild_id = %s AND NOT EXISTS (
                    SELECT 1 FROM messages AS m WHERE m.message_id = r.message_id
                )
            )
            SELECT author_id, last_ts, last_channel_id, last_message_id FROM candidates
            ORDER BY author_id ASC NULLS FIRST, last_ts DESC NULLS LAST, last_message_id DESC NULLS LAST
            """,
            (guild_id, guild_id, guild_id, guild_id),
        )
        result: dict[int, dict[str, str]] = {}
        for row in rows:
            aid = row["author_id"]
            if not aid:
                continue
            try:
                author_id = int(str(aid))
            except Exception:
                continue
            if author_id in result:
                continue
            ts = row["last_ts"]
            channel_id = row["last_channel_id"]
            message_id = row["last_message_id"]
            if not ts or not channel_id or not message_id:
                continue
            result[author_id] = {
                "ts": str(ts),
                "channel_id": str(channel_id),
                "message_id": str(message_id),
            }
        return result

    async def fetch_message_counts_by_user_since(self, guild_id: str, since_ts: str) -> dict[int, int]:
        rows = await self.fetchall(
            """
            WITH counts AS (
                SELECT author_id, COUNT(*) AS cnt FROM messages
                WHERE guild_id = %s AND ts >= %s AND COALESCE(is_deleted, 0) = 0
                GROUP BY author_id
                UNION ALL
                SELECT r.author_id, COUNT(*) FROM inactivity_activity_history AS r
                WHERE r.guild_id = %s AND r.ts >= %s AND NOT EXISTS (
                    SELECT 1 FROM messages AS m WHERE m.message_id = r.message_id
                )
                GROUP BY r.author_id
            )
            SELECT author_id, SUM(cnt) AS cnt FROM counts GROUP BY author_id
            """,
            (guild_id, since_ts, guild_id, since_ts),
        )
        result: dict[int, int] = {}
        for row in rows:
            aid = row["author_id"]
            cnt = row["cnt"]
            if not aid:
                continue
            try:
                result[int(str(aid))] = int(cnt)
            except Exception:
                continue
        return result

    async def upsert_aura_result(self, *, guild_id: str, user_id: str, channel_id: str | None, period_start: str, period_end: str, karma_percent: int, trend_delta: int, points_total: int, metrics_json: str, computed_at: str) -> None:
        await self.execute(
            """
            INSERT INTO aura_results (guild_id, user_id, channel_id, period_start, period_end, karma_percent, trend_delta, points_total, metrics_json, computed_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, user_id, channel_id, period_start, period_end) DO UPDATE SET
                karma_percent = excluded.karma_percent,
                trend_delta = excluded.trend_delta,
                points_total = excluded.points_total,
                metrics_json = excluded.metrics_json,
                computed_at = excluded.computed_at
            """,
            (guild_id, user_id, channel_id, period_start, period_end, karma_percent, trend_delta, points_total, metrics_json, computed_at),
        )

    async def fetch_latest_aura_result(self, guild_id: str, user_id: str, period_start: str, period_end: str, *, channel_id: str | None = None) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT * FROM aura_results
            WHERE guild_id = %s AND user_id = %s AND period_start = %s AND period_end = %s
              AND channel_id IS NOT DISTINCT FROM %s
            ORDER BY computed_at DESC NULLS LAST LIMIT 1
            """,
            (guild_id, user_id, period_start, period_end, channel_id),
        )

    async def fetch_latest_aura_result_covering_window(self, guild_id: str, user_id: str, period_start: str, period_end: str, *, channel_id: str | None = None) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT * FROM aura_results
            WHERE guild_id = %s AND user_id = %s AND period_start <= %s AND period_end >= %s
              AND channel_id IS NOT DISTINCT FROM %s
            ORDER BY computed_at DESC NULLS LAST LIMIT 1
            """,
            (guild_id, user_id, period_start, period_end, channel_id),
        )

    async def increment_usage(self, guild_id: str, user_id: str, command: str, window_date: str, ts: str) -> int:
        row = await self.fetchone(
            """INSERT INTO usage_counters (guild_id,user_id,command,window_date,used_count,last_used_ts)
               VALUES (%s,%s,%s,%s,1,%s)
               ON CONFLICT(guild_id,user_id,command,window_date) DO UPDATE SET
                   used_count = COALESCE(usage_counters.used_count,0) + 1,
                   last_used_ts = excluded.last_used_ts
               RETURNING used_count""",
            (guild_id,user_id,command,window_date,ts),
        )
        return int(row['used_count'])

    async def increment_phrase_user_stats(self, phrase_id: int, user_id: str, ts: str, message_id: str) -> int:
        row = await self.fetchone(
            """INSERT INTO trigger_phrase_user_stats (phrase_id,user_id,count,last_seen_ts,last_seen_message_id)
               VALUES (%s,%s,1,%s,%s)
               ON CONFLICT(phrase_id,user_id) DO UPDATE SET
                   count = trigger_phrase_user_stats.count + 1,
                   last_seen_ts = excluded.last_seen_ts,
                   last_seen_message_id = excluded.last_seen_message_id
               RETURNING count""",
            (phrase_id,user_id,ts,message_id),
        )
        return int(row['count'])

    async def increment_barcello_daily_color(self, guild_id: str, channel_id: str, day_date: str, color: str, ts: str) -> tuple[int,bool]:
        # Two statements in one transaction. The unique key arbitrates concurrent
        # inserts; the UPDATE increments the locked current row, not a stale read.
        async with self.transaction() as tx:
            row = await tx.fetchone(
                """INSERT INTO trigger_barcello_daily_state_stats
                   (guild_id,channel_id,day_date,color,count,first_seen_ts,last_seen_ts)
                   VALUES (%s,%s,%s,%s,1,%s,%s)
                   ON CONFLICT(guild_id,channel_id,day_date,color) DO NOTHING RETURNING count""",
                (guild_id,channel_id,day_date,color,ts,ts),
            )
            if row is not None:
                return int(row['count']), True
            row = await tx.fetchone(
                """UPDATE trigger_barcello_daily_state_stats SET count = count + 1,last_seen_ts = %s
                   WHERE guild_id = %s AND channel_id = %s AND day_date = %s AND color = %s RETURNING count""",
                (ts,guild_id,channel_id,day_date,color),
            )
            if row is None:
                raise RuntimeError('Barcello counter disappeared during transaction')
            return int(row['count']), False

    async def mark_message_deleted(self, message_id: str) -> None:
        async with self.transaction() as tx:
            await tx.execute('UPDATE messages SET is_deleted = 1 WHERE message_id = %s', (message_id,))
            await tx.execute('DELETE FROM inactivity_activity_history WHERE message_id = %s', (message_id,))

    async def prune_inactivity_history(self, guild_id: str, cutoff_ts: str) -> None:
        async with self.transaction() as tx:
            await tx.execute('UPDATE inactivity_activity_checkpoints SET start_ts = %s WHERE guild_id = %s AND start_ts < %s', (cutoff_ts,guild_id,cutoff_ts))
            await tx.execute('DELETE FROM inactivity_activity_history WHERE guild_id = %s AND ts < %s', (guild_id,cutoff_ts))

    async def prune_messages(self, cutoff_ts: str) -> int:
        # ctid is used ONLY within one statement, never as a persisted identifier.
        # Unlike a message_id subquery it includes legacy rows with NULL keys.
        total = 0
        while True:
            deleted = await self.execute(
                'DELETE FROM messages WHERE ctid IN (SELECT ctid FROM messages WHERE ts < %s LIMIT 1000)',
                (cutoff_ts,),
            )
            total += deleted
            if deleted < 1000:
                return total

    async def publication_candidates(self, table: str, cutoff_iso: str) -> list[dict[str, Any]]:
        """Find missed slots using real timestamp comparisons, not SQLite julianday.

        Only fixed internal table/column names may be interpolated. Malformed
        historical timestamps fail closed and must be audited before cutover.
        """
        from app.services.scheduled_publications import TABLES
        active, due, _ = TABLES[table]
        return await self.fetchall(
            f'SELECT * FROM {table} WHERE {active} AND CAST({due} AS timestamptz) <= CAST(%s AS timestamptz)',
            (cutoff_iso,),
        )

    async def compare_and_swap_publication(self, table: str, row: dict[str, Any], following_iso: str | None, now_iso: str) -> bool:
        """Reserve a slot atomically, before AI or Discord side effects."""
        from app.services.scheduled_publications import TABLES
        active, due_expr, summary = TABLES[table]
        due = row.get('next_run_at') or row.get('publish_at')
        if due is None:
            raise ValueError('publication slot has no due date')
        if summary:
            sets = 'next_run_at = %s, status = %s'
            values = (following_iso, 'active' if following_iso else 'completed')
        else:
            sets = 'next_run_at = %s, enabled = %s'
            values = (following_iso or due, int(following_iso is not None))
        return await self.execute(
            f'UPDATE {table} SET {sets}, updated_at = %s WHERE id = %s AND {active} AND {due_expr} = %s AND updated_at = %s',
            (*values,now_iso,int(row['id']),due,row['updated_at']),
        ) == 1

    # Native repository stage 2: remaining domain methods.

    def _serialize_allowed_role_ids(self, allowed_role_ids: list[str] | list[int] | None) -> str | None:
        if not allowed_role_ids:
            return None
        normalized: list[str] = []
        for role_id in allowed_role_ids:
            candidate = str(role_id).strip()
            if not candidate:
                continue
            normalized.append(candidate)
        if not normalized:
            return None
        deduped = list(dict.fromkeys(normalized))
        return json.dumps(deduped, ensure_ascii=False)

    def _parse_allowed_role_ids(self, raw: Any) -> list[str]:
        if raw is None:
            return []
        text = str(raw).strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        values: list[str] = []
        if isinstance(parsed, list):
            for item in parsed:
                candidate = str(item).strip()
                if candidate:
                    values.append(candidate)
        else:
            for item in text.split(","):
                candidate = item.strip()
                if candidate:
                    values.append(candidate)
        return list(dict.fromkeys(values))

    def _normalize_trigger_phrase_row(self, row: dict[str, Any]) -> dict[str, Any]:
        data = dict(row)
        data["allowed_role_ids"] = self._parse_allowed_role_ids(data.get("allowed_role_ids"))
        cooldown = data.get("cooldown_seconds")
        data["cooldown_seconds"] = int(cooldown) if cooldown is not None else None
        return data

    def _normalize_member_flow_event_row(self, row: dict[str, Any]) -> dict[str, Any]:
        data = dict(row)
        try:
            metadata = json.loads(str(data.get("metadata_json") or "{}"))
        except json.JSONDecodeError:
            metadata = {}
        data["visible_in_greetings"] = bool(data.get("visible_in_greetings"))
        data["metadata"] = metadata if isinstance(metadata, dict) else {}
        return data

    async def upsert_aura_policy(self, guild_id: str, **fields: Any) -> None:
        now = datetime.now(timezone.utc).isoformat()
        base: dict[str, Any] = {
            "enabled": 0,
            "eligible_roles_json": [],
            "excluded_roles_json": [],
            "exclude_bots": 1,
            "days_account": 7,
            "min_messages": 20,
            "created_at": now,
            "updated_at": now,
        }
        normalized = dict(fields)
        for list_key in ("eligible_roles_json", "excluded_roles_json"):
            if list_key in normalized:
                value = normalized[list_key]
                if isinstance(value, list):
                    normalized[list_key] = [str(item) for item in value if str(item).strip()]
                elif isinstance(value, str):
                    try:
                        parsed = json.loads(value)
                        normalized[list_key] = [str(item) for item in parsed] if isinstance(parsed, list) else []
                    except json.JSONDecodeError:
                        normalized[list_key] = []
                else:
                    normalized[list_key] = []
        for bool_key in ("enabled", "exclude_bots"):
            if bool_key in normalized:
                normalized[bool_key] = 1 if bool(normalized[bool_key]) else 0
        for int_key in ("days_account", "min_messages"):
            if int_key in normalized:
                normalized[int_key] = max(0, int(normalized[int_key] or 0))

        base.update(normalized)
        base["updated_at"] = now
        values = (
            guild_id,
            int(base["enabled"]),
            json.dumps(list(base["eligible_roles_json"]), ensure_ascii=False),
            json.dumps(list(base["excluded_roles_json"]), ensure_ascii=False),
            int(base["exclude_bots"]),
            int(base["days_account"]),
            int(base["min_messages"]),
            str(base["created_at"]),
            str(base["updated_at"]),
        )
        allowed = ("enabled", "eligible_roles_json", "excluded_roles_json", "exclude_bots", "days_account", "min_messages", "updated_at")
        update_cols = ", ".join(f"{col}=excluded.{col}" for col in allowed if col in normalized or col == "updated_at")
        await self.execute(
            f"""
            INSERT INTO aura_policy (
                guild_id, enabled, eligible_roles_json, excluded_roles_json,
                exclude_bots, days_account, min_messages, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id) DO UPDATE SET {update_cols}
            """,
            values,
        )

    async def upsert_channel(self, channel_id: str, guild_id: str, name: str, enabled: int, channel_type: str, category_id: Optional[str], is_nsfw: int, slowmode_delay: int) -> None:
        await self.execute(
            """
            INSERT INTO channels (channel_id, guild_id, name, enabled, type, category_id, is_nsfw, slowmode_delay)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(channel_id) DO UPDATE SET
                name = excluded.name,
                enabled = excluded.enabled,
                type = excluded.type,
                category_id = excluded.category_id,
                is_nsfw = excluded.is_nsfw,
                slowmode_delay = excluded.slowmode_delay
            """,
            (channel_id, guild_id, name, int(enabled), channel_type, category_id, int(is_nsfw) if is_nsfw is not None else None, slowmode_delay),
        )

    async def set_channel_enabled(self, channel_id: str, enabled: int) -> None:
        await self.execute("UPDATE channels SET enabled = %s WHERE channel_id = %s", (int(enabled), channel_id))

    async def is_channel_enabled(self, channel_id: str) -> bool:
        row = await self.fetchone("SELECT enabled FROM channels WHERE channel_id = %s", (channel_id,))
        if row is None:
            return False
        return bool(row["enabled"])

    async def count_enabled_channels(self) -> int:
        row = await self.fetchone("SELECT COUNT(*) as count FROM channels WHERE enabled = 1")
        return int(row["count"]) if row else 0

    async def get_barcello_snapshot(
        self,
        guild_id: str,
        channel_id: str,
        window_minutes: int,
        window_end_ts: str,
    ) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT * FROM barcello_snapshots
            WHERE guild_id = %s AND channel_id = %s AND window_minutes = %s AND window_end_ts = %s
            """,
            (guild_id, channel_id, window_minutes, window_end_ts),
        )

    async def get_barcello_snapshot_before(
        self,
        guild_id: str,
        channel_id: str,
        window_minutes: int,
        window_end_ts: str,
    ) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT * FROM barcello_snapshots
            WHERE guild_id = %s AND channel_id = %s AND window_minutes = %s AND window_end_ts < %s
            ORDER BY window_end_ts DESC NULLS FIRST
            LIMIT 1
            """,
            (guild_id, channel_id, window_minutes, window_end_ts),
        )

    async def get_barcello_snapshots_before(
        self,
        guild_id: str,
        channel_id: str,
        window_minutes: int,
        window_end_ts: str,
        *,
        limit: int = 48,
    ) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT window_end_ts, score
            FROM barcello_snapshots
            WHERE guild_id = %s AND channel_id = %s AND window_minutes = %s AND window_end_ts < %s
            ORDER BY window_end_ts DESC NULLS FIRST
            LIMIT %s
            """,
            (guild_id, channel_id, window_minutes, window_end_ts, int(max(1, limit))),
        )

    async def put_barcello_snapshot(
        self,
        *,
        guild_id: str,
        channel_id: str,
        window_minutes: int,
        window_end_ts: str,
        score: int,
        reasons_json: str,
        metrics_json: str,
        computed_ts: str,
    ) -> None:
        await self.execute(
            """
            INSERT INTO barcello_snapshots (
                guild_id, channel_id, window_minutes, window_end_ts,
                score, reasons_json, metrics_json, computed_ts
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id, window_minutes, window_end_ts) DO UPDATE SET
                score = excluded.score,
                reasons_json = excluded.reasons_json,
                metrics_json = excluded.metrics_json,
                computed_ts = excluded.computed_ts
            """,
            (
                guild_id,
                channel_id,
                window_minutes,
                window_end_ts,
                score,
                reasons_json,
                metrics_json,
                computed_ts,
            ),
        )

    async def insert_barcello_feedback(
        self,
        *,
        created_at: str,
        channel_id: str,
        snapshot_id: str,
        rater_user_id: str,
        verdict: str,
        reason: Optional[str],
        delta_target: Optional[int],
        score_pred: int,
        profile: Optional[str],
    ) -> None:
        await self.execute(
            """
            INSERT INTO barcello_feedback (
                created_at, channel_id, snapshot_id, rater_user_id, verdict, reason, delta_target, score_pred, profile
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                created_at,
                channel_id,
                snapshot_id,
                rater_user_id,
                verdict,
                reason,
                delta_target,
                score_pred,
                profile,
            ),
        )

    async def put_barcello_window_analysis(
        self,
        *,
        guild_id: str,
        channel_id: str,
        window_end_ts: str,
        window_minutes: int,
        metrics_json: str,
        reasons_json: str,
    ) -> None:
        await self.execute(
            """
            INSERT INTO barcello_window_analysis (
                guild_id, channel_id, window_end_ts, window_minutes, metrics_json, reasons_json
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id, window_end_ts, window_minutes) DO UPDATE SET
                metrics_json = excluded.metrics_json,
                reasons_json = excluded.reasons_json
            """,
            (guild_id, channel_id, window_end_ts, window_minutes, metrics_json, reasons_json),
        )

    async def put_barcello_message_classifications(
        self,
        *,
        guild_id: str,
        channel_id: str,
        window_end_ts: str,
        items_json: str,
    ) -> None:
        await self.execute(
            """
            INSERT INTO barcello_message_classifications (
                guild_id, channel_id, window_end_ts, items_json
            )
            VALUES (%s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id, window_end_ts) DO UPDATE SET
                items_json = excluded.items_json
            """,
            (guild_id, channel_id, window_end_ts, items_json),
        )

    async def list_barcello_feedback(self, days: int = 30) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT *
            FROM barcello_feedback
            WHERE CAST(created_at AS timestamptz) >= CAST(%s AS timestamptz)
            ORDER BY created_at DESC NULLS LAST
            """,
            ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(),),
        )

    async def fetch_barcello_feedback(self, *, time_from: str, time_to: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT *
            FROM barcello_feedback
            WHERE created_at >= %s AND created_at <= %s
            ORDER BY created_at DESC NULLS LAST
            """,
            (time_from, time_to),
        )

    async def get_barcello_snapshot_by_end(
        self,
        *,
        channel_id: str,
        window_minutes: int,
        window_end_ts: str,
    ) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT * FROM barcello_snapshots
            WHERE channel_id = %s AND window_minutes = %s AND window_end_ts = %s
            """,
            (channel_id, window_minutes, window_end_ts),
        )

    async def fetch_messages_in_range_time_bucketed(
        self,
        *,
        channel_id: str,
        start_ts: str,
        end_ts: str,
        buckets: int,
        per_bucket_limit: int,
        include_bots: bool = True,
    ) -> list[dict[str, Any]]:
        start_dt = datetime.fromisoformat(start_ts.replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(end_ts.replace("Z", "+00:00"))
        if end_dt < start_dt:
            start_dt, end_dt = end_dt, start_dt
        total_seconds = max(0, int((end_dt - start_dt).total_seconds()))
        bucket_count = max(1, int(buckets or 1))
        bucket_size = max(1, total_seconds // bucket_count)
        per_bucket = max(1, int(per_bucket_limit or 1))

        base_query = """
            SELECT
                m.*, 
                COALESCE(gm.nickname, u.display_name, u.global_name, u.username, m.author_id) AS author_name
            FROM messages AS m
            LEFT JOIN users AS u ON u.user_id = m.author_id
            LEFT JOIN guild_memberships AS gm ON gm.guild_id = m.guild_id AND gm.user_id = m.author_id
            WHERE m.channel_id = %s AND m.ts >= %s AND m.ts <= %s AND COALESCE(m.is_deleted, 0) = 0
        """
        if not include_bots:
            base_query += " AND COALESCE(u.is_bot, 0) = 0"
        base_query += " ORDER BY m.ts ASC NULLS FIRST LIMIT %s"

        rows: list[dict[str, Any]] = []
        bucket_counts: list[int] = []
        for idx in range(bucket_count):
            bucket_start = start_dt + timedelta(seconds=idx * bucket_size)
            if idx == bucket_count - 1:
                bucket_end = end_dt
            else:
                bucket_end = bucket_start + timedelta(seconds=bucket_size - 1)
            if bucket_end < bucket_start:
                bucket_end = bucket_start
            bucket_rows = await self.fetchall(
                base_query,
                (channel_id, bucket_start.isoformat(), bucket_end.isoformat(), per_bucket),
            )
            bucket_counts.append(len(bucket_rows))
            rows.extend(bucket_rows)

        deduped: list[dict[str, Any]] = []
        seen_message_ids: set[str] = set()
        seen_fallback_keys: set[tuple[str, str, str]] = set()
        for row in rows:
            message_id = str(row["message_id"] or "").strip() if "message_id" in row.keys() else ""
            if message_id:
                if message_id in seen_message_ids:
                    continue
                seen_message_ids.add(message_id)
                deduped.append(row)
                continue
            author_id = str(row["author_id"] or "").strip() if "author_id" in row.keys() else ""
            ts_value = str(row["ts"] or "").strip() if "ts" in row.keys() else ""
            content_value = str(row["content"] or "")
            fallback_key = (author_id, ts_value, content_value)
            if fallback_key in seen_fallback_keys:
                continue
            seen_fallback_keys.add(fallback_key)
            deduped.append(row)

        deduped.sort(key=lambda row: str(row["ts"] or ""))
        logger.info(
            "messages bucketed fetch: channel_id=%s buckets=%s per_bucket_limit=%s include_bots=%s bucket_counts=%s total=%s deduped=%s",
            channel_id,
            bucket_count,
            per_bucket,
            include_bots,
            bucket_counts,
            len(rows),
            len(deduped),
        )
        return deduped

    async def search_channel_messages(
        self,
        channel_id: str,
        query_text: str,
        limit: int = 60,
        candidate_pool: int = 300,
        min_content_length: int = 0,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(60, int(limit or 60)))
        safe_pool = max(safe_limit, min(300, int(candidate_pool or 300)))
        keywords = [token for token in re.findall(r"\w+", query_text.lower()) if len(token) > 2][:12]
        phrase = query_text.strip().lower()

        params: list[Any] = [channel_id]
        where_parts = ["m.channel_id = %s", "COALESCE(m.is_deleted, 0) = 0", "COALESCE(u.is_bot, 0) = 0"]
        if min_content_length > 0:
            where_parts.append("LENGTH(TRIM(COALESCE(m.content, ''))) >= %s")
            params.append(int(min_content_length))
        if keywords:
            like_parts: list[str] = []
            for kw in keywords:
                like_parts.append("LOWER(m.content) LIKE %s")
                params.append(f"%{kw}%")
            where_parts.append("(" + " OR ".join(like_parts) + ")")

        sql = f"""
            SELECT
                m.message_id,
                m.guild_id,
                m.channel_id,
                m.author_id,
                m.ts AS created_at,
                m.content,
                COALESCE(gm.nickname, u.display_name, u.global_name, u.username, m.author_id) AS author_name
            FROM messages AS m
            LEFT JOIN users AS u ON u.user_id = m.author_id
            LEFT JOIN guild_memberships AS gm ON gm.guild_id = m.guild_id AND gm.user_id = m.author_id
            WHERE {' AND '.join(where_parts)}
            ORDER BY m.ts DESC NULLS LAST
            LIMIT %s
        """
        params.append(safe_pool)
        rows = await self.fetchall(sql, tuple(params))
        scored: list[dict[str, Any]] = []
        for row in rows:
            content = str(row["content"] or "")
            lower = content.lower()
            score = 0
            for kw in keywords:
                idx = lower.find(kw)
                if idx >= 0:
                    score += 1
                    if idx < 80:
                        score += 1
            if phrase and phrase in lower:
                score += 2
            if score <= 0 and keywords:
                continue
            scored.append(
                {
                    "message_id": str(row["message_id"] or ""),
                    "guild_id": str(row["guild_id"] or ""),
                    "channel_id": str(row["channel_id"] or ""),
                    "author_id": str(row["author_id"] or ""),
                    "author_name": str(row["author_name"] or row["author_id"] or ""),
                    "created_at": str(row["created_at"] or ""),
                    "content": content,
                    "score": score,
                }
            )
        scored.sort(key=lambda item: (int(item.get("score", 0)), str(item.get("created_at", ""))), reverse=True)
        return scored[:safe_limit]

    async def search_guild_messages(
        self,
        *,
        guild_id: str,
        query_text: str,
        limit: int = 60,
        candidate_pool: int = 300,
        min_content_length: int = 0,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(60, int(limit or 60)))
        safe_pool = max(safe_limit, min(300, int(candidate_pool or 300)))
        keywords = [token for token in re.findall(r"\w+", query_text.lower()) if len(token) > 2][:12]
        phrase = query_text.strip().lower()

        params: list[Any] = [guild_id]
        where_parts = ["m.guild_id = %s", "COALESCE(m.is_deleted, 0) = 0", "COALESCE(u.is_bot, 0) = 0"]
        if min_content_length > 0:
            where_parts.append("LENGTH(TRIM(COALESCE(m.content, ''))) >= %s")
            params.append(int(min_content_length))
        if keywords:
            like_parts: list[str] = []
            for kw in keywords:
                like_parts.append("LOWER(m.content) LIKE %s")
                params.append(f"%{kw}%")
            where_parts.append("(" + " OR ".join(like_parts) + ")")

        sql = f"""
            SELECT
                m.message_id,
                m.guild_id,
                m.channel_id,
                m.author_id,
                m.ts AS created_at,
                m.content,
                COALESCE(gm.nickname, u.display_name, u.global_name, u.username, m.author_id) AS author_name
            FROM messages AS m
            LEFT JOIN users AS u ON u.user_id = m.author_id
            LEFT JOIN guild_memberships AS gm ON gm.guild_id = m.guild_id AND gm.user_id = m.author_id
            WHERE {' AND '.join(where_parts)}
            ORDER BY m.ts DESC NULLS LAST
            LIMIT %s
        """
        params.append(safe_pool)
        rows = await self.fetchall(sql, tuple(params))
        scored: list[dict[str, Any]] = []
        for row in rows:
            content = str(row["content"] or "")
            lower = content.lower()
            score = 0
            for kw in keywords:
                idx = lower.find(kw)
                if idx >= 0:
                    score += 1
                    if idx < 80:
                        score += 1
            if phrase and phrase in lower:
                score += 2
            if score <= 0 and keywords:
                continue
            scored.append(
                {
                    "message_id": str(row["message_id"] or ""),
                    "guild_id": str(row["guild_id"] or ""),
                    "channel_id": str(row["channel_id"] or ""),
                    "author_id": str(row["author_id"] or ""),
                    "author_name": str(row["author_name"] or row["author_id"] or ""),
                    "created_at": str(row["created_at"] or ""),
                    "content": content,
                    "score": score,
                }
            )
        scored.sort(key=lambda item: (int(item.get("score", 0)), str(item.get("created_at", ""))), reverse=True)
        return scored[:safe_limit]

    async def fetch_qna_messages(
        self,
        *,
        guild_id: str,
        start_ts: str,
        end_ts: str,
        limit: int = 12,
        user_id: str | None = None,
        topic: str | None = None,
        candidate_pool_limit: int | None = None,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(50, int(limit or 12)))
        safe_pool = max(safe_limit, min(100, int(candidate_pool_limit or safe_limit)))
        params: list[Any] = [guild_id, start_ts, end_ts]
        where_parts = [
            "m.guild_id = %s",
            "m.ts >= %s",
            "m.ts <= %s",
            "COALESCE(m.is_deleted, 0) = 0",
            "COALESCE(u.is_bot, 0) = 0",
        ]
        if user_id:
            where_parts.append("m.author_id = %s")
            params.append(user_id)
        sql = f"""
            SELECT m.message_id, m.guild_id, m.channel_id, m.author_id,
                   COALESCE(gm.nickname, u.display_name, u.global_name, u.username, m.author_id) AS author_name,
                   m.ts, m.content
            FROM messages m
            LEFT JOIN users u ON u.user_id = m.author_id
            LEFT JOIN guild_memberships gm ON gm.guild_id = m.guild_id AND gm.user_id = m.author_id
            WHERE {' AND '.join(where_parts)}
            ORDER BY m.ts DESC NULLS LAST
            LIMIT %s
        """
        params.append(safe_pool)
        rows = await self.fetchall(sql, tuple(params))
        out: list[dict[str, Any]] = []
        topic_text = (topic or "").strip().lower()
        topic_tokens = [tok for tok in re.split(r"\W+", topic_text) if len(tok) >= 3]
        for row in rows:
            message_id = str(row["message_id"] or "")
            content = str(row["content"] or "")
            content_lower = content.lower()
            score = 0
            if topic_text:
                if topic_text in content_lower:
                    score += 4
                for token in topic_tokens:
                    hits = content_lower.count(token)
                    if hits:
                        score += min(3, hits)
                if score <= 0:
                    continue
            out.append(
                {
                    "message_id": message_id,
                    "guild_id": str(row["guild_id"] or ""),
                    "channel_id": str(row["channel_id"] or ""),
                    "author_id": str(row["author_id"] or ""),
                    "author_name": str(row["author_name"] or row["author_id"] or ""),
                    "ts": str(row["ts"] or ""),
                    "content": content,
                    "jump_url": f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{message_id}" if message_id else None,
                    "_topic_score": score,
                }
            )
        if topic_text:
            out.sort(key=lambda item: (int(item.get("_topic_score", 0)), str(item.get("ts", ""))), reverse=True)
        out = out[:safe_limit]
        for row in out:
            row.pop("_topic_score", None)
        return out

    async def fetch_qna_user_stats(self, *, guild_id: str, user_id: str, start_ts: str, end_ts: str) -> dict[str, int]:
        row = await self.fetchone(
            """
            SELECT COUNT(*) AS messages,
                   COUNT(DISTINCT channel_id) AS channels,
                   COUNT(DISTINCT substr(ts, 1, 10)) AS active_days
            FROM messages
            WHERE guild_id = %s AND author_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, user_id, start_ts, end_ts),
        )
        if not row:
            return {"messages": 0, "channels": 0, "active_days": 0}
        return {
            "messages": int(row["messages"] or 0),
            "channels": int(row["channels"] or 0),
            "active_days": int(row["active_days"] or 0),
        }

    async def fetch_qna_conversation_between_users(
        self,
        *,
        guild_id: str,
        user_a_id: str | None,
        question: str,
        start_ts: str,
        end_ts: str,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        if not user_a_id:
            return []
        mention_ids = re.findall(r"<@!?(\d+)>", question)
        user_b_id = next((uid for uid in mention_ids if uid != user_a_id), None)
        if not user_b_id:
            return []
        rows = await self.fetchall(
            """
            SELECT m.message_id, m.guild_id, m.channel_id, m.author_id,
                   COALESCE(gm.nickname, u.display_name, u.global_name, u.username, m.author_id) AS author_name,
                   m.ts, m.content
            FROM messages m
            LEFT JOIN users u ON u.user_id = m.author_id
            LEFT JOIN guild_memberships gm ON gm.guild_id = m.guild_id AND gm.user_id = m.author_id
            WHERE m.guild_id = %s AND m.ts >= %s AND m.ts <= %s
              AND m.author_id IN (%s, %s)
              AND COALESCE(m.is_deleted, 0) = 0
            ORDER BY m.ts DESC NULLS LAST
            LIMIT %s
            """,
            (guild_id, start_ts, end_ts, user_a_id, user_b_id, max(1, min(50, int(limit or 12)))),
        )
        return [
            {
                "message_id": str(r["message_id"] or ""),
                "guild_id": str(r["guild_id"] or ""),
                "channel_id": str(r["channel_id"] or ""),
                "author_id": str(r["author_id"] or ""),
                "author_name": str(r["author_name"] or r["author_id"] or ""),
                "ts": str(r["ts"] or ""),
                "content": str(r["content"] or ""),
            }
            for r in rows
        ]

    async def get_qna_session_history(self, guild_id: str, channel_id: str, user_id: str, now_iso: str) -> list[dict[str, str]]:
        row = await self.fetchone(
            """
            SELECT history_json, expires_at
            FROM qna_sessions
            WHERE guild_id = %s AND channel_id = %s AND user_id = %s
            """,
            (guild_id, channel_id, user_id),
        )
        if not row:
            return []
        expires_at = str(row["expires_at"] or "")
        if expires_at and expires_at < now_iso:
            await self.execute(
                "DELETE FROM qna_sessions WHERE guild_id = %s AND channel_id = %s AND user_id = %s AND expires_at = %s",
                (guild_id, channel_id, user_id, expires_at),
            )
            return []
        try:
            parsed = json.loads(str(row["history_json"] or "[]"))
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, list):
            return []
        return [item for item in parsed if isinstance(item, dict)]

    async def upsert_qna_session_history(
        self,
        guild_id: str,
        channel_id: str,
        user_id: str,
        history: list[dict[str, str]],
        now_iso: str,
        expires_at_iso: str,
    ) -> None:
        await self.execute(
            """
            INSERT INTO qna_sessions (guild_id, channel_id, user_id, history_json, updated_at, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id, user_id) DO UPDATE SET
                history_json = excluded.history_json,
                updated_at = excluded.updated_at,
                expires_at = excluded.expires_at
            """,
            (guild_id, channel_id, user_id, json.dumps(history, ensure_ascii=False), now_iso, expires_at_iso),
        )

    async def fetch_events_in_range(
        self,
        *,
        channel_id: str,
        start_ts: str,
        end_ts: str,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT * FROM events
            WHERE channel_id = %s AND ts >= %s AND ts <= %s
            ORDER BY ts ASC NULLS FIRST
            LIMIT %s
            """,
            (channel_id, start_ts, end_ts, limit),
        )

    async def fetch_latest_message_in_range(
        self,
        *,
        channel_id: str,
        start_ts: str,
        end_ts: str,
    ) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT ts, message_id
            FROM messages
            WHERE channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            ORDER BY ts DESC NULLS LAST
            LIMIT 1
            """,
            (channel_id, start_ts, end_ts),
        )

    async def fetch_nearest_message_id(
        self,
        *,
        channel_id: str,
        ts: str,
    ) -> Optional[str]:
        row = await self.fetchone(
            """
            SELECT message_id
            FROM messages
            WHERE channel_id = %s AND COALESCE(is_deleted, 0) = 0
            ORDER BY ABS(EXTRACT(EPOCH FROM CAST(ts AS timestamptz)) - EXTRACT(EPOCH FROM CAST(%s AS timestamptz))) ASC NULLS FIRST
            LIMIT 1
            """,
            (channel_id, ts),
        )
        if row:
            return row["message_id"]
        return None

    async def fetch_nearest_message_id_in_range(
        self,
        *,
        channel_id: str,
        start_ts: str,
        end_ts: str,
        ts: str,
    ) -> Optional[str]:
        row = await self.fetchone(
            """
            SELECT message_id
            FROM messages
            WHERE channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            ORDER BY ABS(EXTRACT(EPOCH FROM CAST(ts AS timestamptz)) - EXTRACT(EPOCH FROM CAST(%s AS timestamptz))) ASC NULLS FIRST
            LIMIT 1
            """,
            (channel_id, start_ts, end_ts, ts),
        )
        if row:
            return row["message_id"]
        return None

    async def message_exists_in_channel(self, *, channel_id: str, message_id: str) -> bool:
        row = await self.fetchone(
            """
            SELECT 1
            FROM messages
            WHERE channel_id = %s AND message_id = %s AND COALESCE(is_deleted, 0) = 0
            LIMIT 1
            """,
            (channel_id, message_id),
        )
        return row is not None

    async def fetch_message_by_id(
        self,
        *,
        channel_id: str,
        message_id: str,
    ) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT message_id, author_id, content, ts, embeds_json
            FROM messages
            WHERE channel_id = %s AND message_id = %s AND COALESCE(is_deleted, 0) = 0
            LIMIT 1
            """,
            (channel_id, message_id),
        )

    async def fetch_user_display_name(self, *, guild_id: str, user_id: str) -> Optional[str]:
        row = await self.fetchone(
            """
            SELECT gm.nickname, u.display_name, u.global_name, u.username
            FROM users u
            LEFT JOIN guild_memberships gm
                ON gm.user_id = u.user_id AND gm.guild_id = %s
            WHERE u.user_id = %s
            LIMIT 1
            """,
            (guild_id, user_id),
        )
        if not row:
            return None
        return (
            row["nickname"]
            or row["display_name"]
            or row["global_name"]
            or row["username"]
        )

    async def get_trigger_enabled_any_channel(self, guild_id: str, trigger_key: str) -> bool:
        row = await self.fetchone(
            "SELECT 1 FROM trigger_channels WHERE guild_id = %s AND trigger_key = %s AND enabled = 1 LIMIT 1",
            (guild_id, trigger_key),
        )
        return row is not None

    async def get_trigger_enabled_global(self, guild_id: str, trigger_key: str, *, scope_channel_id: str = "__guild__") -> bool:
        return await self.get_trigger_enabled(guild_id, scope_channel_id, trigger_key)

    async def set_trigger_enabled_global(
        self,
        guild_id: str,
        trigger_key: str,
        enabled: bool,
        *,
        scope_channel_id: str = "__guild__",
    ) -> None:
        await self.set_trigger_enabled(guild_id, scope_channel_id, trigger_key, enabled)

    async def set_trigger_enabled(self, guild_id: str, channel_id: str, trigger_key: str, enabled: bool) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO trigger_channels (guild_id, channel_id, trigger_key, enabled, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id, trigger_key) DO UPDATE SET
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (guild_id, channel_id, trigger_key, 1 if enabled else 0, now, now),
        )

    async def list_triggers(self, guild_id: str, channel_id: str) -> dict[str, bool]:
        rows = await self.fetchall(
            "SELECT trigger_key, enabled FROM trigger_channels WHERE guild_id = %s AND channel_id = %s",
            (guild_id, channel_id),
        )
        data = {"barcello": False, "frasi": False, "prompt": False, "qna": False, "insights": False}
        for row in rows:
            data[str(row["trigger_key"])] = bool(row["enabled"])
        return data

    async def list_enabled_trigger_channels(self, trigger_key: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT guild_id, channel_id FROM trigger_channels WHERE trigger_key = %s AND enabled = 1",
            (trigger_key,),
        )

    async def get_barcello_trigger_state(self, guild_id: str, channel_id: str) -> Optional[dict[str, Any]]:
        row = await self.fetchone(
            """
            SELECT guild_id, channel_id, last_color, last_score, last_ts,
                   recovery_armed, recovery_from, recovery_armed_ts, last_recovery_notified_ts,
                   candidate_color, candidate_since_ts
            FROM trigger_barcello_state
            WHERE guild_id = %s AND channel_id = %s
            """,
            (guild_id, channel_id),
        )
        return dict(row) if row else None

    async def upsert_barcello_trigger_state(
        self,
        guild_id: str,
        channel_id: str,
        last_color: Optional[str],
        last_score: Optional[int],
        last_ts: Optional[str],
    ) -> None:
        await self.execute(
            """
            INSERT INTO trigger_barcello_state (guild_id, channel_id, last_color, last_score, last_ts)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                last_color = excluded.last_color,
                last_score = excluded.last_score,
                last_ts = excluded.last_ts
            """,
            (guild_id, channel_id, last_color, last_score, last_ts),
        )

    async def update_barcello_recovery_state(
        self,
        guild_id: str,
        channel_id: str,
        *,
        recovery_armed: bool,
        recovery_from: str | None,
        recovery_armed_ts: str | None,
        last_recovery_notified_ts: str | None = None,
    ) -> None:
        await self.execute(
            """
            INSERT INTO trigger_barcello_state (
                guild_id, channel_id, recovery_armed, recovery_from, recovery_armed_ts, last_recovery_notified_ts
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                recovery_armed = excluded.recovery_armed,
                recovery_from = excluded.recovery_from,
                recovery_armed_ts = excluded.recovery_armed_ts,
                last_recovery_notified_ts = COALESCE(excluded.last_recovery_notified_ts, trigger_barcello_state.last_recovery_notified_ts)
            """,
            (
                guild_id,
                channel_id,
                1 if recovery_armed else 0,
                recovery_from,
                recovery_armed_ts,
                last_recovery_notified_ts,
            ),
        )

    async def update_barcello_candidate_state(
        self,
        guild_id: str,
        channel_id: str,
        *,
        candidate_color: str | None,
        candidate_since_ts: str | None,
    ) -> None:
        await self.execute(
            """
            INSERT INTO trigger_barcello_state (guild_id, channel_id, candidate_color, candidate_since_ts)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                candidate_color = excluded.candidate_color,
                candidate_since_ts = excluded.candidate_since_ts
            """,
            (guild_id, channel_id, candidate_color, candidate_since_ts),
        )

    async def list_barcello_recovery_armed_channels(self) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT guild_id, channel_id
            FROM trigger_barcello_state
            WHERE recovery_armed = 1
            """
        )

    async def get_barcello_last_seen_for_color(self, guild_id: str, channel_id: str, color: str) -> Optional[str]:
        row = await self.fetchone(
            """
            SELECT last_seen_ts
            FROM trigger_barcello_state_last_seen
            WHERE guild_id = %s AND channel_id = %s AND color = %s
            """,
            (guild_id, channel_id, color),
        )
        return str(row["last_seen_ts"]) if row and row["last_seen_ts"] else None

    async def set_barcello_last_seen_for_color(self, guild_id: str, channel_id: str, color: str, ts: str) -> None:
        await self.execute(
            """
            INSERT INTO trigger_barcello_state_last_seen (guild_id, channel_id, color, last_seen_ts)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id, color) DO UPDATE SET
                last_seen_ts = excluded.last_seen_ts
            """,
            (guild_id, channel_id, color, ts),
        )

    async def add_trigger_phrase(
        self,
        guild_id: str,
        channel_id: str,
        phrase: str,
        match_mode: str,
        case_sensitive: bool,
        embed_color: str | None = None,
        cooldown_seconds: int | None = None,
        allowed_role_ids: list[str] | list[int] | None = None,
    ) -> None:
        serialized_role_ids = self._serialize_allowed_role_ids(allowed_role_ids)
        await self.execute(
            """
            INSERT INTO trigger_phrases (
                guild_id,
                channel_id,
                phrase,
                match_mode,
                case_sensitive,
                enabled,
                embed_color,
                cooldown_seconds,
                allowed_role_ids
            )
            VALUES (%s, %s, %s, %s, %s, 1, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id, phrase) DO UPDATE SET
                match_mode = excluded.match_mode,
                case_sensitive = excluded.case_sensitive,
                enabled = 1,
                embed_color = excluded.embed_color,
                cooldown_seconds = excluded.cooldown_seconds,
                allowed_role_ids = excluded.allowed_role_ids
            """,
            (
                guild_id,
                channel_id,
                phrase,
                match_mode,
                1 if case_sensitive else 0,
                embed_color,
                cooldown_seconds,
                serialized_role_ids,
            ),
        )

    async def remove_trigger_phrase(self, guild_id: str, channel_id: str, phrase: str) -> None:
        await self.execute(
            "DELETE FROM trigger_phrases WHERE guild_id = %s AND channel_id = %s AND phrase = %s",
            (guild_id, channel_id, phrase),
        )

    async def list_trigger_phrases(self, guild_id: str, channel_id: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            "SELECT * FROM trigger_phrases WHERE guild_id = %s AND channel_id = %s ORDER BY id ASC NULLS FIRST",
            (guild_id, channel_id),
        )
        return [self._normalize_trigger_phrase_row(row) for row in rows]

    async def list_trigger_phrases_guild(self, guild_id: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            "SELECT * FROM trigger_phrases WHERE guild_id = %s ORDER BY id ASC NULLS FIRST",
            (guild_id,),
        )
        return [self._normalize_trigger_phrase_row(row) for row in rows]

    async def get_matching_phrases(self, guild_id: str, channel_id: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            "SELECT * FROM trigger_phrases WHERE guild_id = %s AND channel_id = %s AND enabled = 1 ORDER BY id ASC NULLS FIRST",
            (guild_id, channel_id),
        )
        return [self._normalize_trigger_phrase_row(row) for row in rows]

    async def get_matching_phrases_guild(self, guild_id: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            "SELECT * FROM trigger_phrases WHERE guild_id = %s AND enabled = 1 ORDER BY id ASC NULLS FIRST",
            (guild_id,),
        )
        return [self._normalize_trigger_phrase_row(row) for row in rows]

    async def remove_trigger_phrase_guild(self, guild_id: str, phrase: str) -> None:
        await self.execute(
            "DELETE FROM trigger_phrases WHERE guild_id = %s AND phrase = %s",
            (guild_id, phrase),
        )

    async def remove_trigger_phrase_by_id(self, guild_id: str, phrase_id: int) -> None:
        await self.execute(
            "DELETE FROM trigger_phrases WHERE guild_id = %s AND id = %s",
            (guild_id, phrase_id),
        )

    async def get_trigger_phrase_by_id(self, guild_id: str, phrase_id: int) -> dict[str, Any]:
        row = await self.fetchone(
            "SELECT * FROM trigger_phrases WHERE guild_id = %s AND id = %s",
            (guild_id, phrase_id),
        )
        if row is None:
            return {}
        return self._normalize_trigger_phrase_row(row)

    async def update_trigger_phrase(
        self,
        guild_id: str,
        phrase_id: int,
        *,
        phrase: str | None = None,
        match_mode: str | None = None,
        embed_color: str | None = None,
        set_embed_color: bool = False,
        cooldown_seconds: int | None = None,
        set_cooldown_seconds: bool = False,
        allowed_role_ids: list[str] | list[int] | None = None,
        set_allowed_role_ids: bool = False,
        enabled: bool | None = None,
    ) -> bool:
        updates: list[str] = []
        params: list[Any] = []
        if phrase is not None:
            updates.append("phrase = %s")
            params.append(phrase)
        if match_mode is not None:
            updates.append("match_mode = %s")
            params.append(match_mode)
        if set_embed_color:
            updates.append("embed_color = %s")
            params.append(embed_color)
        if set_cooldown_seconds:
            updates.append("cooldown_seconds = %s")
            params.append(cooldown_seconds)
        if set_allowed_role_ids:
            updates.append("allowed_role_ids = %s")
            params.append(self._serialize_allowed_role_ids(allowed_role_ids))
        if enabled is not None:
            updates.append("enabled = %s")
            params.append(1 if enabled else 0)

        if not updates:
            return False
        params.extend([guild_id, phrase_id])
        await self.execute(
            f"UPDATE trigger_phrases SET {', '.join(updates)} WHERE guild_id = %s AND id = %s",
            tuple(params),
        )
        return True

    async def update_phrase_last_seen(self, phrase_id: int, ts: str, message_id: str) -> None:
        await self.execute(
            "UPDATE trigger_phrases SET last_seen_ts = %s, last_seen_message_id = %s WHERE id = %s",
            (ts, message_id, phrase_id),
        )

    async def upsert_trigger_phrase_milestone(self, phrase_id: int, threshold_count: int, template_text: str) -> None:
        await self.execute(
            """
            INSERT INTO trigger_phrase_milestones (phrase_id, threshold_count, template_text)
            VALUES (%s, %s, %s)
            ON CONFLICT(phrase_id, threshold_count) DO UPDATE SET
                template_text = excluded.template_text
            """,
            (phrase_id, threshold_count, template_text),
        )

    async def delete_trigger_phrase_milestone(self, phrase_id: int, threshold_count: int) -> bool:
        return await self.execute(
            "DELETE FROM trigger_phrase_milestones WHERE phrase_id = %s AND threshold_count = %s",
            (phrase_id, threshold_count),
        ) > 0

    async def list_trigger_phrase_milestones(self, phrase_id: int) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT id, phrase_id, threshold_count, template_text, created_at
            FROM trigger_phrase_milestones
            WHERE phrase_id = %s
            ORDER BY threshold_count ASC NULLS FIRST
            """,
            (phrase_id,),
        )
        return [dict(row) for row in rows]

    async def get_trigger_phrase_milestone(self, phrase_id: int, threshold_count: int) -> dict[str, Any]:
        row = await self.fetchone(
            """
            SELECT id, phrase_id, threshold_count, template_text, created_at
            FROM trigger_phrase_milestones
            WHERE phrase_id = %s AND threshold_count = %s
            """,
            (phrase_id, threshold_count),
        )
        return dict(row) if row else {}

    async def set_trigger_phrase_global_milestone(self, guild_id: str, threshold_count: int, template_text: str) -> None:
        await self.execute(
            """
            INSERT INTO trigger_phrase_global_milestones (guild_id, threshold_count, template_text)
            VALUES (%s, %s, %s)
            ON CONFLICT(guild_id, threshold_count) DO UPDATE SET
                template_text = excluded.template_text
            """,
            (guild_id, threshold_count, template_text),
        )

    async def delete_trigger_phrase_global_milestone(self, guild_id: str, threshold_count: int) -> bool:
        return await self.execute(
            "DELETE FROM trigger_phrase_global_milestones WHERE guild_id = %s AND threshold_count = %s",
            (guild_id, threshold_count),
        ) > 0

    async def list_trigger_phrase_global_milestones(self, guild_id: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT id, guild_id, threshold_count, template_text, created_at
            FROM trigger_phrase_global_milestones
            WHERE guild_id = %s
            ORDER BY threshold_count ASC NULLS FIRST
            """,
            (guild_id,),
        )
        return [dict(row) for row in rows]

    async def get_trigger_phrase_global_milestone(self, guild_id: str, threshold_count: int) -> dict[str, Any]:
        row = await self.fetchone(
            """
            SELECT id, guild_id, threshold_count, template_text, created_at
            FROM trigger_phrase_global_milestones
            WHERE guild_id = %s AND threshold_count = %s
            """,
            (guild_id, threshold_count),
        )
        return dict(row) if row else {}

    async def upsert_trigger_phrase_global_user_custom_text(self, guild_id: str, user_id: str, custom_text: str) -> None:
        await self.execute(
            """
            INSERT INTO trigger_phrase_global_user_custom_phrases (guild_id, user_id, custom_text)
            VALUES (%s, %s, %s)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                custom_text = excluded.custom_text,
                updated_at = to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            """,
            (guild_id, user_id, custom_text),
        )

    async def delete_trigger_phrase_global_user_custom_text(self, guild_id: str, user_id: str) -> bool:
        return await self.execute(
            "DELETE FROM trigger_phrase_global_user_custom_phrases WHERE guild_id = %s AND user_id = %s",
            (guild_id, user_id),
        ) > 0

    async def get_trigger_phrase_global_user_custom_text(self, guild_id: str, user_id: str) -> str:
        row = await self.fetchone(
            """
            SELECT custom_text
            FROM trigger_phrase_global_user_custom_phrases
            WHERE guild_id = %s AND user_id = %s
            """,
            (guild_id, user_id),
        )
        return str(row["custom_text"]) if row and row["custom_text"] is not None else ""

    async def list_trigger_phrase_global_user_custom_texts(self, guild_id: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT guild_id, user_id, custom_text, created_at, updated_at
            FROM trigger_phrase_global_user_custom_phrases
            WHERE guild_id = %s
            ORDER BY updated_at DESC NULLS LAST, user_id ASC NULLS FIRST
            """,
            (guild_id,),
        )
        return [dict(row) for row in rows]

    async def get_trigger_phrase_stats_summary(self, guild_id: str, phrase_id: int) -> dict[str, Any]:
        row = await self.fetchone(
            """
            SELECT
                p.id AS phrase_id,
                p.phrase AS phrase,
                p.last_seen_ts AS phrase_last_seen_ts,
                p.last_seen_message_id AS phrase_last_seen_message_id,
                COALESCE(COUNT(s.user_id), 0) AS unique_users,
                COALESCE(SUM(s.count), 0) AS total_uses,
                MAX(s.last_seen_ts) AS last_seen_ts_max,
                MIN(s.last_seen_ts) AS first_seen_ts_min
            FROM trigger_phrases p
            LEFT JOIN trigger_phrase_user_stats s ON s.phrase_id = p.id
            WHERE p.guild_id = %s AND p.id = %s
            GROUP BY p.id, p.phrase, p.last_seen_ts, p.last_seen_message_id
            """,
            (guild_id, phrase_id),
        )
        if not row:
            return {}
        result = dict(row)
        # SUM(bigint) is numeric in PostgreSQL; preserve the Python int contract.
        result["total_uses"] = int(result["total_uses"])
        result["unique_users"] = int(result["unique_users"])
        return result

    async def list_trigger_phrase_user_stats(self, guild_id: str, phrase_id: int, limit: int = 10) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT s.user_id, s.count, s.last_seen_ts, s.last_seen_message_id
            FROM trigger_phrase_user_stats s
            INNER JOIN trigger_phrases p ON p.id = s.phrase_id
            WHERE p.guild_id = %s AND p.id = %s
            ORDER BY s.count DESC NULLS LAST, s.last_seen_ts DESC NULLS LAST
            LIMIT %s
            """,
            (guild_id, phrase_id, limit),
        )
        return [dict(row) for row in rows]

    async def get_phrase_user_stats(self, phrase_id: int, user_id: str) -> dict[str, Any]:
        row = await self.fetchone(
            """
            SELECT phrase_id, user_id, count, last_seen_ts, last_seen_message_id
            FROM trigger_phrase_user_stats
            WHERE phrase_id = %s AND user_id = %s
            """,
            (phrase_id, user_id),
        )
        return dict(row) if row else {}

    async def get_trigger_state(self, guild_id: str, channel_id: str, trigger_key: str) -> dict[str, Any]:
        row = await self.fetchone(
            "SELECT state_json FROM trigger_state WHERE guild_id = %s AND channel_id = %s AND trigger_key = %s",
            (guild_id, channel_id, trigger_key),
        )
        if not row:
            return {}
        try:
            parsed = json.loads(str(row["state_json"] or "{}"))
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    async def get_trigger_state_any_channel(
        self,
        guild_id: str,
        trigger_key: str,
        *,
        scope_channel_id: str = "__guild__",
    ) -> dict[str, Any]:
        global_state = await self.get_trigger_state(guild_id, scope_channel_id, trigger_key)
        if global_state:
            return global_state
        row = await self.fetchone(
            """
            SELECT state_json
            FROM trigger_state
            WHERE guild_id = %s AND trigger_key = %s
            ORDER BY updated_at DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id, trigger_key),
        )
        if not row:
            return {}
        try:
            parsed = json.loads(str(row["state_json"] or "{}"))
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    async def set_trigger_state(self, guild_id: str, channel_id: str, trigger_key: str, state: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO trigger_state (guild_id, channel_id, trigger_key, state_json, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id, trigger_key) DO UPDATE SET
                state_json = excluded.state_json,
                updated_at = excluded.updated_at
            """,
            (guild_id, channel_id, trigger_key, json.dumps(state, ensure_ascii=False), now),
        )

    async def set_trigger_state_global(
        self,
        guild_id: str,
        trigger_key: str,
        state: dict[str, Any],
        *,
        scope_channel_id: str = "__guild__",
    ) -> None:
        await self.set_trigger_state(guild_id, scope_channel_id, trigger_key, state)

    async def get_trigger_phrase_global_milestones_enabled(self, guild_id: str) -> bool:
        state = await self.get_trigger_state_any_channel(guild_id, "frasi")
        value = state.get("global_milestones_enabled")
        return bool(value) if isinstance(value, bool) else False

    async def set_trigger_phrase_global_milestones_enabled(self, guild_id: str, enabled: bool) -> None:
        state = await self.get_trigger_state_any_channel(guild_id, "frasi")
        normalized = dict(state) if isinstance(state, dict) else {}
        normalized["global_milestones_enabled"] = bool(enabled)
        await self.set_trigger_state_global(guild_id, "frasi", normalized)

    async def get_cache(self, key: str) -> Optional[str]:
        now = datetime.now(timezone.utc).isoformat()
        row = await self.fetchone(
            "SELECT value FROM kv_cache WHERE key = %s AND expires_at > %s",
            (key, now),
        )
        if not row:
            await self.execute("DELETE FROM kv_cache WHERE key = %s AND expires_at <= %s", (key, now))
            return None
        return str(row["value"])

    async def set_cache(self, key: str, value: str, ttl_seconds: int) -> None:
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=max(1, ttl_seconds))
        await self.execute(
            """
            INSERT INTO kv_cache (key, value, expires_at, created_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                expires_at = excluded.expires_at,
                created_at = excluded.created_at
            """,
            (key, value, expires_at.isoformat(), now.isoformat()),
        )

    async def claim_automatic_ai_attempt(self, key: str, marker: str, ttl_seconds: int) -> bool:
        """Atomically reserve a bounded-lifetime AI attempt; no external effects in transaction."""
        from app.services.automatic_ai import GUARD_PREFIX
        if not key.startswith(GUARD_PREFIX) or ttl_seconds <= 0:
            raise ValueError('invalid automatic AI attempt')
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(seconds=ttl_seconds)).isoformat()
        # Only remove expired records owned by this guard, never other caches.
        await self.execute("DELETE FROM kv_cache WHERE key >= %s AND key < %s AND expires_at <= %s",
                           (GUARD_PREFIX, GUARD_PREFIX[:-1] + ';', now.isoformat()))
        return await self.execute("""INSERT INTO kv_cache (key,value,expires_at,created_at)
            VALUES (%s,%s,%s,%s) ON CONFLICT(key) DO UPDATE SET
            value=excluded.value, expires_at=excluded.expires_at, created_at=excluded.created_at
            WHERE kv_cache.expires_at <= %s""", (key,marker,expires,now.isoformat(),now.isoformat())) == 1

    async def complete_automatic_ai_attempt(self, key: str, marker: str, result: str) -> bool:
        from app.services.automatic_ai import GUARD_PREFIX
        if not key.startswith(GUARD_PREFIX):
            raise ValueError('invalid automatic AI attempt')
        return await self.execute("UPDATE kv_cache SET value=%s WHERE key=%s AND value=%s AND expires_at > %s",
                                  (result,key,marker,datetime.now(timezone.utc).isoformat())) == 1

    async def finish_claimed_message_campaign(self, row, claimed_at: str, sent_at: str, *, delete: bool) -> bool:
        """Record success without restoring a consumed slot or overwriting a command edit."""
        return await self.execute("""UPDATE message_campaigns SET last_sent_at=%s, updated_at=%s,
            deleted_at=CASE WHEN %s THEN %s ELSE deleted_at END
            WHERE id=%s AND guild_id=%s AND updated_at=%s AND deleted_at IS NULL""",
            (sent_at,sent_at,delete,sent_at,int(row['id']),str(row['guild_id']),claimed_at)) == 1

    async def insert_user_hobby(
        self,
        guild_id: str,
        user_id: str,
        user_name: str,
        hobby: str,
        source_channel_id: str,
        source_message_id: str,
        source_created_at: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO user_hobbies (
                guild_id, user_id, user_name, hobby, source_channel_id, source_message_id, source_created_at, created_at, last_used_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL)
            ON CONFLICT DO NOTHING
            """,
            (guild_id, user_id, user_name, hobby, source_channel_id, source_message_id, source_created_at, now),
        )

    async def list_recent_messages_for_hobbies(
        self,
        guild_id: str,
        channel_id: str,
        limit: int = 60,
    ) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT
                m.message_id,
                m.guild_id,
                m.channel_id,
                m.author_id,
                m.ts,
                m.content,
                COALESCE(gm.nickname, u.display_name, u.global_name, u.username, m.author_id) AS user_name
            FROM messages m
            LEFT JOIN users u ON u.user_id = m.author_id
            LEFT JOIN guild_memberships gm ON gm.guild_id = m.guild_id AND gm.user_id = m.author_id
            WHERE m.guild_id = %s AND m.channel_id = %s AND COALESCE(m.is_deleted, 0) = 0 AND COALESCE(m.content, '') <> ''
            ORDER BY m.ts DESC NULLS LAST
            LIMIT %s
            """,
            (guild_id, channel_id, limit),
        )
        return [dict(row) for row in rows]

    async def get_next_hobby(
        self,
        guild_id: str,
        channel_id: str,
        not_used_since_iso: str,
    ) -> Optional[dict[str, Any]]:
        row = await self.fetchone(
            """
            SELECT * FROM user_hobbies
            WHERE guild_id = %s
              AND source_channel_id = %s
              AND (last_used_at IS NULL OR last_used_at < %s)
            ORDER BY COALESCE(last_used_at, '1970-01-01T00:00:00+00:00') ASC NULLS FIRST, source_created_at DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id, channel_id, not_used_since_iso),
        )
        if row:
            return dict(row)
        fallback = await self.fetchone(
            """
            SELECT * FROM user_hobbies
            WHERE guild_id = %s
              AND (last_used_at IS NULL OR last_used_at < %s)
            ORDER BY COALESCE(last_used_at, '1970-01-01T00:00:00+00:00') ASC NULLS FIRST, source_created_at DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id, not_used_since_iso),
        )
        return dict(fallback) if fallback else None

    async def mark_hobby_used(self, guild_id: str, user_id: str, hobby: str, source_message_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            UPDATE user_hobbies
            SET last_used_at = %s
            WHERE guild_id = %s AND user_id = %s AND hobby = %s AND source_message_id = %s
            """,
            (now, guild_id, user_id, hobby, source_message_id),
        )

    async def close_open_voice_sessions(
        self, *, ended_ts: str, source: str | None = None,
        started_before_ts: str | None = None,
    ) -> int:
        where = "ended_ts IS NULL"
        params: tuple[Any, ...] = ()
        if started_before_ts:
            where += " AND started_ts < %s"
            params = (started_before_ts,)
        if not source:
            return await self.execute(f"UPDATE voice_sessions SET ended_ts = %s WHERE {where}", (ended_ts, *params))
        # Legacy metadata may be invalid JSON. PostgreSQL 14 cannot use IS JSON.
        # Lock only open candidates, skip invalid metadata as SQLite did, and use
        # the physical tuple locator solely within this transaction (never stored).
        async with self.transaction() as tx:
            rows = await tx.fetchall(f"SELECT ctid::text AS locator, meta_json FROM voice_sessions WHERE {where} FOR UPDATE", params)
            count = 0
            for row in rows:
                try:
                    meta = json.loads(row["meta_json"] or "null")
                except (TypeError, ValueError):
                    continue
                if isinstance(meta, dict) and meta.get("source") == source:
                    count += await tx.execute("UPDATE voice_sessions SET ended_ts = %s WHERE ctid = CAST(%s AS tid) AND ended_ts IS NULL", (ended_ts, row["locator"]))
            return count

    async def set_message_channel_enabled(self, guild_id: str, channel_id: str, enabled: bool) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO message_channels (guild_id, channel_id, enabled, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (guild_id, channel_id, 1 if enabled else 0, now, now),
        )

    async def get_message_channel_status(self, guild_id: str, channel_id: str) -> bool:
        row = await self.fetchone(
            "SELECT enabled FROM message_channels WHERE guild_id = %s AND channel_id = %s",
            (guild_id, channel_id),
        )
        return bool(row["enabled"]) if row else False

    async def list_enabled_message_channels(self, guild_id: str) -> list[str]:
        rows = await self.fetchall(
            "SELECT channel_id FROM message_channels WHERE guild_id = %s AND enabled = 1",
            (guild_id,),
        )
        return [row["channel_id"] for row in rows]

    async def set_activity_channel_enabled(self, guild_id: str, channel_id: str, enabled: bool) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO activity_channels (guild_id, channel_id, enabled, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (guild_id, channel_id, 1 if enabled else 0, now, now),
        )

    async def get_activity_channel_status(self, guild_id: str, channel_id: str) -> bool:
        row = await self.fetchone(
            "SELECT enabled FROM activity_channels WHERE guild_id = %s AND channel_id = %s",
            (guild_id, channel_id),
        )
        return bool(row["enabled"]) if row else False

    async def list_enabled_activity_channels(self, guild_id: str) -> list[str]:
        rows = await self.fetchall(
            "SELECT channel_id FROM activity_channels WHERE guild_id = %s AND enabled = 1",
            (guild_id,),
        )
        return [str(row["channel_id"]) for row in rows]

    async def count_messages_in_range_single_channel(self, guild_id: str, channel_id: str, start_ts: str, end_ts: str) -> int:
        row = await self.fetchone(
            """
            SELECT COUNT(*) AS total
            FROM messages
            WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, channel_id, start_ts, end_ts),
        )
        return int(row["total"] or 0) if row else 0

    async def count_user_messages_in_range(
        self,
        guild_id: str,
        user_id: str,
        start_ts: str,
        end_ts: str,
        *,
        channel_ids: list[str] | None = None,
    ) -> int:
        query = (
            "SELECT COUNT(*) AS total FROM messages "
            "WHERE guild_id = %s AND author_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0"
        )
        params: list[str] = [guild_id, user_id, start_ts, end_ts]
        if channel_ids:
            placeholders = ",".join("%s" for _ in channel_ids)
            query += f" AND channel_id IN ({placeholders})"
            params.extend(channel_ids)
        row = await self.fetchone(query, tuple(params))
        return int(row["total"] or 0) if row else 0

    async def count_audio_notes_for_user_in_range(
        self,
        *,
        guild_id: str,
        author_id: str,
        start_ts: str,
        end_ts: str,
    ) -> int:
        row = await self.fetchone(
            """
            SELECT COUNT(*) AS total
            FROM messages
            WHERE guild_id = %s
              AND author_id = %s
              AND ts >= %s
              AND ts < %s
              AND COALESCE(is_deleted, 0) = 0
              AND embeds_json LIKE '%%"source": "audio_note_stt"%%'
            """,
            (guild_id, author_id, start_ts, end_ts),
        )
        return int(row["total"] or 0) if row else 0

    async def fetch_user_messages_in_range(
        self,
        guild_id: str,
        user_id: str,
        start_ts: str,
        end_ts: str,
        *,
        channel_ids: list[str] | None = None,
    ) -> list[dict[str, str | None]]:
        query = (
            "SELECT message_id, channel_id, ts, content, reply_to_message_id, mentions_json "
            "FROM messages WHERE guild_id = %s AND author_id = %s AND ts >= %s AND ts <= %s "
            "AND COALESCE(is_deleted, 0) = 0"
        )
        params: list[str] = [guild_id, user_id, start_ts, end_ts]
        if channel_ids:
            placeholders = ",".join("%s" for _ in channel_ids)
            query += f" AND channel_id IN ({placeholders})"
            params.extend(channel_ids)
        query += " ORDER BY ts ASC NULLS FIRST"
        rows = await self.fetchall(query, tuple(params))
        out: list[dict[str, str | None]] = []
        for row in rows:
            out.append(
                {
                    "message_id": str(row["message_id"]) if row["message_id"] else None,
                    "channel_id": str(row["channel_id"]) if row["channel_id"] else None,
                    "ts": str(row["ts"]) if row["ts"] else None,
                    "content": str(row["content"]) if row["content"] else "",
                    "reply_to_message_id": str(row["reply_to_message_id"]) if row["reply_to_message_id"] else None,
                    "mentions_json": str(row["mentions_json"]) if row["mentions_json"] else None,
                }
            )
        return out

    async def fetch_message_author_id(self, guild_id: str, message_id: str) -> str | None:
        row = await self.fetchone(
            "SELECT author_id FROM messages WHERE guild_id = %s AND message_id = %s AND COALESCE(is_deleted, 0) = 0",
            (guild_id, message_id),
        )
        if not row or not row["author_id"]:
            return None
        return str(row["author_id"])

    async def count_active_users_in_range_single_channel(self, guild_id: str, channel_id: str, start_ts: str, end_ts: str) -> int:
        row = await self.fetchone(
            """
            SELECT COUNT(DISTINCT author_id) AS total
            FROM messages
            WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, channel_id, start_ts, end_ts),
        )
        return int(row["total"] or 0) if row else 0

    async def fetch_user_counts_in_range_channel(self, guild_id: str, channel_id: str, start_ts: str, end_ts: str) -> dict[int, int]:
        rows = await self.fetchall(
            """
            SELECT author_id, COUNT(*) AS c
            FROM messages
            WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            GROUP BY author_id
            """,
            (guild_id, channel_id, start_ts, end_ts),
        )
        result: dict[int, int] = {}
        for row in rows:
            try:
                result[int(row["author_id"])] = int(row["c"])
            except Exception:
                continue
        return result

    async def fetch_distinct_authors_in_range_channel(self, guild_id: str, channel_id: str, start_ts: str, end_ts: str) -> set[int]:
        rows = await self.fetchall(
            """
            SELECT DISTINCT author_id
            FROM messages
            WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, channel_id, start_ts, end_ts),
        )
        result: set[int] = set()
        for row in rows:
            try:
                result.add(int(row["author_id"]))
            except Exception:
                continue
        return result

    async def fetch_user_last_message_in_range_channel(
        self,
        guild_id: str,
        channel_id: str,
        start_ts: str,
        end_ts: str,
    ) -> dict[int, tuple[str, str | None]]:
        rows = await self.fetchall(
            """
            SELECT m.author_id, m.ts, m.message_id
            FROM messages m
            JOIN (
                SELECT author_id, MAX(ts) AS max_ts
                FROM messages
                WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
                GROUP BY author_id
            ) x
              ON x.author_id = m.author_id AND x.max_ts = m.ts
            WHERE m.guild_id = %s AND m.channel_id = %s AND m.ts >= %s AND m.ts <= %s AND COALESCE(m.is_deleted, 0) = 0
            """,
            (guild_id, channel_id, start_ts, end_ts, guild_id, channel_id, start_ts, end_ts),
        )
        result: dict[int, tuple[str, str | None]] = {}
        for row in rows:
            try:
                aid = int(row["author_id"])
            except Exception:
                continue
            ts = str(row["ts"])
            message_id = str(row["message_id"]) if row["message_id"] else None
            prev = result.get(aid)
            if prev is None or ts > prev[0]:
                result[aid] = (ts, message_id)
        return result

    async def fetch_user_last_message_in_channel_since(
        self,
        guild_id: str,
        channel_id: str,
        since_ts: str,
    ) -> dict[int, tuple[str, str | None]]:
        rows = await self.fetchall(
            """
            SELECT m.author_id, m.ts, m.message_id
            FROM messages m
            JOIN (
                SELECT author_id, MAX(ts) AS max_ts
                FROM messages
                WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND COALESCE(is_deleted, 0) = 0
                GROUP BY author_id
            ) x
              ON x.author_id = m.author_id AND x.max_ts = m.ts
            WHERE m.guild_id = %s AND m.channel_id = %s AND m.ts >= %s AND COALESCE(m.is_deleted, 0) = 0
            """,
            (guild_id, channel_id, since_ts, guild_id, channel_id, since_ts),
        )
        result: dict[int, tuple[str, str | None]] = {}
        for row in rows:
            try:
                aid = int(row["author_id"])
            except Exception:
                continue
            ts = str(row["ts"])
            message_id = str(row["message_id"]) if row["message_id"] else None
            prev = result.get(aid)
            if prev is None or ts > prev[0]:
                result[aid] = (ts, message_id)
        return result

    async def fetch_user_timestamps_in_range_channel(
        self,
        guild_id: str,
        channel_id: str,
        start_ts: str,
        end_ts: str,
    ) -> list[tuple[int, str, str | None]]:
        rows = await self.fetchall(
            """
            SELECT author_id, ts, message_id
            FROM messages
            WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            ORDER BY ts ASC NULLS FIRST
            """,
            (guild_id, channel_id, start_ts, end_ts),
        )
        result: list[tuple[int, str, str | None]] = []
        for row in rows:
            try:
                result.append((int(row["author_id"]), str(row["ts"]), str(row["message_id"]) if row["message_id"] else None))
            except Exception:
                continue
        return result

    async def top_authors_in_channel_range(
        self,
        guild_id: str,
        channel_id: str,
        start_ts: str,
        end_ts: str,
        limit: int,
    ) -> list[tuple[int, int]]:
        counts = await self.fetch_user_counts_in_range_channel(guild_id, channel_id, start_ts, end_ts)
        ordered = sorted(counts.items(), key=lambda item: item[1], reverse=True)
        return ordered[: max(1, int(limit))]

    async def fetch_message_timestamps_in_range_single_channel(
        self,
        guild_id: str,
        channel_id: str,
        start_ts: str,
        end_ts: str,
    ) -> list[str]:
        rows = await self.fetchall(
            """
            SELECT ts
            FROM messages
            WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            ORDER BY ts ASC NULLS FIRST
            """,
            (guild_id, channel_id, start_ts, end_ts),
        )
        return [str(row["ts"]) for row in rows if row and row["ts"]]

    async def last_seen_by_user_in_channel(self, guild_id: str, channel_id: str, since_ts: str) -> dict[int, str]:
        latest = await self.fetch_user_last_message_in_channel_since(guild_id, channel_id, since_ts)
        return {uid: item[0] for uid, item in latest.items()}

    async def upsert_campaign_content_message(
        self,
        *,
        message_id: str,
        guild_id: str,
        channel_id: str,
        service_type: str,
        config_id: int,
        embeds_json: str,
        metadata_json: str,
        current_index: int,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO campaign_content_messages (
                message_id, guild_id, channel_id, service_type, config_id,
                embeds_json, metadata_json, current_index, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                service_type = excluded.service_type,
                config_id = excluded.config_id,
                embeds_json = excluded.embeds_json,
                metadata_json = excluded.metadata_json,
                current_index = excluded.current_index,
                updated_at = excluded.updated_at
            """,
            (message_id, guild_id, channel_id, service_type, config_id, embeds_json, metadata_json, current_index, now, now),
        )

    async def get_campaign_content_message(self, message_id: str) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT * FROM campaign_content_messages WHERE message_id = %s
            """,
            (message_id,),
        )

    async def update_campaign_content_current_index(self, message_id: str, current_index: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            UPDATE campaign_content_messages
            SET current_index = %s, updated_at = %s
            WHERE message_id = %s
            """,
            (current_index, now, message_id),
        )

    async def get_inactivity_config(self, guild_id: str) -> Optional[dict[str, Any]]:
        row = await self.fetchone("SELECT * FROM inactivity_config WHERE guild_id = %s", (guild_id,))
        if row is None:
            return None
        data = dict(row)
        data["notify_channel_id"] = data.get("notify_channel_id") or data.get("atrio_channel_id")
        data["template_grace"] = data.get("template_grace") or data.get("dm_reminder_template")
        data["template_tempban"] = data.get("template_tempban") or data.get("dm_kick_template")
        data["template_roleregress"] = data.get("template_roleregress")
        cooldown_seconds = data.get("reminder_cooldown_seconds")
        if cooldown_seconds is None:
            cooldown_seconds = int(data.get("reminder_cooldown_days", 14) or 14) * 86400
        data["reminder_cooldown_seconds"] = max(0, int(cooldown_seconds or 0))
        return data

    async def upsert_inactivity_config(self, guild_id: str, **fields: Any) -> None:
        normalized_fields = dict(fields)
        if "template_grace" in normalized_fields and "dm_reminder_template" not in normalized_fields:
            normalized_fields["dm_reminder_template"] = normalized_fields["template_grace"]
        if "template_tempban" in normalized_fields and "dm_kick_template" not in normalized_fields:
            normalized_fields["dm_kick_template"] = normalized_fields["template_tempban"]
        if "dm_reminder_template" in normalized_fields and "template_grace" not in normalized_fields:
            normalized_fields["template_grace"] = normalized_fields["dm_reminder_template"]
        if "dm_kick_template" in normalized_fields and "template_tempban" not in normalized_fields:
            normalized_fields["template_tempban"] = normalized_fields["dm_kick_template"]
        if "reminder_cooldown_seconds" in normalized_fields and "reminder_cooldown_days" not in normalized_fields:
            normalized_fields["reminder_cooldown_days"] = max(0, int(normalized_fields["reminder_cooldown_seconds"] or 0) // 86400)
        if "reminder_cooldown_days" in normalized_fields and "reminder_cooldown_seconds" not in normalized_fields:
            normalized_fields["reminder_cooldown_seconds"] = max(0, int(normalized_fields["reminder_cooldown_days"] or 0) * 86400)
        now = datetime.now(timezone.utc).isoformat()
        base: dict[str, Any] = {
            "enabled": 0,
            "auto_enabled": 0,
            "dm_reminders_enabled": 1,
            "grace_days_after_reminder": 7,
            "reminder_cooldown_days": 14,
            "reminder_cooldown_seconds": 14 * 86400,
            "ban_days": 7,
            "atrio_channel_id": None,
            "notify_channel_id": None,
            "notify_card_enabled": 0,
            "invite_url": None,
            "excluded_role_ids_json": "[]",
            "default_policy_json": '{"inactive_days":30,"window_days":30,"min_messages":1,"mode":"OR","min_account_age_days":0}',
            "dm_reminder_template": None,
            "dm_kick_template": None,
            "template_grace": None,
            "template_tempban": None,
            "template_grace_embed_color": None,
            "template_tempban_embed_color": None,
            "template_roleregress": None,
            "template_roleregress_embed_color": None,
            "atrio_template": None,
            "template_inactivity_reason": None,
            "template_kick_reason": None,
            "template_ban_reason": None,
            "template_tempban_reason": None,
            "template_grace_reason": None,
            "role_regress_enabled": 0,
            "check_interval_minutes": 60,
            "created_at": now,
            "updated_at": now,
        }
        base.update(normalized_fields)
        base["updated_at"] = now
        columns = [
            "guild_id",
            "enabled",
            "auto_enabled",
            "dm_reminders_enabled",
            "grace_days_after_reminder",
            "reminder_cooldown_days",
            "reminder_cooldown_seconds",
            "ban_days",
            "atrio_channel_id",
            "notify_channel_id",
            "notify_card_enabled",
            "invite_url",
            "excluded_role_ids_json",
            "default_policy_json",
            "dm_reminder_template",
            "dm_kick_template",
            "template_grace",
            "template_tempban",
            "template_grace_embed_color",
            "template_tempban_embed_color",
            "template_roleregress",
            "template_roleregress_embed_color",
            "atrio_template",
            "template_inactivity_reason",
            "template_kick_reason",
            "template_ban_reason",
            "template_tempban_reason",
            "template_grace_reason",
            "role_regress_enabled",
            "check_interval_minutes",
            "updated_at",
            "created_at",
        ]
        values = [guild_id] + [int(base[col]) if isinstance(base[col], bool) else base[col] for col in columns[1:]]
        placeholders = ", ".join("%s" for _ in columns)
        update_cols = ", ".join(f"{col}=excluded.{col}" for col in columns[1:-1] if col in normalized_fields or col == "updated_at")
        await self.execute(
            f"INSERT INTO inactivity_config ({', '.join(columns)}) VALUES ({placeholders}) ON CONFLICT(guild_id) DO UPDATE SET {update_cols}",
            tuple(values),
        )

    async def set_notify_channel(self, guild_id: str, channel_id: str) -> None:
        await self.upsert_inactivity_config(guild_id, notify_channel_id=channel_id)

    async def set_notify_card_enabled(self, guild_id: str, enabled: bool) -> None:
        await self.upsert_inactivity_config(guild_id, notify_card_enabled=1 if enabled else 0)

    async def set_inactivity_enabled(self, guild_id: str, enabled: bool) -> None:
        await self.upsert_inactivity_config(guild_id, enabled=1 if enabled else 0)

    async def set_inactivity_auto_enabled(self, guild_id: str, auto_enabled: bool) -> None:
        await self.upsert_inactivity_config(guild_id, auto_enabled=1 if auto_enabled else 0)

    async def set_inactivity_dm_reminders_enabled(self, guild_id: str, enabled: bool) -> None:
        await self.upsert_inactivity_config(guild_id, dm_reminders_enabled=1 if enabled else 0)

    async def set_inactivity_role_regress_enabled(self, guild_id: str, enabled: bool) -> None:
        await self.upsert_inactivity_config(guild_id, role_regress_enabled=1 if enabled else 0)

    async def log_inactivity_dm_delivery(
        self,
        *,
        guild_id: str,
        user_id: str,
        event_type: str,
        outcome: str,
        reason: str | None = None,
        sent_at: str | None = None,
        error_summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        now = sent_at or datetime.now(timezone.utc).isoformat()
        row_id = str(uuid.uuid4())
        payload = json.dumps(metadata or {}, ensure_ascii=False)
        await self.execute(
            """
            INSERT INTO inactivity_dm_delivery_log (
                id, guild_id, user_id, event_type, reason, sent_at, outcome, error_summary, metadata_json
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (row_id, guild_id, user_id, event_type, reason, now, outcome, error_summary, payload),
        )
        return row_id

    async def get_inactivity_dm_delivery_stats(self, guild_id: str) -> dict[str, Any]:
        totals = await self.fetchone(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) AS ok,
                SUM(CASE WHEN outcome = 'fail' THEN 1 ELSE 0 END) AS fail,
                SUM(CASE WHEN outcome = 'skipped' THEN 1 ELSE 0 END) AS skipped
            FROM inactivity_dm_delivery_log
            WHERE guild_id = %s
            """,
            (guild_id,),
        )
        by_event = await self.fetchall(
            """
            SELECT event_type, COUNT(*) AS total
            FROM inactivity_dm_delivery_log
            WHERE guild_id = %s
            GROUP BY event_type
            ORDER BY total DESC NULLS LAST, event_type ASC NULLS FIRST
            """,
            (guild_id,),
        )
        latest_success = await self.fetchone(
            """
            SELECT user_id, event_type, reason, sent_at
            FROM inactivity_dm_delivery_log
            WHERE guild_id = %s AND outcome = 'success'
            ORDER BY sent_at DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id,),
        )
        latest_fail = await self.fetchone(
            """
            SELECT user_id, event_type, reason, sent_at, error_summary
            FROM inactivity_dm_delivery_log
            WHERE guild_id = %s AND outcome = 'fail'
            ORDER BY sent_at DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id,),
        )
        return {
            "total": int((totals["total"] if totals else 0) or 0),
            "ok": int((totals["ok"] if totals else 0) or 0),
            "fail": int((totals["fail"] if totals else 0) or 0),
            "skipped": int((totals["skipped"] if totals else 0) or 0),
            "by_event": [{"event_type": str(row["event_type"]), "total": int(row["total"] or 0)} for row in by_event],
            "latest_success": dict(latest_success) if latest_success else None,
            "latest_fail": dict(latest_fail) if latest_fail else None,
        }

    async def get_latest_inactivity_dm_delivery(
        self,
        guild_id: str,
        user_id: str,
        event_type: str,
    ) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT user_id, event_type, sent_at, outcome, reason, error_summary
            FROM inactivity_dm_delivery_log
            WHERE guild_id = %s AND user_id = %s AND event_type = %s
            ORDER BY sent_at DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id, user_id, event_type),
        )

    async def list_inactivity_dm_delivery_events(self, guild_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 50))
        return await self.fetchall(
            """
            SELECT user_id, event_type, reason, sent_at, outcome, error_summary
            FROM inactivity_dm_delivery_log
            WHERE guild_id = %s
            ORDER BY sent_at DESC NULLS LAST
            LIMIT %s
            """,
            (guild_id, capped),
        )

    async def get_users_dm_config(self, guild_id: str) -> Optional[dict[str, Any]]:
        row = await self.fetchone("SELECT * FROM users_dm_config WHERE guild_id = %s", (guild_id,))
        if row is None:
            return None
        data = dict(row)
        cooldown_seconds = data.get("cooldown_seconds")
        if cooldown_seconds is None:
            cooldown_seconds = int(data.get("cooldown_days", 14) or 14) * 86400
        data["cooldown_seconds"] = max(0, int(cooldown_seconds or 0))
        return data

    async def upsert_users_dm_config(self, guild_id: str, **fields: Any) -> None:
        normalized_fields = dict(fields)
        if "cooldown_seconds" in normalized_fields and "cooldown_days" not in normalized_fields:
            normalized_fields["cooldown_days"] = max(0, int(normalized_fields["cooldown_seconds"] or 0) // 86400)
        if "cooldown_days" in normalized_fields and "cooldown_seconds" not in normalized_fields:
            normalized_fields["cooldown_seconds"] = max(0, int(normalized_fields["cooldown_days"] or 0) * 86400)
        now = datetime.now(timezone.utc).isoformat()
        base: dict[str, Any] = {
            "enabled": 1,
            "grace_template": None,
            "tempban_template": None,
            "kick_template": None,
            "ban_template": None,
            "grace_embed_color": None,
            "tempban_embed_color": None,
            "kick_embed_color": None,
            "ban_embed_color": None,
            "cooldown_days": 14,
            "cooldown_seconds": 14 * 86400,
            "invite_url": None,
            "created_at": now,
            "updated_at": now,
        }
        base.update(normalized_fields)
        base["updated_at"] = now
        columns = [
            "guild_id",
            "enabled",
            "grace_template",
            "tempban_template",
            "kick_template",
            "ban_template",
            "grace_embed_color",
            "tempban_embed_color",
            "kick_embed_color",
            "ban_embed_color",
            "cooldown_days",
            "cooldown_seconds",
            "invite_url",
            "updated_at",
            "created_at",
        ]
        values = [guild_id] + [int(base[col]) if isinstance(base[col], bool) else base[col] for col in columns[1:]]
        placeholders = ", ".join("%s" for _ in columns)
        update_cols = ", ".join(f"{col}=excluded.{col}" for col in columns[1:-1] if col in normalized_fields or col == "updated_at")
        await self.execute(
            f"INSERT INTO users_dm_config ({', '.join(columns)}) VALUES ({placeholders}) ON CONFLICT(guild_id) DO UPDATE SET {update_cols}",
            tuple(values),
        )

    async def set_users_dm_enabled(self, guild_id: str, enabled: bool) -> None:
        await self.upsert_users_dm_config(guild_id, enabled=1 if enabled else 0)

    async def log_users_dm_delivery(
        self,
        *,
        guild_id: str,
        user_id: str,
        event_type: str,
        outcome: str,
        reason: str | None = None,
        sent_at: str | None = None,
        error_summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        now = sent_at or datetime.now(timezone.utc).isoformat()
        row_id = str(uuid.uuid4())
        payload = json.dumps(metadata or {}, ensure_ascii=False)
        await self.execute(
            """
            INSERT INTO users_dm_delivery_log (
                id, guild_id, user_id, event_type, reason, sent_at, outcome, error_summary, metadata_json
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (row_id, guild_id, user_id, event_type, reason, now, outcome, error_summary, payload),
        )
        return row_id

    async def get_latest_users_dm_delivery(
        self,
        guild_id: str,
        user_id: str,
        event_type: str,
    ) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT user_id, event_type, sent_at, outcome, reason, error_summary
            FROM users_dm_delivery_log
            WHERE guild_id = %s AND user_id = %s AND event_type = %s
            ORDER BY sent_at DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id, user_id, event_type),
        )

    async def get_users_dm_delivery_stats(self, guild_id: str) -> dict[str, Any]:
        totals = await self.fetchone(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) AS ok,
                SUM(CASE WHEN outcome = 'fail' THEN 1 ELSE 0 END) AS fail,
                SUM(CASE WHEN outcome = 'skipped' THEN 1 ELSE 0 END) AS skipped
            FROM users_dm_delivery_log
            WHERE guild_id = %s
            """,
            (guild_id,),
        )
        by_event = await self.fetchall(
            """
            SELECT event_type, COUNT(*) AS total
            FROM users_dm_delivery_log
            WHERE guild_id = %s
            GROUP BY event_type
            ORDER BY total DESC NULLS LAST, event_type ASC NULLS FIRST
            """,
            (guild_id,),
        )
        latest_success = await self.fetchone(
            """
            SELECT user_id, event_type, reason, sent_at
            FROM users_dm_delivery_log
            WHERE guild_id = %s AND outcome = 'success'
            ORDER BY sent_at DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id,),
        )
        latest_fail = await self.fetchone(
            """
            SELECT user_id, event_type, reason, sent_at, error_summary
            FROM users_dm_delivery_log
            WHERE guild_id = %s AND outcome = 'fail'
            ORDER BY sent_at DESC NULLS LAST
            LIMIT 1
            """,
            (guild_id,),
        )
        return {
            "total": int((totals["total"] if totals else 0) or 0),
            "ok": int((totals["ok"] if totals else 0) or 0),
            "fail": int((totals["fail"] if totals else 0) or 0),
            "skipped": int((totals["skipped"] if totals else 0) or 0),
            "by_event": [{"event_type": str(row["event_type"]), "total": int(row["total"] or 0)} for row in by_event],
            "latest_success": dict(latest_success) if latest_success else None,
            "latest_fail": dict(latest_fail) if latest_fail else None,
        }

    async def list_users_dm_delivery_events(self, guild_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 50))
        return await self.fetchall(
            """
            SELECT user_id, event_type, reason, sent_at, outcome, error_summary
            FROM users_dm_delivery_log
            WHERE guild_id = %s
            ORDER BY sent_at DESC NULLS LAST
            LIMIT %s
            """,
            (guild_id, capped),
        )

    async def upsert_inactivity_role_policy(self, guild_id: str, role_id: str, policy_json: str, priority: int) -> None:
        await self.execute(
            """
            INSERT INTO inactivity_role_policies (guild_id, role_id, priority, policy_json)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT(guild_id, role_id) DO UPDATE SET
                priority = excluded.priority,
                policy_json = excluded.policy_json
            """,
            (guild_id, role_id, int(priority), policy_json),
        )

    async def delete_inactivity_role_policy(self, guild_id: str, role_id: str) -> None:
        await self.execute("DELETE FROM inactivity_role_policies WHERE guild_id = %s AND role_id = %s", (guild_id, role_id))

    async def list_inactivity_role_policies(self, guild_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT guild_id, role_id, priority, policy_json FROM inactivity_role_policies WHERE guild_id = %s ORDER BY priority DESC NULLS LAST, role_id ASC NULLS FIRST",
            (guild_id,),
        )

    async def upsert_inactivity_role_regress_policy(
        self,
        guild_id: str,
        role_to_regress: str,
        role_after_regress: str,
        policy_json: str,
    ) -> None:
        await self.execute(
            """
            INSERT INTO inactivity_role_regress_policies (guild_id, role_to_regress, role_after_regress, policy_json)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT(guild_id, role_to_regress) DO UPDATE SET
                role_after_regress = excluded.role_after_regress,
                policy_json = excluded.policy_json
            """,
            (guild_id, role_to_regress, role_after_regress, policy_json),
        )

    async def delete_inactivity_role_regress_policy(self, guild_id: str, role_to_regress: str) -> None:
        await self.execute(
            "DELETE FROM inactivity_role_regress_policies WHERE guild_id = %s AND role_to_regress = %s",
            (guild_id, role_to_regress),
        )

    async def delete_all_inactivity_role_regress_policies(self, guild_id: str) -> None:
        await self.execute("DELETE FROM inactivity_role_regress_policies WHERE guild_id = %s", (guild_id,))

    async def list_inactivity_role_regress_policies(self, guild_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT guild_id, role_to_regress, role_after_regress, policy_json
            FROM inactivity_role_regress_policies
            WHERE guild_id = %s
            ORDER BY role_to_regress ASC NULLS FIRST
            """,
            (guild_id,),
        )

    async def get_inactivity_user_state(self, guild_id: str, user_id: str) -> Optional[dict[str, Any]]:
        return await self.fetchone("SELECT * FROM inactivity_user_state WHERE guild_id = %s AND user_id = %s", (guild_id, user_id))

    async def fetch_inactivity_user_states(self, guild_id: str, user_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not user_ids:
            return {}
        placeholders = ", ".join("%s" for _ in user_ids)
        rows = await self.fetchall(
            f"SELECT * FROM inactivity_user_state WHERE guild_id = %s AND user_id IN ({placeholders})",
            (guild_id, *user_ids),
        )
        return {str(row["user_id"]): row for row in rows}

    async def extend_user_grace(self, guild_id: str, user_id: str, ts_iso: str) -> None:
        await self.execute(
            """
            INSERT INTO inactivity_user_state (guild_id, user_id, last_reminder_at, reminder_count, last_kick_at)
            VALUES (%s, %s, %s, 0, NULL)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                last_reminder_at = excluded.last_reminder_at
            """,
            (guild_id, user_id, ts_iso),
        )

    async def list_inactivity_banned_states(self, guild_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT user_id, last_kick_at FROM inactivity_user_state WHERE guild_id = %s AND last_kick_at IS NOT NULL",
            (guild_id,),
        )

    async def mark_user_reminded(self, guild_id: str, user_id: str, ts_iso: str) -> None:
        await self.execute(
            """
            INSERT INTO inactivity_user_state (guild_id, user_id, last_reminder_at, reminder_count, last_kick_at)
            VALUES (%s, %s, %s, 1, NULL)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                last_reminder_at = excluded.last_reminder_at,
                reminder_count = COALESCE(inactivity_user_state.reminder_count, 0) + 1
            """,
            (guild_id, user_id, ts_iso),
        )

    async def mark_user_kicked(self, guild_id: str, user_id: str, ts_iso: str) -> None:
        await self.execute(
            """
            INSERT INTO inactivity_user_state (guild_id, user_id, last_reminder_at, reminder_count, last_kick_at)
            VALUES (%s, %s, NULL, 0, %s)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                last_kick_at = excluded.last_kick_at
            """,
            (guild_id, user_id, ts_iso),
        )

    async def add_temp_ban(self, guild_id: str, user_id: str, unban_at: str, reason: str | None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO temp_bans (guild_id, user_id, unban_at, reason, created_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                unban_at = excluded.unban_at,
                reason = excluded.reason
            """,
            (guild_id, user_id, unban_at, reason, now),
        )

    async def list_due_temp_unbans(self, now_iso: str) -> list[dict[str, Any]]:
        return await self.fetchall("SELECT guild_id, user_id, unban_at, reason, created_at FROM temp_bans WHERE unban_at <= %s ORDER BY unban_at ASC NULLS FIRST", (now_iso,))

    async def list_due_manual_grace(self, now_iso: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT ma.*
            FROM moderation_actions AS ma
            WHERE ma.action_type = 'grace'
              AND ma.expires_at IS NOT NULL
              AND ma.expires_at <= %s
              AND NOT EXISTS (
                  SELECT 1
                  FROM moderation_actions AS rev
                  WHERE rev.guild_id = ma.guild_id
                    AND rev.user_id = ma.user_id
                    AND rev.action_type = 'ungrace'
                    AND rev.created_at >= ma.created_at
              )
            ORDER BY ma.expires_at ASC NULLS FIRST
            """,
            (now_iso,),
        )

    async def remove_temp_ban(self, guild_id: str, user_id: str) -> None:
        await self.execute("DELETE FROM temp_bans WHERE guild_id = %s AND user_id = %s", (guild_id, user_id))

    async def clear_user_ban_state(self, guild_id: str, user_id: str) -> None:
        async with self.transaction() as tx:
            await tx.execute("DELETE FROM temp_bans WHERE guild_id = %s AND user_id = %s", (guild_id,user_id))
            await tx.execute("UPDATE inactivity_user_state SET last_kick_at = NULL WHERE guild_id = %s AND user_id = %s", (guild_id,user_id))

    async def revoke_user_grace_state(self, guild_id: str, user_id: str, *, now_iso: str | None = None) -> None:
        now_value = now_iso or datetime.now(timezone.utc).isoformat()
        async with self.transaction() as tx:
            await tx.execute(
                """
                UPDATE inactivity_user_state
                SET last_reminder_at = NULL
                WHERE guild_id = %s AND user_id = %s
                """,
                (guild_id, user_id),
            )
            await tx.execute(
                """
                UPDATE moderation_actions
                SET expires_at = %s
                WHERE guild_id = %s
                  AND user_id = %s
                  AND action_type IN ('grace', 'inactive_grace')
                  AND expires_at IS NOT NULL
                  AND expires_at > %s
                """,
                (now_value, guild_id, user_id, now_value),
            )

    async def log_moderation_action(
        self,
        *,
        guild_id: str,
        user_id: str,
        moderator_id: str | None,
        action_type: str,
        reason: str | None,
        duration_seconds: int | None = None,
        expires_at: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        action_id = str(uuid.uuid4())
        created_at = datetime.now(timezone.utc).isoformat()
        duration_days = None
        if duration_seconds is not None:
            duration_days = max(1, int(duration_seconds // 86400))
        await self.execute(
            """
            INSERT INTO moderation_actions (
                id, guild_id, user_id, moderator_id, action_type, reason, duration_seconds, duration_days, expires_at, created_at, metadata_json
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                action_id, guild_id, user_id, moderator_id, action_type, reason, duration_seconds, duration_days, expires_at, created_at, json.dumps(metadata or {}, ensure_ascii=False),
            ),
        )
        return action_id

    async def insert_member_flow_event(
        self,
        *,
        guild_id: str,
        user_id: str,
        event_type_key: str,
        occurred_at: str | None = None,
        moderator_id: str | None = None,
        reason: str | None = None,
        duration_seconds: int | None = None,
        expires_at: str | None = None,
        source: str,
        source_ref: str | None = None,
        operation_id: str | None = None,
        visible_in_greetings: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if event_type_key not in _MEMBER_FLOW_EVENT_TYPES:
            raise ValueError(f"Unsupported member flow event type: {event_type_key}")

        event_id = str(uuid.uuid4())
        occurred_at_value = occurred_at or datetime.now(timezone.utc).isoformat()
        await self.execute(
            """
            INSERT INTO member_flow_events (
                id,
                guild_id,
                user_id,
                event_type_key,
                occurred_at,
                moderator_id,
                reason,
                duration_seconds,
                expires_at,
                source,
                source_ref,
                operation_id,
                visible_in_greetings,
                metadata_json
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(source, source_ref) DO NOTHING
            """,
            (
                event_id,
                guild_id,
                user_id,
                event_type_key,
                occurred_at_value,
                moderator_id,
                reason,
                duration_seconds,
                expires_at,
                source,
                source_ref,
                operation_id,
                int(visible_in_greetings),
                json.dumps(metadata or {}, ensure_ascii=False),
            ),
        )

        row: dict[str, Any] | None
        if source_ref is not None:
            row = await self.find_member_flow_event_by_source_ref(source=source, source_ref=source_ref)
        else:
            stored_row = await self.fetchone("SELECT * FROM member_flow_events WHERE id = %s", (event_id,))
            row = self._normalize_member_flow_event_row(stored_row) if stored_row is not None else None
        if row is None:
            raise RuntimeError("Unable to load member flow event after insert")
        return row

    async def find_member_flow_event_by_source_ref(self, *, source: str, source_ref: str) -> dict[str, Any] | None:
        row = await self.fetchone(
            """
            SELECT *
            FROM member_flow_events
            WHERE source = %s AND source_ref = %s
            LIMIT 1
            """,
            (source, source_ref),
        )
        if row is None:
            return None
        return self._normalize_member_flow_event_row(row)

    async def count_member_flow_events_for_user(
        self,
        guild_id: str,
        user_id: str,
        event_type_key: str,
        *,
        visible_only: bool = True,
    ) -> int:
        if event_type_key not in _MEMBER_FLOW_EVENT_TYPES:
            raise ValueError(f"Unsupported member flow event type: {event_type_key}")

        params: list[Any] = [guild_id, user_id, event_type_key]
        visibility_clause = ""
        if visible_only:
            visibility_clause = " AND visible_in_greetings = 1"
        row = await self.fetchone(
            f"""
            SELECT COUNT(*) AS total
            FROM member_flow_events
            WHERE guild_id = %s
              AND user_id = %s
              AND event_type_key = %s
              {visibility_clause}
            """,
            tuple(params),
        )
        return int(row["total"] if row is not None else 0)

    async def list_recent_visible_departures(self, guild_id: str, user_id: str, since_iso: str) -> list[dict[str, Any]]:
        placeholders = ", ".join("%s" for _ in _MEMBER_FLOW_VISIBLE_DEPARTURE_TYPES)
        rows = await self.fetchall(
            f"""
            SELECT *
            FROM member_flow_events
            WHERE guild_id = %s
              AND user_id = %s
              AND visible_in_greetings = 1
              AND occurred_at >= %s
              AND event_type_key IN ({placeholders})
            ORDER BY occurred_at DESC NULLS LAST
            """,
            (guild_id, user_id, since_iso, *_MEMBER_FLOW_VISIBLE_DEPARTURE_TYPES),
        )
        return [self._normalize_member_flow_event_row(row) for row in rows]

    async def list_member_flow_events_by_operation_id(self, guild_id: str, operation_id: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT *
            FROM member_flow_events
            WHERE guild_id = %s
              AND operation_id = %s
            ORDER BY occurred_at ASC NULLS FIRST, id ASC NULLS FIRST
            """,
            (guild_id, operation_id),
        )
        return [self._normalize_member_flow_event_row(row) for row in rows]

    async def hide_member_flow_events(
        self,
        guild_id: str,
        user_id: str,
        event_type_keys: list[str] | tuple[str, ...],
        *,
        since_iso: str | None = None,
        operation_id: str | None = None,
    ) -> int:
        normalized_types = [event_type for event_type in event_type_keys if event_type in _MEMBER_FLOW_EVENT_TYPES]
        if not normalized_types:
            return 0

        where_clauses = [
            "guild_id = %s",
            "user_id = %s",
            "visible_in_greetings = 1",
        ]
        params: list[Any] = [guild_id, user_id]

        if since_iso is not None:
            where_clauses.append("occurred_at >= %s")
            params.append(since_iso)

        if operation_id is not None:
            where_clauses.append("operation_id = %s")
            params.append(operation_id)

        placeholders = ", ".join("%s" for _ in normalized_types)
        where_clauses.append(f"event_type_key IN ({placeholders})")
        params.extend(normalized_types)

        return await self.execute(
            f"""
            UPDATE member_flow_events
            SET visible_in_greetings = 0
            WHERE {" AND ".join(where_clauses)}
            """,
            tuple(params),
        )

    async def list_recent_kicked_users(self, guild_id: str, *, limit: int = 25) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT * FROM moderation_actions
            WHERE guild_id = %s AND action_type IN ('kick', 'inactive_kick')
            ORDER BY created_at DESC NULLS LAST
            LIMIT %s
            """,
            (guild_id, int(limit)),
        )

    async def list_active_tempbans(
        self,
        guild_id: str,
        *,
        now_iso: str | None = None,
        created_from_iso: str | None = None,
        created_to_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        now_value = now_iso or datetime.now(timezone.utc).isoformat()
        created_from_value = str(created_from_iso).strip() if created_from_iso else None
        created_to_value = str(created_to_iso).strip() if created_to_iso else None
        return await self.fetchall(
            """
            SELECT tb.guild_id, tb.user_id, tb.unban_at AS expires_at, tb.reason, tb.created_at, ma.action_type, ma.moderator_id
            FROM temp_bans AS tb
            LEFT JOIN moderation_actions AS ma
              ON ma.guild_id = tb.guild_id
             AND ma.user_id = tb.user_id
             AND ma.created_at = (
                 SELECT MAX(created_at) FROM moderation_actions
                 WHERE guild_id = tb.guild_id AND user_id = tb.user_id AND action_type IN ('tempban', 'inactive_tempban')
            )
            WHERE tb.guild_id = %s AND tb.unban_at > %s
              AND (CAST(%s AS text) IS NULL OR tb.created_at >= %s)
              AND (CAST(%s AS text) IS NULL OR tb.created_at <= %s)
            ORDER BY tb.unban_at ASC NULLS FIRST
            """,
            (
                guild_id,
                now_value,
                created_from_value,
                created_from_value,
                created_to_value,
                created_to_value,
            ),
        )

    async def list_active_grace_users(
        self,
        guild_id: str,
        *,
        now_iso: str | None = None,
        created_from_iso: str | None = None,
        created_to_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        now_value = now_iso or datetime.now(timezone.utc).isoformat()
        created_from_value = str(created_from_iso).strip() if created_from_iso else None
        created_to_value = str(created_to_iso).strip() if created_to_iso else None
        return await self.fetchall(
            """
            SELECT * FROM moderation_actions
            WHERE guild_id = %s
              AND action_type IN ('grace', 'inactive_grace')
              AND expires_at IS NOT NULL
              AND expires_at > %s
              AND (CAST(%s AS text) IS NULL OR created_at >= %s)
              AND (CAST(%s AS text) IS NULL OR created_at <= %s)
            ORDER BY expires_at ASC NULLS FIRST
            """,
            (
                guild_id,
                now_value,
                created_from_value,
                created_from_value,
                created_to_value,
                created_to_value,
            ),
        )

    async def list_active_bans(
        self,
        guild_id: str,
        *,
        limit: int = 25,
        created_from_iso: str | None = None,
        created_to_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        created_from_value = str(created_from_iso).strip() if created_from_iso else None
        created_to_value = str(created_to_iso).strip() if created_to_iso else None
        return await self.fetchall(
            """
            SELECT ma.*
            FROM moderation_actions AS ma
            WHERE ma.guild_id = %s
              AND ma.action_type = 'ban'
              AND (CAST(%s AS text) IS NULL OR ma.created_at >= %s)
              AND (CAST(%s AS text) IS NULL OR ma.created_at <= %s)
              AND NOT EXISTS (
                  SELECT 1 FROM moderation_actions AS later
                  WHERE later.guild_id = ma.guild_id
                    AND later.user_id = ma.user_id
                    AND later.action_type = 'unban'
                    AND later.created_at > ma.created_at
              )
            ORDER BY ma.created_at DESC NULLS LAST
            LIMIT %s
            """,
            (
                guild_id,
                created_from_value,
                created_from_value,
                created_to_value,
                created_to_value,
                int(limit),
            ),
        )

    async def upsert_aura_rolling_on_message(self, *, guild_id: str, user_id: str, window_key: str, ts: str, unique_increment: int) -> None:
        await self.execute(
            """
            INSERT INTO aura_user_rolling_stats (guild_id, user_id, window_key, msg_count, unique_interactions, quality_counter, last_activity_at)
            VALUES (%s, %s, %s, 1, %s, 1, %s)
            ON CONFLICT(guild_id, user_id, window_key) DO UPDATE SET
                msg_count = aura_user_rolling_stats.msg_count + 1,
                unique_interactions = aura_user_rolling_stats.unique_interactions + excluded.unique_interactions,
                quality_counter = aura_user_rolling_stats.quality_counter + 1,
                last_activity_at = excluded.last_activity_at
            """,
            (guild_id, user_id, window_key, max(unique_increment, 1), ts),
        )

    async def upsert_aura_rolling_on_barcello(self, *, guild_id: str, user_id: str, window_key: str, ts: str, invigorate: bool) -> None:
        col = "invigorate_events" if invigorate else "degrade_events"
        await self.execute(
            f"""
            INSERT INTO aura_user_rolling_stats (guild_id, user_id, window_key, {col}, last_activity_at)
            VALUES (%s, %s, %s, 1, %s)
            ON CONFLICT(guild_id, user_id, window_key) DO UPDATE SET
                {col} = aura_user_rolling_stats.{col} + 1,
                last_activity_at = excluded.last_activity_at
            """,
            (guild_id, user_id, window_key, ts),
        )

    async def fetch_recent_active_users(self, guild_id: str, ts: str, minutes: int = 30) -> list[str]:
        end_dt = datetime.fromisoformat(ts)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        start_ts = (end_dt - timedelta(minutes=minutes)).isoformat()
        rows = await self.fetchall(
            """
            SELECT DISTINCT author_id FROM messages
            WHERE guild_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, start_ts, end_dt.isoformat()),
        )
        return [str(r["author_id"]) for r in rows if r["author_id"]]

    async def upsert_aura_user_profile(self, *, guild_id: str, user_id: str, eligible: int, eligibility_reason: str, role_tier: str, last_computed_at: str) -> None:
        await self.execute(
            """
            INSERT INTO aura_user_profile (guild_id, user_id, eligible, eligibility_reason, role_tier, last_computed_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                eligible = excluded.eligible,
                eligibility_reason = excluded.eligibility_reason,
                role_tier = excluded.role_tier,
                last_computed_at = excluded.last_computed_at
            """,
            (guild_id, user_id, int(eligible), eligibility_reason, role_tier, last_computed_at),
        )

    async def fetch_aura_metrics(self, guild_id: str, user_id: str, start_ts: str, end_ts: str, *, channel_id: str | None = None) -> dict[str, int]:
        params: list[str] = [guild_id, user_id, start_ts, end_ts]
        extra = ""
        if channel_id:
            extra = " AND channel_id = %s"
            params.append(channel_id)
        msg_row = await self.fetchone(
            f"""
            SELECT COUNT(*) AS msg_count,
                   SUM(CASE WHEN reply_to_message_id IS NOT NULL THEN 1 ELSE 0 END) AS replied
            FROM messages
            WHERE guild_id = %s AND author_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0 {extra}
            """,
            tuple(params),
        )
        rolling_row = await self.fetchone(
            """
            SELECT SUM(unique_interactions) AS unique_interactions,
                   SUM(degrade_events) AS degrade_events,
                   SUM(invigorate_events) AS invigorate_events,
                   SUM(quality_counter) AS quality_counter
            FROM aura_user_rolling_stats
            WHERE guild_id = %s AND user_id = %s
            """,
            (guild_id, user_id),
        )
        return {
            "msg_count": int(msg_row["msg_count"] or 0) if msg_row else 0,
            "reply_received": int(msg_row["replied"] or 0) if msg_row else 0,
            "unique_interactions": int(rolling_row["unique_interactions"] or 0) if rolling_row else 0,
            "degrade_events": int(rolling_row["degrade_events"] or 0) if rolling_row else 0,
            "invigorate_events": int(rolling_row["invigorate_events"] or 0) if rolling_row else 0,
            "quality_counter": int(rolling_row["quality_counter"] or 0) if rolling_row else 0,
        }

    async def count_user_messages_for_day(self, guild_id: str, user_id: str, day_iso: str) -> int:
        row = await self.fetchone(
            """
            SELECT COUNT(*) AS cnt
            FROM messages
            WHERE guild_id = %s AND author_id = %s AND substr(ts, 1, 10) = %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, user_id, day_iso),
        )
        return int(row["cnt"] or 0) if row else 0

    async def count_user_distinct_channels_for_day(self, guild_id: str, user_id: str, day_iso: str) -> int:
        row = await self.fetchone(
            """
            SELECT COUNT(DISTINCT channel_id) AS cnt
            FROM messages
            WHERE guild_id = %s AND author_id = %s AND substr(ts, 1, 10) = %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, user_id, day_iso),
        )
        return int(row["cnt"] or 0) if row else 0

    async def count_recent_user_messages_with_same_content(
        self,
        *,
        guild_id: str,
        user_id: str,
        content: str,
        until_ts: str,
        lookback_minutes: int = 5,
    ) -> int:
        end_dt = datetime.fromisoformat(until_ts)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        start_ts = (end_dt - timedelta(minutes=max(1, int(lookback_minutes)))).isoformat()
        row = await self.fetchone(
            """
            SELECT COUNT(*) AS cnt
            FROM messages
            WHERE guild_id = %s AND author_id = %s
              AND ts >= %s AND ts <= %s
              AND COALESCE(is_deleted, 0) = 0
              AND LOWER(TRIM(COALESCE(content, ''))) = LOWER(TRIM(%s))
            """,
            (guild_id, user_id, start_ts, end_dt.isoformat(), content),
        )
        return int(row["cnt"] or 0) if row else 0

    async def count_guild_good_morning_before(self, guild_id: str, day_iso: str, before_ts: str, keywords: list[str]) -> int:
        rows = await self.fetchall(
            """
            SELECT content FROM messages
            WHERE guild_id = %s AND substr(ts, 1, 10) = %s AND ts < %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, day_iso, before_ts),
        )
        lowered = [str(k).lower() for k in keywords if str(k).strip()]
        count = 0
        for row in rows:
            content = str(row["content"] or "").lower()
            if any(k in content for k in lowered):
                count += 1
        return count

    async def fetch_user_channels_in_range(self, guild_id: str, user_id: str, start_ts: str, end_ts: str) -> list[str]:
        rows = await self.fetchall(
            """
            SELECT DISTINCT channel_id FROM messages
            WHERE guild_id = %s AND author_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, user_id, start_ts, end_ts),
        )
        return [str(r["channel_id"]) for r in rows if r["channel_id"]]

    async def insert_aura_ledger_event(
        self,
        guild_id: str,
        user_id: str,
        channel_id: str | None,
        ts: str,
        reason_code: str,
        delta_points: int,
        meta: dict[str, Any],
        *,
        event_id: str | None = None,
    ) -> str:
        ledger_id = (event_id or uuid.uuid4().hex).strip() or uuid.uuid4().hex
        await self.execute(
            "INSERT INTO aura_events_ledger (id, guild_id, user_id, channel_id, ts, reason_code, delta_points, meta_json) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (ledger_id, guild_id, user_id, channel_id, ts, reason_code, delta_points, json.dumps(meta)),
        )
        return ledger_id

    async def aura_ledger_event_already_recorded(
        self,
        *,
        guild_id: str,
        user_id: str,
        reason_code: str,
        message_id: str,
        source_event: str,
        mission_id: str | None = None,
    ) -> bool:
        rows = await self.fetchall(
            """
            SELECT COALESCE(meta_json, '{}') AS meta_json
            FROM aura_events_ledger
            WHERE guild_id = %s AND user_id = %s AND reason_code = %s
            ORDER BY ts DESC NULLS LAST
            LIMIT 200
            """,
            (guild_id, user_id, reason_code),
        )
        for row in rows:
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if str(meta.get("message_id") or "") != message_id:
                continue
            if str(meta.get("source_event") or "") != source_event:
                continue
            if mission_id is not None and str(meta.get("mission_id") or "") != mission_id:
                continue
            return True
        return False

    async def fetch_aura_ledger_aggregate(self, guild_id: str, user_id: str, start_ts: str, end_ts: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT reason_code, SUM(delta_points) AS total
            FROM aura_events_ledger
            WHERE guild_id = %s AND user_id = %s AND ts >= %s AND ts <= %s
            GROUP BY reason_code
            ORDER BY total DESC NULLS LAST
            """,
            (guild_id, user_id, start_ts, end_ts),
        )
        return [{"reason_code": str(r["reason_code"]), "total": int(r["total"] or 0)} for r in rows]

    async def fetch_aura_ledger_events(self, guild_id: str, user_id: str, start_ts: str, end_ts: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT channel_id, ts, reason_code, delta_points, COALESCE(meta_json, '{}') AS meta_json
            FROM aura_events_ledger
            WHERE guild_id = %s AND user_id = %s AND ts >= %s AND ts <= %s
            ORDER BY ts DESC NULLS LAST
            """,
            (guild_id, user_id, start_ts, end_ts),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            meta_raw = row["meta_json"] or "{}"
            try:
                meta = json.loads(meta_raw)
            except json.JSONDecodeError:
                meta = {}
            out.append(
                {
                    "guild_id": guild_id,
                    "user_id": user_id,
                    "channel_id": str(row["channel_id"]) if row["channel_id"] else None,
                    "message_id": str(meta.get("message_id")) if meta.get("message_id") else None,
                    "ts": str(row["ts"]),
                    "reason_code": str(row["reason_code"]),
                    "delta_points": int(row["delta_points"] or 0),
                    "meta": meta,
                }
            )
        return out

    async def fetch_aura_ledger_report(self, guild_id: str, start_ts: str, end_ts: str) -> dict[str, Any]:
        totals = await self.fetchone(
            """
            SELECT
                SUM(CASE WHEN delta_points > 0 THEN delta_points ELSE 0 END) AS total_positive,
                SUM(CASE WHEN delta_points < 0 THEN delta_points ELSE 0 END) AS total_negative,
                COUNT(DISTINCT user_id) AS users_count
            FROM aura_events_ledger
            WHERE guild_id = %s AND ts >= %s AND ts <= %s
            """,
            (guild_id, start_ts, end_ts),
        )
        by_user = await self.fetchall(
            """
            SELECT user_id, SUM(delta_points) AS total
            FROM aura_events_ledger
            WHERE guild_id = %s AND ts >= %s AND ts <= %s
            GROUP BY user_id
            ORDER BY total DESC NULLS LAST
            LIMIT 10
            """,
            (guild_id, start_ts, end_ts),
        )
        by_reason = await self.fetchall(
            """
            SELECT reason_code, SUM(delta_points) AS total, COUNT(*) AS cnt
            FROM aura_events_ledger
            WHERE guild_id = %s AND ts >= %s AND ts <= %s
            GROUP BY reason_code
            ORDER BY ABS(SUM(delta_points)) DESC NULLS LAST
            LIMIT 10
            """,
            (guild_id, start_ts, end_ts),
        )
        by_channel = await self.fetchall(
            """
            SELECT channel_id, COUNT(*) AS cnt
            FROM aura_events_ledger
            WHERE guild_id = %s AND ts >= %s AND ts <= %s
            GROUP BY channel_id
            ORDER BY cnt DESC NULLS LAST
            LIMIT 10
            """,
            (guild_id, start_ts, end_ts),
        )

        positives = [{"user_id": str(row["user_id"]), "total": int(row["total"] or 0)} for row in by_user if int(row["total"] or 0) > 0][:5]
        negatives = [
            {"user_id": str(row["user_id"]), "total": int(row["total"] or 0)}
            for row in sorted(by_user, key=lambda x: int(x["total"] or 0))
            if int(row["total"] or 0) < 0
        ][:5]

        return {
            "totals": {
                "positive": int((totals["total_positive"] if totals else 0) or 0),
                "negative": int((totals["total_negative"] if totals else 0) or 0),
                "users_count": int((totals["users_count"] if totals else 0) or 0),
            },
            "top_positive": positives,
            "top_negative": negatives,
            "by_reason": [
                {"reason_code": str(r["reason_code"]), "total": int(r["total"] or 0), "count": int(r["cnt"] or 0)}
                for r in by_reason
            ],
            "by_channel": [{"channel_id": str(r["channel_id"]) if r["channel_id"] else None, "count": int(r["cnt"] or 0)} for r in by_channel],
        }

    async def fetch_aura_channel_ledger_report(self, guild_id: str, channel_id: str, start_ts: str, end_ts: str) -> dict[str, Any]:
        totals = await self.fetchone(
            """
            SELECT
                SUM(CASE WHEN delta_points > 0 THEN delta_points ELSE 0 END) AS total_positive,
                SUM(CASE WHEN delta_points < 0 THEN delta_points ELSE 0 END) AS total_negative,
                COUNT(DISTINCT user_id) AS users_count
            FROM aura_events_ledger
            WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND ts <= %s
            """,
            (guild_id, channel_id, start_ts, end_ts),
        )
        by_reason = await self.fetchall(
            """
            SELECT reason_code, SUM(delta_points) AS total, COUNT(*) AS cnt
            FROM aura_events_ledger
            WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND ts <= %s
            GROUP BY reason_code
            ORDER BY ABS(SUM(delta_points)) DESC NULLS LAST
            LIMIT 20
            """,
            (guild_id, channel_id, start_ts, end_ts),
        )
        return {
            "totals": {
                "positive": int((totals["total_positive"] if totals else 0) or 0),
                "negative": int((totals["total_negative"] if totals else 0) or 0),
                "users_count": int((totals["users_count"] if totals else 0) or 0),
            },
            "by_reason": [
                {"reason_code": str(r["reason_code"]), "total": int(r["total"] or 0), "count": int(r["cnt"] or 0)}
                for r in by_reason
            ],
        }

    async def fetch_aura_channel_top_users(self, guild_id: str, channel_id: str, start_ts: str, end_ts: str, *, limit: int = 10) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT user_id, SUM(delta_points) AS total
            FROM aura_events_ledger
            WHERE guild_id = %s AND channel_id = %s AND ts >= %s AND ts <= %s
            GROUP BY user_id
            ORDER BY total DESC NULLS LAST, user_id ASC NULLS FIRST
            LIMIT %s
            """,
            (guild_id, channel_id, start_ts, end_ts, max(1, int(limit))),
        )
        return [{"user_id": str(r["user_id"]), "total": int(r["total"] or 0)} for r in rows if r["user_id"]]

    async def fetch_aura_channel_avg_user_karma_score(self, guild_id: str, channel_id: str, start_ts: str, end_ts: str) -> dict[str, Any]:
        row = await self.fetchone(
            """
            WITH per_user AS (
                SELECT
                    l.user_id AS user_id,
                    SUM(CASE WHEN l.delta_points > 0 THEN l.delta_points ELSE 0 END) AS assigned,
                    SUM(CASE WHEN l.delta_points < 0 THEN ABS(l.delta_points) ELSE 0 END) AS revoked
                FROM aura_events_ledger l
                INNER JOIN aura_user_profile p
                  ON p.guild_id = l.guild_id
                 AND p.user_id = l.user_id
                WHERE l.guild_id = %s
                  AND l.channel_id = %s
                  AND l.ts >= %s AND l.ts <= %s
                  AND p.eligible = 1
                  AND COALESCE(NULLIF(TRIM(p.role_tier), ''), 'unknown') IN ('role1', 'role2')
                GROUP BY l.user_id
            ),
            per_user_scores AS (
                SELECT
                    user_id,
                    assigned,
                    revoked,
                    CASE
                        WHEN (assigned + revoked) > 0 THEN (CAST(assigned AS DOUBLE PRECISION) - CAST(revoked AS DOUBLE PRECISION)) / CAST((assigned + revoked) AS DOUBLE PRECISION)
                        ELSE NULL
                    END AS karma_score
                FROM per_user
            )
            SELECT
                AVG(karma_score) AS avg_score,
                COUNT(*) AS participants_count
            FROM per_user_scores
            WHERE karma_score IS NOT NULL
            """,
            (guild_id, channel_id, start_ts, end_ts),
        )
        if not row:
            return {"avg_score": None, "participants_count": 0}
        return {
            "avg_score": float(row["avg_score"]) if row["avg_score"] is not None else None,
            "participants_count": int(row["participants_count"] or 0),
        }

    async def fetch_aura_channel_users_with_history_before(
        self,
        guild_id: str,
        channel_id: str,
        before_ts: str,
        user_ids: list[str],
    ) -> set[str]:
        clean_ids = [str(uid) for uid in user_ids if str(uid).strip()]
        if not clean_ids:
            return set()
        placeholders = ",".join("%s" for _ in clean_ids)
        rows = await self.fetchall(
            f"""
            SELECT DISTINCT user_id
            FROM aura_events_ledger
            WHERE guild_id = %s
              AND channel_id = %s
              AND ts < %s
              AND user_id IN ({placeholders})
            """,
            (guild_id, channel_id, before_ts, *clean_ids),
        )
        result: set[str] = set()
        for row in rows:
            try:
                user_id = row["user_id"]
            except (KeyError, IndexError):
                logger.warning(
                    "fetch_aura_channel_users_with_history_before row missing user_id guild=%s channel=%s row_type=%s",
                    guild_id,
                    channel_id,
                    type(row).__name__,
                )
                continue
            if user_id:
                result.add(str(user_id))
        return result

    async def has_aura_channel_history_before(self, guild_id: str, channel_id: str, before_ts: str) -> bool:
        row = await self.fetchone(
            """
            SELECT 1 AS has_rows
            FROM aura_events_ledger
            WHERE guild_id = %s AND channel_id = %s AND ts < %s
            LIMIT 1
            """,
            (guild_id, channel_id, before_ts),
        )
        if not row:
            return False
        try:
            return bool(row["has_rows"])
        except (KeyError, IndexError):
            logger.warning(
                "has_aura_channel_history_before row missing has_rows guild=%s channel=%s row_type=%s",
                guild_id,
                channel_id,
                type(row).__name__,
            )
            return False

    async def fetch_aura_channel_mission_stats(self, guild_id: str, channel_id: str, start_ts: str, end_ts: str) -> dict[str, int]:
        assigned_rows = await self.fetchall(
            """
            SELECT
                COALESCE(p.role_tier, 'unknown') AS role_tier,
                COUNT(*) AS assigned_count
            FROM aura_mission_assignments a
            LEFT JOIN aura_user_profile p
              ON p.guild_id = a.guild_id AND p.user_id = a.user_id
            WHERE a.guild_id = %s
              AND a.assigned_at >= %s AND a.assigned_at <= %s
              AND EXISTS (
                SELECT 1
                FROM aura_events_ledger l
                WHERE l.guild_id = a.guild_id
                  AND l.user_id = a.user_id
                  AND l.channel_id = %s
                  AND l.ts >= %s AND l.ts <= %s
              )
            GROUP BY COALESCE(p.role_tier, 'unknown')
            """,
            (guild_id, start_ts, end_ts, channel_id, start_ts, end_ts),
        )

        completed_rows = await self.fetchall(
            """
            SELECT
                COALESCE(p.role_tier, 'unknown') AS role_tier,
                COUNT(DISTINCT l.user_id) AS completed_count
            FROM aura_events_ledger l
            LEFT JOIN aura_user_profile p
              ON p.guild_id = l.guild_id AND p.user_id = l.user_id
            WHERE l.guild_id = %s
              AND l.channel_id = %s
              AND l.ts >= %s AND l.ts <= %s
              AND l.reason_code = 'mission_completed'
            GROUP BY COALESCE(p.role_tier, 'unknown')
            """,
            (guild_id, channel_id, start_ts, end_ts),
        )

        eligible_rows = await self.fetchall(
            """
            SELECT
                COALESCE(p.role_tier, 'unknown') AS role_tier,
                COUNT(DISTINCT p.user_id) AS eligible_count
            FROM aura_user_profile p
            JOIN aura_mission_assignments a
              ON a.guild_id = p.guild_id AND a.user_id = p.user_id
            WHERE p.guild_id = %s
              AND p.eligible = 1
              AND a.assigned_at >= %s AND a.assigned_at <= %s
              AND EXISTS (
                SELECT 1
                FROM aura_events_ledger l
                WHERE l.guild_id = p.guild_id
                  AND l.user_id = p.user_id
                  AND l.channel_id = %s
                  AND l.ts >= %s AND l.ts <= %s
              )
            GROUP BY COALESCE(p.role_tier, 'unknown')
            """,
            (guild_id, start_ts, end_ts, channel_id, start_ts, end_ts),
        )

        assigned_by_role = {str(r['role_tier']): int(r['assigned_count'] or 0) for r in assigned_rows}
        completed_by_role = {str(r['role_tier']): int(r['completed_count'] or 0) for r in completed_rows}
        eligible_by_role = {str(r['role_tier']): int(r['eligible_count'] or 0) for r in eligible_rows}

        return {
            'assigned_role1': assigned_by_role.get('role1', 0),
            'assigned_role2': assigned_by_role.get('role2', 0),
            'completed_role1': completed_by_role.get('role1', 0),
            'completed_role2': completed_by_role.get('role2', 0),
            'eligible_role1': eligible_by_role.get('role1', 0),
            'eligible_role2': eligible_by_role.get('role2', 0),
        }

    async def get_channel_name_map(self, guild_id: str) -> dict[str, str]:
        rows = await self.fetchall("SELECT channel_id, name FROM channels WHERE guild_id = %s", (guild_id,))
        return {str(r["channel_id"]): f"#{str(r['name'])}" for r in rows if r["channel_id"]}

    async def get_member_name_map(self, guild_id: str) -> dict[str, str]:
        rows = await self.fetchall("SELECT user_id, nickname FROM guild_memberships WHERE guild_id = %s", (guild_id,))
        out: dict[str, str] = {}
        for row in rows:
            uid = str(row["user_id"])
            nick = str(row["nickname"] or "").strip()
            out[uid] = nick or uid
        return out

    async def assign_aura_mission(
        self,
        *,
        guild_id: str,
        user_id: str,
        mission_id: str,
        assigned_at: str,
        due_date: str,
        reward_points: int,
        meta: dict[str, Any] | None = None,
    ) -> None:
        await self.execute(
            """
            INSERT INTO aura_mission_assignments (guild_id, user_id, mission_id, assigned_at, due_date, status, completed_at, reward_points, meta_json)
            VALUES (%s, %s, %s, %s, %s, 'assigned', NULL, %s, %s)
            """,
            (guild_id, user_id, mission_id, assigned_at, due_date, int(reward_points), json.dumps(meta or {})),
        )

    async def complete_aura_mission(self, *, guild_id: str, user_id: str, mission_id: str, assigned_at: str, completed_at: str) -> None:
        await self.execute(
            """
            UPDATE aura_mission_assignments
            SET status = 'completed', completed_at = %s
            WHERE guild_id = %s AND user_id = %s AND mission_id = %s AND assigned_at = %s AND status = 'assigned'
            """,
            (completed_at, guild_id, user_id, mission_id, assigned_at),
        )

    async def expire_aura_missions(self, *, guild_id: str, user_id: str, now_ts: str) -> None:
        await self.execute(
            """
            UPDATE aura_mission_assignments
            SET status = 'expired'
            WHERE guild_id = %s AND user_id = %s AND status = 'assigned' AND due_date < %s
            """,
            (guild_id, user_id, now_ts),
        )

    async def list_aura_missions_for_user(self, guild_id: str, user_id: str, start_ts: str, end_ts: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT *
            FROM aura_mission_assignments
            WHERE guild_id = %s AND user_id = %s AND assigned_at >= %s AND assigned_at <= %s
            ORDER BY assigned_at DESC NULLS LAST
            """,
            (guild_id, user_id, start_ts, end_ts),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except json.JSONDecodeError:
                meta = {}
            out.append(
                {
                    "mission_id": str(row["mission_id"]),
                    "assigned_at": str(row["assigned_at"]),
                    "due_date": str(row["due_date"]),
                    "status": str(row["status"]),
                    "completed_at": str(row["completed_at"]) if row["completed_at"] else None,
                    "reward_points": int(row["reward_points"] or 0),
                    "meta": meta,
                }
            )
        return out

    async def fetch_aura_mission_stats(self, guild_id: str, start_ts: str, end_ts: str) -> dict[str, int]:
        row = await self.fetchone(
            """
            SELECT
                COUNT(*) AS assigned_count,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_count,
                SUM(CASE WHEN status = 'assigned' THEN 1 ELSE 0 END) AS pending_count,
                COUNT(DISTINCT user_id) AS users_count
            FROM aura_mission_assignments
            WHERE guild_id = %s AND assigned_at >= %s AND assigned_at <= %s
            """,
            (guild_id, start_ts, end_ts),
        )
        if not row:
            return {"assigned_count": 0, "completed_count": 0, "pending_count": 0, "users_count": 0}
        return {
            "assigned_count": int(row["assigned_count"] or 0),
            "completed_count": int(row["completed_count"] or 0),
            "pending_count": int(row["pending_count"] or 0),
            "users_count": int(row["users_count"] or 0),
        }

    async def fetch_aura_ledger_events_for_guild(self, guild_id: str, start_ts: str, end_ts: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT *
            FROM aura_events_ledger
            WHERE guild_id = %s AND ts >= %s AND ts <= %s
            ORDER BY ts ASC NULLS FIRST
            """,
            (guild_id, start_ts, end_ts),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except json.JSONDecodeError:
                meta = {}
            out.append(
                {
                    "guild_id": str(row["guild_id"]),
                    "user_id": str(row["user_id"]),
                    "channel_id": str(row["channel_id"]) if row["channel_id"] else None,
                    "ts": str(row["ts"]),
                    "reason_code": str(row["reason_code"]),
                    "delta_points": int(row["delta_points"] or 0),
                    "meta": meta,
                }
            )
        return out

    async def fetch_aura_user_reason_totals(self, guild_id: str, user_id: str, start_ts: str, end_ts: str) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT reason_code, SUM(delta_points) AS total
            FROM aura_events_ledger
            WHERE guild_id = %s AND user_id = %s AND ts >= %s AND ts <= %s
            GROUP BY reason_code
            ORDER BY ABS(SUM(delta_points)) DESC NULLS LAST
            LIMIT 3
            """,
            (guild_id, user_id, start_ts, end_ts),
        )
        return [{"reason_code": str(r["reason_code"]), "total": int(r["total"] or 0)} for r in rows]

    async def sum_aura_points(self, guild_id: str, user_id: str, *, channel_id: str | None = None) -> int:
        row = await self.fetchone(
            """
            SELECT SUM(delta_points) AS total
            FROM aura_events_ledger
            WHERE guild_id = %s AND user_id = %s
              AND ((channel_id IS NULL AND CAST(%s AS text) IS NULL) OR channel_id = %s)
            """,
            (guild_id, user_id, channel_id, channel_id),
        )
        return int(row["total"] or 0) if row else 0

    async def upsert_archetype_profile(self, *, guild_id: str, user_id: str, period_days: int, archetype_scores_json: str, metrics_json: str, computed_at: str) -> None:
        await self.execute(
            """
            INSERT INTO archetype_profiles (guild_id, user_id, period_days, archetype_scores_json, metrics_json, computed_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT(guild_id, user_id, period_days) DO UPDATE SET
                archetype_scores_json = excluded.archetype_scores_json,
                metrics_json = excluded.metrics_json,
                computed_at = excluded.computed_at
            """,
            (guild_id, user_id, period_days, archetype_scores_json, metrics_json, computed_at),
        )

    async def fetch_latest_archetype_profile(self, guild_id: str, user_id: str, period_days: int = 90) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            "SELECT * FROM archetype_profiles WHERE guild_id = %s AND user_id = %s AND period_days = %s ORDER BY computed_at DESC NULLS LAST LIMIT 1",
            (guild_id, user_id, period_days),
        )

    async def list_custom_campaigns_enabled(self, guild_id: str) -> list[dict[str, object]]:
        rows = await self.fetchall(
            """
            SELECT *
            FROM message_campaigns
            WHERE guild_id = %s AND type = 'CUSTOM' AND enabled = 1 AND deleted_at IS NULL
            ORDER BY id ASC NULLS FIRST
            """,
            (guild_id,),
        )
        return [dict(row) for row in rows]

    async def list_campaign_guilds(self) -> list[str]:
        rows = await self.fetchall(
            """
            SELECT DISTINCT guild_id
            FROM message_campaigns
            WHERE enabled = 1 AND deleted_at IS NULL
            """,
        )
        return [row["guild_id"] for row in rows]

    # Native query endpoints for SQL currently owned by other services.
    # The next integration stage connects callers to these named operations.
    async def list_settings_by_prefix(self, prefix: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT key, value FROM settings WHERE LOWER(key) LIKE LOWER(%s) ORDER BY key ASC NULLS FIRST",
            (f"{prefix}%",),
        )

    async def count_open_voice_sessions(self) -> int:
        row = await self.fetchone("SELECT COUNT(*) AS c FROM voice_sessions WHERE ended_ts IS NULL")
        return int(row['c']) if row else 0

    async def get_channel_enabled_value(self, channel_id: str) -> int | None:
        row = await self.fetchone("SELECT enabled FROM channels WHERE channel_id = %s", (channel_id,))
        return int(row['enabled'] or 0) if row else None

    async def delete_expired_qna_followups(self, now_iso: str) -> int:
        return await self.execute("DELETE FROM qna_followup_sessions WHERE expires_at <= %s", (now_iso,))

    async def upsert_qna_followup(self, *, anchor_message_id: str, guild_id: str,
            channel_id: str, user_id: str | None, scope: str, history_json: str,
            model_name: str | None, created_at: str, updated_at: str, expires_at: str) -> None:
        await self.execute(
            """INSERT INTO qna_followup_sessions (
                anchor_message_id, guild_id, channel_id, user_id, scope, history_json,
                model_name, created_at, updated_at, expires_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(anchor_message_id) DO UPDATE SET
                guild_id = excluded.guild_id, channel_id = excluded.channel_id,
                user_id = excluded.user_id, scope = excluded.scope,
                history_json = excluded.history_json, model_name = excluded.model_name,
                updated_at = excluded.updated_at, expires_at = excluded.expires_at""",
            (anchor_message_id,guild_id,channel_id,user_id,scope,history_json,model_name,created_at,updated_at,expires_at),
        )

    async def fetch_qna_followup(self, anchor_message_id: str, now_iso: str) -> dict[str, Any] | None:
        return await self.fetchone(
            """SELECT anchor_message_id, guild_id, channel_id, user_id, scope,
                history_json, model_name, created_at, updated_at
                FROM qna_followup_sessions WHERE anchor_message_id = %s AND expires_at > %s""",
            (anchor_message_id, now_iso),
        )

    async def count_nonbot_channel_messages(self, channel_id: str, start_ts: str, end_ts: str) -> int:
        row = await self.fetchone(
            """SELECT COUNT(*) AS count FROM messages AS m
                LEFT JOIN users AS u ON u.user_id = m.author_id
                WHERE m.channel_id = %s AND m.ts >= %s AND m.ts <= %s
                  AND COALESCE(m.is_deleted, 0) = 0 AND COALESCE(u.is_bot, 0) = 0""",
            (channel_id,start_ts,end_ts),
        )
        return int(row['count']) if row else 0

    async def recent_barcello_activity(self, channel_id: str, start_ts: str, end_ts: str) -> dict[str, Any]:
        row = await self.fetchone(
            """SELECT COUNT(*) AS count, COUNT(DISTINCT author_id) AS authors, MAX(ts) AS last_message_ts
                FROM messages WHERE channel_id = %s AND ts >= %s AND ts <= %s
                AND COALESCE(is_deleted, 0) = 0""",
            (channel_id,start_ts,end_ts),
        )
        return {'count':int(row['count'] or 0) if row else 0,
                'authors':int(row['authors'] or 0) if row else 0,
                'last_message_ts':str(row['last_message_ts'] or '') if row else ''}

    async def fetch_trigger_target_messages(self, channel_id: str, author_id: str, start_ts: str, end_ts: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """SELECT m.ts, m.content, m.message_id, m.guild_id, m.channel_id
                FROM messages AS m LEFT JOIN users AS u ON u.user_id = m.author_id
                WHERE m.channel_id = %s AND m.author_id = %s AND m.ts >= %s AND m.ts <= %s
                  AND COALESCE(m.is_deleted, 0) = 0 AND COALESCE(u.is_bot, 0) = 0
                ORDER BY m.ts ASC NULLS FIRST LIMIT 120""",
            (channel_id,author_id,start_ts,end_ts),
        )

    async def count_canonical_member_flow(self, guild_id: str | None) -> int:
        if guild_id is None:
            row = await self.fetchone("SELECT COUNT(*) AS total FROM member_flow_events")
        else:
            row = await self.fetchone("SELECT COUNT(*) AS total FROM member_flow_events WHERE guild_id = %s", (guild_id,))
        return int(row['total']) if row else 0

    async def list_moderation_backfill_rows(self, guild_id: str | None, action_types: tuple[str, ...]) -> list[dict[str, Any]]:
        if not action_types:
            return []
        marks = ', '.join('%s' for _ in action_types)
        query = f"SELECT * FROM moderation_actions WHERE action_type IN ({marks})"
        params = tuple(action_types)
        if guild_id is not None:
            query += " AND guild_id = %s"
            params += (guild_id,)
        return await self.fetchall(query + " ORDER BY created_at ASC NULLS FIRST, id ASC NULLS FIRST", params)

    async def list_member_join_leave_events(self, guild_id: str | None) -> list[dict[str, Any]]:
        query = "SELECT * FROM events WHERE event_type IN ('member.join', 'member.leave')"
        params: tuple[str, ...] = ()
        if guild_id is not None:
            query += " AND guild_id = %s"
            params = (guild_id,)
        return await self.fetchall(query + " ORDER BY ts ASC NULLS FIRST, id ASC NULLS FIRST", params)

    async def list_temp_ban_backfill_rows(self, guild_id: str | None) -> list[dict[str, Any]]:
        query = "SELECT guild_id, user_id, unban_at, reason, created_at FROM temp_bans"
        params: tuple[str, ...] = ()
        if guild_id is not None:
            query += " WHERE guild_id = %s"
            params = (guild_id,)
        return await self.fetchall(query + " ORDER BY created_at ASC NULLS FIRST", params)

    async def list_inactivity_backfill_rows(self, guild_id: str | None) -> list[dict[str, Any]]:
        query = "SELECT guild_id, user_id, last_reminder_at, reminder_count, last_kick_at FROM inactivity_user_state"
        params: tuple[str, ...] = ()
        if guild_id is not None:
            query += " WHERE guild_id = %s"
            params = (guild_id,)
        return await self.fetchall(query, params)

    async def record_summary_publication_sent(self, table: str, schedule_id: int, now_iso: str) -> None:
        if table not in ('channel_summary_schedule', 'server_summary_schedule'):
            raise ValueError('Not a summary schedule table')
        await self.execute(f'UPDATE {table} SET last_run_at = %s, last_sent_at = %s WHERE id = %s', (now_iso,now_iso,schedule_id))

    async def list_member_display_names(self, guild_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """SELECT gm.user_id, COALESCE(gm.nickname, u.display_name, u.global_name, u.username, gm.user_id) AS display
            FROM guild_memberships gm LEFT JOIN users u ON u.user_id = gm.user_id
            WHERE gm.guild_id = %s""", (guild_id,)
        )

    async def fetch_archetype_metric_rows(self, guild_id: str, user_id: str, period_start: str, period_end: str) -> tuple:
        totals = await self.fetchone(
            """
            SELECT
                COUNT(*) AS msg_count,
                COUNT(DISTINCT channel_id) AS channel_diversity,
                COUNT(DISTINCT substr(ts, 1, 10)) AS active_days,
                SUM(CASE WHEN reply_to_message_id IS NOT NULL THEN 1 ELSE 0 END) AS replies_sent
            FROM messages
            WHERE guild_id = %s AND author_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, user_id, period_start, period_end),
        )
        day_rows = await self.fetchall(
            """
            SELECT substr(ts, 1, 10) AS day_key, COUNT(*) AS day_msgs
            FROM messages
            WHERE guild_id = %s AND author_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            GROUP BY day_key
            """,
            (guild_id, user_id, period_start, period_end),
        )
        mention_rows = await self.fetchall(
            """
            SELECT mentions_json
            FROM messages
            WHERE guild_id = %s AND author_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
            """,
            (guild_id, user_id, period_start, period_end),
        )
        first_msg_days = await self.fetchone(
            """
            SELECT COUNT(*) AS cnt
            FROM (
                SELECT m.message_id
                FROM messages m
                JOIN (
                    SELECT substr(ts, 1, 10) AS day_key, MIN(ts) AS min_ts
                    FROM messages
                    WHERE guild_id = %s AND ts >= %s AND ts <= %s AND COALESCE(is_deleted, 0) = 0
                    GROUP BY day_key
                ) first_of_day ON substr(m.ts, 1, 10) = first_of_day.day_key AND m.ts = first_of_day.min_ts
                WHERE m.guild_id = %s AND m.author_id = %s
            ) t
            """,
            (guild_id, period_start, period_end, guild_id, user_id),
        )
        mission_row = await self.fetchone(
            """
            SELECT COUNT(*) AS completed
            FROM aura_events_ledger
            WHERE guild_id = %s AND user_id = %s AND ts >= %s AND ts <= %s AND reason_code = 'mission_completed'
            """,
            (guild_id, user_id, period_start, period_end),
        )
        return totals, day_rows, mention_rows, first_msg_days, mission_row
