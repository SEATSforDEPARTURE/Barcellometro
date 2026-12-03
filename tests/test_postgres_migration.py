"""Offline migration contracts; real COPY verified by VPS rehearsal only."""
from contextlib import contextmanager, closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3

import pytest
from tools.maintenance import bm_postgres_migrate as m
from app.services.postgres_schema_v1 import TABLE_NAMES, IDENTITY_TABLES, INDEX_DDL


@pytest.fixture
def contract():
    return json.loads(m.CONTRACT.read_text())


@pytest.fixture
def source(tmp_path, contract):
    path = tmp_path / 'fixture.sqlite'
    with closing(sqlite3.connect(path)) as db:
        for table in TABLE_NAMES:
            db.execute(contract['tables'][table]['ddl'])
        for _, _, _, ddl in contract['objects']:
            db.execute(ddl)
        db.commit()
    return path


def test_frozen_inventory_and_drift(source, contract):
    actual = m.inventory(source)
    m.verify_inventory(actual,contract)
    assert len(actual['tables']) == 67
    assert sum(len(t['columns']) for t in actual['tables'].values()) == 548
    assert len(actual['objects']) == len(INDEX_DDL) == 23
    changed = deepcopy(actual)
    changed['tables']['messages']['columns'][0] = (0,'wrong','TEXT',0,None,1,0)
    with pytest.raises(m.MigrationError,match='messages'):
        m.verify_inventory(changed,contract)
    changed = deepcopy(actual)
    changed['objects'].pop()
    with pytest.raises(m.MigrationError,match='index/view/trigger'):
        m.verify_inventory(changed,contract)
    changed = deepcopy(actual)
    del changed['tables']['activity_monitoring_config']
    with pytest.raises(m.MigrationError,match='67-table'):
        m.verify_inventory(changed,contract)


@pytest.mark.parametrize('original,highest,expected',[(None,None,(1,False)),(0,-2,(1,False)),(10,4,(10,True)),(3,8,(8,True)),(None,5,(5,True))])
def test_sequence_high_water(original,highest,expected):
    assert m.sequence_state(original,highest)==expected


@pytest.mark.parametrize('original,highest',[(-1,4),(2**63-1,4),('5',4),(0,2**63-1)])
def test_invalid_identity_blocks(original,highest):
    with pytest.raises(m.MigrationError):
        m.sequence_state(original,highest)


def test_multiset_checksum_reordering_duplicates_null_unicode():
    rows=[(None,'caffè 🐹'),(1,'x'),(None,'caffè 🐹'),(0,'')]
    def digest(values):
        result=m.RowDigest()
        for row in values:
            result.add(row)
        return result
    assert digest(rows)==digest(reversed(rows))
    assert digest(rows)!=digest(rows[:-1])
    assert digest(rows)!=digest([*rows[:-1],(0,None)])
    assert digest(rows).hexdigest()==digest(reversed(rows)).hexdigest()
    assert len(digest(rows).hexdigest())==64


@pytest.mark.parametrize('value,declared',[(b'private','TEXT'),('private\x00','TEXT'),(1,'TEXT'),(1.5,'INTEGER'),('private','INTEGER'),(True,'INTEGER'),('\ud800','TEXT')])
def test_incompatible_values_block_without_disclosure(value,declared):
    with pytest.raises(m.MigrationError,match='fixture.column: row ordinal 1') as error:
        m.checked_row((value,),[('column',declared)],'fixture',1)
    assert 'private' not in str(error.value)


def test_source_audit_valid_and_invalid_timestamps(source):
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO messages(message_id,ts,content) VALUES ('one','2026-12-03T10:00:00+00:00','private')")
        m.audit_sqlite(db)
        db.execute("UPDATE messages SET ts='private invalid' WHERE message_id='one'")
        with pytest.raises(m.MigrationError,match='messages: 1 invalid timestamps') as error:
            m.audit_sqlite(db)
        assert 'private' not in str(error.value)


