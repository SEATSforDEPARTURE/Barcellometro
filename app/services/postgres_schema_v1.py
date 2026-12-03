"""Frozen PostgreSQL 14 schema from the production SQLite inventory.

Native DDL, not a runtime translation layer. No production row data or sequence
values are included. Nullable SQLite primary keys become ordinary UNIQUE keys
so NULL-containing legacy rows keep their original semantics. No destructive DDL.
"""
from __future__ import annotations

SCHEMA_VERSION = 1
TABLE_NAMES = ('activity_channels', 'activity_monitoring_config', 'archetype_profiles', 'aura_events_ledger', 'aura_mission_assignments', 'aura_policy', 'aura_results', 'aura_user_profile', 'aura_user_rolling_stats', 'barcello_feedback', 'barcello_message_classifications', 'barcello_snapshots', 'barcello_window_analysis', 'campaign_content_configs', 'campaign_content_messages', 'channel_activity', 'channel_summary_schedule', 'channels', 'daily_report_pagination_state', 'daily_reports', 'events', 'guild_memberships', 'inactivity_activity_checkpoints', 'inactivity_activity_history', 'inactivity_config', 'inactivity_dm_delivery_log', 'inactivity_role_policies', 'inactivity_role_regress_policies', 'inactivity_user_state', 'kv_cache', 'member_flow_events', 'message_campaigns', 'message_channels', 'message_rotation_state', 'messages', 'moderation_actions', 'qna_followup_sessions', 'qna_sessions', 'qna_user_bonus', 'reactions', 'role_policies', 'server_summary_schedule', 'settings', 'temp_bans', 'trigger_barcello_daily_state_stats', 'trigger_barcello_notify_cooldown', 'trigger_barcello_publish_anchor', 'trigger_barcello_quiet_hours', 'trigger_barcello_schedules', 'trigger_barcello_state', 'trigger_barcello_state_last_seen', 'trigger_channels', 'trigger_phrase_global_milestones', 'trigger_phrase_global_user_custom_phrases', 'trigger_phrases', 'trigger_state', 'usage_counters', 'user_hobbies', 'user_policies', 'users', 'users_dm_config', 'users_dm_delivery_log', 'voice_participant_events', 'voice_sessions', 'message_send_log', 'trigger_phrase_milestones', 'trigger_phrase_user_stats')
IDENTITY_TABLES = ('barcello_feedback', 'campaign_content_configs', 'channel_summary_schedule', 'events', 'message_campaigns', 'server_summary_schedule', 'trigger_barcello_schedules', 'trigger_phrase_global_milestones', 'trigger_phrases', 'message_send_log', 'trigger_phrase_milestones')
NULLABLE_UNIQUE_TABLES = ('activity_monitoring_config', 'aura_events_ledger', 'aura_policy', 'aura_results', 'campaign_content_messages', 'channels', 'daily_report_pagination_state', 'guild_memberships', 'inactivity_activity_history', 'inactivity_config', 'inactivity_dm_delivery_log', 'kv_cache', 'member_flow_events', 'message_rotation_state', 'messages', 'moderation_actions', 'qna_followup_sessions', 'role_policies', 'settings', 'usage_counters', 'user_policies', 'users', 'users_dm_config', 'users_dm_delivery_log', 'voice_participant_events', 'voice_sessions')

