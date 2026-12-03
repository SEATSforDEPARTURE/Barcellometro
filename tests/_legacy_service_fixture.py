"""Temporary TEST ONLY port for historical SQLite integration fixtures.

Application services call the same named repository methods in all tests.
Keep the old fixture's database and schema until the native integration test
migration is complete. Never import this module from app or maintenance.
This is not a PostgreSQL emulator and cannot validate PostgreSQL semantics.
"""
from tests._legacy_sqlite_reference import DatabaseService
from app.services.postgres_repository import PostgresRepository
from app.services.scheduled_publications import TABLES


class _NativeQueryFixture(PostgresRepository):
    def __init__(self, legacy):
        self.legacy = legacy

    async def fetchall(self, query, params=()):
        return [dict(row) for row in await self.legacy.fetchall(query.replace('%s', '?'), params)]

    async def fetchone(self, query, params=()):
        row = await self.legacy.fetchone(query.replace('%s', '?'), params)
        return dict(row) if row is not None else None

    async def execute(self, query, params=()):
        cursor = await self.legacy._conn.execute(query.replace('%s', '?'), params)
        await self.legacy._conn.commit()
        return cursor.rowcount

    async def publication_candidates(self, table, cutoff_iso):
        # SQLite has no timestamptz. The actual native query remains covered
        # by bm_postgres_smoke on PostgreSQL, including offset comparisons.
        active, due, _ = TABLES[table]
        return await self.fetchall(
            f'SELECT * FROM {table} WHERE {active} AND julianday({due}) <= julianday(?)',
            (cutoff_iso,),
        )


class LegacyServiceFixture(DatabaseService):
    _ENDPOINTS = frozenset({
        'list_settings_by_prefix', 'count_open_voice_sessions',
        'get_channel_enabled_value', 'delete_expired_qna_followups',
        'upsert_qna_followup', 'fetch_qna_followup', 'count_nonbot_channel_messages',
        'recent_barcello_activity', 'fetch_trigger_target_messages',
        'count_canonical_member_flow', 'list_moderation_backfill_rows',
        'list_member_join_leave_events', 'list_temp_ban_backfill_rows',
        'list_inactivity_backfill_rows', 'record_summary_publication_sent',
        'list_member_display_names', 'fetch_archetype_metric_rows',
        'compare_and_swap_publication', 'publication_candidates',
        'finish_claimed_message_campaign',
    })

    def __getattr__(self, name):
        if name in self._ENDPOINTS:
            return getattr(_NativeQueryFixture(self), name)
        raise AttributeError(name)
