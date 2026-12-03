"""Regression guard: application code cannot select or import the legacy DB."""
import ast
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.core.database_config import DatabaseConfig
from app.core import database_cutover as gate
from app.services import database_runtime as runtime


def test_no_application_imports_legacy_repository():
    for path in Path('app').rglob('*.py'):
        if path == Path('app/services/database.py'):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.ImportFrom):
                assert node.module not in {'app.services.database', 'aiosqlite'}, path
                if node.module == 'app.services':
                    assert all(alias.name != 'database' for alias in node.names), path
            if isinstance(node, ast.Import):
                assert all(alias.name not in {'app.services.database','aiosqlite'}
                           for alias in node.names), path


@pytest.mark.parametrize('state', [None, 'pending', 'ready', 'postgresql'])
def test_sqlite_rejected_independent_of_cutover_state(monkeypatch, state):
    monkeypatch.setattr(gate, 'read_state', lambda root=None: None if state is None else {'phase':state})
    config = DatabaseConfig(backend='sqlite')
    with pytest.raises(RuntimeError, match='SQLite startup blocked'):
        gate.require_live_backend(config)
    with pytest.raises(RuntimeError, match='SQLite startup blocked'):
        runtime.create_live_repository(config)
    with pytest.raises(RuntimeError, match='SQLite repository creation blocked'):
        runtime.create_repository(config)


def test_legacy_db_path_is_ignored_for_postgres():
    config = DatabaseConfig.from_env({'BM_DB_BACKEND':'postgresql',
                                     'BM_POSTGRES_DSN':'unused', 'DB_PATH':''})
    assert config.backend == 'postgresql'
    assert not hasattr(config, 'sqlite_path')


def test_runtime_does_not_initialize_non_postgres_schema():
    from types import SimpleNamespace
    legacy = SimpleNamespace(initialize_schema=AsyncMock())
    with pytest.raises(RuntimeError, match='Non-PostgreSQL runtime'):
        asyncio.run(runtime.initialize_runtime_database(legacy))
    legacy.initialize_schema.assert_not_awaited()


def test_application_services_do_not_dispatch_on_database_type_or_issue_raw_sql():
    """SQL lives in the repository; scheduler and AI cannot bypass native claims."""
    allowed = {
        Path('app/services/database.py'),  # historical test/migration reference
        Path('app/services/postgres_database.py'),
        Path('app/services/postgres_repository.py'),
        Path('app/services/postgres_schema_v1.py'),
        Path('app/services/database_runtime.py'),  # startup identity checks
    }
    for path in Path('app').rglob('*.py'):
        if path in allowed:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.ImportFrom):
                assert node.module not in {'sqlite3', 'aiosqlite', 'tests._legacy_service_fixture'}, path
                assert all(alias.name != 'is_postgres' for alias in node.names), path
            if isinstance(node, ast.Import):
                assert not any(alias.name in {'sqlite3', 'aiosqlite', 'tests._legacy_service_fixture'} for alias in node.names), path
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {'fetchone', 'fetchall', 'execute'}, (path, node.lineno)
            if isinstance(node, ast.Attribute):
                assert node.attr != '_conn', (path, node.lineno)


def test_runtime_error_classifier_does_not_import_sqlite():
    tree = ast.parse(Path('app/services/database_runtime.py').read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name not in {'sqlite3', 'aiosqlite'} for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {'sqlite3', 'aiosqlite'}
