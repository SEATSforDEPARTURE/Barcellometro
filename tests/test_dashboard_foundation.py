import asyncio
import json
import re
import socket

import pytest
from aiohttp import web
from aiohttp.base_protocol import BaseProtocol
from aiohttp.streams import StreamReader
from aiohttp.test_utils import make_mocked_request

from app.dashboard import server


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise PermissionError('Network forbidden in dashboard unit tests')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket.socket, 'connect_ex', blocked)
    monkeypatch.setattr(socket.socket, 'bind', blocked)


async def dispatch(app, method, path, headers, data=None):
    """Use aiohttp's real router and middleware, with an in-memory body.

    No test server, listening port, HTTP client, or monkeypatch of production
    authentication code. The HTTP transport itself is tested after deployment.
    """
    headers = dict(headers)
    loop = asyncio.get_running_loop()
    payload = StreamReader(BaseProtocol(loop), limit=4096, loop=loop)
    if data is not None:
        body = json.dumps(data).encode()
        headers.update({'Content-Type': 'application/json', 'Content-Length': str(len(body))})
        payload.feed_data(body)
    payload.feed_eof()
    request = make_mocked_request(method, path, headers=headers, app=app,
                                  payload=payload, client_max_size=4096, loop=loop)
    return await app._handle(request)


def test_auth_and_status_boundary():
    async def run():
        calls = []
        async def probe():
            calls.append(1)
            return {'services': {}, 'database': 'active', 'dashboard': 'active', 'checked_at': 1}
        salt = b'a' * 32
        origin = 'http://127.0.0.1:8765'
        app = server.create_app((salt, server.password_digest('a secure password', salt)), origin, probe)
        app.freeze()
        headers = {'Host': '127.0.0.1:8765', 'Origin': origin}
        r = await dispatch(app, 'GET', '/admin', headers)
        assert isinstance(r, web.FileResponse) and r._path == server.STATIC / 'login.html'
        assert 'Accedi al pannello' in r._path.read_text()
        assert r.headers['Cache-Control'] == 'no-store'
        assert 'frame-ancestors' in r.headers['Content-Security-Policy']
        assert (await dispatch(app, 'GET', '/admin/api/status', headers)).status == 401
        assert not calls
        assert (await dispatch(app, 'GET', '/admin', {'Host': 'evil.test'})).status == 403
        assert (await dispatch(app, 'POST', '/admin/api/login', {'Host':headers['Host']}, {'password':'a secure password'})).status == 403
        assert (await dispatch(app, 'POST', '/admin/api/login', headers, {'password':'wrong'})).status == 401
        r = await dispatch(app, 'POST', '/admin/api/login', headers, {'password':'a secure password'})
        assert r.status == 200
        cookie = r.cookies[server.COOKIE]
        assert cookie['httponly'] and cookie['samesite'] == 'Strict'
        assert not cookie['secure']
        assert cookie['path'] == '/admin'
        assert r.cookies[server.LEGACY_COOKIE]['max-age'] == '0'
        authed = {**headers, 'Cookie': f'{server.COOKIE}={cookie.value}'}
        r = await dispatch(app, 'GET', '/admin', authed)
        assert isinstance(r, web.FileResponse) and r._path == server.STATIC / 'index.html'
        assert 'Servizi e diagnostica' in r._path.read_text()
        for _ in range(2):
            r = await dispatch(app, 'GET', '/admin/api/status', authed)
            assert r.status == 200 and json.loads(r.text)['database'] == 'active'
        assert len(calls) == 1
        assert (await dispatch(app, 'POST', '/admin/api/logout', {**authed,'Origin':'https://evil.test'})).status == 403
        r = await dispatch(app, 'POST', '/admin/api/logout', authed)
        assert r.status == 200
        assert r.cookies[server.COOKIE]['path'] == '/admin'
        assert r.cookies[server.COOKIE]['max-age'] == '0'
        assert (await dispatch(app, 'GET', '/admin/api/status', authed)).status == 401
    asyncio.run(run())


