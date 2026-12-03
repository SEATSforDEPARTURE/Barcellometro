import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace

import pytest

from app.core.database_config import DatabaseConfig
from app.core.config import load_config
from app.services import postgres_database as pg
from tools.maintenance.bm_sqlite_inventory import inventory


def test_configuration_and_pool_defaults():
    with pytest.raises(ValueError, match='BM_POSTGRES_DSN'):
        DatabaseConfig.from_env({})
    assert DatabaseConfig.from_env({'BM_POSTGRES_DSN': 'fixture'}).backend == 'postgresql'
    assert DatabaseConfig.from_env({'BM_POSTGRES_DSN': 'fixture'}).pool_max == 3
    assert DatabaseConfig.from_env({'BM_POSTGRES_DSN': 'fixture'}, instance_mode='worker1').pool_max == 2
    c = DatabaseConfig.from_env({'BM_DB_BACKEND': 'postgresql', 'BM_POSTGRES_DSN': 'secret-dsn'})
    assert 'secret-dsn' not in repr(c)


@pytest.mark.parametrize('env', [
    {'BM_DB_BACKEND': 'other'},
    {'BM_DB_BACKEND': 'postgresql'},
    {'BM_POSTGRES_POOL_MIN': '3', 'BM_POSTGRES_POOL_MAX': '2'},
    {'BM_POSTGRES_POOL_MAX': '8'},
    {'BM_POSTGRES_CONNECT_TIMEOUT': '0'},
    {'BM_POSTGRES_LOCK_TIMEOUT_MS': '50000'},
    {'BM_POSTGRES_POOL_MAX': 'not-int'},
])
def test_invalid_config(env):
    with pytest.raises(ValueError):
        DatabaseConfig.from_env({**({'BM_POSTGRES_DSN':'fixture'} if env != {'BM_DB_BACKEND':'postgresql'} else {}), **env})


