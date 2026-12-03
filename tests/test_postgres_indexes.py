"""Offline index-installation guard tests; native DDL runs in the release gate."""
import asyncio
from pathlib import Path

import pytest
from tools.maintenance import bm_postgres_indexes as indexes
from tests.test_postgres_schema_repository import LocalExecutor


class FakeConn:
    autocommit = True

    def __init__(self):
        self.identity = {'database': 'barcellometro', 'role': 'barcellometro_app'}
        self.rows = {}
        self.writes = []
        self.fail_on = None
        self.result = None

    def cursor(self): return self
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def fetchone(self): return self.result

    def execute(self, query, params=None):
        if query.startswith('SELECT current_database'):
            self.result = self.identity
        elif query == indexes.CATALOG:
            self.result = self.rows.get(params[0])
        elif query.startswith('CREATE INDEX CONCURRENTLY '):
            name = query.split()[3]
            self.writes.append(query)
            spec = next(s for s in indexes.INDEXES if s[0] == name)
            self.rows[name] = index_row(spec, valid=(name != self.fail_on))
            if name == self.fail_on:
                raise TimeoutError('synthetic interrupted index build')
        elif query.startswith('DROP INDEX CONCURRENTLY public.'):
            self.writes.append(query)
            self.rows.pop(query.rsplit('.', 1)[1])
        else:
            raise AssertionError(query)


def index_row(spec, valid=True):
    return {'definition': indexes.expected_definition(spec), 'indisvalid': valid,
            'indisready': valid, 'indislive': True}


def apply(conn, **kwargs):
    indexes.install(conn, expected_identity=('barcellometro', 'barcellometro_app'), **kwargs)


def test_five_additive_nonunique_indexes_and_idempotence():
    conn = FakeConn()
    apply(conn)
    assert len(conn.writes) == len(indexes.INDEXES) == 5
    assert all(q.startswith('CREATE INDEX CONCURRENTLY ') for q in conn.writes)
    assert all('ON public.' in q and 'IF NOT EXISTS' not in q for q in conn.writes)
    apply(conn)
    assert len(conn.writes) == 5


@pytest.mark.parametrize('bad_identity', [('overlay_manager', 'barcellometro_app'), ('barcellometro', 'postgres')])
def test_refuses_wrong_target_before_ddl(bad_identity):
    conn = FakeConn()
    conn.identity = dict(zip(('database', 'role'), bad_identity))
    with pytest.raises(RuntimeError, match='identity'):
        apply(conn)
    assert not conn.writes


def test_requires_autocommit():
    conn = FakeConn()
    conn.autocommit = False
    with pytest.raises(RuntimeError, match='autocommit'):
        apply(conn)
    assert not conn.writes


@pytest.mark.parametrize('repair', [False, True])
def test_conflicting_definition_never_dropped(repair):
    conn = FakeConn()
    spec = indexes.INDEXES[-1]
    conn.rows[spec[0]] = {**index_row(spec, valid=False), 'definition': 'unexpected index definition'}
    with pytest.raises(RuntimeError, match='Unexpected index'):
        apply(conn, repair_invalid=repair)
    assert not conn.writes


def test_interrupted_build_can_be_repaired_only_explicitly():
    conn = FakeConn()
    conn.fail_on = indexes.INDEXES[1][0]
    with pytest.raises(TimeoutError):
        apply(conn)
    assert len(conn.writes) == 2
    conn.fail_on = None
    with pytest.raises(RuntimeError, match='--repair-invalid'):
        apply(conn)
    assert len(conn.writes) == 2
    apply(conn, repair_invalid=True)
    drops = [q for q in conn.writes if q.startswith('DROP')]
    assert drops == ['DROP INDEX CONCURRENTLY public.' + indexes.INDEXES[1][0]]
    assert all(row['indisvalid'] for row in conn.rows.values())


def test_barcello_existing_primary_key_covers_reversed_order():
    source = Path('app/services/postgres_schema_v1.py').read_text()
    assert 'window_end_ts TEXT COLLATE "C" NOT NULL' in source
    assert 'PRIMARY KEY (guild_id, channel_id, window_minutes, window_end_ts)' in source
    db = LocalExecutor()
    async def verify():
        for ts, score in [('2026-01-03', 30), ('2026-01-01', 10), ('2026-01-02', 20)]:
            await db.put_barcello_snapshot(guild_id='g',channel_id='c',window_minutes=60,
                window_end_ts=ts,score=score,reasons_json='{}',metrics_json='{}',computed_ts=ts)
        rows = await db.get_barcello_snapshots_before('g','c',60,'2026-01-03',limit=2)
        assert [r['score'] for r in rows] == [20,10]
        row = await db.get_barcello_snapshot_before('g','c',60,'2026-01-03')
        assert row['score'] == 20
        assert all('DESC NULLS FIRST' in sql for sql, _ in db.statements[-2:])
    try:
        asyncio.run(verify())
    finally:
        db.conn.close()
