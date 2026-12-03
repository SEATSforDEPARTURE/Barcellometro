import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from tests._sqlite_stub import ensure_sqlite_stub
ensure_sqlite_stub()
from tests._legacy_service_fixture import LegacyServiceFixture as DatabaseService
from app.services.ingest import EventEnvelope, IngestService
from app.services.scheduled_publications import TABLES, claim, next_publication, skip_expired, summary_window

NOW = datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc)
OLD = datetime(2026, 4, 10, 7, 0, tzinfo=timezone.utc).isoformat()
SENT = '2026-04-09T07:00:00+00:00'


async def insert(db, table, *, due=OLD, recurring=True, enabled=True):
    row = {'guild_id': '1', 'created_at': OLD, 'updated_at': OLD, 'next_run_at': due, 'last_sent_at': SENT}
    if table in ('channel_summary_schedule', 'server_summary_schedule'):
        row.update(publish_at=due, repeat_every_value=1 if recurring else None, repeat_every_unit='days' if recurring else None)
        row['type' if table.startswith('channel') else 'schedule_type'] = 'oggi'
        if table.startswith('channel'):
            row['channel_id'] = '2'
            row['status'] = 'active' if enabled else 'completed'
        else:
            row['enabled'] = int(enabled)
    else:
        row.update(channel_id='2', enabled=int(enabled))
        if table == 'trigger_barcello_schedules':
            row.update(publish_at=due, every_minutes=1440 if recurring else 0)
        elif table == 'message_campaigns':
            row.update(start_time_local='09:00', interval_minutes=1440 if recurring else 0)
        else:
            row.update(time_local='09:00', service_type='NEWS', interval_minutes=1440 if recurring else 0)
    keys = ','.join(row)
    placeholders = ','.join('?' for _ in row)
    await db.execute(f'INSERT INTO {table} ({keys}) VALUES ({placeholders})', tuple(row.values()))
    return dict(await db.fetchone(f'SELECT * FROM {table} ORDER BY id DESC LIMIT 1'))


def test_startup_discards_months_of_missed_publications_in_all_five_tables():
    async def run():
        db = DatabaseService(':memory:')
        await db.connect()
        await db.initialize_schema()
        for table in TABLES:
            await insert(db, table)
            await insert(db, table, recurring=False)
            await insert(db, table, due=(NOW + timedelta(hours=1)).isoformat())
            await insert(db, table, enabled=False)
        assert await skip_expired(db, NOW, startup=True) == 10
        for table in TABLES:
            rows = [dict(r) for r in await db.fetchall(f'SELECT * FROM {table} ORDER BY id')]
            assert datetime.fromisoformat(rows[0]['next_run_at']) > NOW
            assert all(r['last_sent_at'] == SENT for r in rows)
            if TABLES[table][2]:
                assert rows[1]['status'] == 'completed' and rows[1]['next_run_at'] is None
            else:
                assert rows[1]['enabled'] == 0
            assert rows[2]['next_run_at'] == (NOW + timedelta(hours=1)).isoformat()
            assert rows[3]['next_run_at'] == OLD
        assert await skip_expired(db, NOW, startup=True) == 0
        await db.close()
    asyncio.run(run())


def test_claim_fresh_slot_only_once_and_skip_stale_without_generation():
    async def run():
        db = DatabaseService(':memory:')
        await db.connect()
        await db.initialize_schema()
        for table in TABLES:
            fresh = await insert(db, table, due=(NOW - timedelta(seconds=30)).isoformat())
            assert await claim(db, table, fresh, NOW)
            assert not await claim(db, table, fresh, NOW)
            stale = await insert(db, table)
            assert not await claim(db, table, stale, NOW)
            current = dict(await db.fetchone(f'SELECT * FROM {table} WHERE id = ?', (stale['id'],)))
            assert datetime.fromisoformat(current['next_run_at']) > NOW
            assert current['last_sent_at'] == SENT
        await db.close()
    asyncio.run(run())


def test_runtime_tolerance_and_startup_strict_cutoff():
    async def run():
        db = DatabaseService(':memory:')
        await db.connect()
        await db.initialize_schema()
        for table in TABLES:
            await insert(db, table, due=(NOW-timedelta(seconds=30)).isoformat())
        assert await skip_expired(db, NOW) == 0
        assert await skip_expired(db, NOW, startup=True) == 5
        await db.close()
    asyncio.run(run())


def test_relative_windows_follow_execution_and_fixed_range_is_unchanged():
    old = {'start_ts': OLD, 'end_ts': '2026-04-10T09:00:00+00:00'}
    a,b,k = summary_window({**old,'schedule_type':'oggi'},NOW)
    assert (a.date(), b.date(), k) == (NOW.date(),NOW.date(),'oggi')
    a,b,k = summary_window({**old,'schedule_type':'ieri'},NOW)
    assert a.day == 2 and b.day == 3 and a.hour == b.hour == 0
    a,b,k = summary_window({**old,'schedule_type':'ultimi'},NOW)
    assert b-a == timedelta(hours=2) and b.date() == NOW.date()
    a,b,k = summary_window({**old,'schedule_type':'range'},NOW)
    assert a.month == b.month == 4 and a.day == b.day == 10


def test_daily_recurrence_preserves_rome_clock_after_dst_and_fast_forwards():
    rome = ZoneInfo('Europe/Rome')
    old = datetime(2026, 4, 10, 9, 15, tzinfo=rome).astimezone(timezone.utc).isoformat()
    for value,unit in [(1,'days'),(24,'hours'),(1440,'min')]:
        candidate = next_publication('server_summary_schedule', {'next_run_at':old,'repeat_every_value':value,'repeat_every_unit':unit},NOW)
        assert candidate > NOW and candidate.astimezone(rome).strftime('%H:%M') == '09:15'
    candidate = next_publication('channel_summary_schedule',{'next_run_at':old,'repeat_every_value':1,'repeat_every_unit':'min'},NOW)
    assert NOW < candidate <= NOW+timedelta(minutes=1)


def test_historical_ingest_stores_but_does_not_notify_live_consumers():
    async def run():
        db = AsyncMock()
        ingest = IngestService(db)
        consumer = AsyncMock()
        ingest.register_consumer(consumer)
        def envelope(meta):
            return EventEnvelope('1','message.create','discord',OLD,'1','2',None,'3','text',meta)
        await ingest.emit(envelope({'backfill':True}))
        db.insert_event.assert_awaited_once()
        consumer.assert_not_awaited()
        await ingest.emit(envelope({}))
        consumer.assert_awaited_once()
    asyncio.run(run())