def test_rate_limit_and_secure_cookie():
    async def run():
        salt = b'a'*32
        origin = 'https://bm.example.invalid'
        app = server.create_app((salt, server.password_digest('correct password', salt)), origin)
        app.freeze()
        h = {'Host':'bm.example.invalid','Origin':origin}
        r = await dispatch(app, 'POST', '/admin/api/login', h, {'password':'correct password'})
        assert r.status == 200 and r.cookies[server.COOKIE]['secure']
        for _ in range(5):
            assert (await dispatch(app, 'POST', '/admin/api/login', h, {'password':'wrong'})).status == 401
        assert (await dispatch(app, 'POST', '/admin/api/login', h, {'password':'correct password'})).status == 429
    asyncio.run(run())


def test_themes_and_shared_geometry():
    css = (server.STATIC / 'themes.css').read_text()
    variants = re.findall(r'\[data-theme="([^"]+)"\]\[data-mode="([^"]+)"\]', css)
    assert len(variants) == len(set(variants)) == 42
    assert len({name for name, _ in variants}) == 21
    style = (server.STATIC / 'dashboard.css').read_text()
    assert '--field-height:44px' in style and '--rule-height:32px' in style and '--field-gap:.28rem' in style
    declared = set(re.findall(r'(--[\w-]+):', style + css))
    assert not set(re.findall(r'var\((--[\w-]+)\)', style)) - declared


def test_no_remote_http_origin_or_arbitrary_units():
    import pytest
    with pytest.raises(ValueError):
        server.create_app((b'', ''), 'http://example.invalid')
    with pytest.raises(ValueError):
        asyncio.run(server.unit_status('postgresql.service'))


def test_password_file_permissions(tmp_path, monkeypatch):
    import pytest
    path = tmp_path / 'auth.json'
    monkeypatch.setattr(server.getpass, 'getpass', lambda _: 'a long test password')
    server.create_password(path)
    salt, digest = server.load_password(path)
    assert digest == server.password_digest('a long test password', salt)
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o644)
    with pytest.raises(ValueError):
        server.load_password(path)


def test_database_status_delegates_and_redacts(monkeypatch):
    import sys
    from types import ModuleType
    from unittest.mock import AsyncMock

    module = ModuleType('app.services.database_runtime')
    module.verify_dashboard_database = AsyncMock()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert asyncio.run(server.database_status()) == 'active'
    module.verify_dashboard_database.assert_awaited_once_with()
    module.verify_dashboard_database.side_effect = RuntimeError('private diagnostic detail')
    assert asyncio.run(server.database_status()) == 'unavailable'


