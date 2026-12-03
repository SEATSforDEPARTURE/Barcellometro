"""Native repository: stage 1 of application SQL migration.

Not wired to the Discord runtime. The live SQLite service remains unchanged.
Statements are explicitly authored with Psycopg bind parameters; no runtime
SQLite translation or automatic fallback. Remaining methods are tracked by
contract tests before activation.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.services.postgres_database import PostgresDatabase
from app.services.scheduler_utils import calculate_next_summary_schedule_run_utc

logger = logging.getLogger(__name__)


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
        data["exclude_bots"] = bool(int(data.get("exclude_bots", 1) or 1))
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
            ORDER BY ts ASC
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
            ORDER BY started_ts ASC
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
            ORDER BY ts ASC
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
            ORDER BY ts DESC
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
            ORDER BY ts DESC
            LIMIT 1
            """,
            (channel_id, ts, "voice.privacy_on", "voice.privacy_off"),
        )

    async def fetch_enabled_channels(self) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT channel_id, guild_id, name, type FROM channels WHERE enabled = 1"
        )

    async def count_table(self, table_name: str) -> int:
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
                ORDER BY id ASC
                """,
                (guild_id,),
            )
        return await self.fetchall(
            """
            SELECT *
            FROM trigger_barcello_schedules
            WHERE guild_id = %s AND channel_id = %s AND deleted_at IS NULL
            ORDER BY id ASC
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
            ORDER BY next_run_at ASC, id ASC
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
            "SELECT role_id, command, usage_limit, cooldown_seconds FROM role_policies WHERE guild_id = %s ORDER BY role_id, command",
            (guild_id,),
        )

    async def list_user_policies(self, guild_id: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT user_id, command, usage_limit, cooldown_seconds FROM user_policies WHERE guild_id = %s ORDER BY user_id, command",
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
            ORDER BY started_ts DESC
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
            ORDER BY COALESCE(next_run_at, publish_at) ASC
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
            ORDER BY COALESCE(next_run_at, publish_at) ASC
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
            ORDER BY COALESCE(next_run_at, publish_at) ASC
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
            ORDER BY COALESCE(next_run_at, publish_at) ASC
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
        query = f"SELECT * FROM message_campaigns WHERE {' AND '.join(conditions)} ORDER BY id ASC"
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
            ORDER BY next_run_at ASC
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
        query = f"SELECT * FROM campaign_content_configs WHERE {' AND '.join(conditions)} ORDER BY id ASC"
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
            ORDER BY id DESC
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
        query = f"SELECT * FROM campaign_content_configs WHERE {' AND '.join(conditions)} ORDER BY id ASC"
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
            ORDER BY next_run_at ASC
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
            ORDER BY id ASC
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
            ORDER BY author_id, last_ts DESC, last_message_id DESC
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
            ORDER BY computed_at DESC LIMIT 1
            """,
            (guild_id, user_id, period_start, period_end, channel_id),
        )

    async def fetch_latest_aura_result_covering_window(self, guild_id: str, user_id: str, period_start: str, period_end: str, *, channel_id: str | None = None) -> Optional[dict[str, Any]]:
        return await self.fetchone(
            """
            SELECT * FROM aura_results
            WHERE guild_id = %s AND user_id = %s AND period_start <= %s AND period_end >= %s
              AND channel_id IS NOT DISTINCT FROM %s
            ORDER BY computed_at DESC LIMIT 1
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
