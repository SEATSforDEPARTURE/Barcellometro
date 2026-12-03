"""Offline functional assertions; actual SQL dialect is tested by the release gate."""
import asyncio
import ast
from pathlib import Path

import pytest
from tests.test_postgres_schema_repository import LocalExecutor
from tools.maintenance.bm_postgres_functional import SHARED_SCENARIOS


@pytest.mark.parametrize('scenario', SHARED_SCENARIOS, ids=lambda s:s.__name__)
def test_shared_functional_contract(scenario):
    db = LocalExecutor()
    try:
        asyncio.run(scenario(db))
    finally:
        db.conn.close()


def test_python_regexes_preserved_in_native_repository():
    def patterns(path):
        tree = ast.parse(Path(path).read_text(encoding='utf-8'))
        return sorted(ast.unparse(n) for n in ast.walk(tree) if isinstance(n,ast.Call)
                      and isinstance(n.func,ast.Attribute) and isinstance(n.func.value,ast.Name)
                      and n.func.value.id=='re')
    assert patterns('tests/_legacy_sqlite_reference.py') == patterns('app/services/postgres_repository.py')


@pytest.mark.parametrize('change', [
    {'database_name':'barcellometro'},
    {'role_name':'barcellometro_app'},
    {'local_socket':False},
    {'socket_directory':'/var/run/postgresql'},
])
def test_functional_gate_refuses_non_private_target(change):
    from tools.maintenance.bm_postgres_functional import run_functional_contracts
    class Probe:
        async def fetchone(self, query):
            return {'database_name':'barcellometro_test_smoke','role_name':'bm_test',
                    'local_socket':True,'socket_directory':'/tmp/bm-pg-fixture/socket', **change}
    # Probe intentionally has no write methods. Refusal must precede all writes.
    with pytest.raises(AssertionError, match='refusing non-isolated'):
        asyncio.run(run_functional_contracts(Probe()))
