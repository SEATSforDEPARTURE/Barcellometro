import json
import hashlib
from pathlib import Path
import sqlite3
import stat
from types import SimpleNamespace
import zipfile

import pytest
from tools.maintenance import bm_deploy as bm


DSN = 'postgresql://barcellometro_app:fixture@127.0.0.1:5432/barcellometro'


@pytest.fixture(autouse=True)
def fake_database_maintenance(monkeypatch):
    # These are deployment/ZIP/rollback tests, not the native database gate.
    # No production endpoint is ever opened by these in-process fixtures.
    for key in ('BM_DB_BACKEND', 'BM_POSTGRES_DSN'):
        monkeypatch.delenv(key, raising=False)
    def dump(target, destination):
        assert target == bm.production_pg_target(DSN)
        destination.write_bytes(b'PGDMP fixture')
        return {'database': target.database, 'format': 'pg_dump_custom',
                'archive': bm.PG_ARCHIVE, 'bytes': destination.stat().st_size,
                'sha256': hashlib.sha256(destination.read_bytes()).hexdigest()}
    monkeypatch.setattr(bm, 'postgres_dump', dump)
    monkeypatch.setattr(bm, 'run_postgres_gate', lambda *args: None)


def synthetic_cli_gate(root):
    # Subprocess tests use a synthetic candidate and a recent fixture FULL.
    # The real CLI still invokes its mandatory integration entrypoint.
    smoke = root / 'tools/maintenance/bm_postgres_smoke.py'
    smoke.parent.mkdir(parents=True, exist_ok=True)
    smoke.write_text('print("SYNTHETIC CLI TEST GATE")\n')
    dump = b'PGDMP fixture'
    with zipfile.ZipFile(root / 'BM_snapshots' / f'{bm.PREFIX}-dev7.4-full.zip', 'w') as archive:
        archive.writestr(bm.PG_ARCHIVE, dump)
        archive.writestr('_restore/manifest.json', json.dumps({'database_backend': 'postgresql',
            'postgresql': {'database':'barcellometro', 'format':'pg_dump_custom', 'archive':bm.PG_ARCHIVE,
                           'bytes':len(dump), 'sha256':hashlib.sha256(dump).hexdigest()}}))


def init(root):
    root.mkdir()
    bm.git(root, "init", "-b", "dev7.4")
    bm.git(root, "config", "user.name", "BM Test")
    bm.git(root, "config", "user.email", "test@example.invalid")
    (root / ".gitignore").write_text("*.env\n*.sqlite*\n/.bm-database-state.json\n/BM_snapshots/\n/BM_patches/\n")
    (root / "README.md").write_text("base\n")
    bm.git(root, "add", ".")
    bm.git(root, "commit", "-m", "base")
    bm.setup(root)
    for name in ('main', 'worker1', 'worker2'):
        (root / f'{name}.env').write_text(f'BM_DB_BACKEND=postgresql\nBM_POSTGRES_DSN={DSN}\n')
    marker = root / '.bm-database-state.json'
    marker.write_text(json.dumps({'version':1, 'phase':'postgresql', 'id':'a'*32,
                                  'dsn_sha256':hashlib.sha256(DSN.encode()).hexdigest()}))
    marker.chmod(0o600)
    return bm.git(root, "rev-parse", "HEAD").strip()


def make_zip(path, members):
    with zipfile.ZipFile(path, "w") as z:
        for name, value in members.items():
            z.writestr(name, value)
    return path


@pytest.mark.parametrize("name", ["../escape", "/etc/passwd", "app/../../escape", ".git/config", "main.env", "settings/private.json", "app/token.key", "app/.env", "app/x.sqlite-wal", "BM_snapshots/x", "app\\bad.py"])
def test_forbidden_patch_paths(name):
    with pytest.raises(ValueError):
        bm.patch_path(name)


def test_patch_manifest_and_modes(tmp_path):
    repo = tmp_path / "repo"
    base = init(repo)
    patch = make_zip(tmp_path / "patch.zip", {"BM_PATCH.json": json.dumps({"base_commit": base, "delete": ["README.md"]}), "deploy.sh": "#!/bin/bash\n", "app/x.py": "pass\n"})
    bm.load_patch(patch, repo, base)
    assert not (repo / "README.md").exists()
    assert (repo / "deploy.sh").stat().st_mode & stat.S_IXUSR
    assert (repo / "app/x.py").read_text() == "pass\n"


def test_reject_stale_patch(tmp_path):
    repo = tmp_path / "repo"
    base = init(repo)
    patch = make_zip(tmp_path / "patch.zip", {"BM_PATCH.json": '{"base_commit":"stale"}', "README.md": "new"})
    with pytest.raises(ValueError, match="Base patch"):
        bm.load_patch(patch, repo, base)
    assert (repo / "README.md").read_text() == "base\n"


def test_reject_zip_symlink(tmp_path):
    repo = tmp_path / "repo"
    base = init(repo)
    patch = tmp_path / "link.zip"
    with zipfile.ZipFile(patch, "w") as z:
        entry = zipfile.ZipInfo("app/link.py")
        entry.create_system = 3
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(entry, "../../elsewhere")
    with pytest.raises(ValueError):
        bm.load_patch(patch, repo, base)


def test_full_wal_and_code_private(tmp_path, monkeypatch):
    monkeypatch.setenv("BM_DISK_RESERVE_MB", "0")
    repo = tmp_path / "repo"
    init(repo)
    with (repo / "main.env").open("a") as stream:
        stream.write("DISCORD_TOKEN=private\n")
    (repo / ".venv").mkdir()
    (repo / ".venv/heavy").write_text("do not archive")
    db = sqlite3.connect(repo / "bot.sqlite")
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE events (id INTEGER)")
        db.execute("INSERT INTO events VALUES (42)")
        db.commit()
        assert (repo / "bot.sqlite-wal").exists()
        code = bm.code_snapshot(repo, "dev7.4")
        with zipfile.ZipFile(code) as z:
            assert set(z.namelist()) == {".gitignore", "README.md"}
        full = bm.full_snapshot(repo, "dev7.4")
        assert full.stat().st_mode & 0o077 == 0
        with zipfile.ZipFile(full) as z:
            assert "main.env" in z.namelist()
            assert "bot.sqlite" in z.namelist()
            assert not any(n.endswith(("-wal", "-shm")) or n.startswith(".venv/") for n in z.namelist())
            z.extract("bot.sqlite", tmp_path / "restore")
        with sqlite3.connect(tmp_path / "restore/bot.sqlite") as restored:
            assert restored.execute("SELECT id FROM events").fetchall() == [(42,)]
        assert bm.full_snapshot(repo, "dev7.4") == full
        next_code = bm.code_snapshot(repo, "dev7.4")
        assert next_code != code and not code.exists()
        assert (repo / "BM_snapshots/old_snapshots" / code.name).exists()
    finally:
        db.close()


