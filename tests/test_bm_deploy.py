import json
from pathlib import Path
import sqlite3
import stat
from types import SimpleNamespace
import zipfile

import pytest
from tools.maintenance import bm_deploy as bm


def init(root):
    root.mkdir()
    bm.git(root, "init", "-b", "dev7.4")
    bm.git(root, "config", "user.name", "BM Test")
    bm.git(root, "config", "user.email", "test@example.invalid")
    (root / ".gitignore").write_text("*.env\n*.sqlite*\n/BM_snapshots/\n/BM_patches/\n")
    (root / "README.md").write_text("base\n")
    bm.git(root, "add", ".")
    bm.git(root, "commit", "-m", "base")
    bm.setup(root)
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
    (repo / "main.env").write_text("DISCORD_TOKEN=private\nDB_PATH=bot.sqlite\n")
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
    assert patch.exists()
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
    assert patch.exists()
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
    assert not Path(os.environ['DB_PATH']).exists()
    Path(os.environ['DB_PATH']).touch()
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