TABLE_DDL = (
    """CREATE TABLE activity_channels (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                enabled BIGINT NOT NULL DEFAULT 0,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            )""",
    """CREATE TABLE activity_monitoring_config (
                guild_id TEXT COLLATE "C" UNIQUE,
                enabled BIGINT NOT NULL DEFAULT 0,
                mod_channel_id TEXT COLLATE "C" NULL,
                send_time_local TEXT COLLATE "C" NOT NULL DEFAULT '09:00',
                last_sent_local_date TEXT COLLATE "C" NULL,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL
            )""",
    """CREATE TABLE archetype_profiles (
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                period_days BIGINT NOT NULL,
                archetype_scores_json TEXT COLLATE "C" NOT NULL,
                metrics_json TEXT COLLATE "C" NOT NULL,
                computed_at TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, user_id, period_days)
            )""",
    """CREATE TABLE aura_events_ledger (
                id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C",
                ts TEXT COLLATE "C" NOT NULL,
                reason_code TEXT COLLATE "C" NOT NULL,
                delta_points BIGINT NOT NULL,
                meta_json TEXT COLLATE "C"
            )""",
    """CREATE TABLE aura_mission_assignments (
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                mission_id TEXT COLLATE "C" NOT NULL,
                assigned_at TEXT COLLATE "C" NOT NULL,
                due_date TEXT COLLATE "C" NOT NULL,
                status TEXT COLLATE "C" NOT NULL DEFAULT 'assigned',
                completed_at TEXT COLLATE "C",
                reward_points BIGINT NOT NULL DEFAULT 0,
                meta_json TEXT COLLATE "C",
                PRIMARY KEY (guild_id, user_id, mission_id, assigned_at)
            )""",
    """CREATE TABLE aura_policy (
                guild_id TEXT COLLATE "C" UNIQUE,
                enabled BIGINT NOT NULL DEFAULT 0,
                eligible_roles_json TEXT COLLATE "C" NOT NULL DEFAULT '[]',
                excluded_roles_json TEXT COLLATE "C" NOT NULL DEFAULT '[]',
                exclude_bots BIGINT NOT NULL DEFAULT 1,
                days_account BIGINT NOT NULL DEFAULT 7,
                min_messages BIGINT NOT NULL DEFAULT 20,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL
            )""",
    """CREATE TABLE aura_results (
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C",
                period_start TEXT COLLATE "C" NOT NULL,
                period_end TEXT COLLATE "C" NOT NULL,
                karma_percent BIGINT NOT NULL,
                trend_delta BIGINT NOT NULL,
                points_total BIGINT NOT NULL,
                metrics_json TEXT COLLATE "C" NOT NULL,
                computed_at TEXT COLLATE "C" NOT NULL,
                UNIQUE (guild_id, user_id, channel_id, period_start, period_end)
            )""",
    """CREATE TABLE aura_user_profile (
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                eligible BIGINT NOT NULL DEFAULT 0,
                eligibility_reason TEXT COLLATE "C",
                role_tier TEXT COLLATE "C",
                aura_lifetime BIGINT NOT NULL DEFAULT 0,
                aura_season BIGINT NOT NULL DEFAULT 0,
                last_computed_at TEXT COLLATE "C",
                PRIMARY KEY (guild_id, user_id)
            )""",
    """CREATE TABLE aura_user_rolling_stats (
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                window_key TEXT COLLATE "C" NOT NULL,
                msg_count BIGINT NOT NULL DEFAULT 0,
                reply_received BIGINT NOT NULL DEFAULT 0,
                unique_interactions BIGINT NOT NULL DEFAULT 0,
                degrade_events BIGINT NOT NULL DEFAULT 0,
                invigorate_events BIGINT NOT NULL DEFAULT 0,
                quality_counter BIGINT NOT NULL DEFAULT 0,
                last_activity_at TEXT COLLATE "C",
                PRIMARY KEY (guild_id, user_id, window_key)
            )""",
    """CREATE TABLE barcello_feedback (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                created_at TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                snapshot_id TEXT COLLATE "C" NOT NULL,
                rater_user_id TEXT COLLATE "C" NOT NULL,
                verdict TEXT COLLATE "C" NOT NULL CHECK(verdict IN ('accurate', 'inaccurate')),
                reason TEXT COLLATE "C" NULL,
                delta_target BIGINT NULL,
                score_pred BIGINT NOT NULL,
                profile TEXT COLLATE "C" NULL
            )""",
    """CREATE TABLE barcello_message_classifications (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                window_end_ts TEXT COLLATE "C" NOT NULL,
                items_json TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" NOT NULL DEFAULT (to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')),
                PRIMARY KEY (guild_id, channel_id, window_end_ts)
            )""",
    """CREATE TABLE barcello_snapshots (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                window_minutes BIGINT NOT NULL,
                window_end_ts TEXT COLLATE "C" NOT NULL,
                score BIGINT NOT NULL,
                reasons_json TEXT COLLATE "C" NOT NULL,
                metrics_json TEXT COLLATE "C" NOT NULL,
                computed_ts TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id, window_minutes, window_end_ts)
            )""",
    """CREATE TABLE barcello_window_analysis (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                window_end_ts TEXT COLLATE "C" NOT NULL,
                window_minutes BIGINT NOT NULL,
                metrics_json TEXT COLLATE "C" NOT NULL,
                reasons_json TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" NOT NULL DEFAULT (to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')),
                PRIMARY KEY (guild_id, channel_id, window_end_ts, window_minutes)
            )""",
    """CREATE TABLE campaign_content_configs (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                service_type TEXT COLLATE "C" NOT NULL,
                enabled BIGINT NOT NULL DEFAULT 1,
                time_local TEXT COLLATE "C" NOT NULL,
                interval_minutes BIGINT NOT NULL,
                embed_title TEXT COLLATE "C" NULL,
                embed_color TEXT COLLATE "C" NULL,
                sources_json TEXT COLLATE "C" NOT NULL DEFAULT '[]',
                categories_json TEXT COLLATE "C" NULL,
                last_sent_at TEXT COLLATE "C" NULL,
                next_run_at TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                deleted_at TEXT COLLATE "C" NULL
            , extras_json TEXT COLLATE "C" NULL)""",
    """CREATE TABLE campaign_content_messages (
                message_id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                service_type TEXT COLLATE "C" NOT NULL,
                config_id BIGINT,
                embeds_json TEXT COLLATE "C" NOT NULL,
                metadata_json TEXT COLLATE "C" NOT NULL DEFAULT '{}',
                current_index BIGINT DEFAULT 0,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL
            )""",
    """CREATE TABLE channel_activity (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                last_message_at TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            )""",
    """CREATE TABLE channel_summary_schedule (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                type TEXT COLLATE "C" NOT NULL,
                start_ts TEXT COLLATE "C" NULL,
                end_ts TEXT COLLATE "C" NULL,
                publish_at TEXT COLLATE "C" NOT NULL,
                repeat_every_value BIGINT NULL,
                repeat_every_unit TEXT COLLATE "C" NULL,
                created_by TEXT COLLATE "C" NULL,
                status TEXT COLLATE "C" NOT NULL DEFAULT 'active',
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                last_sent_at TEXT COLLATE "C" NULL
            , last_run_at TEXT COLLATE "C" NULL, next_run_at TEXT COLLATE "C" NULL, embed_section TEXT COLLATE "C" NULL)""",
    """CREATE TABLE channels (
                channel_id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C",
                name TEXT COLLATE "C",
                enabled BIGINT DEFAULT 0,
                type TEXT COLLATE "C",
                category_id TEXT COLLATE "C",
                is_nsfw BIGINT,
                slowmode_delay BIGINT
            )""",
    """CREATE TABLE daily_report_pagination_state (
                message_id TEXT COLLATE "C" UNIQUE,
                channel_id TEXT COLLATE "C" NOT NULL,
                guild_id TEXT COLLATE "C" NOT NULL,
                report_type TEXT COLLATE "C" NOT NULL,
                embeds_json TEXT COLLATE "C" NOT NULL,
                metadata_json TEXT COLLATE "C" NOT NULL DEFAULT '{}',
                current_index BIGINT NOT NULL DEFAULT 0,
                updated_at TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" NOT NULL
            )""",
    """CREATE TABLE daily_reports (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                enabled BIGINT NOT NULL DEFAULT 0,
                send_time_local TEXT COLLATE "C" NOT NULL DEFAULT '00:00',
                last_sent_local_date TEXT COLLATE "C" NULL,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL, last_sent_time_local TEXT COLLATE "C" NULL, last_sent_kind TEXT COLLATE "C" NULL,
                PRIMARY KEY (guild_id, channel_id)
            )""",
    """CREATE TABLE events (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                ts TEXT COLLATE "C",
                event_type TEXT COLLATE "C",
                platform TEXT COLLATE "C",
                guild_id TEXT COLLATE "C",
                channel_id TEXT COLLATE "C",
                actor_id TEXT COLLATE "C",
                target_id TEXT COLLATE "C",
                meta_json TEXT COLLATE "C"
            )""",
    """CREATE TABLE guild_memberships (
                guild_id TEXT COLLATE "C",
                user_id TEXT COLLATE "C",
                nickname TEXT COLLATE "C",
                joined_at TEXT COLLATE "C",
                last_seen_ts TEXT COLLATE "C",
                UNIQUE (guild_id, user_id)
            )""",
    """CREATE TABLE inactivity_activity_checkpoints (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                start_ts TEXT COLLATE "C" NOT NULL,
                end_ts TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            )""",
    """CREATE TABLE inactivity_activity_history (
                message_id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                author_id TEXT COLLATE "C" NOT NULL,
                ts TEXT COLLATE "C" NOT NULL
            )""",
    """CREATE TABLE inactivity_config (
                guild_id TEXT COLLATE "C" UNIQUE,
                enabled BIGINT NOT NULL DEFAULT 0,
                auto_enabled BIGINT NOT NULL DEFAULT 0,
                grace_days_after_reminder BIGINT NOT NULL DEFAULT 7,
                reminder_cooldown_days BIGINT NOT NULL DEFAULT 14,
                ban_days BIGINT NOT NULL DEFAULT 7,
                atrio_channel_id TEXT COLLATE "C" NULL,
                invite_url TEXT COLLATE "C" NULL,
                excluded_role_ids_json TEXT COLLATE "C" NOT NULL DEFAULT '[]',
                default_policy_json TEXT COLLATE "C" NOT NULL DEFAULT '{"inactive_days":30,"window_days":30,"min_messages":1,"mode":"OR","min_account_age_days":0}',
                dm_reminder_template TEXT COLLATE "C" NULL,
                dm_kick_template TEXT COLLATE "C" NULL,
                atrio_template TEXT COLLATE "C" NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" NOT NULL
            , notify_channel_id TEXT COLLATE "C" NULL, notify_card_enabled BIGINT NOT NULL DEFAULT 0, template_inactivity_reason TEXT COLLATE "C" NULL, template_kick_reason TEXT COLLATE "C" NULL, template_ban_reason TEXT COLLATE "C" NULL, template_tempban_reason TEXT COLLATE "C" NULL, template_grace_reason TEXT COLLATE "C" NULL, dm_reminders_enabled BIGINT NOT NULL DEFAULT 1, template_grace TEXT COLLATE "C" NULL, template_tempban TEXT COLLATE "C" NULL, reminder_cooldown_seconds BIGINT NOT NULL DEFAULT 1209600, template_grace_embed_color TEXT COLLATE "C" NULL, template_tempban_embed_color TEXT COLLATE "C" NULL, check_interval_minutes BIGINT NOT NULL DEFAULT 60, role_regress_enabled BIGINT NOT NULL DEFAULT 0, template_roleregress TEXT COLLATE "C" NULL, template_roleregress_embed_color TEXT COLLATE "C" NULL)""",
    """CREATE TABLE inactivity_dm_delivery_log (
                id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                event_type TEXT COLLATE "C" NOT NULL,
                reason TEXT COLLATE "C" NULL,
                sent_at TEXT COLLATE "C" NOT NULL,
                outcome TEXT COLLATE "C" NOT NULL CHECK(outcome IN ('success', 'fail')),
                error_summary TEXT COLLATE "C" NULL,
                metadata_json TEXT COLLATE "C" NOT NULL DEFAULT '{}'
            )""",
    """CREATE TABLE inactivity_role_policies (
                guild_id TEXT COLLATE "C" NOT NULL,
                role_id TEXT COLLATE "C" NOT NULL,
                priority BIGINT NOT NULL DEFAULT 0,
                policy_json TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            )""",
    """CREATE TABLE inactivity_role_regress_policies (
                guild_id TEXT COLLATE "C" NOT NULL,
                role_to_regress TEXT COLLATE "C" NOT NULL,
                role_after_regress TEXT COLLATE "C" NOT NULL,
                policy_json TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, role_to_regress)
            )""",
    """CREATE TABLE inactivity_user_state (
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                last_reminder_at TEXT COLLATE "C" NULL,
                reminder_count BIGINT NOT NULL DEFAULT 0,
                last_kick_at TEXT COLLATE "C" NULL,
                PRIMARY KEY (guild_id, user_id)
            )""",
    """CREATE TABLE kv_cache (
                key TEXT COLLATE "C" UNIQUE,
                value TEXT COLLATE "C" NOT NULL,
                expires_at TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" NOT NULL
            )""",
    """CREATE TABLE "member_flow_events" (
                id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                event_type_key TEXT COLLATE "C" NOT NULL CHECK (
                    event_type_key IN (
                        'join',
                        'leave',
                        'kick',
                        'ban',
                        'unban',
                        'tempban',
                        'grace',
                        'inactive_kick',
                        'inactive_tempban',
                        'inactive_grace',
                        'inactive_role_regress'
                    )
                ),
                occurred_at TEXT COLLATE "C" NOT NULL,
                moderator_id TEXT COLLATE "C" NULL,
                reason TEXT COLLATE "C" NULL,
                duration_seconds BIGINT NULL,
                expires_at TEXT COLLATE "C" NULL,
                source TEXT COLLATE "C" NOT NULL,
                source_ref TEXT COLLATE "C" NULL,
                operation_id TEXT COLLATE "C" NULL,
                visible_in_greetings BIGINT NOT NULL DEFAULT 1,
                metadata_json TEXT COLLATE "C" NOT NULL DEFAULT '{}'
            )""",
    """CREATE TABLE message_campaigns (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                guild_id TEXT COLLATE "C" NOT NULL,
                type TEXT COLLATE "C" NOT NULL DEFAULT 'CUSTOM',
                name TEXT COLLATE "C" NULL,
                text TEXT COLLATE "C" NULL,
                enabled BIGINT NOT NULL DEFAULT 1,
                start_time_local TEXT COLLATE "C" NOT NULL,
                interval_minutes BIGINT NOT NULL,
                jitter_seconds BIGINT NOT NULL DEFAULT 0,
                only_if_idle_minutes BIGINT NOT NULL DEFAULT 0,
                last_sent_at TEXT COLLATE "C" NULL,
                next_run_at TEXT COLLATE "C" NOT NULL,
                created_by TEXT COLLATE "C" NULL,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                deleted_at TEXT COLLATE "C" NULL
            , text_green TEXT COLLATE "C" NULL, text_yellow TEXT COLLATE "C" NULL, text_red TEXT COLLATE "C" NULL, mood_mode TEXT COLLATE "C" NOT NULL DEFAULT 'AUTO', text_black TEXT COLLATE "C" NULL, channel_id TEXT COLLATE "C" NULL, embed_title TEXT COLLATE "C" NULL, embed_color TEXT COLLATE "C" NULL)""",
    """CREATE TABLE message_channels (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                enabled BIGINT NOT NULL DEFAULT 1,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            )""",
    """CREATE TABLE message_rotation_state (
                guild_id TEXT COLLATE "C" UNIQUE,
                last_campaign_id BIGINT NULL,
                updated_at TEXT COLLATE "C" NOT NULL
            )""",
    """CREATE TABLE messages (
                message_id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C",
                channel_id TEXT COLLATE "C",
                author_id TEXT COLLATE "C",
                ts TEXT COLLATE "C",
                edited_ts TEXT COLLATE "C",
                content TEXT COLLATE "C",
                is_deleted BIGINT DEFAULT 0,
                reply_to_message_id TEXT COLLATE "C",
                mentions_json TEXT COLLATE "C",
                attachments_json TEXT COLLATE "C",
                embeds_json TEXT COLLATE "C"
            )""",
    """CREATE TABLE moderation_actions (
                id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                moderator_id TEXT COLLATE "C" NULL,
                action_type TEXT COLLATE "C" NOT NULL,
                reason TEXT COLLATE "C" NULL,
                duration_seconds BIGINT NULL,
                duration_days BIGINT NULL,
                expires_at TEXT COLLATE "C" NULL,
                created_at TEXT COLLATE "C" NOT NULL,
                metadata_json TEXT COLLATE "C" NOT NULL DEFAULT '{}'
            )""",
    """CREATE TABLE qna_followup_sessions (
                anchor_message_id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C",
                scope TEXT COLLATE "C" NOT NULL,
                history_json TEXT COLLATE "C" NOT NULL,
                model_name TEXT COLLATE "C",
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                expires_at TEXT COLLATE "C" NOT NULL
            )""",
    """CREATE TABLE qna_sessions (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                history_json TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                expires_at TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id, user_id)
            )""",
    """CREATE TABLE qna_user_bonus (
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                bonus BIGINT NOT NULL,
                expires_at TEXT COLLATE "C" NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            )""",
    """CREATE TABLE reactions (
                message_id TEXT COLLATE "C",
                user_id TEXT COLLATE "C",
                emoji TEXT COLLATE "C",
                ts TEXT COLLATE "C"
            )""",
    """CREATE TABLE role_policies (
                guild_id TEXT COLLATE "C",
                role_id TEXT COLLATE "C",
                command TEXT COLLATE "C",
                usage_limit BIGINT,
                cooldown_seconds BIGINT,
                UNIQUE (guild_id, role_id, command)
            )""",
    """CREATE TABLE server_summary_schedule (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                guild_id TEXT COLLATE "C" NOT NULL,
                schedule_type TEXT COLLATE "C" NOT NULL,
                start_ts TEXT COLLATE "C" NULL,
                end_ts TEXT COLLATE "C" NULL,
                publish_at TEXT COLLATE "C" NOT NULL,
                repeat_every_value BIGINT NULL,
                repeat_every_unit TEXT COLLATE "C" NULL,
                enabled BIGINT NOT NULL DEFAULT 1,
                created_by TEXT COLLATE "C" NULL,
                status TEXT COLLATE "C" NOT NULL DEFAULT 'active',
                last_run_at TEXT COLLATE "C" NULL,
                next_run_at TEXT COLLATE "C" NULL,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                last_sent_at TEXT COLLATE "C" NULL
            )""",
    """CREATE TABLE settings (
                key TEXT COLLATE "C" UNIQUE,
                value TEXT COLLATE "C"
            )""",
    """CREATE TABLE temp_bans (
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                unban_at TEXT COLLATE "C" NOT NULL,
                reason TEXT COLLATE "C" NULL,
                created_at TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            )""",
    """CREATE TABLE trigger_barcello_daily_state_stats (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                day_date TEXT COLLATE "C" NOT NULL,
                color TEXT COLLATE "C" NOT NULL,
                count BIGINT NOT NULL DEFAULT 0,
                first_seen_ts TEXT COLLATE "C" NULL,
                last_seen_ts TEXT COLLATE "C" NULL,
                PRIMARY KEY (guild_id, channel_id, day_date, color)
            )""",
    """CREATE TABLE trigger_barcello_notify_cooldown (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                color TEXT COLLATE "C" NOT NULL,
                last_notified_ts TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id, color)
            )""",
    """CREATE TABLE trigger_barcello_publish_anchor (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                last_color TEXT COLLATE "C" NOT NULL,
                last_score BIGINT NOT NULL,
                last_ts TEXT COLLATE "C" NOT NULL,
                last_kind TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            )""",
    """CREATE TABLE trigger_barcello_quiet_hours (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                quiet_start TEXT COLLATE "C" NOT NULL,
                quiet_end TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            )""",
    """CREATE TABLE trigger_barcello_schedules (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                enabled BIGINT NOT NULL DEFAULT 1,
                publish_at TEXT COLLATE "C" NOT NULL,
                next_run_at TEXT COLLATE "C" NOT NULL,
                every_minutes BIGINT NOT NULL DEFAULT 0,
                embed_title TEXT COLLATE "C" NULL,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                last_run_at TEXT COLLATE "C" NULL,
                last_sent_at TEXT COLLATE "C" NULL,
                deleted_at TEXT COLLATE "C" NULL
            )""",
    """CREATE TABLE trigger_barcello_state (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                last_color TEXT COLLATE "C" NULL,
                last_score BIGINT NULL,
                last_ts TEXT COLLATE "C" NULL, recovery_armed BIGINT NOT NULL DEFAULT 0, recovery_from TEXT COLLATE "C" NULL, recovery_armed_ts TEXT COLLATE "C" NULL, last_recovery_notified_ts TEXT COLLATE "C" NULL, candidate_color TEXT COLLATE "C" NULL, candidate_since_ts TEXT COLLATE "C" NULL,
                PRIMARY KEY (guild_id, channel_id)
            )""",
    """CREATE TABLE trigger_barcello_state_last_seen (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                color TEXT COLLATE "C" NOT NULL,
                last_seen_ts TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id, color)
            )""",
    """CREATE TABLE trigger_channels (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                trigger_key TEXT COLLATE "C" NOT NULL,
                enabled BIGINT NOT NULL DEFAULT 0,
                created_at TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id, trigger_key)
            )""",
    """CREATE TABLE trigger_phrase_global_milestones (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                guild_id TEXT COLLATE "C" NOT NULL,
                threshold_count BIGINT NOT NULL,
                template_text TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" DEFAULT (to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')),
                UNIQUE(guild_id, threshold_count)
            )""",
    """CREATE TABLE trigger_phrase_global_user_custom_phrases (
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                custom_text TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" DEFAULT (to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')),
                updated_at TEXT COLLATE "C" DEFAULT (to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')),
                PRIMARY KEY (guild_id, user_id)
            )""",
    """CREATE TABLE trigger_phrases (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                phrase TEXT COLLATE "C" NOT NULL,
                match_mode TEXT COLLATE "C" NOT NULL DEFAULT 'CONTAINS',
                case_sensitive BIGINT NOT NULL DEFAULT 0,
                enabled BIGINT NOT NULL DEFAULT 1,
                last_seen_ts TEXT COLLATE "C" NULL,
                last_seen_message_id TEXT COLLATE "C" NULL, embed_color TEXT COLLATE "C" NULL, cooldown_seconds BIGINT NULL, allowed_role_ids TEXT COLLATE "C" NULL,
                UNIQUE (guild_id, channel_id, phrase)
            )""",
    """CREATE TABLE trigger_state (
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                trigger_key TEXT COLLATE "C" NOT NULL,
                state_json TEXT COLLATE "C" NOT NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                PRIMARY KEY (guild_id, channel_id, trigger_key)
            )""",
    """CREATE TABLE usage_counters (
                guild_id TEXT COLLATE "C",
                user_id TEXT COLLATE "C",
                command TEXT COLLATE "C",
                window_date TEXT COLLATE "C",
                used_count BIGINT,
                last_used_ts TEXT COLLATE "C",
                UNIQUE (guild_id, user_id, command, window_date)
            )""",
    """CREATE TABLE user_hobbies (
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                user_name TEXT COLLATE "C",
                hobby TEXT COLLATE "C" NOT NULL,
                source_channel_id TEXT COLLATE "C" NOT NULL,
                source_message_id TEXT COLLATE "C" NOT NULL,
                source_created_at TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" NOT NULL,
                last_used_at TEXT COLLATE "C" NULL,
                PRIMARY KEY (guild_id, user_id, hobby, source_message_id)
            )""",
    """CREATE TABLE user_policies (
                guild_id TEXT COLLATE "C",
                user_id TEXT COLLATE "C",
                command TEXT COLLATE "C",
                usage_limit BIGINT,
                cooldown_seconds BIGINT,
                UNIQUE (guild_id, user_id, command)
            )""",
    """CREATE TABLE users (
                user_id TEXT COLLATE "C" UNIQUE,
                username TEXT COLLATE "C",
                global_name TEXT COLLATE "C",
                display_name TEXT COLLATE "C",
                avatar_url TEXT COLLATE "C",
                is_bot BIGINT,
                first_seen_ts TEXT COLLATE "C",
                last_seen_ts TEXT COLLATE "C",
                message_count BIGINT DEFAULT 0
            )""",
    """CREATE TABLE users_dm_config (
                guild_id TEXT COLLATE "C" UNIQUE,
                enabled BIGINT NOT NULL DEFAULT 1,
                grace_template TEXT COLLATE "C" NULL,
                tempban_template TEXT COLLATE "C" NULL,
                cooldown_days BIGINT NOT NULL DEFAULT 14,
                invite_url TEXT COLLATE "C" NULL,
                updated_at TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" NOT NULL
            , cooldown_seconds BIGINT NOT NULL DEFAULT 1209600, kick_template TEXT COLLATE "C" NULL, ban_template TEXT COLLATE "C" NULL, grace_embed_color TEXT COLLATE "C" NULL, tempban_embed_color TEXT COLLATE "C" NULL, kick_embed_color TEXT COLLATE "C" NULL, ban_embed_color TEXT COLLATE "C" NULL)""",
    """CREATE TABLE users_dm_delivery_log (
                id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                event_type TEXT COLLATE "C" NOT NULL,
                reason TEXT COLLATE "C" NULL,
                sent_at TEXT COLLATE "C" NOT NULL,
                outcome TEXT COLLATE "C" NOT NULL CHECK(outcome IN ('success', 'fail', 'skipped')),
                error_summary TEXT COLLATE "C" NULL,
                metadata_json TEXT COLLATE "C" NOT NULL DEFAULT '{}'
            )""",
    """CREATE TABLE voice_participant_events (
                event_id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C" NOT NULL,
                voice_channel_id TEXT COLLATE "C" NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                username TEXT COLLATE "C",
                event_type TEXT COLLATE "C" NOT NULL,
                ts TEXT COLLATE "C" NOT NULL,
                from_channel_id TEXT COLLATE "C",
                to_channel_id TEXT COLLATE "C",
                meta_json TEXT COLLATE "C"
            )""",
    """CREATE TABLE voice_sessions (
                voice_session_id TEXT COLLATE "C" UNIQUE,
                guild_id TEXT COLLATE "C",
                voice_channel_id TEXT COLLATE "C",
                started_ts TEXT COLLATE "C",
                ended_ts TEXT COLLATE "C" NULL,
                meta_json TEXT COLLATE "C" NULL
            )""",
    """CREATE TABLE message_send_log (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                campaign_id BIGINT NOT NULL,
                guild_id TEXT COLLATE "C" NOT NULL,
                channel_id TEXT COLLATE "C" NOT NULL,
                sent_at TEXT COLLATE "C" NOT NULL,
                status TEXT COLLATE "C" NOT NULL,
                reason TEXT COLLATE "C" NULL,
                error TEXT COLLATE "C" NULL,
                FOREIGN KEY(campaign_id) REFERENCES message_campaigns(id)
            )""",
    """CREATE TABLE trigger_phrase_milestones (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                phrase_id BIGINT NOT NULL,
                threshold_count BIGINT NOT NULL,
                template_text TEXT COLLATE "C" NOT NULL,
                created_at TEXT COLLATE "C" DEFAULT (to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')),
                UNIQUE (phrase_id, threshold_count),
                FOREIGN KEY (phrase_id) REFERENCES trigger_phrases(id) ON DELETE CASCADE
            )""",
    """CREATE TABLE trigger_phrase_user_stats (
                phrase_id BIGINT NOT NULL,
                user_id TEXT COLLATE "C" NOT NULL,
                count BIGINT NOT NULL DEFAULT 0,
                last_seen_ts TEXT COLLATE "C" NULL,
                last_seen_message_id TEXT COLLATE "C" NULL,
                PRIMARY KEY (phrase_id, user_id),
                FOREIGN KEY (phrase_id) REFERENCES trigger_phrases(id) ON DELETE CASCADE
            )""",
)