def test_tracked_secret_blocks_code(tmp_path, monkeypatch):
    monkeypatch.setenv("BM_DISK_RESERVE_MB", "0")
    repo = tmp_path / "repo"
    init(repo)
    (repo / "main.env").write_text("private")
    bm.git(repo, "add", "-f", "main.env")
    bm.git(repo, "commit", "-m", "bad")
    with pytest.raises(ValueError, match="CODE"):
        bm.code_snapshot(repo, "dev7.4")


def test_deploy_gate_and_publish(tmp_path, monkeypatch):
    monkeypatch.setenv("BM_DISK_RESERVE_MB", "0")
    monkeypatch.setattr(bm, "memory_guard", lambda: None)
    monkeypatch.setattr(bm, "active", lambda unit: False)
    monkeypatch.setattr(bm, "service", lambda action, units: None)
    repo = tmp_path / "repo"
    base = init(repo)
    remote = tmp_path / "remote.git"
    bm.run(["git", "init", "--bare", remote])
    bm.git(repo, "remote", "add", "origin", str(remote))
    bm.git(repo, "push", "-u", "origin", "dev7.4")
    with sqlite3.connect(repo / "bot.sqlite") as db:
        db.execute("CREATE TABLE x (a INTEGER)")
    patch = make_zip(repo / "BM_patches/change.zip", {"README.md": "candidate\n"})
    def fail(*args):
        raise RuntimeError("test gate")
    monkeypatch.setattr(bm, "test_candidate", fail)
    args = SimpleNamespace(patch=None, start=False)
    with pytest.raises(RuntimeError, match="test gate"):
        bm.deploy(repo, "dev7.4", args)
    assert bm.git(repo, "rev-parse", "HEAD").strip() == base
    assert bm.git(remote, "rev-parse", "dev7.4").strip() == base
    failed = repo / "BM_patches/failed/change.zip"
    assert not patch.exists() and failed.is_file()
    assert bm.pick_patch(repo, None) is None
    # An explicit retry is possible, but never implicit.
    failed.rename(patch)
    monkeypatch.setattr(bm, "test_candidate", lambda *a: None)
    bm.deploy(repo, "dev7.4", args)
    assert (repo / "README.md").read_text() == "candidate\n"
    assert bm.git(repo, "rev-parse", "HEAD").strip() == bm.git(remote, "rev-parse", "dev7.4").strip()
    assert (repo / "BM_patches/applied/change.zip").exists()
    assert bm.git(repo, "status", "--porcelain") == ""


def test_push_failure_rolls_back_local_before_start(tmp_path, monkeypatch):
    monkeypatch.setenv("BM_DISK_RESERVE_MB", "0")
    monkeypatch.setattr(bm, "memory_guard", lambda: None)
    monkeypatch.setattr(bm, "active", lambda unit: False)
    monkeypatch.setattr(bm, "service", lambda action, units: None)
    monkeypatch.setattr(bm, "test_candidate", lambda *a: None)
    repo = tmp_path / "repo"
    base = init(repo)
    remote = tmp_path / "remote.git"
    bm.run(["git", "init", "--bare", remote])
    bm.git(repo, "remote", "add", "origin", str(remote))
    bm.git(repo, "push", "-u", "origin", "dev7.4")
    hook = remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with sqlite3.connect(repo / "bot.sqlite") as db:
        db.execute("CREATE TABLE x (a INTEGER)")
    patch = make_zip(repo / "BM_patches/change.zip", {"README.md": "candidate\n"})
    with pytest.raises(Exception):
        bm.deploy(repo, "dev7.4", SimpleNamespace(patch=None, start=False))
    assert bm.git(repo, "rev-parse", "HEAD").strip() == base
    assert bm.git(remote, "rev-parse", "dev7.4").strip() == base
    assert (repo / "README.md").read_text() == "base\n"
    assert not patch.exists()
    assert (repo / "BM_patches/failed/change.zip").is_file()
    assert bm.git(repo, "status", "--porcelain") == ""


def test_db_path_external_fails(tmp_path):
    repo = tmp_path / "repo"
    init(repo)
    (repo / "main.env").write_text("DB_PATH=/var/lib/other.sqlite\n")
    with pytest.raises(ValueError, match="esterno"):
        bm.db_paths(repo)


def test_gate_collects_all_file_failures(tmp_path, monkeypatch, capsys):
    # Real subprocesses, no network or production data, and no deployment.
    monkeypatch.setenv("TEST_BATCH_MAX_WORKERS", "2")
    monkeypatch.setattr(bm, "test_memory", lambda: {"MemAvailable": 8192})
    import sys
    import shlex
    monkeypatch.setattr(bm, "memory_guard", lambda: None)
    root = tmp_path / "root"
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    candidate = tmp_path / "candidate"
    tests = candidate / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text("def test_bad(): assert False\n")
    (tests / "test_b.py").write_text("def test_good(): assert True\n")
    (tests / "test_c.py").write_text("def test_bad(): assert False\n")
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    with pytest.raises(RuntimeError, match="2 file su 3"):
        bm.test_candidate(root, candidate, temporary)
    output = capsys.readouterr().out
    assert "1/3 file OK, 2 file falliti" in output
    assert "FAIL: tests/test_a.py (exit 1)" in output
    assert "FAIL: tests/test_c.py (exit 1)" in output
    assert "TEST 2/3: test_b.py" in output


