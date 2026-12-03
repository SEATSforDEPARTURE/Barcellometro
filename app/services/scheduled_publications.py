"""Discard missed publication slots; never replay a historical queue."""
from datetime import datetime, timedelta, timezone
import logging
from zoneinfo import ZoneInfo

from app.services.database_runtime import is_postgres
from app.services.scheduler_utils import _parse_utc_iso

logger = logging.getLogger(__name__)
ROME = ZoneInfo('Europe/Rome')
LATE_SECONDS = 120
TABLES = {
    'channel_summary_schedule': ("status = 'active'", 'COALESCE(next_run_at, publish_at)', True),
    'server_summary_schedule': ("status = 'active' AND enabled = 1", 'COALESCE(next_run_at, publish_at)', True),
    'message_campaigns': ('enabled = 1 AND deleted_at IS NULL', 'next_run_at', False),
    'campaign_content_configs': ('enabled = 1 AND deleted_at IS NULL', 'next_run_at', False),
    'trigger_barcello_schedules': ('enabled = 1 AND deleted_at IS NULL', 'next_run_at', False),
}


def next_publication(table, row, now):
    due = str(row.get('next_run_at') or row.get('publish_at') or '')
    base = _parse_utc_iso(due)
    if base is None:
        return None
    if TABLES[table][2]:
        value = int(row.get('repeat_every_value') or 0)
        unit = str(row.get('repeat_every_unit') or '').lower()
        minutes = value * {'min': 1, 'hours': 60, 'days': 1440}.get(unit, 0)
        if minutes <= 0:
            return None
        # Preserve the existing summary rule: whole days are local wall time;
        # shorter intervals are elapsed UTC time (including DST transitions).
        if minutes % 1440:
            step = timedelta(minutes=minutes)
            return base + step * max(1, (now - base) // step + 1)
    else:
        minutes = int(row.get('every_minutes') or row.get('interval_minutes') or 0)
        if minutes <= 0:
            return None
    # Match the wall-clock phase; in the repeated autumn hour the first
    # occurrence can already be past even if its local clock looks future.
    step = timedelta(minutes=minutes)
    local_base = base.astimezone(ROME).replace(tzinfo=None)
    local_now = now.astimezone(ROME).replace(tzinfo=None)
    n = max(1, (local_now - local_base) // step + 1)
    candidate = (local_base + n * step).replace(tzinfo=ROME).astimezone(timezone.utc)
    while candidate <= now:
        n += 1
        candidate = (local_base + n * step).replace(tzinfo=ROME).astimezone(timezone.utc)
    return candidate


async def advance(db, table, row, now, *, reason):
    """CAS the slot before external effects; no fabricated last_sent_at."""
    active, due_expr, summary = TABLES[table]
    row = dict(row)
    due = row.get('next_run_at') or row.get('publish_at')
    following = next_publication(table, row, now)
    if summary:
        values = (following.isoformat() if following else None, 'active' if following else 'completed')
        sets = 'next_run_at = ?, status = ?'
    else:
        values = (following.isoformat() if following else str(due), int(following is not None))
        sets = 'next_run_at = ?, enabled = ?'
    # Only scheduler owns the slot; concurrent command edits are not overwritten.
    if is_postgres(db):
        changed = await db.compare_and_swap_publication(table, row, following.isoformat() if following else None, now.isoformat())
    else:
        conn = db._conn
        cursor = await conn.execute(
            f'UPDATE {table} SET {sets}, updated_at = ? WHERE id = ? AND {active} AND {due_expr} = ?',
            (*values, now.isoformat(), int(row['id']), due),
        )
        await conn.commit()
        changed = cursor.rowcount == 1
    if changed:
        logger.info('publication %s table=%s id=%s due=%s next=%s', reason, table, row['id'], due, following)
    return changed


async def skip_expired(db, now=None, *, startup=False, tables=None):
    now = now or datetime.now(timezone.utc)
    cutoff = now if startup else now - timedelta(seconds=LATE_SECONDS)
    count = 0
    for table in tables or TABLES:
        active, due_expr, _ = TABLES[table]
        if is_postgres(db):
            rows = await db.publication_candidates(table, cutoff.isoformat())
        else:
            rows = await db.fetchall(f'SELECT * FROM {table} WHERE {active} AND julianday({due_expr}) <= julianday(?)',
                                     (cutoff.isoformat(),))
        for row in rows:
            count += await advance(db, table, row, now, reason='SKIP_EXPIRED')
    return count


async def claim(db, table, row, now=None):
    now = now or datetime.now(timezone.utc)
    row = dict(row)
    due = _parse_utc_iso(row.get('next_run_at') or row.get('publish_at'))
    if due is None or due > now:
        return False
    if due <= now - timedelta(seconds=LATE_SECONDS):
        await advance(db, table, row, now, reason='SKIP_EXPIRED')
        return False
    return await advance(db, table, row, now, reason='CLAIM')


async def record_summary_sent(db, table, schedule_id):
    assert table in ('channel_summary_schedule', 'server_summary_schedule')
    now = datetime.now(timezone.utc).isoformat()
    if is_postgres(db):
        await db.record_summary_publication_sent(table, schedule_id, now)
    else:
        await db.execute(f'UPDATE {table} SET last_run_at = ?, last_sent_at = ? WHERE id = ?', (now, now, schedule_id))


def summary_window(row, now):
    """Resolve relative windows on execution, not schedule creation."""
    kind = str(row.get('type') or row.get('schedule_type') or 'oggi').lower()
    local = now.astimezone(ROME)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if kind == 'ieri':
        return midnight - timedelta(days=1), midnight, kind
    if kind == 'ultimi':
        start = _parse_utc_iso(row.get('start_ts'))
        end = _parse_utc_iso(row.get('end_ts'))
        duration = max(timedelta(minutes=1), end - start) if start and end else timedelta(hours=1)
        return (local.astimezone(timezone.utc) - duration).astimezone(ROME), local, kind
    if kind == 'range':
        start = _parse_utc_iso(row.get('start_ts'))
        end = _parse_utc_iso(row.get('end_ts'))
        if start is None or end is None or end <= start:
            raise ValueError('invalid fixed summary range')
        return start.astimezone(ROME), end.astimezone(ROME), kind
    return midnight, local, 'oggi'