INDEX_DDL = (
    """CREATE INDEX idx_aura_events_ledger_gut
            ON aura_events_ledger (guild_id, user_id, ts)""",
    """CREATE INDEX idx_campaign_content_configs_due
            ON campaign_content_configs (guild_id, enabled, next_run_at)""",
    """CREATE INDEX idx_channel_summary_schedule_due
            ON channel_summary_schedule (guild_id, channel_id, status, publish_at)""",
    """CREATE INDEX idx_inactivity_activity_history_guild_ts
            ON inactivity_activity_history (guild_id, ts)""",
    """CREATE INDEX idx_inactivity_dm_delivery_log_guild_outcome
            ON inactivity_dm_delivery_log (guild_id, outcome, sent_at DESC)""",
    """CREATE INDEX idx_inactivity_dm_delivery_log_guild_sent
            ON inactivity_dm_delivery_log (guild_id, sent_at DESC)""",
    """CREATE INDEX idx_member_flow_events_guild_user_type_occurred
            ON member_flow_events (guild_id, user_id, event_type_key, occurred_at DESC)""",
    """CREATE INDEX idx_member_flow_events_operation
            ON member_flow_events (guild_id, operation_id, occurred_at DESC)""",
    """CREATE INDEX idx_member_flow_events_visible_departures
            ON member_flow_events (guild_id, user_id, visible_in_greetings, occurred_at DESC)""",
    """CREATE INDEX idx_message_campaigns_due
            ON message_campaigns (guild_id, enabled, next_run_at)""",
    """CREATE INDEX idx_messages_ts
            ON messages (ts)""",
    """CREATE INDEX idx_moderation_actions_guild_created
            ON moderation_actions (guild_id, created_at DESC)""",
    """CREATE INDEX idx_moderation_actions_type
            ON moderation_actions (guild_id, action_type, created_at DESC)""",
    """CREATE INDEX idx_moderation_actions_user
            ON moderation_actions (guild_id, user_id, created_at DESC)""",
    """CREATE INDEX idx_server_summary_schedule_due
            ON server_summary_schedule (guild_id, status, next_run_at)""",
    """CREATE INDEX idx_trigger_barcello_schedules_due
            ON trigger_barcello_schedules (enabled, next_run_at)""",
    """CREATE INDEX idx_users_dm_delivery_log_guild_outcome
            ON users_dm_delivery_log (guild_id, outcome, sent_at DESC)""",
    """CREATE INDEX idx_users_dm_delivery_log_guild_sent
            ON users_dm_delivery_log (guild_id, sent_at DESC)""",
    """CREATE INDEX idx_voice_sessions_channel
            ON voice_sessions (guild_id, voice_channel_id, started_ts)""",
    """CREATE INDEX idx_vpe_guild_channel_ts
            ON voice_participant_events (guild_id, voice_channel_id, ts)""",
    """CREATE INDEX idx_vpe_guild_user_ts
            ON voice_participant_events (guild_id, user_id, ts)""",
    """CREATE UNIQUE INDEX uniq_active_voice_session_per_channel
            ON voice_sessions (guild_id, voice_channel_id)
            WHERE ended_ts IS NULL""",
    """CREATE UNIQUE INDEX uniq_member_flow_events_source_ref
            ON member_flow_events (source, source_ref)""",
)


