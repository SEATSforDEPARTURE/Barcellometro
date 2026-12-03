"""Functional assertions against native PostgreSQL."""
import asyncio
import ast
from pathlib import Path

import pytest
from tests.postgres_native.repository import open_test_repository
from tools.maintenance.bm_postgres_functional import SHARED_SCENARIOS


@pytest.mark.parametrize('scenario', SHARED_SCENARIOS, ids=lambda s:s.__name__)
def test_shared_functional_contract(scenario):
    async def run():
        db = await open_test_repository()
        try:
            await scenario(db)
        finally:
            await db.close()
    asyncio.run(run())
