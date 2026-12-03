"""Offline state-machine, preservation and activation safety tests."""
from contextlib import contextmanager, closing
import asyncio
import json
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock

import pytest
from app.core import database_cutover as gate
from app.core.database_config import DatabaseConfig
from app.services.database_runtime import create_live_repository, initialize_runtime_database
from app.services.postgres_repository import PostgresRepository
from app.services.postgres_schema_v1 import TABLE_NAMES
from tools.maintenance import bm_postgres_cutover as c
from tools.maintenance import bm_postgres_migrate as m
from tools.maintenance import bm_deploy as deploy

DSN = 'postgresql://barcellometro_app:test%3Asecret@127.0.0.1:5432/barcellometro'
RESULT = {'tables':67,'rows':1,'identities':11}


def state(phase='postgresql', dsn=DSN):
    return {'version':1,'phase':phase,'id':'a'*32,'dsn_sha256':gate.dsn_fingerprint(dsn)}


def receipt(s=None):
    return {'id':(s or state())['id'],'schema_version':1,'source_sha256':'b'*64,
            'table_count':67,'row_count':1,'identity_count':11}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    import os
    for key in list(os.environ):
        if key.startswith('PG') or key in ('BM_DB_BACKEND','BM_POSTGRES_DSN'):
            monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize('bad',[DSN.replace('/barcellometro','/overlay_manager'),DSN.replace('127.0.0.1','otherhost'),
    DSN.replace('5432','55432'),DSN.replace('barcellometro_app','postgres'),DSN+'?options=wrong',
    DSN.replace('test%3Asecret',''),DSN.replace('test%3Asecret','%00secret')])
def test_dedicated_target_only(bad):
    assert gate.validate_production_dsn(DSN)
    assert not gate.validate_production_dsn(bad)
    with pytest.raises(m.MigrationError):
        c.edited_env(b'SECRET=private\n',bad)


@pytest.mark.parametrize('phase',['pending','ready'])
def test_pending_fences_both_backends(tmp_path,phase):
    c.write_json(tmp_path/gate.STATE_FILE,state(phase))
    with pytest.raises(RuntimeError,match='SQLite startup blocked'):
        create_live_repository(DatabaseConfig(backend='sqlite'))
    with pytest.raises(RuntimeError,match='not enabled'):
        create_live_repository(DatabaseConfig(backend='postgresql',postgres_dsn=DSN))
    with pytest.raises(RuntimeError,match='Cutover'):
        deploy.check_cutover_for_deploy(tmp_path)


def test_active_config_is_exact_and_no_fallback(tmp_path,monkeypatch):
    pg = DatabaseConfig(backend='postgresql',postgres_dsn=DSN)
    with pytest.raises(RuntimeError,match='not enabled'):
        create_live_repository(pg)
    c.write_json(tmp_path/gate.STATE_FILE,state())
    assert isinstance(create_live_repository(pg),PostgresRepository)
    with pytest.raises(RuntimeError,match='SQLite startup blocked'):
        create_live_repository(DatabaseConfig(backend='sqlite'))
    with pytest.raises(RuntimeError,match='not enabled'):
        create_live_repository(DatabaseConfig(backend='postgresql',postgres_dsn=DSN.replace('test','other')))
    monkeypatch.setenv('PGHOSTADDR','192.0.2.1')
    with pytest.raises(RuntimeError,match='libpq'):
        create_live_repository(pg)


def test_state_permissions_and_symlink(tmp_path):
    path=tmp_path/gate.STATE_FILE
    c.write_json(path,state())
    assert gate.read_state(tmp_path)==state()
    path.chmod(0o644)
    with pytest.raises(RuntimeError,match='Invalid'):
        gate.read_state(tmp_path)
    path.unlink()
    path.symlink_to(tmp_path/'missing')
    with pytest.raises(RuntimeError,match='inaccessible'):
        gate.read_state(tmp_path)


@pytest.mark.parametrize('kind',['missing','wrong-id','schema','identity','table-count','wrong-role','ok'])
def test_live_receipt_before_runtime_writes(tmp_path,kind):
    c.write_json(tmp_path/gate.STATE_FILE,state())
    pg=create_live_repository(DatabaseConfig(backend='postgresql',postgres_dsn=DSN))
    r=receipt()
    if kind=='wrong-id': r['id']='c'*32
    if kind=='schema': r['schema_version']=2
    if kind=='identity': r['identity_count']=10
    if kind=='table-count': r['table_count']=66
    pg.fetchone=AsyncMock(side_effect=[{'name':gate.DATABASE,'version':'140024'}, {'role':'wrong' if kind=='wrong-role' else gate.ROLE}])
    pg.fetchall=AsyncMock(side_effect=[[{'tablename':n} for n in TABLE_NAMES], [] if kind=='missing' else [r]])
    pg.execute=AsyncMock(side_effect=AssertionError('unexpected write'))
    if kind=='ok':
        asyncio.run(initialize_runtime_database(pg))
    else:
        with pytest.raises(RuntimeError):
            asyncio.run(initialize_runtime_database(pg))
    pg.execute.assert_not_awaited()