async def initialize_empty_schema(database, *, expected_database: str) -> None:
    """Create v1 only in an explicitly named, empty Barcellometro database.

    This is deliberately separate from bot startup. The entire DDL operation
    is transactional. A nonempty target is rejected, never dropped or overwritten.
    Caller must provision a dedicated database and role before using this tool.
    """
    import re
    if not re.fullmatch(r'barcellometro(?:_test_[a-z0-9_]+)?', expected_database):
        raise ValueError('schema target must be a dedicated Barcellometro database')
    async with database.transaction() as tx:
        target = await tx.fetchone('SELECT current_database() AS name')
        if target is None or target['name'] != expected_database:
            raise RuntimeError('PostgreSQL target database mismatch')
        # Serialize schema installation in this database; never use the lock for
        # any other project. Check target after acquisition within transaction.
        await tx.execute('SELECT pg_advisory_xact_lock(68130711001)')
        existing = await tx.fetchone("""SELECT COUNT(*) AS count FROM pg_class c
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','S','f')""")
        if existing is None or int(existing['count']) != 0:
            raise RuntimeError('PostgreSQL target schema is not empty')
        await tx.execute('SET LOCAL search_path TO public, pg_catalog')
        for statement in (*TABLE_DDL,*INDEX_DDL):
            await tx.execute(statement)