def test_orphan_blocks(source):
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO message_send_log(campaign_id,guild_id,channel_id,sent_at,status) VALUES (999,'g','c','now','sent')")
        with pytest.raises(m.MigrationError,match='foreign_key_check'):
            m.audit_sqlite(db)


def test_source_backup_preserves_wal_and_does_not_change_live(source,tmp_path):
    with closing(sqlite3.connect(source)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute("INSERT INTO settings VALUES ('key','value')")
        db.commit()
        snap=tmp_path/'backup.sqlite'
        m.deploy.sqlite_backup(source,snap)
        db.execute("UPDATE settings SET value='new' WHERE key='key'")
        db.commit()
        with closing(sqlite3.connect(snap)) as copied:
            assert copied.execute('SELECT value FROM settings').fetchone()==('value',)
        assert db.execute('SELECT value FROM settings').fetchone()==('new',)


class FakeTarget:
    """Protocol test only: no driver, no real SQL semantics or network."""
    def __init__(self, *, corrupt=None, wrong_name=False, nonempty=False):
        self.data={}
        self.seqs={}
        self.commands=[]
        self.corrupt=corrupt
        self.wrong_name=wrong_name
        self.nonempty=nonempty

    @contextmanager
    def cursor(self, name=None):
        yield FakeCursor(self)


class FakeCursor:
    def __init__(self,target):
        self.target=target
        self.rows=[]

    def execute(self,sql,params=()):
        import re
        self.target.commands.append(sql)
        if 'current_database()' in sql:
            self.rows=[('overlay_manager' if self.target.wrong_name else m.smoke.DB_NAME,m.smoke.DB_USER,'140024')]
        elif 'FROM information_schema.columns' in sql:
            contract=json.loads(m.CONTRACT.read_text())
            self.rows=[(table,name,{'INTEGER':'bigint','TEXT':'text'}[declared])
                       for table in TABLE_NAMES for name,declared in m.columns_for(contract,table)]
        elif 'FROM pg_indexes' in sql:
            self.rows=[(obj[1],) for obj in json.loads(m.CONTRACT.read_text())['objects'] if obj[0]=='index']
        elif 'SELECT COUNT(*) FROM pg_class' in sql:
            self.rows=[(int(self.target.nonempty),)]
        elif 'pg_get_serial_sequence' in sql:
            self.rows=[(params[0]+'_id_seq',)]
        elif 'SELECT setval' in sql:
            self.target.seqs[params[0].removeprefix('public.')]=(params[1],params[2])
            self.rows=[(params[1],)]
        elif 'SELECT last_value,is_called' in sql:
            self.rows=[self.target.seqs[sql.split('"')[1]]]
        elif 'SELECT COUNT(*) FROM public.' in sql:
            self.rows=[(0,)]
        elif sql.startswith('SELECT ') and 'FROM public."' in sql:
            table=re.search(r'FROM public\."([a-z_]+)"',sql)[1]
            self.rows=list(reversed(self.target.data[table]))
            if self.target.corrupt==table and self.rows:
                self.rows.pop()
        else:
            self.rows=[]

    def fetchone(self):
        return self.rows.pop(0)

    def fetchall(self):
        rows,self.rows=self.rows,[]
        return rows

    def fetchmany(self,size):
        rows,self.rows=self.rows[:size],self.rows[size:]
        return rows

    @contextmanager
    def copy(self,sql):
        table=sql.split('"')[1]
        self.target.commands.append(sql)
        self.target.data[table]=[]
        yield self
        self.current=None

    def write_row(self,row):
        self.target.data[next(reversed(self.target.data))].append(tuple(row))


def test_copy_complete_and_verify_all_tables(source,contract,capsys):
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO settings VALUES ('key','private')")
        db.execute("INSERT INTO activity_monitoring_config(guild_id,created_at,updated_at) VALUES (NULL,'a','b')")
        db.execute("INSERT INTO activity_monitoring_config(guild_id,created_at,updated_at) VALUES (NULL,'a','b')")
        db.execute("INSERT INTO events(id) VALUES (70)")
        db.execute('DELETE FROM events')
        db.execute('INSERT INTO events(id) VALUES (4)')
        db.commit()
        actual=m.inventory(source)
        target=FakeTarget()
        result=m.copy_and_verify(db,target,contract,actual['sequences'])
        assert result=={'tables':67,'rows':4,'identities':11}
        assert target.seqs['events_id_seq']==(70,True)
        assert len(target.data['activity_monitoring_config'])==2
        assert target.seqs['barcello_feedback_id_seq']==(1,False)
        assert len([x for x in target.commands if x.startswith('COPY ')])==67
        assert 'private' not in capsys.readouterr().out
        with pytest.raises(m.MigrationError,match='settings: row count or content checksum mismatch'):
            m.copy_and_verify(db,FakeTarget(corrupt='settings'),contract,actual['sequences'])


@pytest.mark.parametrize('flags',[{'wrong_name':True},{'nonempty':True}])
def test_wrong_or_nonempty_target_blocked_before_ddl(source,contract,flags):
    target=FakeTarget(**flags)
    with closing(sqlite3.connect(source)) as db, pytest.raises(m.MigrationError):
        m.copy_and_verify(db,target,contract,{})
    assert not any(x.startswith('CREATE TABLE') for x in target.commands)


def test_raw_error_is_redacted():
    class PrivateError(Exception):
        sqlstate='23503'
    err=m.safe_error(PrivateError('private user content'),'COPY messages')
    assert 'private user content' not in str(err)
    assert '23503' in str(err)


def test_private_endpoint_guard():
    import tempfile
    with tempfile.TemporaryDirectory(prefix='bm-pg-',dir='/tmp') as tmp:
        socket=Path(tmp)/'socket'
        socket.mkdir(mode=0o700)
        cfg=dict(host=str(socket),port=str(m.smoke.PORT),dbname=m.smoke.DB_NAME,user=m.smoke.DB_USER,sslmode='disable')
        m.verify_private_config(cfg)
        for extra in ({'dbname':'overlay_manager'},{'host':'127.0.0.1'},{'port':'5432'},{'user':'postgres'},{'service':'production'}):
            with pytest.raises(m.MigrationError,match='private cluster'):
                m.verify_private_config(dict(cfg,**extra))


def test_rehearsal_lock_excludes_deploy(tmp_path):
    (tmp_path/'BM_snapshots').mkdir()
    with m.rehearsal_lock(tmp_path):
        with pytest.raises(m.MigrationError,match='already in progress'):
            with m.rehearsal_lock(tmp_path):
                pytest.fail('lock not exclusive')
    with m.rehearsal_lock(tmp_path):
        pass


def test_source_preflight_refuses_mixed_and_multiple_databases(tmp_path,monkeypatch):
    from types import SimpleNamespace
    source=tmp_path/'bot.sqlite'
    source.write_bytes(b'fixture')
    monkeypatch.setattr(m.deploy,'postgres_backup_target',lambda root, **kwargs: None)
    monkeypatch.setattr(m.deploy,'db_paths',lambda root: {source})
    monkeypatch.setattr(m.shutil,'disk_usage',lambda path:SimpleNamespace(free=20*m.GIB))
    assert m.preflight_source(tmp_path,tmp_path)[0]==source
    monkeypatch.setattr(m.deploy,'db_paths',lambda root:{source,tmp_path/'other.sqlite'})
    with pytest.raises(m.MigrationError,match='one SQLite source'):
        m.preflight_source(tmp_path,tmp_path)
    monkeypatch.setattr(m.deploy,'db_paths',lambda root:{source})
    monkeypatch.setattr(m.shutil,'disk_usage',lambda path:SimpleNamespace(free=m.GIB))
    with pytest.raises(m.MigrationError,match='Insufficient temporary disk'):
        m.preflight_source(tmp_path,tmp_path)
    monkeypatch.setattr(m.deploy,'postgres_backup_target',lambda root, **kwargs: object())
    with pytest.raises(m.MigrationError,match='still use SQLite'):
        m.preflight_source(tmp_path,tmp_path)
