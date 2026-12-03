"""Database configuration for the staged PostgreSQL migration.

This module does not connect to either database. The live application remains
SQLite-only until the complete PostgreSQL repository is implemented and tested.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping


@dataclass(frozen=True)
class DatabaseConfig:
    backend: str = "sqlite"
    sqlite_path: str = "bot.sqlite"
    postgres_dsn: str = field(default="", repr=False)
    pool_min: int = 1
    pool_max: int = 3
    connect_timeout: int = 10
    pool_timeout: int = 15
    statement_timeout_ms: int = 30000
    lock_timeout_ms: int = 5000
    application_name: str = "barcellometro-main"

    def __post_init__(self) -> None:
        if self.backend not in {"sqlite", "postgresql"}:
            raise ValueError("BM_DB_BACKEND must be sqlite or postgresql")
        if not self.sqlite_path:
            raise ValueError("DB_PATH cannot be empty")
        if self.backend == "postgresql" and not self.postgres_dsn.strip():
            raise ValueError("BM_POSTGRES_DSN is required for PostgreSQL")
        if not 1 <= self.pool_min <= self.pool_max <= 7:
            raise ValueError("Invalid PostgreSQL pool bounds (1 <= min <= max <= 7)")
        if not 1 <= self.connect_timeout <= 60 or not 1 <= self.pool_timeout <= 120:
            raise ValueError("Invalid PostgreSQL connection/pool timeout")
        if not 100 <= self.lock_timeout_ms <= self.statement_timeout_ms <= 600000:
            raise ValueError("Invalid PostgreSQL lock/statement timeout")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, instance_mode: str = "main") -> DatabaseConfig:
        env = os.environ if env is None else env
        mode = instance_mode.strip().lower()
        worker = mode.startswith("worker")
        def number(name: str, default: int) -> int:
            try:
                return int(env.get(name, str(default)))
            except ValueError:
                raise ValueError(f"{name} must be an integer") from None
        return cls(
            backend=env.get("BM_DB_BACKEND", "sqlite").strip().lower(),
            sqlite_path=env.get("DB_PATH", "bot.sqlite"),
            postgres_dsn=env.get("BM_POSTGRES_DSN", ""),
            pool_min=number("BM_POSTGRES_POOL_MIN", 1),
            pool_max=number("BM_POSTGRES_POOL_MAX", 2 if worker else 3),
            connect_timeout=number("BM_POSTGRES_CONNECT_TIMEOUT", 10),
            pool_timeout=number("BM_POSTGRES_POOL_TIMEOUT", 15),
            statement_timeout_ms=number("BM_POSTGRES_STATEMENT_TIMEOUT_MS", 30000),
            lock_timeout_ms=number("BM_POSTGRES_LOCK_TIMEOUT_MS", 5000),
            application_name=f"barcellometro-{mode if mode in {'main', 'worker', 'worker1', 'worker2'} else 'main'}",
        )

    def require_live_sqlite(self) -> None:
        if self.backend != "sqlite":
            raise RuntimeError("PostgreSQL runtime is not enabled yet; complete migration and cutover first. No SQLite fallback.")