def test_env_edit_preserves_other_settings_and_keeps_secret_private(tmp_path):
    raw=b'# comment\nDISCORD_TOKEN=private\nBM_DB_BACKEND=sqlite\nexport BM_POSTGRES_DSN=""\nDB_PATH=bot.sqlite\n'
    expected=c.edited_env(raw,DSN)
    assert b'# comment\nDISCORD_TOKEN=private\nDB_PATH=bot.sqlite\n' in expected
    assert expected.count(b'BM_DB_BACKEND=')==1
    assert expected.count(b'BM_POSTGRES_DSN=')==1
    path=tmp_path/'main.env'
    c.atomic_write(path,expected)
    assert path.stat().st_mode & 0o077==0
    assert deploy.pg_config_values(path)=={'BM_DB_BACKEND':'postgresql','BM_POSTGRES_DSN':DSN}


@pytest.fixture
def fake_cutover(tmp_path,monkeypatch):
    root=tmp_path
    (root/'BM_snapshots').mkdir()
    original=b'BM_DB_BACKEND=sqlite\nDB_PATH=bot.sqlite\nDISCORD_TOKEN=private\n'
    for name in c.INSTANCES: c.atomic_write(root/name,original)
    source=root/'bot.sqlite'
    with closing(sqlite3.connect(source)) as db:
        db.execute('CREATE TABLE fixture(id INTEGER)')
        db.execute('INSERT INTO fixture VALUES (1)')
        db.commit()
    monkeypatch.setattr(m,'preflight_source',lambda *a:(source,0))
    monkeypatch.setattr(c,'PG_PARENT',root)
    monkeypatch.setattr(deploy,'test_memory',lambda:{'MemAvailable':4096})
    events=[]
    monkeypatch.setattr(c,'ensure_stopped',lambda:events.append('stopped'))
    monkeypatch.setattr(c,'stop_instances',lambda:events.append('stop'))
    class Cursor:
        def execute(self,*a): pass
    class Conn:
        @contextmanager
        def cursor(self): yield Cursor()
    @contextmanager
    def connect(target):
        events.append('connect'); yield Conn(); events.append('commit')
    monkeypatch.setattr(c,'connection',connect)
    monkeypatch.setattr(c,'target_preflight',lambda *a,**k:None)
    monkeypatch.setattr(m,'inventory',lambda *a:{'sequences':{}})
    monkeypatch.setattr(m,'verify_inventory',lambda *a:None)
    monkeypatch.setattr(m,'audit_sqlite',lambda *a:None)
    monkeypatch.setattr(m,'copy_and_verify',lambda *a,**k:dict(RESULT))
    rec={}
    def make_receipt(conn,state,result,sha):
        rec.update(receipt(state),source_sha256=sha)
    monkeypatch.setattr(c,'create_receipt',make_receipt)
    monkeypatch.setattr(c,'verify_receipt',lambda *a:rec)
    monkeypatch.setattr(c,'verify_final_contents',lambda *a:events.append('reverify'))
    def dump(target,path):
        path.write_bytes(b'PGDMP synthetic')
        return {'sha256':deploy.file_sha256(path)}
    monkeypatch.setattr(deploy,'postgres_dump',dump)
    return root, original, events


def test_prepare_activate_and_block_abort_after_authorization(fake_cutover):
    root,original,events=fake_cutover
    c.prepare(root,'test:secret')
    s=gate.read_state(root)
    assert s['phase']=='ready'
    folder=c.backup_directory(root,s)
    assert (folder/'source.sqlite').exists() and (folder/'barcellometro.dump').exists()
    assert all((folder/n).read_bytes()==original for n in c.INSTANCES)
    assert all(deploy.pg_config_values(root/n)['BM_POSTGRES_DSN']==DSN for n in c.INSTANCES)
    with pytest.raises(RuntimeError,match='Cutover'):
        deploy.check_cutover_for_deploy(root)
    c.activate(root)
    assert 'reverify' in events
    assert gate.read_state(root)['phase']=='postgresql'
    deploy.check_cutover_for_deploy(root)
    with pytest.raises(m.MigrationError,match='BEFORE activation'):
        c.abort(root)
    assert (root/'bot.sqlite').exists()


