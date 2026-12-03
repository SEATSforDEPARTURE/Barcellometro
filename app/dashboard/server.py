"""Independent, loopback-only administration panel (BM-0025). No bot writes."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import hmac
import json
import logging
import os
import secrets
import stat
import time
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

LOG = logging.getLogger(__name__)
STATIC = Path(__file__).with_name('static')
UNITS = tuple(f'barcellometro@{name}.service' for name in ('main', 'worker1', 'worker2'))
ADMIN_PATH = '/admin'
COOKIE = 'bm_dashboard_admin_session'
LEGACY_COOKIE = 'bm_dashboard_session'
AUTH_PATH = Path.home() / '.config' / 'barcellometro-dashboard' / 'auth.json'
ASSETS = {'index.html', 'login.html', 'dashboard.css', 'themes.css', 'dashboard.js', 'login.js'}


def password_digest(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def create_password(path: Path = AUTH_PATH) -> None:
    password = getpass.getpass('Password amministratore (minimo 14 caratteri): ')
    if len(password) < 14 or len(password) > 256 or password != getpass.getpass('Ripeti password: '):
        raise SystemExit('Password non valida o non coincidente.')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    salt = secrets.token_bytes(32)
    tmp = path.with_name('.auth-' + secrets.token_hex(8))
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump({'salt': salt.hex(), 'hash': password_digest(password, salt)}, stream)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def load_password(path: Path = AUTH_PATH) -> tuple[bytes, str]:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'r') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 1024:
            raise ValueError('File credenziali non sicuro')
        data = json.load(stream)
    salt, digest = bytes.fromhex(data['salt']), data['hash']
    if len(salt) != 32 or len(bytes.fromhex(digest)) != 64:
        raise ValueError('File credenziali non valido')
    return salt, digest


async def database_status() -> str:
    """Use the shared PostgreSQL runtime boundary; expose status only."""
    try:
        from app.services.database_runtime import verify_dashboard_database
        await verify_dashboard_database()
        return 'active'
    except Exception:
        return 'unavailable'  # Never expose DSN or exception text.


async def unit_status(unit: str) -> str:
    if unit not in UNITS:
        raise ValueError('Unità non autorizzata')
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec('systemctl', 'is-active', unit,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        output, _ = await asyncio.wait_for(proc.communicate(), 3)
        value = output.decode().strip()
        return value if value in {'active', 'inactive', 'failed', 'activating', 'deactivating', 'reloading'} else 'unknown'
    except (OSError, asyncio.TimeoutError):
        return 'unknown'
    finally:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()


@web.middleware
async def security(request, handler):
    app = request.app
    if request.host != app[ORIGIN].netloc:
        response = web.Response(status=403)
    elif request.method not in {'GET', 'HEAD', 'POST'}:
        response = web.Response(status=405)
    elif request.method == 'POST' and request.headers.get('Origin') != app[ORIGIN].geturl():
        response = web.Response(status=403)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = web.Response(status=exc.status, reason=exc.reason, text=exc.text, headers=exc.headers)
    response.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        'X-Frame-Options': 'DENY', 'Referrer-Policy': 'no-referrer',
        'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"})
    return response


ORIGIN = web.AppKey('origin', object)
AUTH = web.AppKey('auth', tuple)
STATE = web.AppKey('state', dict)
PROBE = web.AppKey('probe', object)


def session(request):
    token = request.cookies.get(COOKIE, '')
    sessions = request.app[STATE]['sessions']
    now = time.monotonic()
    for key in list(sessions):
        if sessions[key] <= now:
            del sessions[key]
    return token if token in sessions else None


def serve_file(name):
    return web.FileResponse(STATIC / name)


async def redirect_to_admin(request):
    return web.HTTPFound(location=ADMIN_PATH)


async def root(request):
    return serve_file('index.html' if session(request) else 'login.html')


async def asset(request):
    name = request.match_info['name']
    if name not in ASSETS - {'index.html', 'login.html'}:
        raise web.HTTPNotFound()
    return serve_file(name)


async def login(request):
    state = request.app[STATE]
    async with state['login_lock']:
        now = time.monotonic()
        state['attempts'] = [t for t in state['attempts'] if now - t < 60]
        if len(state['attempts']) >= 5:
            return web.json_response({'error': 'Troppi tentativi. Riprova tra un minuto.'}, status=429)
        state['attempts'].append(now)
        try:
            data = await request.json()
            password = data['password']
            if not isinstance(password, str) or not 1 <= len(password) <= 256:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return web.json_response({'error': 'Richiesta non valida.'}, status=400)
        salt, expected = request.app[AUTH]
        digest = await asyncio.to_thread(password_digest, password, salt)
        if not hmac.compare_digest(digest, expected):
            return web.json_response({'error': 'Credenziali non valide.'}, status=401)
        old = session(request)
        if old:
            state['sessions'].pop(old, None)
        if len(state['sessions']) >= 32:
            state['sessions'].pop(next(iter(state['sessions'])))
        token = secrets.token_urlsafe(32)
        state['sessions'][token] = now + 8 * 3600
        state['attempts'].clear()
        response = web.json_response({'ok': True})
        response.set_cookie(COOKIE, token, httponly=True, samesite='Strict', secure=request.app[ORIGIN].scheme == 'https', path=ADMIN_PATH)
        response.del_cookie(LEGACY_COOKIE, path='/')
        return response


async def logout(request):
    if not session(request):
        raise web.HTTPUnauthorized()
    request.app[STATE]['sessions'].pop(session(request), None)
    response = web.json_response({'ok': True})
    response.del_cookie(COOKIE, path=ADMIN_PATH)
    response.del_cookie(LEGACY_COOKIE, path='/')
    return response


async def collect_status():
    values = await asyncio.gather(*(unit_status(unit) for unit in UNITS), database_status())
    return {'services': dict(zip(UNITS, values[:-1])), 'database': values[-1], 'dashboard': 'active', 'checked_at': int(time.time())}


async def status(request):
    if not session(request):
        raise web.HTTPUnauthorized()
    state = request.app[STATE]
    async with state['probe_lock']:
        if time.monotonic() - state['last_probe'] >= 15:
            try:
                state['status'] = await asyncio.wait_for(request.app[PROBE](), 10)
            except Exception:
                return web.json_response({'error': 'Diagnostica non disponibile.'}, status=503)
            state['last_probe'] = time.monotonic()
    return web.json_response(state['status'])


def create_app(auth, origin='http://127.0.0.1:8765', probe=collect_status):
    parsed = urlsplit(origin)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ValueError('Origine non valida')
    if parsed.scheme == 'http' and parsed.hostname != '127.0.0.1':
        raise ValueError('HTTP consentito solo via loopback / tunnel SSH')
    app = web.Application(middlewares=[security], client_max_size=4096)
    app[ORIGIN], app[AUTH], app[PROBE] = parsed, auth, probe
    app[STATE] = {'sessions': {}, 'attempts': [], 'login_lock': asyncio.Lock(), 'probe_lock': asyncio.Lock(), 'last_probe': float('-inf'), 'status': {}}
    app.add_routes([
        web.get('/', redirect_to_admin),
        web.get(ADMIN_PATH + '/', redirect_to_admin),
        web.get(ADMIN_PATH, root),
        web.get(ADMIN_PATH + '/static/{name}', asset),
        web.post(ADMIN_PATH + '/api/login', login),
        web.post(ADMIN_PATH + '/api/logout', logout),
        web.get(ADMIN_PATH + '/api/status', status),
    ])
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--set-password', action='store_true')
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    if args.set_password:
        create_password()
        return
    try:
        auth = load_password()
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit('Credenziali assenti/non valide: eseguire --set-password.') from None
    origin = os.environ.get('BM_DASHBOARD_ORIGIN', f'http://127.0.0.1:{args.port}')
    web.run_app(create_app(auth, origin), host='127.0.0.1', port=args.port, access_log=None)


if __name__ == '__main__':
    main()
