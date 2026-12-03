"""Repository API and schema regression checks."""
import asyncio
import inspect
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest

from app.services.postgres_repository import PostgresRepository
from app.services.postgres_schema_v1 import (
    TABLE_DDL, INDEX_DDL, TABLE_NAMES, IDENTITY_TABLES, NULLABLE_UNIQUE_TABLES,
    initialize_empty_schema,
)


def test_native_repository_contract_and_dependencies():
    import ast
    from pathlib import Path
    source = Path(inspect.getsourcefile(PostgresRepository)).read_text()
    klass = next(n for n in ast.parse(source).body if isinstance(n,ast.ClassDef))
    methods={n.name for n in klass.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
    import json
    contract = json.loads(Path("tests/postgres_repository_contract.json").read_text())["methods"]
    common = methods & set(contract)
    # All domain methods must be implemented independently, not inherited
    # from SQLite. Only the transport and SQLite-specific schema lifecycle
    # methods are allowed to differ.
    assert common == set(contract)
    assert len(common) == 332
    for name in contract:
        right = inspect.signature(getattr(PostgresRepository, name))
        assert [[p.name,p.kind.name,repr(p.default)] for p in right.parameters.values()] == contract[name], name
    assert {'increment_usage','record_inactivity_history','create_message_campaign','mark_message_deleted'} <= common
    for n in ast.walk(klass):
        if isinstance(n,ast.Attribute) and isinstance(n.value,ast.Name) and n.value.id=='self':
            assert n.attr in methods or n.attr in {'execute','fetchone','fetchall','transaction'}, n.attr
    assert 'self._conn' not in source and 'lastrowid' not in source
    assert 'julianday(' not in source and 'INSERT OR IGNORE' not in source
    assert 'require_live_backend' in Path('app/core/config.py').read_text()


class SchemaProbe:
    def __init__(self,name='barcellometro_test_schema',count=0):
        self.name=name;self.count=count;self.executed=[];self.state=[]
    @asynccontextmanager
    async def transaction(self):
        self.state.append('begin')
        try: yield self
        except BaseException:
            self.state.append('rollback');raise
        else: self.state.append('commit')
    async def fetchone(self,query,params=()):
        return {'name':self.name} if 'current_database' in query else {'count':self.count}
    async def execute(self,query,params=()): self.executed.append(query);return 0


@pytest.mark.parametrize('name,count,expected,error',[
    ('overlay_manager',0,'overlay_manager',ValueError),
    ('overlay_manager',0,'barcellometro_test_schema',RuntimeError),
    ('barcellometro_test_schema',1,'barcellometro_test_schema',RuntimeError),
    ('barcellometro_test_schema',0,'barcellometro_test_schema',None),
])
def test_schema_init_rejects_wrong_or_nonempty_database(name,count,expected,error):
    probe=SchemaProbe(name,count)
    if error:
        with pytest.raises(error): asyncio.run(initialize_empty_schema(probe,expected_database=expected))
        assert not any(q.startswith('CREATE ') for q in probe.executed)
    else:
        asyncio.run(initialize_empty_schema(probe,expected_database=expected))
        assert probe.state==['begin','commit']
        assert sum(q.startswith('CREATE TABLE') for q in probe.executed)==67
        assert len(probe.executed)==92


def test_schema_init_rolls_back_on_ddl_error():
    class Broken(SchemaProbe):
        async def execute(self, query, params=()):
            await super().execute(query,params)
            if query.startswith('CREATE TABLE aura_results'):
                raise RuntimeError('simulated DDL error')
    probe=Broken()
    with pytest.raises(RuntimeError,match='simulated DDL error'):
        asyncio.run(initialize_empty_schema(probe,expected_database=probe.name))
    assert probe.state==['begin','rollback']
    assert not any(q.startswith('CREATE INDEX') for q in probe.executed)


def test_publication_candidates_use_native_timestamp_cast_and_fixed_tables():
    class Probe(PostgresRepository):
        def __init__(self): self.queries=[]
        async def fetchall(self,query,params=()):
            self.queries.append((query,params));return []
    async def run():
        from app.services.scheduled_publications import TABLES
        db=Probe();cutoff='2026-12-03T10:00:00+00:00'
        for table,(_,expr,_) in TABLES.items():
            assert await db.publication_candidates(table,cutoff)==[]
            query,params=db.queries[-1]
            assert f'CAST({expr} AS timestamptz)' in query
            assert 'CAST(%s AS timestamptz)' in query and params==(cutoff,)
        with pytest.raises(KeyError): await db.publication_candidates('settings',cutoff)
        assert len(db.queries)==5
    asyncio.run(run())


def test_native_voice_cleanup_skips_invalid_metadata_and_locks_rows():
    class Probe(PostgresRepository):
        def __init__(self): self.queries=[];self.in_tx=False
        @asynccontextmanager
        async def transaction(self):
            self.in_tx=True
            try: yield self
            finally: self.in_tx=False
        async def fetchall(self,q,params=()):
            assert self.in_tx and 'FOR UPDATE' in q
            self.queries.append((q,params))
            return [{'locator':'(0,1)','meta_json':'{"source":"worker"}'},{'locator':'(0,2)','meta_json':'bad'},{'locator':'(0,3)','meta_json':'{"source":"main"}'}]
        async def execute(self,q,params=()):
            assert self.in_tx
            self.queries.append((q,params));return 1
    async def run():
        db=Probe(); assert await db.close_open_voice_sessions(ended_ts='end',source='worker',started_before_ts='cutoff')==1
        assert db.queries[0][1]==('cutoff',)
        assert db.queries[1][1]==('end','(0,1)')
        assert not db.in_tx
    asyncio.run(run())


def test_native_query_placeholders_and_no_sqlite_specific_operations():
    import ast
    from pathlib import Path
    source=Path(inspect.getsourcefile(PostgresRepository)).read_text()
    tree=ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node,ast.Call) or not isinstance(node.func,ast.Attribute) or node.func.attr not in {'execute','fetchone','fetchall'} or not node.args:
            continue
        sql=node.args[0]
        if not isinstance(sql,ast.Constant) or not isinstance(sql.value,str):
            continue
        query=sql.value
        assert '?' not in query
        assert not re.search(r'\b(?:julianday|strftime|json_extract|json_valid|changes)\s*\(|INSERT OR IGNORE|PRAGMA ',query,re.I)
        assert '%s IS NULL' not in query
        assert 'ABS(total)' not in query
        if len(node.args)>1 and isinstance(node.args[1],ast.Tuple) and not any(isinstance(v,ast.Starred) for v in node.args[1].elts):
            assert len(re.findall(r'%s',query.replace('%%',''))) == len(node.args[1].elts),query
