"""Offline deploy/backup safety. No PostgreSQL server or external commands needed."""
from pathlib import Path
import hashlib
import json
import os
import sqlite3
import time
import zipfile

import pytest
from tools.maintenance import bm_deploy as bm

DSN = 'postgresql://barcellometro_app:s%3Ae%5Ccret@127.0.0.1:5432/barcellometro'


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in ('BM_DB_BACKEND','BM_POSTGRES_DSN','BM_POSTGRES_TEST_GATE'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('BM_DISK_RESERVE_MB','0')


def configure(root):
    (root / '.env').write_text(f'BM_DB_BACKEND=postgresql\nBM_POSTGRES_DSN={DSN}\n')


def test_instance_config_and_redaction(tmp_path):
    assert bm.postgres_backup_target(tmp_path, legacy_recovery=True) is None
    (tmp_path/'.env').write_text('BM_DB_BACKEND=sqlite\nBM_POSTGRES_DSN=\n')
    assert bm.postgres_backup_target(tmp_path, legacy_recovery=True) is None
    configure(tmp_path)
    target = bm.postgres_backup_target(tmp_path)
    assert target.database == 'barcellometro' and target.password == 's:e\\cret'
    assert target.password not in repr(target)
    (tmp_path/'worker2.env').write_text('BM_DB_BACKEND=sqlite\n')
    with pytest.raises(ValueError,match='misti'):
        bm.postgres_backup_target(tmp_path)
    (tmp_path/'worker2.env').write_text('BM_POSTGRES_DSN='+DSN.replace('s%3A','other')+'\n')
    with pytest.raises(ValueError,match='diverse'):
        bm.postgres_backup_target(tmp_path)


def test_ordinary_deploy_refuses_legacy_and_requires_cutover(tmp_path):
    with pytest.raises(ValueError):
        bm.postgres_backup_target(tmp_path)
    (tmp_path/'.env').write_text('BM_DB_BACKEND=sqlite\n')
    with pytest.raises(ValueError):
        bm.postgres_backup_target(tmp_path)
    assert bm.postgres_backup_target(tmp_path, legacy_recovery=True) is None
    (tmp_path/'.env').write_text(f'BM_DB_BACKEND=sqlite\nBM_POSTGRES_DSN={DSN}\n')
    with pytest.raises(ValueError, match='recupero bloccato'):
        bm.postgres_backup_target(tmp_path, legacy_recovery=True)
    configure(tmp_path)
    with pytest.raises(RuntimeError, match='senza ricevuta'):
        bm.check_cutover_for_deploy(tmp_path)


def test_backup_target_defaults_to_postgres_when_dsn_present(tmp_path):
    (tmp_path/'.env').write_text(f'BM_POSTGRES_DSN={DSN}\n')
    assert bm.postgres_backup_target(tmp_path) == bm.production_pg_target(DSN)


@pytest.mark.parametrize('bad',[DSN.replace('postgresql://','http://'),
    DSN.replace('/barcellometro','/overlay_manager'),DSN.replace('127.0.0.1','otherhost'),
    DSN.replace('5432','55432'), DSN.replace('barcellometro_app','postgres'),
    DSN+'?service=other',DSN.replace('s%3Ae%5Ccret',''),DSN.replace('s%3Ae%5Ccret','%0Asecret')])
def test_wrong_target_rejected_without_credentials(bad):
    with pytest.raises(ValueError) as err:
        bm.production_pg_target(bad)
    assert 's%3Ae%5Ccret' not in str(err.value)


def test_pg_environment_uses_private_passfile(tmp_path,monkeypatch):
    monkeypatch.setenv('PGHOST','other')
    monkeypatch.setenv('PGSERVICE','production')
    monkeypatch.setenv('PGPASSWORD','old-secret')
    monkeypatch.setenv('DISCORD_TOKEN','private')
    with bm.pg_tool_environment(bm.production_pg_target(DSN),tmp_path) as env:
        passfile=Path(env['PGPASSFILE'])
        assert env['PGHOST']=='127.0.0.1' and env['PGDATABASE']=='barcellometro'
        assert 'PGSERVICE' not in env and 'PGPASSWORD' not in env and 'DISCORD_TOKEN' not in env
        assert passfile.stat().st_mode & 0o077==0
        assert passfile.read_text()==r'127.0.0.1:5432:barcellometro:barcellometro_app:s\:e\\cret'+'\n'
    assert not passfile.exists()


def fake_pg(monkeypatch, *, fail=None, identity='barcellometro|barcellometro_app|1024'):
    seen=[]
    def fake(bin_dir, command, args, env, timeout):
        seen.append(command)
        assert env['PGDATABASE']=='barcellometro'
        assert DSN not in repr(args) and 's:e\\cret' not in repr(args)
        if command=='psql':
            return identity+'\n'
        if command=='pg_dump':
            destination=Path(args[args.index('--file')+1])
            destination.write_bytes(b'PGDMP synthetic')
        if command==fail:
            raise RuntimeError('fixture failure')
        return '1; TABLE DATA public settings barcellometro_app\n'
    monkeypatch.setattr(bm,'pg_tool',fake)
    return seen


def test_dump_manifest_and_checksum(tmp_path,monkeypatch):
    seen=fake_pg(monkeypatch)
    path=tmp_path/'backup.dump'
    result=bm.postgres_dump(bm.production_pg_target(DSN),path)
    assert seen==['psql','pg_dump','pg_restore']
    assert result['sha256']==hashlib.sha256(path.read_bytes()).hexdigest()
    assert result['bytes']==path.stat().st_size
    assert path.stat().st_mode & 0o077==0
    assert DSN not in repr(result)


@pytest.mark.parametrize('command',['pg_dump','pg_restore'])
def test_failed_dump_removes_partial(tmp_path,monkeypatch,command):
    fake_pg(monkeypatch,fail=command)
    path=tmp_path/'backup.dump'
    with pytest.raises(RuntimeError,match='fixture failure'):
        bm.postgres_dump(bm.production_pg_target(DSN),path)
    assert not path.exists()
    assert not list(tmp_path.iterdir())


def test_identity_mismatch_never_dumps(tmp_path,monkeypatch):
    seen=fake_pg(monkeypatch,identity='overlay_manager|postgres|1024')
    with pytest.raises(RuntimeError,match='Identità'):
        bm.postgres_dump(bm.production_pg_target(DSN),tmp_path/'backup.dump')
    assert seen==['psql']


def test_full_backup_transition_and_failure_preserves_previous(tmp_path,monkeypatch):
    root=tmp_path/'repo';root.mkdir();(root/'BM_snapshots').mkdir()
    monkeypatch.setattr(bm,'git',lambda *a,**kw:'fixture_commit\n')
    with sqlite3.connect(root/'bot.sqlite') as conn:
        conn.execute('CREATE TABLE fixture (id INTEGER)')
        conn.execute('INSERT INTO fixture VALUES (5)')
    first=root/'BM_snapshots'/f'{bm.PREFIX}-dev7.4-full.zip'
    with zipfile.ZipFile(first,'w') as archive:
        archive.write(root/'bot.sqlite','bot.sqlite')
        archive.writestr('_restore/manifest.json',json.dumps({'database_backend':'sqlite'}))
    original=first.read_bytes()
    with pytest.raises(ValueError):
        bm.full_snapshot(root,'dev7.4')
    assert first.read_bytes()==original
    configure(root)
    fake_pg(monkeypatch,fail='pg_restore')
    with pytest.raises(RuntimeError):
        bm.full_snapshot(root,'dev7.4')
    assert first.read_bytes()==original
    seen=fake_pg(monkeypatch)
    assert bm.full_snapshot(root,'dev7.4')==first
    with zipfile.ZipFile(first) as z:
        manifest=json.loads(z.read('_restore/manifest.json'))
        assert z.testzip() is None
        assert manifest['database_backend']=='postgresql'
        assert manifest['postgresql']['sha256']==hashlib.sha256(z.read(bm.PG_ARCHIVE)).hexdigest()
        assert 'bot.sqlite' in z.namelist() # retained historical source, not runtime
        assert DSN not in json.dumps(manifest)
    assert first.stat().st_mode & 0o077==0
    bm.full_snapshot(root,'dev7.4')
    assert seen==['psql','pg_dump','pg_restore']
    os.utime(first,(time.time()-90000,)*2)
    bm.full_snapshot(root,'dev7.4')
    assert seen==['psql','pg_dump','pg_restore']*2


def test_postgres_full_without_sqlite_source(tmp_path,monkeypatch):
    (tmp_path/'BM_snapshots').mkdir();configure(tmp_path)
    monkeypatch.setattr(bm,'git',lambda *a,**kw:'fixture_commit\n')
    fake_pg(monkeypatch)
    with zipfile.ZipFile(bm.full_snapshot(tmp_path,'dev7.4')) as z:
        assert bm.PG_ARCHIVE in z.namelist() and 'bot.sqlite' not in z.namelist()


def test_real_gate_mandatory_and_legacy_refused(tmp_path,monkeypatch):
    candidate=tmp_path/'candidate';candidate.mkdir()
    root=tmp_path/'root';root.mkdir()
    monkeypatch.setenv('PGDATABASE','overlay_manager')
    monkeypatch.setenv('DISCORD_TOKEN','private')
    calls=[]
    def run(args,cwd,*,env):
        assert cwd==candidate and args[-2:]==['-m','tools.maintenance.bm_postgres_smoke']
        assert 'PGDATABASE' not in env and 'DISCORD_TOKEN' not in env and 'BM_POSTGRES_DSN' not in env
        assert Path(env['HOME']).is_dir()
        calls.append(True)
    monkeypatch.setattr(bm,'run',run)
    with pytest.raises(ValueError):
        bm.run_postgres_gate(root,candidate,tmp_path)
    assert not calls
    configure(root)
    monkeypatch.setenv('BM_POSTGRES_TEST_GATE','0')
    bm.run_postgres_gate(root,candidate,tmp_path)
    monkeypatch.delenv('BM_POSTGRES_TEST_GATE')
    bm.run_postgres_gate(root,candidate,tmp_path)
    assert len(calls)==2


@pytest.mark.parametrize('name',['backup.dump','app/private.pgdump','tools/.pgpass'])
def test_no_postgres_private_artifacts_in_code(name):
    assert not bm.code_allowed(name)