def test_live_config_refuses_sqlite_and_early_cutover(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr('app.core.config.load_dotenv', lambda: None)
    monkeypatch.setenv('BM_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('DB_PATH', 'custom.sqlite')
    monkeypatch.setenv('INSTANCE_MODE', 'worker2')
    with pytest.raises(RuntimeError, match='SQLite startup blocked'):
        load_config()
    assert DatabaseConfig.from_env({'BM_POSTGRES_DSN': 'fixture'}, instance_mode='worker2').pool_max == 2
    monkeypatch.setenv('BM_DB_BACKEND', 'postgresql')
    monkeypatch.setenv('BM_POSTGRES_DSN', 'secret-dsn')
    with pytest.raises(RuntimeError, match='No SQLite fallback'):
        load_config()


class FakePool:
    def __init__(self):
        self.events = []
        self.fail_open = False
    async def open(self, **kwargs):
        self.events.append(('open', kwargs))
        if self.fail_open:
            raise TimeoutError('fake')
    async def close(self):
        self.events.append('close')
    @asynccontextmanager
    async def connection(self):
        self.events.append('borrow')
        try:
            yield self
        finally:
            self.events.append('return')
    @asynccontextmanager
    async def cursor(self):
        yield self
    async def execute(self, query, params):
        self.events.append((query, params))
    rowcount = 1
    async def fetchone(self):
        return {'id': 42}
    async def fetchall(self):
        return [{'id': 42}]
    @asynccontextmanager
    async def transaction(self):
        self.events.append('begin')
        try:
            yield
        except BaseException:
            self.events.append('rollback')
            raise
        else:
            self.events.append('commit')


def config():
    return DatabaseConfig(backend='postgresql', postgres_dsn='fake')


def test_pool_lifecycle_and_bound_params(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(pg, '_build_pool', lambda _: pool)
    async def run():
        db = pg.PostgresDatabase(config())
        with pytest.raises(RuntimeError, match='not open'):
            await db.fetchone('SELECT 1')
        async with db:
            await db.connect()
            assert await db.execute('UPDATE t SET v=%s', ('x',)) == 1
            assert await db.fetchone('SELECT id FROM t WHERE v=%s', ('x',)) == {'id': 42}
            assert await db.fetchall('SELECT id FROM t') == [{'id': 42}]
        await db.close()
    asyncio.run(run())
    assert pool.events[0] == ('open', {'wait': True, 'timeout': 15})
    assert pool.events.count('borrow') == pool.events.count('return') == 3
    assert pool.events.count('close') == 1
    assert ('UPDATE t SET v=%s', ('x',)) in pool.events


def test_transaction_uses_one_connection_and_rolls_back(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(pg, '_build_pool', lambda _: pool)
    async def run():
        async with pg.PostgresDatabase(config()) as db:
            async with db.transaction() as tx:
                await tx.execute('UPDATE x SET v=%s', (1,))
                await tx.fetchone('SELECT v FROM x')
            with pytest.raises(ValueError):
                async with db.transaction() as tx:
                    await tx.execute('UPDATE x SET v=%s', (2,))
                    raise ValueError('abort')
            with pytest.raises(asyncio.CancelledError):
                async with db.transaction():
                    raise asyncio.CancelledError()
    asyncio.run(run())
    assert pool.events.count('borrow') == pool.events.count('return') == 3
    assert pool.events.count('commit') == 1
    assert pool.events.count('rollback') == 2


def test_failed_open_closes_pool_without_fallback(monkeypatch):
    pool = FakePool()
    pool.fail_open = True
    monkeypatch.setattr(pg, '_build_pool', lambda _: pool)
    async def run():
        db = pg.PostgresDatabase(config())
        with pytest.raises(TimeoutError):
            await db.connect()
        with pytest.raises(RuntimeError, match='not open'):
            await db.execute('SELECT 1')
    asyncio.run(run())
    assert pool.events[-1] == 'close'


def test_transaction_error_classification():
    assert pg.retryable_transaction_error(SimpleNamespace(sqlstate='40001'))
    assert pg.retryable_transaction_error(SimpleNamespace(sqlstate='40P01'))
    assert not pg.retryable_transaction_error(SimpleNamespace(sqlstate='23505'))
    assert not pg.retryable_transaction_error(TimeoutError())


def test_inventory_keeps_legacy_schema_without_row_data(tmp_path):
    p = tmp_path / 'source.sqlite'
    with closing(sqlite3.connect(p)) as db:
        db.executescript('''CREATE TABLE activity_monitoring_config(id INTEGER PRIMARY KEY AUTOINCREMENT, value TEXT);
        CREATE INDEX value_idx ON activity_monitoring_config(value);
        INSERT INTO activity_monitoring_config(value) VALUES ('private-content');''')
        db.commit()
    data = inventory(p)
    assert set(data['tables']) == {'activity_monitoring_config'}
    assert data['sequences'] == {'activity_monitoring_config': 1}
    assert data['tables']['activity_monitoring_config']['indexes']
    assert 'private-content' not in repr(data)
    with closing(sqlite3.connect(p)) as db:
        assert db.execute('SELECT value FROM activity_monitoring_config').fetchone() == ('private-content',)
    with pytest.raises(FileNotFoundError):
        inventory(tmp_path / 'missing.sqlite')


def test_pool_constructor_uses_native_psycopg_options(monkeypatch):
    import sys
    import types
    rows = types.ModuleType('psycopg.rows')
    rows.dict_row = object()
    pool_module = types.ModuleType('psycopg_pool')
    pool_module.AsyncConnectionPool = lambda **kwargs: kwargs
    monkeypatch.setitem(sys.modules, 'psycopg.rows', rows)
    monkeypatch.setitem(sys.modules, 'psycopg_pool', pool_module)
    pool = pg._build_pool(DatabaseConfig(backend='postgresql', postgres_dsn='fake', pool_max=2))
    assert pool['conninfo'] == 'fake'
    assert pool['open'] is False
    assert pool['min_size'] == 1 and pool['max_size'] == 2
    assert pool['kwargs']['autocommit'] is True
    assert pool['kwargs']['row_factory'] is rows.dict_row
    assert pool['kwargs']['options'] == '-c timezone=UTC -c search_path=public,pg_catalog -c statement_timeout=30000 -c lock_timeout=5000'