def test_worker_cap_and_configuration(monkeypatch):
    monkeypatch.setenv("TEST_BATCH_MAX_WORKERS", "12")
    assert bm.test_options()["workers"] == 4
    monkeypatch.setenv("TEST_BATCH_MAX_WORKERS", "1")
    assert bm.test_options()["workers"] == 1
    monkeypatch.setenv("TEST_BATCH_MAX_WORKERS", "0")
    with pytest.raises(ValueError):
        bm.test_options()


def test_parallel_files_isolated_and_reported(tmp_path, monkeypatch):
    import sys
    import shlex
    monkeypatch.setattr(bm, "memory_guard", lambda: None)
    monkeypatch.setattr(bm, "test_memory", lambda: {"MemAvailable": 8192})
    monkeypatch.setenv("TEST_BATCH_MAX_WORKERS", "2")
    root = tmp_path / "root"
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    candidate = tmp_path / "candidate"
    tests = candidate / "tests"
    tests.mkdir(parents=True)
    content = """def test_isolated():
    import os, time
    from pathlib import Path
    marker = Path('worker-local')
    assert not marker.exists()
    marker.write_text('private')
    assert 'DB_PATH' not in os.environ
    assert 'BM_POSTGRES_DSN' not in os.environ
    private_file = Path(os.environ['HOME']) / 'test-marker'
    assert not private_file.exists()
    private_file.touch()
    assert Path(os.environ['HOME']).is_dir()
    time.sleep(0.2)
"""
    for i in range(4):
        (tests / f"test_{i}.py").write_text(content)
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    bm.test_candidate(root, candidate, temporary)
    data = json.loads((root / "BM_snapshots/pytest-batches-last-success.json").read_text())
    assert data["peak_workers"] == 2
    assert len(data["results"]) == 4
    assert {r["file"] for r in data["results"]} == {f"tests/test_{i}.py" for i in range(4)}
    assert all(r["status"] == "OK" for r in data["results"])
    assert not (candidate / "worker-local").exists()
    assert not list(temporary.iterdir())


def test_admission_reduces_worker_count(tmp_path, monkeypatch):
    import sys
    import shlex
    monkeypatch.setattr(bm, "memory_guard", lambda: None)
    monkeypatch.setattr(bm, "test_memory", lambda: {"MemAvailable": 3100})
    monkeypatch.setenv("TEST_BATCH_MAX_WORKERS", "4")
    monkeypatch.setenv("TEST_BATCH_PARALLEL_RESERVE_MB", "2000")
    root = tmp_path / "root"
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    candidate = tmp_path / "candidate"
    tests = candidate / "tests"
    tests.mkdir(parents=True)
    for i in range(2):
        (tests / f"test_{i}.py").write_text("def test_ok(): assert True\n")
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    bm.test_candidate(root, candidate, temporary)
    data = json.loads((root / "BM_snapshots/pytest-batches-last-success.json").read_text())
    assert data["peak_workers"] == 1


def test_memory_guard_before_spawn(tmp_path, monkeypatch):
    monkeypatch.setattr(bm, "memory_guard", lambda: None)
    monkeypatch.setattr(bm, "test_memory", lambda: {"MemAvailable": 100})
    with pytest.raises(RuntimeError, match="RAM disponibile"):
        bm.test_candidate(tmp_path, tmp_path, tmp_path)


def run_cli(repo, *args, runner=None):
    import os
    import subprocess
    import sys
    return subprocess.run([sys.executable, str(runner or Path(bm.__file__).resolve()), '--root', str(repo), *args],
                          capture_output=True, text=True, timeout=30,
                          env={**os.environ, 'BM_DISK_RESERVE_MB': '0', 'FOLLOW_LOGS': '0'})


def test_cli_log_exact_pair_rotation_and_failed_preflight(tmp_path):
    repo = tmp_path / 'repo'
    init(repo)
    folder = repo / 'BM_snapshots'
    first = run_cli(repo, '--snapshot', 'code')
    assert first.returncode == 0, first.stdout + first.stderr
    code, = folder.glob('*-code-*.zip')
    pair = code.with_suffix('.txt')
    contents = pair.read_text()
    assert f'✅ Snapshot CODE aggiornata: {code}' in contents
    assert '== DEPLOY LOG START ==' in contents
    assert '== DEPLOY LOG END ==' in contents
    assert 'Esito deploy: RIUSCITO (exit code: 0)' in contents
    assert '[deploy-timing] TOTAL:' in contents
    assert pair.stat().st_mode & 0o077 == 0
    assert len(list((folder / 'deploy_logs').glob('*.txt'))) == 1
    (repo / 'README.md').write_text('dirty')
    failure = run_cli(repo, '--snapshot', 'code')
    assert failure.returncode == 1
    failed_code, = folder.glob('*-code-*.zip')
    assert failed_code != code
    failed_log = failed_code.with_suffix('.txt').read_text()
    assert 'Esito deploy: FALLITO (exit code: 1)' in failed_log
    assert 'Working tree non pulita' in failed_log
    assert (folder / 'old_snapshots' / pair.name).read_text() == contents
    with zipfile.ZipFile(failed_code) as archive:
        assert archive.read('README.md') == b'base\n'
        assert archive.comment.decode() == bm.git(repo, 'rev-parse', 'HEAD').strip()
    fallback = folder / 'Barcellometro-2.0-deploy-latest.txt'
    assert not fallback.exists()
    (repo / 'README.md').write_text('base\n')
    fallback.write_text("legacy failure log")
    second = run_cli(repo, '--snapshot', 'code')
    assert second.returncode == 0, second.stdout + second.stderr
    archived = folder / 'old_snapshots' / code.name
    assert archived.is_file() and archived.with_suffix('.txt').read_text() == contents
    current, = folder.glob('*-code-*.zip')
    assert current != code and current.with_suffix('.txt').is_file()
    assert (folder / 'old_snapshots' / failed_code.with_suffix('.txt').name).read_text() == failed_log
    assert not fallback.exists()
    assert len(list((folder / 'deploy_logs').glob('*.txt'))) == 4


