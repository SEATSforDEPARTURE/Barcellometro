"""Offline release-gate checks (no database or network required)."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from tools.maintenance import bm_postgres_native_tests as gate


def test_manifest_contains_all_converted_cases_and_no_legacy_adapter():
    assert {p.name for p in gate.DIRECTORY.glob('pg_*.py')} == set(gate.CASES)
    assert len(gate.CASES) == 22
    assert sum(gate.CASES.values()) == 116
    # Mixed files retain unit tests in the offline suite; DB tests must not be duplicated.
    for name, count in gate.CASES.items():
        path = gate.DIRECTORY / name
        tree = ast.parse(path.read_text())
        native_names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith('test_')}
        assert 0 < len(native_names) <= count
        offline = Path('tests') / ('test_' + name[3:])
        if offline.exists():
            offline_names = {n.name for n in ast.parse(offline.read_text()).body if isinstance(n, ast.FunctionDef) and n.name.startswith('test_')}
            assert native_names.isdisjoint(offline_names), name
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module not in {'app.services.database', 'tests._legacy_service_fixture', 'tests._legacy_sqlite_reference', 'tests._sqlite_stub', 'aiosqlite', 'sqlite3'}
            if isinstance(node, ast.Import):
                assert not any(a.name in {'sqlite3', 'aiosqlite'} for a in node.names)


def report(nodeid, when, *, outcome='passed', xfail=False):
    item = SimpleNamespace(nodeid=nodeid, when=when, passed=outcome=='passed',
                           skipped=outcome=='skipped', failed=outcome=='failed')
    if xfail:
        item.wasxfail = 'fixture'
    return item


@pytest.mark.parametrize('bad', ['skip', 'xfail', 'fail', 'missing', 'count'])
def test_coverage_refuses_incomplete_native_run(bad):
    c = gate.Coverage()
    c.pytest_collection_finish(SimpleNamespace(items=[SimpleNamespace(nodeid='one')]))
    if bad == 'skip':
        c.pytest_runtest_logreport(report('one', 'setup', outcome='skipped'))
    elif bad == 'xfail':
        c.pytest_runtest_logreport(report('one', 'call', xfail=True))
    elif bad == 'fail':
        c.pytest_runtest_logreport(report('one', 'call', outcome='failed'))
    elif bad == 'count':
        c.pytest_runtest_logreport(report('one', 'call'))
    if bad != 'missing':
        c.pytest_runtest_logreport(report('one', 'teardown'))
    assert not c.valid(2 if bad=='count' else 1)


def test_coverage_accepts_only_completed_pass():
    c = gate.Coverage()
    c.pytest_collection_finish(SimpleNamespace(items=[SimpleNamespace(nodeid='one')]))
    for phase in ('setup', 'call', 'teardown'):
        c.pytest_runtest_logreport(report('one', phase))
    assert c.valid(1)


def test_runner_is_wired_into_mandatory_smoke():
    assert 'run_native_tests(dsn)' in Path('tools/maintenance/bm_postgres_smoke.py').read_text()


def test_runner_refuses_unverified_target_before_starting_any_test(monkeypatch):
    from tools.maintenance import bm_postgres_migrate as migration
    calls = []
    def reject(_):
        raise migration.MigrationError('not private')
    monkeypatch.setattr(migration, 'verify_private_endpoint', reject)
    monkeypatch.setattr(gate.subprocess, 'run', lambda *args, **kwargs: calls.append(args))
    with pytest.raises(migration.MigrationError, match='not private'):
        gate.run_native_tests('not-private')
    assert calls == []


def test_runner_uses_only_manifest_and_sanitized_environment(monkeypatch):
    from tools.maintenance import bm_postgres_migrate as migration
    calls = []
    monkeypatch.setattr(migration, 'verify_private_endpoint', lambda dsn: None)
    monkeypatch.setenv('BM_POSTGRES_DSN', 'production')
    monkeypatch.setenv('DISCORD_TOKEN', 'secret')
    monkeypatch.setenv('PGHOST', 'production')
    monkeypatch.setenv('PYTEST_ADDOPTS', '--collect-only')
    def run(args, **kwargs):
        calls.append((args, kwargs))
    monkeypatch.setattr(gate.subprocess, 'run', run)
    gate.run_native_tests('private-test-only')
    assert [args[-1] for args, _ in calls] == list(gate.CASES)
    for _, kwargs in calls:
        env = kwargs['env']
        assert env['BM_NATIVE_TEST_DSN'] == 'private-test-only'
        assert not {'BM_POSTGRES_DSN','DISCORD_TOKEN','PGHOST','PYTEST_ADDOPTS'} & env.keys()
        assert kwargs['check'] and kwargs['timeout'] == 120


def test_old_application_repository_and_external_sqlite_dependency_removed():
    assert not Path('app/services/database.py').exists()
    assert not Path('tests/_sqlite_stub.py').exists()
    assert 'aiosqlite' not in Path('requirements.txt').read_text().lower()
    assert '-r tools/maintenance/requirements_postgres.txt' in Path('requirements.txt').read_text()
    assert not Path('tests/_legacy_sqlite_reference.py').exists()
    assert not Path('tests/_legacy_service_fixture.py').exists()
    for path in Path('tests').rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.ImportFrom):
                assert node.module not in {'tests._legacy_sqlite_reference','tests._legacy_service_fixture','app.services.database','aiosqlite'}, path
                assert all(a.name != 'LocalExecutor' for a in node.names), path
            if isinstance(node, ast.ClassDef):
                assert node.name != 'LocalExecutor', path
            if isinstance(node, ast.Import):
                assert all(a.name != 'aiosqlite' for a in node.names), path
