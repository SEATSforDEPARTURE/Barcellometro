import asyncio
from app.core.database_config import DatabaseConfig
from app.services.postgres_repository import PostgresRepository


def repository():
    return PostgresRepository(DatabaseConfig(backend="postgresql", postgres_dsn="unused"))


def run(coro):
    return asyncio.run(coro)


def test_fetch_aura_channel_users_with_history_before_handles_dict_rows_and_null_user_id() -> None:
    async def _scenario() -> None:
        db = repository()
        valid_row = {"user_id": 123}
        null_row = {"user_id": None}
        missing_user_id_row = {"other_col": 1}
        
        async def _fake_fetchall(*_args, **_kwargs):
            return [valid_row, null_row, missing_user_id_row]

        db.fetchall = _fake_fetchall  # type: ignore[method-assign]

        users = await db.fetch_aura_channel_users_with_history_before("g1", "c1", "2026-04-02T00:00:00+00:00", ["123", "999"])
        assert users == {"123"}

    run(_scenario())


def test_has_aura_channel_history_before_handles_dict_row_with_missing_key() -> None:
    async def _scenario() -> None:
        db = repository()
        has_rows_row = {"has_rows": 1}
        missing_key_row = {"other_col": 1}

        async def _fake_fetchone_has_rows(*_args, **_kwargs):
            return has_rows_row

        db.fetchone = _fake_fetchone_has_rows  # type: ignore[method-assign]
        assert await db.has_aura_channel_history_before("g1", "c1", "2026-04-02T00:00:00+00:00") is True

        async def _fake_fetchone_missing_key(*_args, **_kwargs):
            return missing_key_row

        db.fetchone = _fake_fetchone_missing_key  # type: ignore[method-assign]
        assert await db.has_aura_channel_history_before("g1", "c1", "2026-04-02T00:00:00+00:00") is False

    run(_scenario())
