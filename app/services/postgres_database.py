"""Native asynchronous PostgreSQL transport, not a SQLite SQL translator.

BM-0010: available to future repositories and isolated tools only. It is not
registered with the running Discord bot. The driver is loaded on explicit open.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Mapping, Protocol, Sequence

from app.core.database_config import DatabaseConfig

Params = Sequence[Any] | Mapping[str, Any]


class DatabaseExecutor(Protocol):
    """Native parameterized SQL interface; transactions use one connection."""
    async def execute(self, query: str, params: Params = ()) -> int: ...
    async def fetchone(self, query: str, params: Params = ()) -> dict[str, Any] | None: ...
    async def fetchall(self, query: str, params: Params = ()) -> list[dict[str, Any]]: ...


class _PostgresSession:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def execute(self, query: str, params: Params = ()) -> int:
        async with self._conn.cursor() as cur:
            await cur.execute(query, params)
            return cur.rowcount

    async def fetchone(self, query: str, params: Params = ()) -> dict[str, Any] | None:
        async with self._conn.cursor() as cur:
            await cur.execute(query, params)
            return await cur.fetchone()

    async def fetchall(self, query: str, params: Params = ()) -> list[dict[str, Any]]:
        async with self._conn.cursor() as cur:
            await cur.execute(query, params)
            return await cur.fetchall()


def _build_pool(config: DatabaseConfig) -> Any:
    try:
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool
    except ImportError:
        raise RuntimeError("PostgreSQL dependencies missing; install tools/maintenance/requirements_postgres.txt in the venv") from None
    # Options are validated integers, not user-provided SQL. UTC for stored
    # timestamps; scheduler Europe/Rome conversion stays in application code.
    return AsyncConnectionPool(
        conninfo=config.postgres_dsn,
        min_size=config.pool_min,
        max_size=config.pool_max,
        timeout=config.pool_timeout,
        open=False,
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "connect_timeout": config.connect_timeout,
            "application_name": config.application_name,
            "options": f"-c timezone=UTC -c search_path=public,pg_catalog -c statement_timeout={config.statement_timeout_ms} -c lock_timeout={config.lock_timeout_ms}",
        },
    )


class PostgresDatabase:
    def __init__(self, config: DatabaseConfig) -> None:
        if config.backend != "postgresql":
            raise ValueError("PostgresDatabase requires an explicit PostgreSQL configuration")
        self._config = config
        self._pool: Any = None
        self._lifecycle = asyncio.Lock()

    async def connect(self) -> None:
        async with self._lifecycle:
            if self._pool is not None:
                return
            pool = _build_pool(self._config)
            try:
                await pool.open(wait=True, timeout=self._config.pool_timeout)
            except BaseException:
                await pool.close()
                raise
            self._pool = pool

    async def close(self) -> None:
        async with self._lifecycle:
            if self._pool is not None:
                pool, self._pool = self._pool, None
                await pool.close()

    async def __aenter__(self) -> PostgresDatabase:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def _require_pool(self) -> Any:
        if self._pool is None:
            raise RuntimeError("PostgreSQL pool is not open")
        return self._pool

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[DatabaseExecutor]:
        """Commit on success, roll back on exception/cancellation; no retries.

        Use the yielded executor for every operation in the transaction. Never
        call the outer database methods from inside it (they borrow separately).
        """
        async with self._require_pool().connection() as conn:
            async with conn.transaction():
                yield _PostgresSession(conn)

    async def execute(self, query: str, params: Params = ()) -> int:
        async with self._require_pool().connection() as conn:
            return await _PostgresSession(conn).execute(query, params)

    async def fetchone(self, query: str, params: Params = ()) -> dict[str, Any] | None:
        async with self._require_pool().connection() as conn:
            return await _PostgresSession(conn).fetchone(query, params)

    async def fetchall(self, query: str, params: Params = ()) -> list[dict[str, Any]]:
        async with self._require_pool().connection() as conn:
            return await _PostgresSession(conn).fetchall(query, params)


def retryable_transaction_error(exc: BaseException) -> bool:
    """Only classify; callers must retry an entire safe transaction explicitly."""
    return getattr(exc, "sqlstate", None) in {"40001", "40P01"}