@pytest.mark.parametrize('fault', [None, 'gate', 'database', 'role', 'version', 'schema', 'receipt'])
def test_database_probe_read_only_and_fail_closed(monkeypatch, fault):
    import sys
    from types import ModuleType, SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, Mock
    from app.services import database_runtime as runtime
    from app.services.postgres_schema_v1 import TABLE_NAMES

    # Do not use any production DSN or actual network driver in this test.
    fake_dsn = 'postgresql://test:test@127.0.0.1:5432/test'
    monkeypatch.setattr(runtime.DatabaseConfig, 'from_env', lambda: SimpleNamespace(postgres_dsn=fake_dsn))
    gate = Mock(return_value={'id': 'a' * 32})
    if fault == 'gate':
        gate.side_effect = RuntimeError('cutover rejected')
    monkeypatch.setattr(runtime, 'require_live_backend', gate)
    identity = {'name': runtime.DATABASE, 'role': runtime.ROLE, 'version': '140000'}
    if fault == 'database':
        identity['name'] = 'overlay_manager'
    if fault == 'role':
        identity['role'] = 'postgres'
    if fault == 'version':
        identity['version'] = '130000'
    receipt = {'id': 'a' * 32, 'schema_version': 1, 'source_sha256': 'b' * 64,
               'table_count': 67, 'row_count': 0, 'identity_count': 11}
    if fault == 'receipt':
        receipt['id'] = 'c' * 32
    tables = list(TABLE_NAMES)
    if fault == 'schema':
        tables.append('unexpected_table')
    cursor_identity = SimpleNamespace(fetchone=AsyncMock(return_value=identity))
    cursor_tables = SimpleNamespace(fetchall=AsyncMock(return_value=[{'tablename': t} for t in tables]))
    cursor_receipt = SimpleNamespace(fetchall=AsyncMock(return_value=[receipt]))
    conn = SimpleNamespace(execute=AsyncMock(side_effect=[cursor_identity, cursor_tables, cursor_receipt]))
    context = MagicMock(__aenter__=AsyncMock(return_value=conn), __aexit__=AsyncMock(return_value=False))
    driver = ModuleType('psycopg')
    driver.AsyncConnection = SimpleNamespace(connect=AsyncMock(return_value=context))
    rows = ModuleType('psycopg.rows')
    rows.dict_row = object()
    monkeypatch.setitem(sys.modules, 'psycopg', driver)
    monkeypatch.setitem(sys.modules, 'psycopg.rows', rows)
    if fault is None:
        asyncio.run(runtime.verify_dashboard_database())
    else:
        with pytest.raises(RuntimeError):
            asyncio.run(runtime.verify_dashboard_database())
    if fault == 'gate':
        driver.AsyncConnection.connect.assert_not_awaited()
        return
    driver.AsyncConnection.connect.assert_awaited_once()
    args, kwargs = driver.AsyncConnection.connect.await_args
    assert args == (fake_dsn,)
    assert 'default_transaction_read_only=on' in kwargs['options']
    assert kwargs['connect_timeout'] == 3
    assert kwargs['application_name'] == 'barcellometro-dashboard'
    statements = [call.args[0] for call in conn.execute.await_args_list]
    assert all(sql.lstrip().upper().startswith('SELECT ') for sql in statements)
    assert len(statements) == (1 if fault in {'database', 'role', 'version'} else 2 if fault == 'schema' else 3)
    context.__aexit__.assert_awaited_once()


def test_admin_canonical_routes_and_old_endpoints_removed():
    async def run():
        app = server.create_app((b'', ''), 'https://bm.example.invalid')
        app.freeze()
        headers = {'Host': 'bm.example.invalid', 'Origin': 'https://bm.example.invalid'}
        for path in ('/', '/admin/'):
            for method in ('GET', 'HEAD'):
                r = await dispatch(app, method, path, headers)
                assert r.status == 302 and r.headers['Location'] == '/admin'
                assert r.headers['Cache-Control'] == 'no-store'
        assert (await dispatch(app, 'GET', '/', {'Host':'evil.test'})).status == 403
        for method, path in [('GET', '/api/status'), ('POST', '/api/login'),
                             ('POST', '/api/logout'), ('GET', '/static/dashboard.js')]:
            assert (await dispatch(app, method, path, headers)).status == 404
        assert (await dispatch(app, 'GET', '/admin/api/status', headers)).status == 401
        for name in ('dashboard.js', 'login.js', 'themes.css', 'dashboard.css'):
            r = await dispatch(app, 'GET', '/admin/static/' + name, headers)
            assert isinstance(r, web.FileResponse) and r._path == server.STATIC / name
        for name in ('index.html', 'login.html', 'missing.js'):
            assert (await dispatch(app, 'GET', '/admin/static/' + name, headers)).status == 404
    asyncio.run(run())


def test_frontend_uses_admin_paths_and_origin_has_no_path():
    for name in ('index.html', 'login.html'):
        html = (server.STATIC / name).read_text()
        assert '/admin/static/' in html
        assert all(path.startswith('/admin/static/') for path in re.findall(r'(?:src|href)="(/[^"]+)"', html))
    for name in ('dashboard.js', 'login.js'):
        js = (server.STATIC / name).read_text()
        assert all(path.startswith('/admin/api/') for path in re.findall(r"fetch\('([^']+)'", js))
        assert all(path == '/admin' for path in re.findall(r"location\.replace\('([^']+)'", js))
    with pytest.raises(ValueError):
        server.create_app((b'', ''), 'https://bm.example.invalid/admin')