def test_failed_dump_blocks_startup_and_abort_restores(fake_cutover,monkeypatch):
    root,original,events=fake_cutover
    def fail(*a): raise RuntimeError('fixture failure')
    monkeypatch.setattr(deploy,'postgres_dump',fail)
    with pytest.raises(RuntimeError,match='fixture failure'):
        c.prepare(root,'test:secret')
    s=gate.read_state(root)
    assert s['phase']=='pending'
    assert (c.backup_directory(root,s)/'source.sqlite').exists()
    with pytest.raises(m.MigrationError,match='not ready'):
        c.activate(root)
    c.abort(root)
    assert gate.read_state(root) is None
    assert all((root/n).read_bytes()==original for n in c.INSTANCES)
    assert deploy.postgres_backup_target(root, legacy_recovery=True) is None


@pytest.mark.parametrize('damage',['dump','env','source'])
def test_activation_rejects_changed_prepared_files(fake_cutover,damage):
    root,original,events=fake_cutover
    c.prepare(root,'test:secret')
    s=gate.read_state(root)
    folder=c.backup_directory(root,s)
    if damage=='dump': (folder/'barcellometro.dump').write_bytes(b'wrong')
    elif damage=='env': (root/'worker1.env').write_bytes(b'BM_DB_BACKEND=sqlite\n')
    else:
        with closing(sqlite3.connect(root/'bot.sqlite')) as db:
            db.execute('INSERT INTO fixture VALUES (2)'); db.commit()
    with pytest.raises(m.MigrationError): c.activate(root)
    assert gate.read_state(root)['phase']=='ready'
    assert 'reverify' not in events


def test_partial_env_replacement_abort(fake_cutover,monkeypatch):
    root,original,events=fake_cutover
    atomic=c.atomic_write
    def write(path,data):
        if path == root/'worker2.env': raise OSError('fixture write error')
        atomic(path,data)
    monkeypatch.setattr(c,'atomic_write',write)
    with pytest.raises(OSError): c.prepare(root,'test:secret')
    assert gate.read_state(root)['phase']=='pending'
    assert (root/'main.env').read_bytes()!=original
    monkeypatch.setattr(c,'atomic_write',atomic)
    c.abort(root)
    assert all((root/n).read_bytes()==original for n in c.INSTANCES)
    assert gate.read_state(root) is None


def test_daily_backup_rotation_only_after_success(fake_cutover,monkeypatch):
    root,original,events=fake_cutover
    c.prepare(root,'test:secret'); c.activate(root)
    for _ in range(4): c.daily_backup(root)
    folder=root/'BM_snapshots'/'postgres_daily'
    assert len(list(folder.iterdir()))==3
    before=set(folder.iterdir())
    def fail(*a): raise RuntimeError('fixture failure')
    monkeypatch.setattr(deploy,'postgres_dump',fail)
    with pytest.raises(RuntimeError): c.daily_backup(root)
    assert set(folder.iterdir())==before
    assert (c.backup_directory(root,gate.read_state(root))/'source.sqlite').exists()


def test_code_snapshot_excludes_private_state():
    assert not deploy.code_allowed(gate.STATE_FILE)
    assert not deploy.code_allowed('.bm-cutover-test.tmp')


def test_final_verification_detects_changed_rows_and_sequences(tmp_path, monkeypatch):
    monkeypatch.setattr(m,'reserve_guard',lambda *a:None)
    from tests.test_postgres_migration import FakeTarget
    contract=json.loads(m.CONTRACT.read_text())
    source=tmp_path/'source.sqlite'
    with closing(sqlite3.connect(source)) as db:
        for table in TABLE_NAMES: db.execute(contract['tables'][table]['ddl'])
        for _,_,_,ddl in contract['objects']: db.execute(ddl)
        db.execute("INSERT INTO settings VALUES ('key','value')")
        db.execute('INSERT INTO events(id) VALUES (10)'); db.execute('DELETE FROM events')
        db.execute('INSERT INTO events(id) VALUES (1)'); db.commit()
        actual=m.inventory(source)
        target=FakeTarget()
        result=m.copy_and_verify(db,target,contract,actual['sequences'])
    c.verify_final_contents(source,target,{'result':result})
    target.data['settings']=[('key','changed')]
    with pytest.raises(m.MigrationError,match='Final target content changed: settings'):
        c.verify_final_contents(source,target,{'result':result})
    target.data['settings']=[('key','value')]
    target.seqs['events_id_seq']=(1,True)
    with pytest.raises(m.MigrationError,match='Final identity changed: events'):
        c.verify_final_contents(source,target,{'result':result})