def test_contended_deploy_keeps_previous_pair_and_fallback(tmp_path):
    import fcntl
    repo = tmp_path / 'repo'
    init(repo)
    folder = repo / 'BM_snapshots'
    fallback = folder / 'Barcellometro-2.0-deploy-latest.txt'
    fallback.write_text('previous failure')
    with (folder / '.deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = run_cli(repo, '--snapshot', 'code')
        assert result.returncode == 75
        assert not list(folder.glob('*-code-*.zip'))
        assert fallback.read_text() == 'previous failure'
        log, = (folder / 'deploy_logs').glob('*.txt')
        assert 'exit code: 75' in log.read_text()


def test_capture_includes_native_stdout_and_stderr(tmp_path):
    import subprocess
    import sys
    log = tmp_path / 'test.txt'
    script = f'''import sys, subprocess
sys.path.insert(0, {str(Path(bm.__file__).resolve().parents[2])!r})
from tools.maintenance.bm_deploy import capture_output
from pathlib import Path
with capture_output(Path({str(log)!r})) as tee:
    print('python-output', flush=True)
    subprocess.run(['sh', '-c', 'echo native-output; echo native-error >&2'], check=True)
assert tee.returncode == 0
print('outside', flush=True)
'''
    result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert all(x in log.read_text() for x in ('python-output', 'native-output', 'native-error'))
    assert 'outside' in result.stdout and 'outside' not in log.read_text()


def test_prune_removes_matching_log_not_other_files(tmp_path):
    import os
    folder = tmp_path
    old = folder / 'old_snapshots'
    old.mkdir()
    for i in range(31):
        path = old / f'Barcellometro-2.0-dev7.4-code-{i:02}.zip'
        path.touch()
        path.with_suffix('.txt').touch()
        os.utime(path, (100+i, 100+i))
    other = old / 'notes.txt'
    other.touch()
    bm.prune_code(folder)
    assert len(list(old.glob('*.zip'))) == 30
    assert len(list(old.glob('*-code-*.txt'))) == 30
    assert other.exists()


def test_real_deploy_pairs_log_and_captures_git_output(tmp_path, monkeypatch):
    import os
    import shlex
    import sys
    repo = tmp_path / 'repo'
    base = init(repo)
    tests = repo / 'tests'
    tests.mkdir()
    (tests / 'test_smoke.py').write_text('def test_ok(): assert True\n')
    (repo / '.gitignore').write_text((repo / '.gitignore').read_text() + '.venv/\n')
    bm.git(repo, 'add', '.')
    synthetic_cli_gate(repo)
    bm.git(repo, 'add', '.')
    bm.git(repo, 'commit', '-m', 'suite')
    remote = tmp_path / 'remote.git'
    bm.run(['git', 'init', '--bare', remote])
    bm.git(repo, 'remote', 'add', 'origin', str(remote))
    bm.git(repo, 'push', '-u', 'origin', 'dev7.4')
    python = repo / '.venv/bin/python'
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    fake = tmp_path / 'bin'
    fake.mkdir()
    ctl = fake / 'systemctl'
    ctl.write_text('#!/bin/sh\necho inactive\n')
    ctl.chmod(0o700)
    monkeypatch.setenv('PATH', f'{fake}:{os.environ["PATH"]}')
    monkeypatch.setenv('BM_MIN_RAM_MB', '1')
    monkeypatch.setenv('TEST_MIN_AVAILABLE_MEMORY_MB', '1')
    monkeypatch.setenv('TEST_BATCH_MIN_AVAILABLE_MEMORY_MB', '1')
    monkeypatch.setenv('TEST_BATCH_MAX_WORKERS', '1')
    with sqlite3.connect(repo / 'bot.sqlite') as db:
        db.execute('CREATE TABLE x (a INTEGER)')
    make_zip(repo / 'BM_patches/change.zip', {'README.md': 'new version\n'})
    result = run_cli(repo, '--patch', 'change.zip')
    assert result.returncode == 0, result.stdout + result.stderr
    folder = repo / 'BM_snapshots'
    code, = folder.glob('*-code-*.zip')
    log = code.with_suffix('.txt').read_text()
    assert 'Fast-forward' in log and '-> dev7.4' in log
    assert '[batch-runner] PASS 1/1' in log
    assert 'SYNTHETIC CLI TEST GATE' in log
    assert '✅ DEPLOY COMPLETATO' in log and 'Esito deploy: RIUSCITO' in log
    assert 'LOG LIVE' not in log
    assert bm.git(repo, 'rev-parse', 'HEAD') == bm.git(remote, 'rev-parse', 'dev7.4')
    assert (repo / 'BM_patches/applied/change.zip').is_file()
    assert bm.git(repo, 'status', '--porcelain') == ''


def _batch_manifest(candidate, names):
    import hashlib
    manifest = candidate / 'tools/maintenance/bm_batch_safe.json'
    manifest.parent.mkdir(parents=True, exist_ok=True)
    conftest = candidate / 'tests/conftest.py'
    conftest.write_text('# audited fixtures\n')
    manifest.write_text(json.dumps({'schema': 1, 'conftest_sha256': hashlib.sha256(conftest.read_bytes()).hexdigest(),
                                    'files': {name: hashlib.sha256((candidate / name).read_bytes()).hexdigest() for name in names}}))


def test_batches_balance_and_fingerprint_changes(tmp_path):
    tests = tmp_path / 'tests'
    tests.mkdir()
    names = [f'tests/test_{i}.py' for i in range(10)]
    for name in names:
        (tmp_path / name).write_text('def test_ok(): assert True\n')
    _batch_manifest(tmp_path, names[:8])
    opts = {'workers': 2, 'max_files': 3}
    history = {name: 1.0+i for i, name in enumerate(names)}
    plan = bm.plan_batches(tmp_path, names, history, opts)
    assert sorted(n for group in plan for n in group) == sorted(names)
    assert any(len(group) > 1 for group in plan)
    assert max(map(len, plan)) == 3
    assert [names[8]] in plan and [names[9]] in plan
    (tmp_path / names[0]).write_text('def test_changed(): pass\n')
    assert [names[0]] in bm.plan_batches(tmp_path, names, history, opts)
    (tests / 'conftest.py').write_text('# modified\n')
    assert all(len(group) == 1 for group in bm.plan_batches(tmp_path, names, history, opts))


def test_real_multifile_batch_and_coverage(tmp_path, monkeypatch, capsys):
    import shlex
    import sys
    monkeypatch.setattr(bm, 'memory_guard', lambda: None)
    monkeypatch.setattr(bm, 'test_memory', lambda: {'MemAvailable': 8192})
    monkeypatch.setenv('TEST_BATCH_MAX_WORKERS', '1')
    root = tmp_path / 'root'
    python = root / '.venv/bin/python'
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    candidate = tmp_path / 'candidate'
    tests = candidate / 'tests'
    tests.mkdir(parents=True)
    a, b = 'tests/test_a.py', 'tests/test_b.py'
    (candidate / a).write_text('def test_set():\n    import builtins\n    builtins.bm_batch_probe = True\n')
    (candidate / b).write_text('def test_same_interpreter():\n    import builtins\n    assert builtins.bm_batch_probe\n')
    _batch_manifest(candidate, [a, b])
    temporary = tmp_path / 'temporary'
    temporary.mkdir()
    bm.test_candidate(root, candidate, temporary)
    report = root / 'BM_snapshots/pytest-batches-last-success.json'
    data = json.loads(report.read_text())
    assert data['batches'] == 1 and len(data['results']) == 2
    assert all(r['batch_size'] == 2 and r['status'] == 'OK' for r in data['results'])
    assert '2 files, 1 batches' in capsys.readouterr().out
    prior = report.read_bytes()
    # A module skipped in collection must not be hidden by a passing neighbour.
    (candidate / b).write_text('import pytest\npytest.skip("missing", allow_module_level=True)\n')
    _batch_manifest(candidate, [a, b])
    with pytest.raises(RuntimeError, match='Suite fallita'):
        bm.test_candidate(root, candidate, temporary)
    assert 'copertura pytest incompleta' in capsys.readouterr().out
    assert report.read_bytes() == prior
    # A failure within a multi-file batch must also block the deployment.
    (candidate / b).write_text('def test_bad(): assert False\n')
    _batch_manifest(candidate, [a, b])
    with pytest.raises(RuntimeError, match='Suite fallita'):
        bm.test_candidate(root, candidate, temporary)
    assert 'test_bad' in capsys.readouterr().out
    assert report.read_bytes() == prior


@pytest.mark.parametrize('failure', ['test', 'stop', 'fetch', None])
def test_services_stop_before_updates_and_restore_initial_state(tmp_path, monkeypatch, failure):
    monkeypatch.setenv('BM_DISK_RESERVE_MB', '0')
    repo = tmp_path / 'repo'
    base = init(repo)
    remote = tmp_path / 'remote.git'
    bm.run(['git', 'init', '--bare', remote])
    bm.git(repo, 'remote', 'add', 'origin', str(remote))
    bm.git(repo, 'push', '-u', 'origin', 'dev7.4')
    patch = make_zip(repo / 'BM_patches/change.zip', {'README.md': 'candidate\n'})
    initial = {bm.UNITS[0], bm.UNITS[1]}
    running = set(initial)
    events = []
    original_run, original_git, original_load = bm.run, bm.git, bm.load_patch
    def run(args, *a, **kw):
        assert list(args)[0] != 'sudo', 'No generic sudo validation during deploy'
        return original_run(args, *a, **kw)
    def service(action, units):
        events.append(action)
        assert set(units) <= set(bm.UNITS)
        if action == 'stop':
            if failure == 'stop':
                running.discard(bm.UNITS[0])  # simulate a partially completed stop
                raise RuntimeError('stop failed')
            running.difference_update(units)
        elif action == 'start':
            running.update(units)
    def git(root, *args, **kw):
        if args[0] == 'fetch':
            assert not running
            events.append('fetch')
            if failure == 'fetch':
                raise RuntimeError('fetch failed')
        return original_git(root, *args, **kw)
    def load(*a):
        assert not running
        events.append('patch')
        return original_load(*a)
    def memory():
        assert not running
        events.append('memory')
    def test(*a):
        assert not running
        events.append('test')
        if failure == 'test':
            raise RuntimeError('test failed')
    monkeypatch.setattr(bm, 'run', run)
    monkeypatch.setattr(bm, 'git', git)
    monkeypatch.setattr(bm, 'service', service)
    monkeypatch.setattr(bm, 'active', lambda u: u in running)
    monkeypatch.setattr(bm, 'healthy', lambda u: u in running)
    monkeypatch.setattr(bm, 'load_patch', load)
    monkeypatch.setattr(bm, 'memory_guard', memory)
    monkeypatch.setattr(bm, 'test_candidate', test)
    monkeypatch.setattr(bm, 'full_snapshot', lambda *a: None)
    monkeypatch.setattr(bm.time, 'sleep', lambda *a: None)
    args = SimpleNamespace(patch=None, start=True)
    if failure:
        with pytest.raises(RuntimeError, match=f'{failure} failed'):
            bm.deploy(repo, 'dev7.4', args)
        assert running == initial
        assert bm.git(repo, 'rev-parse', 'HEAD').strip() == base
        assert bm.git(remote, 'rev-parse', 'dev7.4').strip() == base
        assert not patch.exists()
        assert (repo / "BM_patches/failed/change.zip").is_file()
        assert events[-1] == 'start'
        if failure == 'stop':
            assert events == ['stop', 'start']
    else:
        assert bm.deploy(repo, 'dev7.4', args) == bm.UNITS
        assert running == set(bm.UNITS)
        assert not patch.exists()
    assert events[0] == 'stop'
    if failure not in ('stop', 'fetch'):
        assert events[:5] == ['stop', 'fetch', 'patch', 'memory', 'test']


def test_service_commands_use_noninteractive_sudo(monkeypatch):
    calls = []
    monkeypatch.setattr(bm, 'run', lambda args, **kw: calls.append(args))
    bm.service('stop', bm.UNITS)
    bm.service('start', bm.UNITS[:1])
    bm.service('stop', ())
    assert calls == [
        ['sudo', '-n', '--', '/usr/bin/systemctl', 'stop', *bm.UNITS],
        ['sudo', '-n', '--', '/usr/bin/systemctl', 'start', bm.UNITS[0]],
    ]


def test_journal_uses_noninteractive_sudo(monkeypatch, capsys):
    calls = []
    def run(args, **kw):
        calls.append((args, kw))
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(bm.subprocess, 'run', run)
    bm.follow_journal(bm.UNITS)
    assert calls == [(['sudo', '-n', '--', '/usr/bin/journalctl',
                       *[x for unit in bm.UNITS for x in ('-u', unit)],
                       '--lines=20', '--follow'], {'check': False})]
    assert 'NOPASSWD' in capsys.readouterr().out


def _family_manifest(candidate, names, expected, helpers=()):
    import hashlib
    def sha(name):
        return hashlib.sha256((candidate / name).read_bytes()).hexdigest()
    _batch_manifest(candidate, names)
    manifest = candidate / 'tools/maintenance/bm_batch_safe.json'
    data = json.loads(manifest.read_text())
    data['schema'] = 2
    data['families'] = [{'name': 'probe', 'helpers': {name: sha(name) for name in helpers},
                         'members': [{'file': name, 'sha256': sha(name), 'passed': count}
                                     for name, count in zip(names, expected)]}]
    manifest.write_text(json.dumps(data))


def test_fixed_family_order_and_invalidation(tmp_path):
    (tmp_path / 'tests').mkdir()
    names = ['tests/test_b.py', 'tests/test_a.py', 'tests/test_c.py']
    for name in names:
        (tmp_path / name).write_text('def test_ok(): assert True\n')
    helper = 'tests/_common.py'
    (tmp_path / helper).write_text('# version one\n')
    _family_manifest(tmp_path, names[:2], [1, 1], [helper])
    opts = {'workers': 4, 'max_files': 100}
    # Even extreme timing changes cannot mix/reorder the fixed family.
    plan = bm.plan_batches(tmp_path, names, {names[1]: 1000}, opts)
    assert names[:2] in plan and [names[2]] in plan
    assert bm.eligible_families(tmp_path, names, opts) == [(names[:2], dict.fromkeys(names[:2], 1))]
    assert sorted(n for group in plan for n in group) == sorted(names)
    assert all(len(group) == 1 for group in bm.plan_batches(tmp_path, names, {}, {**opts, 'max_files': 1}))
    (tmp_path / helper).write_text('# version two\n')
    assert all(len(group) == 1 for group in bm.plan_batches(tmp_path, names, {}, opts))
    (tmp_path / helper).write_text('# version one\n')
    (tmp_path / names[0]).write_text('def test_changed(): pass\n')
    assert all(len(group) == 1 for group in bm.plan_batches(tmp_path, names, {}, opts))


def test_family_pass_count_blocks_skipped_and_missing_cases(tmp_path, monkeypatch, capsys):
    import shlex
    import sys
    monkeypatch.setattr(bm, 'memory_guard', lambda: None)
    monkeypatch.setattr(bm, 'test_memory', lambda: {'MemAvailable': 8192})
    monkeypatch.setenv('TEST_BATCH_MAX_WORKERS', '1')
    root = tmp_path / 'root'
    python = root / '.venv/bin/python'
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    candidate = tmp_path / 'candidate'
    (candidate / 'tests').mkdir(parents=True)
    a, b = 'tests/test_a.py', 'tests/test_b.py'
    (candidate / a).write_text('def test_a(): assert True\n')
    (candidate / b).write_text('def test_b(): assert True\n')
    _family_manifest(candidate, [a, b], [1, 1])
    temporary = tmp_path / 'temporary'
    temporary.mkdir()
    bm.test_candidate(root, candidate, temporary)
    report = root / 'BM_snapshots/pytest-batches-last-success.json'
    prior = report.read_bytes()
    assert 'FAMILY COVERAGE: 1 gruppi, 2 file' in capsys.readouterr().out
    # Same number of collected/teardown cases, but one is skipped: must fail.
    (candidate / b).write_text('import pytest\ndef test_b(): pytest.skip("unexpected")\n')
    _family_manifest(candidate, [a, b], [1, 1])
    with pytest.raises(RuntimeError, match='Suite fallita'):
        bm.test_candidate(root, candidate, temporary)
    assert 'COVERAGE MISMATCH' in capsys.readouterr().out
    assert report.read_bytes() == prior
    # A passing subset cannot satisfy the reference count either.
    (candidate / b).write_text('def test_b(): assert True\n')
    _family_manifest(candidate, [a, b], [1, 2])
    with pytest.raises(RuntimeError, match='Suite fallita'):
        bm.test_candidate(root, candidate, temporary)
    assert 'conteggio pytest diverso dal riferimento isolato' in capsys.readouterr().out
    assert report.read_bytes() == prior


@pytest.mark.parametrize('kind', ['patch', 'remote', 'failure', 'incompatible', 'unchanged', 'push_failure', 'interrupted', 'helper_added', 'helper_changed'])
def test_self_reexec_candidate_pipeline_transaction(tmp_path, monkeypatch, kind):
    """Real Git + CLI handoff, fake systemd, no production services."""
    import os
    import shlex
    import sys
    repo = tmp_path / 'repo'
    init(repo)
    source = Path(bm.__file__).resolve().parents[2]
    runner = 'tools/maintenance/bm_deploy.py'
    # Reproduce the full maintenance tree used by pipeline_changed().
    import shutil
    shutil.copytree(source / 'tools/maintenance', repo / 'tools/maintenance',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
    (repo / 'deploy.sh').write_bytes((source / 'deploy.sh').read_bytes())
    (repo / 'deploy.sh').chmod(0o755)
    (repo / '.gitignore').write_text((repo / '.gitignore').read_text() + '.venv/\n__pycache__/\n')
    (repo / 'tests').mkdir()
    (repo / 'tests/test_smoke.py').write_text('def test_ok(): assert True\n')
    bm.git(repo, 'add', '.')
    synthetic_cli_gate(repo)
    bm.git(repo, 'add', '.')
    bm.git(repo, 'commit', '-m', 'pipeline and tests')
    base = bm.git(repo, 'rev-parse', 'HEAD').strip()
    remote = tmp_path / 'remote.git'
    bm.run(['git', 'init', '--bare', remote])
    bm.git(repo, 'remote', 'add', 'origin', str(remote))
    bm.git(repo, 'push', '-u', 'origin', 'dev7.4')
    python = repo / '.venv/bin/python'
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    fake = tmp_path / 'bin'
    fake.mkdir()
    active_file = tmp_path / 'active'
    events = tmp_path / 'events'
    initially_active = kind in ('failure', 'incompatible', 'push_failure', 'interrupted')
    active_file.write_text(bm.UNITS[0] + '\n' if initially_active else '')
    events.touch()
    ctl = fake / 'systemctl'
    ctl.write_text(f'#!/bin/sh\nfor unit do :; done\nif grep -Fxq "$unit" {shlex.quote(str(active_file))}; then echo active; else echo inactive; fi\n')
    ctl.chmod(0o700)
    sudo = fake / 'sudo'
    sudo.write_text(f'''#!/bin/sh
[ "$1 $2 $3" = "-n -- /usr/bin/systemctl" ] || exit 99
shift 3
case "$1" in
  stop) echo stop >> {shlex.quote(str(events))}; : > {shlex.quote(str(active_file))};;
  start) echo start >> {shlex.quote(str(events))}; shift; printf '%s\\n' "$@" > {shlex.quote(str(active_file))};;
  *) exit 99;;
esac
''')
    sudo.chmod(0o700)
    monkeypatch.setenv('PATH', f'{fake}:{os.environ["PATH"]}')
    monkeypatch.setenv('BM_MIN_RAM_MB', '1')
    monkeypatch.setenv('TEST_MIN_AVAILABLE_MEMORY_MB', '1')
    monkeypatch.setenv('TEST_BATCH_MIN_AVAILABLE_MEMORY_MB', '1')
    monkeypatch.setenv('TEST_BATCH_MAX_WORKERS', '1')
    with sqlite3.connect(repo / 'bot.sqlite') as db:
        db.execute('CREATE TABLE x (a INTEGER)')
    # The marker is only in the candidate runner. Verify it actually executes
    # before merge, and a different open description cannot acquire the lock.
    replacement = (repo / runner).read_text().replace(
        'def test_candidate(root, candidate, temporary):\n',
        '''def test_candidate(root, candidate, temporary):
    assert (root / "README.md").read_text() == "base\\n"
    with (root / "BM_snapshots/.deploy.lock").open("a") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say("CANDIDATE RUNNER: lock held")
        else:
            raise RuntimeError("lock lost")
''')
    if kind == 'interrupted':
        replacement = replacement.replace('say("CANDIDATE RUNNER: lock held")', 'say("CANDIDATE RUNNER: lock held"); os.kill(os.getpid(), signal.SIGTERM)')
    if kind == 'push_failure':
        hook = remote / 'hooks/pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
    wrapper = (repo / 'deploy.sh').read_text().replace('exec python3', 'echo CANDIDATE_WRAPPER\nexec python3')
    payload = {'README.md': 'new version\n'}
    if kind not in ('unchanged', 'helper_added', 'helper_changed'):
        payload.update({runner: replacement, 'deploy.sh': wrapper})
    if kind == 'helper_added':
        payload['tools/maintenance/new_probe.py'] = '# new maintenance helper\n'
    if kind == 'helper_changed':
        helper = 'tools/maintenance/bm_sqlite_inventory.py'
        payload[helper] = (repo / helper).read_text() + '\n# updated maintenance helper\n'
    if kind == 'failure':
        payload['tests/test_smoke.py'] = 'def test_bad(): assert False\n'
    if kind == 'incompatible':
        payload['deploy.sh'] = '#!/bin/sh\nexit 0\n'
    if kind == 'remote':
        other = tmp_path / 'other'
        bm.run(['git', 'clone', '-b', 'dev7.4', remote, other])
        bm.git(other, 'config', 'user.name', 'BM Test')
        bm.git(other, 'config', 'user.email', 'test@example.invalid')
        for name, value in payload.items():
            (other / name).write_text(value)
        bm.git(other, 'commit', '-am', 'remote pipeline')
        bm.git(other, 'push', 'origin', 'dev7.4')
        patch = None
    else:
        patch = make_zip(repo / 'BM_patches/change.zip', payload)
    result = run_cli(repo, *(['--start'] if initially_active else []), runner=repo / runner)
    log_folder = repo / 'BM_snapshots'
    logs = list((log_folder / 'deploy_logs').glob('*.txt'))
    assert len(logs) == 1
    log = logs[0].read_text()
    assert log.count('== DEPLOY LOG START ==') == log.count('== DEPLOY LOG END ==') == 1
    assert log.count('STOP SERVICE PRE-UPDATE') == log.count('GIT PULL / FETCH') == log.count('APPLY PATCH ZIP') == 1
    if kind == 'unchanged':
        assert 'DEPLOY SELF-REEXEC' not in log
    else:
        assert log.count('DEPLOY SELF-REEXEC') == 1
    if kind in ('patch', 'remote', 'failure', 'push_failure', 'interrupted'):
        assert 'CANDIDATE_WRAPPER' in log and 'CANDIDATE RUNNER: lock held' in log
    if kind in ('helper_added', 'helper_changed'):
        assert 'Pipeline candidata caricata (self-reexec 1/1)' in log
        helper = 'new_probe.py' if kind == 'helper_added' else 'bm_sqlite_inventory.py'
        assert 'Pipeline aggiornata: tools/maintenance/' + helper in log
    if initially_active:
        assert result.returncode == 1, result.stdout + result.stderr
        assert bm.git(repo, 'rev-parse', 'HEAD').strip() == base
        assert bm.git(remote, 'rev-parse', 'dev7.4').strip() == base
        assert not patch.exists()
        assert (repo / "BM_patches/failed/change.zip").is_file()
        assert "Patch fallita archiviata" in log
        assert events.read_text().splitlines() == ['stop', 'start']
        assert active_file.read_text().splitlines() == [bm.UNITS[0]]
        assert 'Esito deploy: FALLITO' in log
        code, = log_folder.glob('*-code-*.zip')
        with zipfile.ZipFile(code) as archive:
            assert archive.comment.decode() == base
        assert code.with_suffix('.txt').read_text() == log
        assert not (log_folder / 'Barcellometro-2.0-deploy-latest.txt').exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert bm.git(repo, 'rev-parse', 'HEAD') == bm.git(remote, 'rev-parse', 'dev7.4')
        assert (repo / 'README.md').read_text() == 'new version\n'
        assert 'Esito deploy: RIUSCITO' in log
        code, = log_folder.glob('*-code-*.zip')
        assert code.with_suffix('.txt').read_text() == log
        assert events.read_text() == ''
    assert bm.git(repo, 'status', '--porcelain') == ''
    assert bm.git(repo, 'worktree', 'list').count('\n') == 1


@pytest.mark.parametrize("published", [False, True])
def test_patch_archive_collision_preserves_all_zips(tmp_path, monkeypatch, published):
    repo = tmp_path / "repo"
    init(repo)
    folder = repo / "BM_patches" / ("applied" if published else "failed")
    monkeypatch.setattr(bm, "stamp", lambda: "fixed")
    (folder / "change.zip").write_bytes(b"first")
    (folder / "fixed-change.zip").write_bytes(b"second")
    patch = make_zip(repo / "BM_patches/change.zip", {"README.md": "new"})
    original = patch.read_bytes()
    destination = bm.archive_patch(repo, patch, published=published)
    assert destination == folder / "fixed-1-change.zip"
    assert destination.read_bytes() == original
    assert (folder / "change.zip").read_bytes() == b"first"
    assert (folder / "fixed-change.zip").read_bytes() == b"second"
    assert not patch.exists() and bm.pick_patch(repo, None) is None


@pytest.mark.parametrize("failure", ["invalid_patch", "rollback", "healthcheck", "preflight", "archive_error"])
def test_patch_archive_deploy_outcomes(tmp_path, monkeypatch, capsys, failure):
    monkeypatch.setenv("BM_DISK_RESERVE_MB", "0")
    repo = tmp_path / "repo"
    base = init(repo)
    remote = tmp_path / "remote.git"
    bm.run(["git", "init", "--bare", remote])
    bm.git(repo, "remote", "add", "origin", str(remote))
    bm.git(repo, "push", "-u", "origin", "dev7.4")
    patch = make_zip(repo / "BM_patches/change.zip", {"README.md": "candidate\n"})
    original = patch.read_bytes()
    other = make_zip(repo / "BM_patches/other.zip", {"README.md": "other\n"})
    running = {bm.UNITS[0]}
    def service(action, units):
        if action == "stop":
            running.difference_update(units)
        elif failure != "rollback":
            running.update(units)
    def test(*args):
        if failure in ("rollback", "archive_error"):
            raise RuntimeError("test gate")
    monkeypatch.setattr(bm, "active", lambda u: u in running)
    monkeypatch.setattr(bm, "healthy", lambda u: u in running and failure != "healthcheck")
    monkeypatch.setattr(bm, "service", service)
    monkeypatch.setattr(bm, "memory_guard", lambda *a: None)
    monkeypatch.setattr(bm, "test_candidate", test)
    monkeypatch.setattr(bm, "full_snapshot", lambda *a: None)
    monkeypatch.setattr(bm.time, "sleep", lambda *a: None)
    if failure == "invalid_patch":
        patch.write_bytes(b"not a ZIP")
        original = patch.read_bytes()
    elif failure == "preflight":
        (repo / "README.md").write_text("dirty")
    elif failure == "archive_error":
        def archive(*args, **kwargs):
            raise OSError("archive unavailable")
        monkeypatch.setattr(bm, "archive_patch", archive)
    with pytest.raises(Exception) as caught:
        bm.deploy(repo, "dev7.4", SimpleNamespace(patch=patch.name, start=False))
    assert other.is_file()
    if failure == "healthcheck":
        assert (repo / "BM_patches/applied/change.zip").read_bytes() == original
        assert bm.git(repo, "rev-parse", "HEAD").strip() != base
        assert not patch.exists()
    elif failure in ("preflight", "archive_error"):
        assert patch.read_bytes() == original
        assert not list((repo / "BM_patches/failed").iterdir())
        if failure == "archive_error":
            assert str(caught.value) == "test gate"
            assert "Archiviazione patch non riuscita" in capsys.readouterr().out
    else:
        assert (repo / "BM_patches/failed/change.zip").read_bytes() == original
        assert not patch.exists()
        assert bm.git(repo, "rev-parse", "HEAD").strip() == base
        if failure == "rollback":
            assert "Ripristino servizi incompleto" in str(caught.value)


def test_failure_snapshot_replaces_rejected_candidate_and_preserves_old_pair(tmp_path, monkeypatch):
    monkeypatch.setenv('BM_DISK_RESERVE_MB', '0')
    repo = tmp_path / 'repo'
    base = init(repo)
    previous = bm.code_snapshot(repo, 'dev7.4')
    previous.with_suffix('.txt').write_text('previous successful deploy')
    (repo / 'README.md').write_text('candidate')
    bm.git(repo, 'commit', '-am', 'candidate')
    candidate = bm.code_snapshot(repo, 'dev7.4')
    bm.git(repo, 'reset', '--hard', base)
    restored = bm.failure_code_snapshot(repo, 'dev7.4', candidate)
    assert restored != candidate
    with zipfile.ZipFile(restored) as archive:
        assert archive.comment.decode() == base
    assert bm.failure_code_snapshot(repo, 'dev7.4', restored) == restored
    assert (repo / 'BM_snapshots/old_snapshots' / previous.with_suffix('.txt').name).read_text() == 'previous successful deploy'


def test_publish_log_without_code_never_creates_latest(tmp_path):
    repo = tmp_path / 'repo'
    init(repo)
    folder = repo / 'BM_snapshots'
    log = folder / 'deploy_logs/failed.txt'
    log.write_text('snapshot failed')
    bm.publish_log(repo, log, None, 1, 0, owns_lock=True)
    assert 'Esito deploy: FALLITO' in log.read_text()
    assert not (folder / 'Barcellometro-2.0-deploy-latest.txt').exists()
