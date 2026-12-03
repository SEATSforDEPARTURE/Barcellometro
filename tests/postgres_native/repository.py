"""Test-only fixture; each scenario provisions a fresh private PostgreSQL DB."""
from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

from app.core.database_config import DatabaseConfig
from app.services.postgres_repository import PostgresRepository
from app.services.postgres_schema_v1 import initialize_empty_schema


class NativeTestRepository(PostgresRepository):
    def __init__(self):
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        from tools.maintenance.bm_postgres_migrate import verify_private_endpoint

        dsn = os.environ.get('BM_NATIVE_TEST_DSN', '')
        verify_private_endpoint(dsn)
        cfg = conninfo_to_dict(dsn)
        self._expected_data = str(Path(cfg['host']).parent / 'data')
        self._test_name = 'barcellometro_test_reg_' + uuid4().hex
        self._admin_dsn = make_conninfo(dsn, dbname='postgres')
        self._created = False
        self.statements = []
        super().__init__(DatabaseConfig(backend='postgresql',
                                       postgres_dsn=make_conninfo(dsn, dbname=self._test_name),
                                       pool_min=1, pool_max=2,
                                       application_name='bm-native-regression'))

    async def _admin(self, *, create):
        from psycopg import AsyncConnection, sql
        async with await AsyncConnection.connect(self._admin_dsn, autocommit=True,
                                                connect_timeout=5) as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT current_database(), current_user, "
                                  "current_setting('data_directory'), current_setting('listen_addresses')")
                identity = await cur.fetchone()
                if identity != ('postgres', 'bm_test', self._expected_data, ''):
                    raise RuntimeError('Native regression cluster identity mismatch')
                if create:
                    await cur.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(self._test_name)))
                else:
                    await cur.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(self._test_name)))

    async def connect(self):
        if not self._created:
            await self._admin(create=True)
            self._created = True
        try:
            await super().connect()
        except BaseException:
            await self.close()
            raise

    async def initialize_test_schema(self):
        await initialize_empty_schema(self, expected_database=self._test_name)

    async def close(self):
        await super().close()
        if self._created:
            await self._admin(create=False)
            self._created = False

    async def execute(self, query, params=()):
        self.statements.append((query, params))
        return await super().execute(query, params)

    async def fetchone(self, query, params=()):
        self.statements.append((query, params))
        return await super().fetchone(query, params)

    async def fetchall(self, query, params=()):
        self.statements.append((query, params))
        return await super().fetchall(query, params)


async def open_test_repository():
    db = NativeTestRepository()
    await db.connect()
    try:
        await db.initialize_test_schema()
    except BaseException:
        await db.close()
        raise
    return db
