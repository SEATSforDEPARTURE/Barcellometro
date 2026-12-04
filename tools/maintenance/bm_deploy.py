#!/usr/bin/env python3
"""Barcellometro deployment and snapshots. No third-party runtime dependencies."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
from dataclasses import dataclass, field
import fcntl
import hashlib
import http.client
import math
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from urllib.parse import urlsplit, unquote

PREFIX = "Barcellometro-2.0"
UNITS = tuple(f"barcellometro@{x}.service" for x in ("main", "worker1", "worker2"))
DASHBOARD_UNIT = "barcellometro-dashboard.service"
MANAGED_UNITS = (*UNITS, DASHBOARD_UNIT)
SYSTEMD_DIR = Path("/etc/systemd/system")
LEGACY_UNIT = "barcellometro.service"
EXCLUDED = {".git", ".venv", "venv", "ENV", "env", "BM_patches", "BM_snapshots",
            "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules"}
PATCH_ROOTS = {"app", "tests", "scripts", "docs", "settings", "tools", "PATCH_NOTES"}
PATCH_FILES = {".gitignore", ".env.example", "README.md", "requirements.txt", "pytest.ini",
               "deploy.sh", "deploy_patch.sh", "deploy_update.sh", "deploy_update.sh.save",
               "prompt.txt", "validate_embed_standards.py", "pyproject.toml"}
SIDECARS = ("-wal", "-shm", "-journal")
MAX_PATCH = 128 * 1024**2
_capture_code = None


def run(args, cwd=None, capture=False, **kwargs):
    return subprocess.run([str(x) for x in args], cwd=cwd, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None, **kwargs).stdout


def git(root, *args, capture=True):
    return run(["git", *args], root, capture=capture)


def say(message):
    print(message, flush=True)


def section(label):
    say(f"\n== {label} ==")


def timing(label, started):
    say(f"[deploy-timing] {label}: {time.monotonic() - started:.2f}s")


def code_allowed(name):
    p = PurePosixPath(name)
    if any(part in EXCLUDED for part in p.parts):
        return False
    n = p.name.lower()
    if n == ".bm-database-state.json" or n.startswith(".bm-cutover-"):
        return False
    if n == ".env.example" or (n.startswith("example.") and n.endswith(".env")):
        return True
    if n == ".env" or n.startswith(".env.") or n.endswith((".env", ".pem", ".key", ".crt", ".p12", ".pfx", ".sqlite", ".sqlite3", ".db", ".wal", ".shm", ".dump", ".pgdump", ".pgpass", *SIDECARS)):
        return False
    if p.parts[0] == "settings" and n.endswith(".json") and not n.endswith(".example.json"):
        return False
    return True


def patch_path(name):
    p = PurePosixPath(name)
    if (not name or name.startswith("/") or "\\" in name or ":" in name or
            any(x in ("", ".", "..") for x in name.split("/")) or
            not code_allowed(name) or not (p.parts[0] in PATCH_ROOTS or
                 (len(p.parts) == 1 and (name in PATCH_FILES or name.startswith("example.") and name.endswith(".env"))))):
        raise ValueError(f"Percorso patch vietato: {name!r}")
    return p


def load_patch(path, candidate, base):
    """Flat ZIP overlay; optional manifest pins base and declares tracked deletions."""
    with zipfile.ZipFile(path) as z:
        members = z.infolist()
        if len(members) > 5000 or sum(x.file_size for x in members) > MAX_PATCH:
            raise ValueError("Patch troppo grande")
        seen = set()
        files = []
        manifest = {}
        for item in members:
            name = item.filename.rstrip("/")
            mode = item.external_attr >> 16
            if name in seen or stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError(f"Elemento ZIP duplicato o speciale: {name}")
            seen.add(name)
            if item.is_dir():
                patch_path(name)
                continue
            if name == "BM_PATCH.json":
                manifest = json.loads(z.read(item))
                if not isinstance(manifest, dict):
                    raise ValueError("Manifest non valido")
                continue
            p = patch_path(name)
            files.append((item, p, mode))
        if manifest.get("base_commit") not in (None, base):
            raise ValueError("Base patch diversa da HEAD remoto: rigenerare la patch")
        deletes = manifest.get("delete", [])
        if not isinstance(deletes, list) or not all(isinstance(x, str) for x in deletes):
            raise ValueError("delete deve essere una lista di percorsi")
        for name in deletes:
            p = patch_path(name)
            if name in seen or not (candidate / p).is_file() or (candidate / p).is_symlink():
                raise ValueError(f"Cancellazione patch non valida: {name}")
            git(candidate, "ls-files", "--error-unmatch", "--", name)
            (candidate / p).unlink()
        for item, p, mode in files:
            target = candidate / p
            if any(x.is_symlink() for x in (target, *target.parents) if x != candidate.parent):
                raise ValueError(f"Symlink nel percorso patch: {p}")
            target.parent.mkdir(parents=True, exist_ok=True)
            old_exec = target.exists() and bool(target.stat().st_mode & 0o111)
            with z.open(item) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            target.chmod(0o755 if old_exec or mode & 0o111 or p.name in {"deploy.sh", "deploy_patch.sh"} else 0o644)
            git(candidate, "add", "--", p.as_posix())
        if not files and not deletes:
            raise ValueError("Patch vuota")


def setup(root):
    for name in ("BM_patches", "BM_patches/applied", "BM_patches/failed", "BM_snapshots", "BM_snapshots/old_snapshots", "BM_snapshots/deploy_logs"):
        p = root / name
        if p.is_symlink():
            raise ValueError(f"Directory non sicura: {p}")
        p.mkdir(mode=0o700, exist_ok=True)
        p.chmod(0o700)
    exclude = Path(git(root, "rev-parse", "--git-path", "info/exclude").strip())
    if not exclude.is_absolute():
        exclude = root / exclude
    old = exclude.read_text() if exclude.exists() else ""
    missing = [x for x in ("/BM_patches/", "/BM_snapshots/") if x not in old.splitlines()]
    if missing:
        with exclude.open("a") as f:
            f.write("\n" + "\n".join(missing) + "\n")


def check_tree(root, ref="HEAD"):
    entries = git(root, "ls-tree", "-rz", ref).split("\0")
    for entry in filter(None, entries):
        meta, name = entry.split("\t", 1)
        if not code_allowed(name) or not meta.startswith(("100644 ", "100755 ")):
            raise ValueError(f"File Git non ammesso nello snapshot CODE: {name}")


def disk_guard(path, required=0):
    reserve = int(os.environ.get("BM_DISK_RESERVE_MB", "4096")) * 1024**2
    if shutil.disk_usage(path).free < required + reserve:
        raise RuntimeError("Spazio disco insufficiente (inclusa riserva)")


def memory_guard():
    available = int(re.search(r"^MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)[1])
    if available < int(os.environ.get("BM_MIN_RAM_MB", "1024")) * 1024:
        raise RuntimeError("RAM disponibile insufficiente per i test")


def stamp():
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def branch_name(branch):
    return re.sub(r"[^A-Za-z0-9._-]", "-", branch)


def verify_zip(path):
    with zipfile.ZipFile(path) as z:
        bad = z.testzip()
        if bad:
            raise RuntimeError(f"CRC ZIP fallito: {bad}")


def code_snapshot(root, branch, label="code", ref="HEAD"):
    global _capture_code
    check_tree(root, ref)
    disk_guard(root)
    folder = root / "BM_snapshots"
    name = f"{PREFIX}-{branch_name(branch)}-{label}-{stamp()}.zip"
    tmp = folder / ("." + name + ".tmp")
    final = folder / name
    try:
        git(root, "archive", "--format=zip", f"--output={tmp}", ref)
        tmp.chmod(0o600)
        verify_zip(tmp)
        tmp.replace(final)
    finally:
        tmp.unlink(missing_ok=True)
    if label == "code":
        archive = folder / "old_snapshots"
        for p in [*folder.glob(f"{PREFIX}-*-code-*.zip"), *folder.glob(f"{PREFIX}-code-*.zip")]:
            if p != final and p.is_file():
                companion = p.with_suffix('.txt')
                destination = archive / p.name
                n = 0
                while destination.exists() or destination.with_suffix('.txt').exists():
                    n += 1
                    destination = archive / f"{p.stem}_{n}.zip"
                p.rename(destination)
                try:
                    if companion.is_file():
                        companion.rename(destination.with_suffix('.txt'))
                except OSError:
                    destination.rename(p)
                    raise
                say(f"📁 Snapshot precedente archiviata: {destination}")
        prune_code(folder)
        _capture_code = final
    say(f"✅ Snapshot {label.upper()} {'aggiornata' if label == 'code' else 'creata'}: {final}")
    return final


def prune_code(folder):
    # Keep 30 historical CODE/pre-deploy snapshots across branches; no FULL deletion.
    old = folder / "old_snapshots"
    paths = sorted([*old.glob(f"{PREFIX}-*-code-*.zip"), *old.glob(f"{PREFIX}-code-*.zip"), *old.glob(f"{PREFIX}-*-before-*.zip")],
                   key=lambda p: p.stat().st_mtime, reverse=True)
    for p in paths[30:]:
        p.unlink()
        p.with_suffix(".txt").unlink(missing_ok=True)


def env_db(path):
    if not path.exists():
        return None
    if path.is_symlink():
        raise ValueError(f"Configurazione symlink non supportata: {path.name}")
    result = None
    for line in path.read_text().splitlines():
        if re.match(r"^\s*(?:export\s+)?DB_PATH\s*=", line):
            value = line.split("=", 1)[1].strip()
            tokens = shlex.split(value, comments=False)
            if len(tokens) != 1 or any(x in tokens[0] for x in ("$", "~", "\n", "\\")):
                raise ValueError(f"DB_PATH non interpretabile in {path.name}")
            result = tokens[0]
    return result


def db_paths(root):
    default = env_db(root / ".env") or "bot.sqlite"
    paths = set()
    for instance in ("main", "worker1", "worker2"):
        raw = env_db(root / f"{instance}.env") or default
        p = root / raw
        if p.is_symlink() or not p.resolve().is_relative_to(root):
            raise ValueError(f"DB_PATH esterno o symlink per {instance}; backup non automatico")
        p = p.resolve()
        if not p.is_file() or not p.stat().st_size:
            raise ValueError(f"Database configurato mancante o vuoto per {instance}: {p.name}")
        paths.add(p)
    return paths


def sqlite_backup(src, dst):
    """Coherent archival copy only; never used as the live backend."""
    import sqlite3
    deadline = time.monotonic() + 600
    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError("Backup SQLite oltre 600 secondi")
    with contextlib.closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=10)) as source:
        with contextlib.closing(sqlite3.connect(dst)) as target:
            source.backup(target, pages=4096, progress=progress, sleep=0.1)
            target.execute("PRAGMA journal_mode=DELETE")
            if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("Controllo SQLite fallito")


# Production backup deliberately supports only the agreed local cluster and
# dedicated database/role. No arbitrary libpq service/options or remote DSNs.
PG_BIN = Path("/usr/lib/postgresql/14/bin")
PG_ARCHIVE = "_restore/postgresql/barcellometro.dump"


@dataclass(frozen=True)
class PgTarget:
    host: str
    port: int
    database: str
    user: str
    password: str = field(default="", repr=False)


def pg_config_values(path):
    if path.is_symlink():
        raise ValueError(f"Configurazione symlink non supportata: {path.name}")
    if not path.exists():
        return {}
    values = {}
    for line in path.read_text().splitlines():
        match = re.match(r"^\s*(?:export\s+)?(BM_DB_BACKEND|BM_POSTGRES_DSN)\s*=\s*(.*)$", line)
        if not match:
            continue
        key, raw = match.groups()
        try:
            tokens = shlex.split(raw, comments=True)
        except ValueError:
            raise ValueError(f"{key} non interpretabile in {path.name}") from None
        if not tokens and key == "BM_POSTGRES_DSN":
            tokens = [""]  # an inactive optional DSN is allowed in SQLite mode
        if len(tokens) != 1 or key in values or any(c in tokens[0] for c in ("$", "\n", "\r", "\x00")):
            raise ValueError(f"{key} non interpretabile in {path.name}")
        values[key] = tokens[0]
    return values


def production_pg_target(dsn):
    try:
        if any(ord(c) < 33 or ord(c) == 127 for c in dsn):
            raise ValueError
        parsed = urlsplit(dsn)
        raw_password = parsed.password or ""
        if not re.fullmatch(r"(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+", raw_password):
            raise ValueError
        password = unquote(raw_password, errors="strict")
        if (parsed.scheme not in {"postgresql", "postgres"} or parsed.hostname != "127.0.0.1"
                or parsed.port != 5432 or parsed.path != "/barcellometro"
                or parsed.username != "barcellometro_app" or parsed.query or parsed.fragment
                or not password or any(ord(c) < 32 or ord(c) == 127 for c in password)):
            raise ValueError
    except (ValueError, UnicodeError, TypeError):
        raise ValueError("BM_POSTGRES_DSN: richiesto URI locale 127.0.0.1:5432/barcellometro con ruolo barcellometro_app e password percent-encoded; nessuna opzione") from None
    return PgTarget("127.0.0.1", 5432, "barcellometro", "barcellometro_app", password)


def postgres_backup_target(root, *, legacy_recovery=False):
    """Resolve the production PostgreSQL target; legacy recovery is explicit only."""
    default_backend = "sqlite" if legacy_recovery else "postgresql"
    default = pg_config_values(root / ".env")
    configs = [dict(default, **pg_config_values(root / f"{name}.env"))
               for name in ("main", "worker1", "worker2")]
    # The systemd instance files override .env. Do not silently use the deploy
    # shell's credentials, nor accept three diverging database destinations.
    for config in configs:
        for key in ("BM_DB_BACKEND", "BM_POSTGRES_DSN"):
            if key in os.environ and os.environ[key] != config.get(key, default_backend if key == "BM_DB_BACKEND" else ""):
                raise ValueError(f"{key}: ambiente deploy diverso dai file delle istanze")
    modes = {c.get("BM_DB_BACKEND", default_backend).strip().lower() for c in configs}
    if legacy_recovery and modes == {"sqlite"}:
        if any(c.get("BM_POSTGRES_DSN", "").strip() for c in configs):
            raise ValueError("Configurazione legacy con DSN PostgreSQL: recupero bloccato")
        return None
    if modes != {"postgresql"}:
        raise ValueError("Backend database misti o sconosciuti: backup bloccato")
    targets = [production_pg_target(c.get("BM_POSTGRES_DSN", "")) for c in configs]
    if any(t != targets[0] for t in targets[1:]):
        raise ValueError("Connessioni PostgreSQL diverse tra le istanze: backup bloccato")
    return targets[0]


def check_cutover_for_deploy(root):
    """Do not deploy or snapshot over a partially switched production DB."""
    state_path = root / ".bm-database-state.json"
    if state_path.is_symlink():
        raise RuntimeError("Stato cutover non valido")
    if not state_path.exists():
        raise RuntimeError("PostgreSQL senza ricevuta cutover: deploy bloccato")
    info = state_path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 8192:
        raise RuntimeError("Stato cutover non valido")
    state = json.loads(state_path.read_text())
    if (not isinstance(state, dict) or state.get("version") != 1
            or not re.fullmatch(r"[0-9a-f]{32}", str(state.get("id", "")))
            or state.get("phase") != "postgresql"):
        raise RuntimeError("Cutover database non concluso: deploy/snapshot bloccato")
    postgres_backup_target(root)
    for name in ("main", "worker1", "worker2"):
        dsn = pg_config_values(root / f"{name}.env").get("BM_POSTGRES_DSN", "")
        if hashlib.sha256(dsn.encode()).hexdigest() != state.get("dsn_sha256"):
            raise RuntimeError("Configurazioni database diverse dalla ricevuta cutover")


@contextlib.contextmanager
def pg_tool_environment(target, directory):
    # libpq inherits many PG* variables (including service files). Supply a
    # minimal connection configuration; credentials never appear in argv/logs.
    with tempfile.TemporaryDirectory(prefix=".pg-auth-", dir=directory) as tmp:
        password_file = Path(tmp) / "pgpass"
        escape = lambda value: str(value).replace("\\", "\\\\").replace(":", "\\:")
        with password_file.open("x", encoding="utf-8") as f:
            password_file.chmod(0o600)
            if target.password:
                f.write(":".join(escape(v) for v in (target.host, target.port, target.database, target.user, target.password)) + "\n")
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
        env.update(HOME=tmp, PGHOST=target.host, PGPORT=str(target.port),
                   PGDATABASE=target.database, PGUSER=target.user, PGPASSFILE=str(password_file),
                   PGCONNECT_TIMEOUT="10", PGSSLMODE="disable", PGAPPNAME="barcellometro-backup")
        yield env


def pg_tool(bin_dir, command, args, env, timeout):
    binary = bin_dir / command
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise RuntimeError(f"Utility PostgreSQL mancante: {command}")
    try:
        result = subprocess.run([str(binary), *map(str, args)], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError(f"{command}: esecuzione non riuscita") from None
    if result.returncode:
        # Raw diagnostic output can contain credentials or private row data.
        raise RuntimeError(f"{command}: exit {result.returncode} (diagnostica privata omessa)")
    return result.stdout


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024**2), b""):
            digest.update(chunk)
    return digest.hexdigest()


def postgres_dump(target, destination, *, bin_dir=PG_BIN):
    """Consistent custom-format dump; retain no partial file on failure."""
    with pg_tool_environment(target, destination.parent) as env:
        size = pg_tool(bin_dir, "psql", ["-X", "--no-password", "-At", "-v", "ON_ERROR_STOP=1", "-c",
             "SELECT current_database() || '|' || current_user || '|' || pg_database_size(current_database())"], env, 30).strip().split("|")
        if len(size) != 3 or size[:2] != [target.database, target.user] or not size[2].isdigit():
            raise RuntimeError("Identità database PostgreSQL non verificata")
        disk_guard(destination.parent, 2 * int(size[2]) + 128*1024**2)
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            pg_tool(bin_dir, "pg_dump", ["--no-password", "--format=custom", "--file", destination], env, 1800)
            if destination.stat().st_size == 0:
                raise RuntimeError("Dump PostgreSQL vuoto")
            toc = pg_tool(bin_dir, "pg_restore", ["--list", destination], env, 60)
            if "TABLE DATA" not in toc:
                raise RuntimeError("Archivio PostgreSQL privo di dati tabellari")
            return {"database": target.database, "format": "pg_dump_custom", "archive": PG_ARCHIVE,
                    "bytes": destination.stat().st_size, "sha256": file_sha256(destination)}
        except BaseException:
            destination.unlink(missing_ok=True)
            raise


def dashboard_systemd_files():
    """Only the installed dashboard unit and its unit-specific drop-ins."""
    unit = SYSTEMD_DIR / DASHBOARD_UNIT
    if not unit.is_file():
        return {}
    dropins = SYSTEMD_DIR / (DASHBOARD_UNIT + ".d")
    if dropins.is_symlink():
        raise RuntimeError("Directory drop-in dashboard non archiviabile")
    paths = [unit, *sorted(dropins.glob("*.conf"))]
    result = {}
    for path in paths:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise RuntimeError("Configurazione systemd dashboard non archiviabile")
        result["_restore/systemd/" + path.relative_to(SYSTEMD_DIR).as_posix()] = path.read_bytes()
    return result


def reusable_full(final, target, dashboard_files=None):
    if not final.is_file() or final.is_symlink():
        return False
    max_age = 86400
    if not 0 <= time.time() - final.stat().st_mtime < max_age:
        return False
    try:
        with zipfile.ZipFile(final) as z:
            manifest = json.loads(z.read("_restore/manifest.json"))
            pg = manifest.get("postgresql", {})
            return (manifest.get("database_backend") == "postgresql" and pg.get("database") == target.database
                    and pg.get("format") == "pg_dump_custom" and pg.get("archive") == PG_ARCHIVE
                    and z.getinfo(PG_ARCHIVE).file_size == pg.get("bytes") > 0
                    and bool(re.fullmatch(r"[0-9a-f]{64}", pg.get("sha256", "")))
                    and all(z.read(name) == data for name, data in (dashboard_files or {}).items())
                    and (dashboard_files is None or {name for name in z.namelist()
                        if name == "_restore/systemd/" + DASHBOARD_UNIT
                        or name.startswith("_restore/systemd/" + DASHBOARD_UNIT + ".d/")} == set(dashboard_files)))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, zipfile.BadZipFile):
        return False


def full_snapshot(root, branch, force=False):
    folder = root / "BM_snapshots"
    final = folder / f"{PREFIX}-{branch_name(branch)}-full.zip"
    target = postgres_backup_target(root)
    dashboard_files = dashboard_systemd_files()
    if not force and reusable_full(final, target, dashboard_files):
        say(f"✅ Snapshot FULL già recente: {final}")
        return final
    dbs = set()  # historical archives only, not a configured database backend
    files = []
    for dirpath, dirs, names in os.walk(root):
        here = Path(dirpath)
        dirs[:] = [d for d in dirs if d not in EXCLUDED]
        if any((here / d).is_symlink() for d in dirs):
            raise ValueError("Symlink directory nel backup FULL: verifica manuale richiesta")
        for name in names:
            p = here / name
            if name.endswith((".pyc", ".pyo")):
                continue
            if p.is_symlink() or not p.is_file():
                raise ValueError(f"File speciale nel backup FULL: {p.relative_to(root)}")
            if any(p == Path(str(db) + ext) for db in dbs for ext in SIDECARS):
                continue
            if name.endswith(SIDECARS):
                files.append(p)
                continue
            # Include additional nonempty SQLite databases with native backup too.
            with p.open("rb") as f:
                is_db = f.read(16) == b"SQLite format 3\x00"
            if is_db:
                dbs.add(p)
            files.append(p)
    # Remove sidecars discovered after their database; unknown sidecars fail safely.
    files = [p for p in files if not any(p == Path(str(db) + ext) for db in dbs for ext in SIDECARS)]
    if any(p.name.endswith(SIDECARS) for p in files):
        raise ValueError("Sidecar database non riconosciuto: verifica manuale richiesta")
    disk_guard(folder, sum(p.stat().st_size for p in files) + sum(p.stat().st_size for p in dbs) + 128*1024**2)
    fd, filename = tempfile.mkstemp(prefix=".full-", suffix=".tmp", dir=folder)
    os.close(fd)
    tmp = Path(filename)
    try:
        with tempfile.TemporaryDirectory(prefix=".full-", dir=folder) as temp:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as z:
                tmp.chmod(0o600)
                for i, p in enumerate(sorted(set(files) | dbs)):
                    rel = p.relative_to(root).as_posix()
                    if p in dbs:
                        copy = Path(temp) / f"{i}.sqlite"
                        sqlite_backup(p, copy)
                        z.write(copy, rel)
                        copy.unlink()
                    else:
                        z.write(p, rel)
                say("📦 Backup PostgreSQL: barcellometro (custom format)")
                dump = Path(temp) / "barcellometro.dump"
                pg_manifest = postgres_dump(target, dump)
                z.write(dump, PG_ARCHIVE, compress_type=zipfile.ZIP_STORED)
                dump.unlink()
                for unit in ("barcellometro@.service", LEGACY_UNIT):
                    unit_path = SYSTEMD_DIR / unit
                    if unit_path.is_file():
                        z.write(unit_path, f"_restore/systemd/{unit}")
                for name, data in dashboard_files.items():
                    z.writestr(name, data)
                if (root / ".venv/bin/python").is_file():
                    freeze = run([root / ".venv/bin/python", "-m", "pip", "freeze", "--local"], root, capture=True, timeout=60)
                    z.writestr("_restore/pip-freeze.txt", freeze)
                z.writestr("_restore/manifest.json", json.dumps({"commit": git(root, "rev-parse", "HEAD").strip(),
                    "branch": branch, "created": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "databases": sorted(str(p.relative_to(root)) for p in dbs), "excluded_dirs": sorted(EXCLUDED),
                    "database_backend": "postgresql", "postgresql": pg_manifest}, indent=2))
        verify_zip(tmp)
        tmp.replace(final)
    finally:
        tmp.unlink(missing_ok=True)
    say(f"✅ Snapshot FULL privata: {final}")
    return final


def active(unit):
    state = run(["systemctl", "show", "--property=ActiveState", "--value", unit], capture=True).strip()
    if state not in {"active", "reloading", "activating", "deactivating", "refreshing", "inactive", "failed", "maintenance"}:
        raise RuntimeError(f"Stato systemd non riconosciuto per {unit}")
    return state not in {"inactive", "failed"}


def healthy(unit):
    return run(["systemctl", "show", "--property=ActiveState", "--value", unit], capture=True).strip() == "active"


def service(action, units):
    if action not in {"stop", "start"} or any(unit not in MANAGED_UNITS for unit in units):
        raise ValueError("Azione/unità systemd non autorizzata")
    bots = tuple(unit for unit in units if unit != DASHBOARD_UNIT)
    dashboard = DASHBOARD_UNIT in units
    # Keep existing exact sudoers rules for the bot group. No shell or wildcard.
    if action == "stop" and dashboard:
        run(["sudo", "-n", "--", "/usr/bin/systemctl", action, DASHBOARD_UNIT])
    if action == "start" and dashboard:
        # The independent panel must still be started if a bot unit fails.
        try:
            if bots:
                run(["sudo", "-n", "--", "/usr/bin/systemctl", action, *bots])
        finally:
            run(["sudo", "-n", "--", "/usr/bin/systemctl", action, DASHBOARD_UNIT])
    elif bots:
        run(["sudo", "-n", "--", "/usr/bin/systemctl", action, *bots])


def dashboard_http_healthy():
    """Direct local HTTP, no proxy, redirects, credentials or public requests."""
    conn = None
    try:
        # The installed unit uses the default port and BM_DASHBOARD_ORIGIN in
        # its systemd override (the documented HTTPS setup).
        values = shlex.split(run(["systemctl", "show", "--property=Environment", "--value",
                                  DASHBOARD_UNIT], capture=True, timeout=5))
        origin = next((v.split("=", 1)[1] for v in reversed(values)
                       if v.startswith("BM_DASHBOARD_ORIGIN=")), "http://127.0.0.1:8765")
        parsed = urlsplit(origin)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                or parsed.password or parsed.path or parsed.query or parsed.fragment):
            return False
        conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=5)
        for path, expected in (("/admin", 200), ("/admin/api/status", 401)):
            conn.request("GET", path, headers={"Host": parsed.netloc})
            response = conn.getresponse()
            if response.status != expected:
                return False
            body = response.read(65537)
            if len(body) > 65536 or (path == "/admin" and b"Accedi al pannello" not in body):
                return False
        return True
    except (OSError, ValueError, subprocess.SubprocessError, http.client.HTTPException):
        return False
    finally:
        if conn is not None:
            conn.close()



def follow_journal(units):
    if DASHBOARD_UNIT in units:
        say("Dashboard: log con journalctl -u barcellometro-dashboard.service (se autorizzato)")
        # Preserve the exact existing journal permissions for bot units.
        units = tuple(unit for unit in units if unit != DASHBOARD_UNIT)
        if not units:
            return
    result = subprocess.run(["sudo", "-n", "--", "/usr/bin/journalctl",
                             *[x for u in units for x in ("-u", u)],
                             "--lines=20", "--follow"], check=False)
    if result.returncode:
        say("⚠️ Follow journal terminato: verificare accesso NOPASSWD a journalctl")


def test_memory():
    info = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        key, _, value = line.partition(':')
        if key in {'MemAvailable', 'SwapTotal', 'SwapFree'}:
            info[key] = int(value.split()[0]) // 1024
    return info


def worker_rss(pids):
    """Sum RSS of process groups, including child processes (Linux)."""
    totals = dict.fromkeys(pids, 0)
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
            group = int(fields[2])
            if group in totals:
                totals[group] += max(0, int(fields[21])) * os.sysconf('SC_PAGE_SIZE')
        except (OSError, ValueError, IndexError):
            continue
    return {pid: (size + 1024**2 - 1) // 1024**2 for pid, size in totals.items()}


def test_options():
    def number(name, default, minimum=1):
        value = int(os.environ.get(name, default))
        if value < minimum:
            raise ValueError(f'{name} deve essere >= {minimum}')
        return value
    return {
        'workers': min(4, number('TEST_BATCH_MAX_WORKERS', 2)),
        'start': number('TEST_MIN_AVAILABLE_MEMORY_MB', 3072),
        'floor': number('TEST_BATCH_MIN_AVAILABLE_MEMORY_MB', 1536),
        'reserve': number('TEST_BATCH_PARALLEL_RESERVE_MB', 1000, 0),
        'rss': number('TEST_BATCH_MAX_RSS_MB', 4096),
        'swap': min(100, number('TEST_BATCH_MAX_SWAP_PERCENT', 90)),
        'timeout': number('BM_TEST_TIMEOUT_SEC', os.environ.get('TEST_BATCH_TIMEOUT_SECONDS', 1800)),
        'max_files': number('TEST_BATCH_MAX_FILES', 100),
    }


def stop_worker(process):
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def read_batch_manifest(candidate):
    try:
        data = json.loads((candidate / 'tools/maintenance/bm_batch_safe.json').read_text())
        if data['schema'] in (1, 2) and hashlib.sha256((candidate / 'tests/conftest.py').read_bytes()).hexdigest() == data['conftest_sha256']:
            return data
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {}


def eligible_families(candidate, tests, opts, data=None):
    """Fixed, ordered families: never mix incompatible test doubles.

    Any changed member/helper invalidates the whole family. The reference
    pass count is an extra guard against collection loss or accidental skips.
    """
    data = read_batch_manifest(candidate) if data is None else data
    if data.get('schema') != 2 or not isinstance(data.get('families'), list):
        return []
    remaining = set(tests) - {'tests/test_bm_deploy.py'}
    result = []
    for family in data['families']:
        try:
            members = family['members']
            names = [entry['file'] for entry in members]
            if not (2 <= len(names) <= opts['max_files'] and len(set(names)) == len(names) and set(names) <= remaining):
                continue
            if not all(type(entry['passed']) is int and entry['passed'] > 0 and
                       hashlib.sha256((candidate / entry['file']).read_bytes()).hexdigest() == entry['sha256']
                       for entry in members):
                continue
            if not all(hashlib.sha256((candidate / name).read_bytes()).hexdigest() == digest
                       for name, digest in family['helpers'].items()):
                continue
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
        remaining.difference_update(names)
        result.append((names, {entry['file']: entry['passed'] for entry in members}))
    return result


def plan_batches(candidate, tests, history, opts):
    """Balance the original compatible pool; keep additional families separate.

    New/edited tests (or a changed conftest) fall back to per-file isolation.
    Fixed families retain their declared collection/execution order.
    """
    data = read_batch_manifest(candidate)
    safe = data.get('files', {})
    if not isinstance(safe, dict):
        safe = {}
    families = eligible_families(candidate, tests, opts, data)
    grouped = {name for group, _ in families for name in group}
    # Never regroup an invalidated family in the general pool.
    reserved = set()
    if data.get('schema') == 2 and isinstance(data.get('families'), list):
        for family in data['families']:
            try:
                reserved.update(entry['file'] for entry in family['members'])
            except (TypeError, KeyError, AttributeError):
                pass
    def weight(name):
        return max(0.01, history.get(name, 0.5))
    compatible, single = [], []
    for name in sorted(tests, key=lambda x: (-weight(x), x)):
        if name in grouped:
            continue
        if name != 'tests/test_bm_deploy.py' and name not in reserved and safe.get(name) == hashlib.sha256((candidate / name).read_bytes()).hexdigest():
            compatible.append(name)
        else:
            single.append([name])
    groups = [group for group, _ in families]
    if compatible:
        count = min(len(compatible), max(math.ceil(len(compatible) / opts['max_files']), opts['workers']))
        bins = [[] for _ in range(count)]
        weights = [0.0] * count
        for name in compatible:
            i = min((i for i in range(count) if len(bins[i]) < opts['max_files']), key=lambda i: (weights[i], i))
            bins[i].append(name)
            weights[i] += weight(name)
        groups.extend(group for group in bins if group)
    return sorted(single + groups, key=lambda group: (-sum(weight(n) for n in group), group[0]))


def wait_for_test_memory(opts):
    """Allow a short settling period after stopping services, never lower the gate."""
    required = max(opts['start'], opts['floor'])
    for attempt in range(16):  # initial sample + 15 x 2 seconds
        available = test_memory()['MemAvailable']
        if available >= required:
            say(f"[memory-preflight] RAM disponibile: {available} MiB; richiesta: {required} MiB")
            return
        if attempt == 0:
            say(f"[memory-preflight] RAM disponibile: {available} MiB; richiesta: {required} MiB; attesa fino a 30s")
        if attempt < 15:
            time.sleep(2)
    raise RuntimeError(f'RAM disponibile insufficiente prima della suite: {available} MiB disponibili, {required} MiB richiesti (dopo 30s)')


def check_suite_memory(info, opts):
    available = info['MemAvailable']
    swap_total = info.get('SwapTotal', 0)
    swap_used = swap_total - info.get('SwapFree', 0)
    if available < opts['floor'] or (swap_total >= 256 and
            swap_used * 100 >= swap_total * opts['swap']):
        raise RuntimeError(f"Guardia RAM/swap: suite interrotta prima del deploy "
                           f"(RAM {available} MiB, minimo {opts['floor']} MiB; "
                           f"swap {swap_used}/{swap_total} MiB)")
    return available


def wait_for_worker_memory(opts, available):
    """Only called with no active workers, above the emergency floor."""
    required = max(opts['start'], opts['floor'])
    say(f"[batch-runner] RAM disponibile: {available} MiB; richiesta: {required} MiB; "
        "nessun worker attivo, attesa fino a 30s")
    for _ in range(15):
        time.sleep(2)
        available = check_suite_memory(test_memory(), opts)
        if available >= required:
            say(f"[batch-runner] RAM recuperata: {available} MiB; ripresa suite")
            return available
    raise RuntimeError(f'RAM insufficiente per avviare il prossimo worker: '
                       f'{available} MiB disponibili, {required} MiB richiesti (dopo 30s)')


def test_candidate(root, candidate, temporary):
    memory_guard()
    opts = test_options()
    wait_for_test_memory(opts)
    python = root / '.venv/bin/python'
    if not python.is_file():
        raise RuntimeError('Ambiente virtuale Python mancante')
    tests = sorted(p.relative_to(candidate).as_posix() for p in (candidate / 'tests').rglob('test_*.py'))
    if not tests:
        raise RuntimeError('Suite test assente')
    report = root / 'BM_snapshots/pytest-batches-last-success.json'
    history = {}
    try:
        data = json.loads(report.read_text())
        history = {r['file']: float(r['seconds']) for r in data['results'] if r['status'] == 'OK'}
    except (OSError, ValueError, TypeError, KeyError):
        pass
    # Longest known files first; unknown files still run exactly once.
    batches = plan_batches(candidate, tests, history, opts)
    pending = list(enumerate(batches, 1))
    expected_by_group = {tuple(group): counts for group, counts in eligible_families(candidate, tests, opts)}
    runner = """import json, os, sys
from pathlib import Path
from collections import defaultdict
def guard(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.sendto'):
        raise PermissionError('Rete non consentita nei test deploy')
sys.addaudithook(guard)
import pytest
class Coverage:
    def __init__(self):
        self.collected = defaultdict(set)
        self.completed = defaultdict(set)
        self.seconds = defaultdict(float)
        self.passed = defaultdict(set)
    def pytest_collection_finish(self, session):
        for item in session.items:
            self.collected[item.nodeid.split('::', 1)[0]].add(item.nodeid)
    def pytest_runtest_logreport(self, report):
        name = report.nodeid.split('::', 1)[0]
        self.seconds[name] += report.duration
        if report.when == 'call' and report.passed and not hasattr(report, 'wasxfail'):
            self.passed[name].add(report.nodeid)
        if report.when == 'teardown':
            self.completed[name].add(report.nodeid)
coverage = Coverage()
code = pytest.main(sys.argv[1:], plugins=[coverage])
Path(os.environ['BM_PYTEST_COVERAGE_PATH']).write_text(json.dumps({
    name: {'collected': len(nodes), 'completed': len(nodes & coverage.completed[name]), 'seconds': coverage.seconds[name], 'passed': len(nodes & coverage.passed[name])}
    for name, nodes in coverage.collected.items()}))
raise SystemExit(code)
"""
    active_jobs = {}
    results = []
    peak = 0
    suite_start = time.monotonic()
    section("🧪 TEST")
    say(f"[batch-runner] {len(tests)} files, {len(batches)} batches (max {opts['workers']} workers; max {opts['max_files']} files/batch; RAM minima {opts['floor']} MiB)")
    if expected_by_group:
        say(f"[batch-runner] FAMILY COVERAGE: {len(expected_by_group)} gruppi, {sum(len(group) for group in expected_by_group)} file con conteggio di riferimento")
    try:
        while pending or active_jobs:
            available = check_suite_memory(test_memory(), opts)
            rss = worker_rss([j['process'].pid for j in active_jobs.values()]) if active_jobs else {}
            for slot, job in list(active_jobs.items()):
                p = job['process']
                elapsed = time.monotonic() - job['started']
                job['peak_rss'] = max(job['peak_rss'], rss.get(p.pid, 0))
                code = p.poll()
                if job['peak_rss'] > opts['rss']:
                    status = f"RSS oltre {opts['rss']} MiB"
                elif code is not None:
                    status = 'OK' if code == 0 else f'exit {code}'
                elif elapsed >= opts['timeout']:
                    status = 'timeout'
                else:
                    continue
                stop_worker(p)
                job['log'].close()
                group = job['files']
                coverage = {}
                if status == 'OK':
                    try:
                        coverage = json.loads(job['coverage_path'].read_text())
                        if not all(coverage[name]['collected'] > 0 and coverage[name]['completed'] == coverage[name]['collected'] for name in group):
                            status = 'copertura pytest incompleta'
                        expected = expected_by_group.get(tuple(group), {})
                        if status == 'OK' and any(coverage[name]['collected'] != count or coverage[name]['passed'] != count for name, count in expected.items()):
                            status = 'conteggio pytest diverso dal riferimento isolato'
                            say(f'[batch-runner] COVERAGE MISMATCH: expected={expected!r}, actual={coverage!r}')
                    except (OSError, ValueError, TypeError, KeyError):
                        status = 'copertura pytest incompleta'
                outcome = 'PASS' if status == 'OK' else 'FAIL'
                say(f"[batch-runner] {outcome} {job['index']}/{len(batches)} in {elapsed:.1f}s (worker {slot}, peak pytest RSS {job['peak_rss']} MiB) | TEST {job['index']}/{len(batches)}: {', '.join(Path(name).name for name in group)}")
                output = job['log_path'].read_text(errors='replace').rstrip()
                if status != 'OK':
                    say(output)
                else:
                    # OM-style compact success lines; retain pytest counts and
                    # warning totals rather than printing every progress bar.
                    plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
                    summary = next((line.strip() for line in reversed(plain.splitlines())
                                    if re.search(r"\b\d+ (?:passed|skipped|xfailed|xpassed)\b", line)
                                    and " in " in line), "")
                    if summary:
                        say(f"[batch-runner] {summary}")
                # Measured test phases plus an apportioned share of interpreter/collection overhead.
                # A failed batch is never a passing file, even if some individual cases passed.
                weights = [max(0.01, history.get(name, 0.5)) for name in group]
                measured = [float(coverage[name]['seconds']) if status == 'OK' else 0.0 for name in group]
                overhead = max(0.0, elapsed - sum(measured))
                for name, weight, duration in zip(group, weights, measured):
                    results.append({'file': name, 'status': status, 'seconds': round(duration + overhead * weight / sum(weights), 3),
                                    'test_seconds': round(duration, 3), 'peak_rss_mb': job['peak_rss'],
                                    'batch': job['index'], 'batch_size': len(group)})
                shutil.rmtree(job['directory'])
                del active_jobs[slot]
                if status.startswith('RSS oltre'):
                    raise RuntimeError('Guardia RSS worker: deploy bloccato')
            # Admission is deliberately conservative; never start a fifth worker.
            while pending and len(active_jobs) < opts['workers']:
                # Infrastructure tests launch their own subprocesses; do not overlap
                # them with the rest of the suite.
                exclusive = pending[0][1] == ['tests/test_bm_deploy.py']
                if active_jobs and (exclusive or any(j['files'] == ['tests/test_bm_deploy.py'] for j in active_jobs.values())):
                    break
                available = check_suite_memory(test_memory(), opts)
                required = max(opts['start'], opts['floor']) if not active_jobs else max(opts['start'], opts['floor'] + opts['reserve'] * len(active_jobs))
                if available < required:
                    if active_jobs:
                        break
                    available = wait_for_worker_memory(opts, available)
                slot = next(i for i in range(1, opts['workers'] + 1) if i not in active_jobs)
                index, group = pending.pop(0)
                directory = temporary / f'worker-{slot}-batch-{index}'
                directory.mkdir()
                test_root = directory / 'project'
                shutil.copytree(candidate, test_root, ignore=shutil.ignore_patterns('.git'))
                home = directory / 'home'
                home.mkdir()
                tmp = home / 'tmp'
                tmp.mkdir()
                env = {'PATH': f'{python.parent}:/usr/bin:/bin', 'HOME': str(home), 'TMPDIR': str(tmp),
                       'LANG': 'C.UTF-8', 'TERM': 'xterm-256color', 'PYTHONPATH': str(test_root),
                       'PYTHONNOUSERSITE': '1', 'PYTHONDONTWRITEBYTECODE': '1',
                       'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1', 'OMP_NUM_THREADS': '1',
                       'BM_PYTEST_COVERAGE_PATH': str(directory / 'coverage.json'), 'MKL_NUM_THREADS': '1',
                       'OPENBLAS_NUM_THREADS': '1'}
                log_path = directory / 'pytest.log'
                log = log_path.open('wb')
                try:
                    p = subprocess.Popen([str(python), '-c', runner, '--color=yes', '-q', *group],
                                         cwd=test_root, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                except BaseException:
                    log.close()
                    raise
                active_jobs[slot] = {'process': p, 'files': group, 'index': index, 'started': time.monotonic(),
                                     'peak_rss': 0, 'directory': directory, 'log': log, 'log_path': log_path,
                                     'coverage_path': directory / 'coverage.json'}
                peak = max(peak, len(active_jobs))
                say(f"[batch-runner] START {index}/{len(batches)} ({len(group)} file, {'EXCLUSIVE' if exclusive else 'parallel'}, workers={len(active_jobs)}, available={available} MiB) | worker {slot}: {', '.join(group)}")
                if exclusive:
                    break
            if active_jobs:
                time.sleep(0.15)
    finally:
        for job in active_jobs.values():
            stop_worker(job['process'])
            job['log'].close()
    failures = [r for r in results if r['status'] != 'OK']
    say(f'== RIEPILOGO TEST: {len(results) - len(failures)}/{len(tests)} file OK, {len(failures)} file falliti ==')
    say(f'Worker simultanei: {peak}/{opts["workers"]} | durata suite: {time.monotonic()-suite_start:.2f}s')
    if any(r['batch_size'] > 1 for r in failures):
        say('Nota: i file di un batch fallito non sono certificati individualmente; consultare il dettaglio pytest.')
    for result in failures:
        say(f'FAIL: {result["file"]} ({result["status"]})')
    if failures or len(results) != len(tests):
        raise RuntimeError(f'Suite fallita: {len(failures)} file su {len(tests)}; deploy bloccato')
    say(f"[batch-runner] ALL {len(batches)} batches passed ({len(tests)} files)")
    say("✅ TEST PASSATI")
    timing("pytest-complete", suite_start)
    report.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=report.parent, delete=False) as stream:
        tmp_report = Path(stream.name)
        json.dump({'workers': opts['workers'], 'peak_workers': peak, 'batches': len(batches), 'results': results}, stream, indent=2)
    tmp_report.replace(report)


def pick_patch(root, explicit):
    directory = root / "BM_patches"
    if explicit:
        if Path(explicit).name != explicit or not explicit.endswith(".zip"):
            raise ValueError("Specificare solo il nome ZIP in BM_patches")
        p = directory / explicit
        if not p.is_file() or p.is_symlink():
            raise ValueError("Patch non trovata o symlink")
        return p
    paths = sorted(directory.glob("*.zip"))
    if len(paths) > 1:
        raise ValueError("Più patch presenti: specificarne una con --patch NOME.zip")
    if paths and (paths[0].is_symlink() or not paths[0].is_file()):
        raise ValueError("Patch non regolare")
    return paths[0] if paths else None


def archive_patch(root, patch, *, published):
    """Move only the selected ZIP, under the supervisor's deploy lock."""
    folder = root / "BM_patches" / ("applied" if published else "failed")
    if folder.is_symlink() or not folder.is_dir():
        raise RuntimeError(f"Directory archivio patch non sicura: {folder}")
    if patch.parent != root / "BM_patches" or patch.is_symlink() or not patch.is_file():
        raise RuntimeError(f"Patch selezionata non più disponibile o non regolare: {patch}")
    destination = folder / patch.name
    if destination.exists() or destination.is_symlink():
        prefix = stamp()
        destination = folder / f"{prefix}-{patch.name}"
        n = 1
        while destination.exists() or destination.is_symlink():
            destination = folder / f"{prefix}-{n}-{patch.name}"
            n += 1
    patch.rename(destination)
    say(f"{'📦 Patch applicata' if published else '📁 Patch fallita archiviata'}: {destination}")
    return destination


def run_postgres_gate(root, candidate, temporary):
    # Always require the same verified production PostgreSQL target. The test
    # subprocess receives no production credentials and creates its own cluster.
    postgres_backup_target(root)
    section("🧪 POSTGRESQL INTEGRATION / BACKUP RESTORE")
    pg_started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="pg-gate-", dir=temporary) as home:
        env = {"PATH": f"{root / '.venv/bin'}:/usr/bin:/bin", "HOME": home,
               "LANG": "C.UTF-8", "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        run([root / ".venv/bin/python", "-m", "tools.maintenance.bm_postgres_smoke"], candidate, env=env)
    timing("postgresql-integration-complete", pg_started)


def complete_candidate(root, branch, candidate, temporary, patch, old, remote, checkpoint):
    """Protocol v1 continuation: only candidate testing/publication, never reacquire lock."""
    section("🧹 PREPARAZIONE MEMORIA TEST")
    memory_guard()
    if any(active(u) for u in MANAGED_UNITS) or active(LEGACY_UNIT):
        raise RuntimeError("Un servizio Barcellometro è ripartito prima dei test")
    tested_tree = git(candidate, "write-tree").strip()
    test_candidate(root, candidate, temporary)
    run_postgres_gate(root, candidate, temporary)
    git(candidate, "diff", "--quiet")
    if git(candidate, "write-tree").strip() != tested_tree:
        raise RuntimeError("Indice candidato cambiato durante i test")
    if git(candidate, "status", "--porcelain").strip():
        git(candidate, "commit", "-m", f"BM deploy: {patch.name if patch else 'update'}", capture=False)
    new = git(candidate, "rev-parse", "HEAD").strip()
    checkpoint(new=new)
    if git(root, "status", "--porcelain").strip() or git(root, "rev-parse", "HEAD").strip() != old:
        raise RuntimeError("Repository operativo cambiato durante i test")
    if any(active(u) for u in MANAGED_UNITS) or active(LEGACY_UNIT):
        raise RuntimeError("Un servizio Barcellometro è ripartito durante i test")
    section("🗜️ PROJECT SNAPSHOT ZIP")
    snapshot_started = time.monotonic()
    before = code_snapshot(root, branch, "before")
    before.rename(root / "BM_snapshots/old_snapshots" / before.name)
    full_snapshot(root, branch)
    section("📥 AGGIORNAMENTO REPOSITORY")
    git(root, "merge", "--ff-only", "--no-overwrite-ignore", new, capture=False)
    say("✅ REPOSITORY AGGIORNATO")
    section("🗜️ PROJECT SNAPSHOT CODE")
    code = code_snapshot(root, branch)
    checkpoint(code=str(code))
    timing("snapshot-and-update", snapshot_started)
    if new != remote:
        section("📤 GIT PUSH")
        git(root, "push", "origin", f"{new}:refs/heads/{branch}", capture=False)
    checkpoint(published=True)


SELF_REEXEC_PROTOCOL = 1


def pipeline_changed(root, candidate):
    """Compare against the code actually launched, including a manual bootstrap."""
    running = Path(__file__).resolve().parents[2]
    entrypoints = ("deploy.sh", "tools/maintenance/bm_deploy.py")
    # Minimal synthetic repositories used by the deploy unit tests have no entrypoint.
    if not any((base / name).exists() for base in (root, candidate) for name in entrypoints):
        return []
    for name in entrypoints:
        if not (candidate / name).is_file() or (candidate / name).is_symlink():
            raise RuntimeError(f"Pipeline candidata incompleta: {name}")
    paths = set(entrypoints)
    for base in (running, candidate):
        paths.update(p.relative_to(base).as_posix() for p in (base / "tools/maintenance").rglob("*")
                     if p.is_file() and p.suffix in (".py", ".sh") and "__pycache__" not in p.parts)
    def fingerprint(path):
        return hashlib.sha256(path.read_bytes()).digest() if path.is_file() else None
    return sorted(name for name in paths if fingerprint(running / name) != fingerprint(candidate / name))


def save_resume_state(path, state):
    # Atomic replacement: the supervisor never reads a half-written checkpoint.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".resume-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def resume_candidate(root, path, lock_fd):
    """Private entrypoint called once from a locked, already-stopped deployment."""
    path = path.resolve()
    state = json.loads(path.read_text())
    candidate = path.parent / "candidate"
    if (path.name != "deploy-resume.json" or state.get("protocol") != SELF_REEXEC_PROTOCOL
            or state.get("entered") or state.get("root") != str(root)
            or Path(__file__).resolve() != candidate / "tools/maintenance/bm_deploy.py"
            or not path.parent.name.startswith("bm-deploy-")):
        raise RuntimeError("Stato self-reexec non valido o già consumato")
    if not stat.S_ISREG(path.stat().st_mode) or path.stat().st_mode & 0o077:
        raise RuntimeError("Checkpoint self-reexec non privato")
    lock_stat = (root / "BM_snapshots/.deploy.lock").stat()
    inherited = os.fstat(lock_fd)
    if (lock_stat.st_dev, lock_stat.st_ino) != (inherited.st_dev, inherited.st_ino):
        raise RuntimeError("Lock self-reexec non valido")
    # Same open file description, inherited via pass_fds; do not unlock here.
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.set_inheritable(lock_fd, False)
    old, remote, branch = state["old"], state["remote"], state["branch"]
    if (git(root, "symbolic-ref", "--short", "HEAD").strip() != branch
            or git(root, "rev-parse", "HEAD").strip() != old
            or git(root, "status", "--porcelain").strip()
            or git(candidate, "rev-parse", "HEAD").strip() != remote
            or git(candidate, "write-tree").strip() != state["tree"]):
        raise RuntimeError("Worktree/HEAD cambiati prima del self-reexec")
    if git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip() != git(candidate, "rev-parse", "--path-format=absolute", "--git-common-dir").strip():
        raise RuntimeError("Worktree self-reexec non associata al repository")
    check_tree(candidate, state["tree"])
    git(candidate, "diff", "--quiet")
    patch = pick_patch(root, state["patch"]) if state["patch"] else None
    def checkpoint(**values):
        state.update(values)
        save_resume_state(path, state)
    checkpoint(entered=True)
    say("✅ Pipeline candidata caricata (self-reexec 1/1); lock e log ereditati")
    complete_candidate(root, branch, candidate, path.parent, patch, old, remote, checkpoint)
    return 0


def launch_candidate(root, candidate, path, lock_fd):
    if lock_fd is None:
        raise RuntimeError("Self-reexec richiesto senza supervisore/lock")
    # A new shell + interpreter loads the candidate entrypoint, not the live one.
    env = dict(os.environ, BM_PROJECT_DIR=str(root), PYTHONPATH=str(candidate))
    process = subprocess.Popen(["bash", str(candidate / "deploy.sh"), "--resume-state", str(path),
                                "--resume-lock-fd", str(lock_fd)], cwd=candidate, env=env,
                               pass_fds=(lock_fd,), start_new_session=True)
    try:
        rc = process.wait()
    except BaseException:
        # Forward interruptions to the candidate so its pytest cleanup runs before
        # the supervisor removes the worktree or restores the services.
        # Do not let a second Ctrl+C start rollback while the child is still
        # using the candidate. The child has its own SIGTERM cleanup handler.
        handlers = {sig: signal.signal(sig, signal.SIG_IGN)
                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            process.wait()
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        raise
    if rc:
        raise RuntimeError(f"Pipeline candidata interrotta (exit code {rc})")


def deploy(root, branch, args, *, lock_fd=None):
    global _capture_code
    if git(root, "status", "--porcelain").strip():
        raise RuntimeError("Working tree non pulita; nessuna modifica automatica")
    if git(root, "rev-parse", "--abbrev-ref", "@{upstream}").strip() != f"origin/{branch}":
        raise RuntimeError("Upstream non corrispondente a origin/branch")
    if active(LEGACY_UNIT):
        raise RuntimeError("Servizio legacy attivo: verificare prima del deploy")
    old = git(root, "rev-parse", "HEAD").strip()
    patch = pick_patch(root, args.patch)
    # Cheap preflight checks before downtime; memory is checked AFTER stopping.
    disk_guard(root, 128*1024**2)
    disk_guard(Path(tempfile.gettempdir()), 256*1024**2)
    initial = tuple(u for u in MANAGED_UNITS if active(u))
    # --start retains its existing bot-only meaning; an already running
    # dashboard is always restored, but an absent/disabled one is not enabled.
    desired = UNITS + ((DASHBOARD_UNIT,) if DASHBOARD_UNIT in initial else ()) if args.start else initial
    published = False
    stopped = False
    new = old
    try:
        section("🛑 STOP SERVICE PRE-UPDATE")
        say(", ".join(initial) or "Servizi già spenti")
        stopped = True  # includes partial stop failures
        service("stop", initial)
        if any(active(u) for u in MANAGED_UNITS) or active(LEGACY_UNIT):
            raise RuntimeError("Servizi Barcellometro non tutti arrestati")
        say("✅ Tutte le istanze Barcellometro sono ferme")
        section("📥 GIT PULL / FETCH")
        git(root, "fetch", "origin", capture=False)
        remote = git(root, "rev-parse", f"origin/{branch}").strip()
        git(root, "merge-base", "--is-ancestor", old, remote)
        check_tree(root, remote)
        say("✅ Controlli repository e disco superati")
        with tempfile.TemporaryDirectory(prefix="bm-deploy-") as temp:
            temporary = Path(temp)
            candidate = temporary / "candidate"
            git(root, "worktree", "add", "--detach", str(candidate), remote, capture=False)
            try:
                section("📦 APPLY PATCH ZIP")
                say(patch.name if patch else "Nessuna patch ZIP in attesa")
                if patch:
                    load_patch(patch, candidate, remote)
                git(candidate, "add", "-A", capture=False)
                tree = git(candidate, "write-tree").strip()
                check_tree(candidate, tree)
                changed = pipeline_changed(root, candidate)
                state = {"protocol": SELF_REEXEC_PROTOCOL, "entered": False, "root": str(root),
                         "old": old, "remote": remote, "branch": branch, "tree": tree,
                         "patch": patch.name if patch else None, "new": old, "published": False, "code": None}
                def checkpoint(**values):
                    state.update(values)
                try:
                    if changed:
                        section("🔁 DEPLOY SELF-REEXEC")
                        say("Pipeline aggiornata: " + ", ".join(changed))
                        resume = temporary / "deploy-resume.json"
                        save_resume_state(resume, state)
                        try:
                            launch_candidate(root, candidate, resume, lock_fd)
                        finally:
                            state.update(json.loads(resume.read_text()))
                        if not state["entered"] or not state["published"]:
                            raise RuntimeError("Self-reexec non completato: protocollo candidato incompatibile")
                    else:
                        complete_candidate(root, branch, candidate, temporary, patch, old, remote, checkpoint)
                finally:
                    new, published = state["new"], state["published"]
                    if state["code"]:
                        _capture_code = Path(state["code"])
            finally:
                try:
                    git(root, "worktree", "remove", "--force", str(candidate), capture=False)
                except Exception as exc:
                    if not published:
                        raise
                    say(f"⚠️ Pulizia worktree dopo pubblicazione non riuscita: {exc}")
    except BaseException:
        try:
            if stopped and not published:
                section("♻️ RIPRISTINO SERVICE / REPOSITORY")
                head = git(root, "rev-parse", "HEAD").strip()
                if head == new and new != old:
                    git(root, "reset", "--keep", old, capture=False)
                if git(root, "rev-parse", "HEAD").strip() != old or git(root, "status", "--porcelain").strip():
                    raise RuntimeError("Rollback non verificato: servizi lasciati fermi")
                # Never start previously stopped services because of --start on a failed deploy.
                service("start", initial)
                if not all(healthy(u) for u in initial):
                    raise RuntimeError("Ripristino servizi incompleto: controllare journalctl")
                if new != old and head == new:
                    with contextlib.suppress(Exception):
                        code_snapshot(root, branch)
                say("✅ Versione precedente e stato iniziale dei servizi ripristinati")
        finally:
            # Supervisor owns the ZIP and lock, including when the candidate
            # failed via self-reexec or rollback itself failed. Do not mask the
            # original deployment error if the archive cannot be moved.
            if patch:
                try:
                    archive_patch(root, patch, published=published)
                except Exception as exc:
                    say(f"⚠️ Archiviazione patch non riuscita: {exc}; verificare {patch}")
        raise
    # A published candidate may have migrations: never auto-revert after starting it.
    try:
        if patch:
            archive_patch(root, patch, published=True)
    finally:
        section("▶️ START SERVICE")
        say(", ".join(desired) or "Servizi lasciati spenti")
        service("start", desired)
    if desired:
        section("🩺 HEALTHCHECK")
        time.sleep(8)
        if not all(healthy(u) for u in desired):
            raise RuntimeError("Versione pubblicata, avvio non riuscito: controllare journalctl; nessun rollback DB automatico")
        if DASHBOARD_UNIT in desired:
            if not dashboard_http_healthy():
                raise RuntimeError("Versione pubblicata, healthcheck HTTP dashboard fallito; nessun rollback DB automatico")
            say("✅ Dashboard: /admin 200, API protetta 401 (loopback)")
    section("📜 STATUS")
    say(f"✅ DEPLOY OK: {old[:12]} -> {new[:12]} | servizi: {', '.join(desired) or 'lasciati spenti'}")
    say("✅ DEPLOY COMPLETATO")
    return desired


@contextlib.contextmanager
def capture_output(log_file):
    """Capture native subprocesses as well as Python; keep stdin for sudo.

    tee owns the log descriptor and ignores Ctrl+C; restore terminal streams
    before waiting, so the log is closed before final publication.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    out, err = os.dup(1), os.dup(2)
    process = None
    try:
        process = subprocess.Popen(["tee", "-i", "--output-error=warn", "-a", "--", str(log_file)],
                                   stdin=subprocess.PIPE, stdout=out, stderr=err, start_new_session=True)
        try:
            os.dup2(process.stdin.fileno(), 1)
            os.dup2(process.stdin.fileno(), 2)
            process.stdin.close()
            yield process
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(out, 1)
            os.dup2(err, 2)
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
            process.wait()
    finally:
        os.close(out)
        os.close(err)


def publish_log(root, log_file, code, rc, tee_rc, *, owns_lock):
    """Publish the exact ZIP/TXT pair under the same lock as rotation."""
    folder = root / "BM_snapshots"
    try:
        head = git(root, "rev-parse", "--short", "HEAD").strip()
    except Exception:
        head = "non disponibile"
    footer = (f"\n== DEPLOY LOG END ==\nFine acquisizione: {dt.datetime.now().astimezone().isoformat()}\n"
              f"Esito deploy: {'RIUSCITO' if rc == 0 else 'FALLITO'} (exit code: {rc})\n"
              f"HEAD al termine acquisizione: {head}\nAcquisizione output: exit code {tee_rc}\n")
    with log_file.open("a", encoding="utf-8") as stream:
        stream.write(footer)
    say(footer.rstrip())
    say(f"📄 Log deploy salvato: {log_file}")
    if not owns_lock:
        return  # A concurrent attempt must not replace the active deploy's pair.
    if code is None or code.parent != folder or not code.is_file():
        say("⚠️ Nessuna snapshot CODE associabile; conservato il log storico")
        return
    target = code.with_suffix('.txt')
    with tempfile.NamedTemporaryFile(dir=folder, prefix='.deploy-log-', delete=False) as stream:
        temp = Path(stream.name)
    try:
        shutil.copyfile(log_file, temp)
        temp.chmod(0o600)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    fallback = folder / f"{PREFIX}-deploy-latest.txt"
    if fallback.is_file():
        fallback.rename(log_file.parent / f"{PREFIX}-deploy-legacy-{stamp()}.txt")
    say(f"📄 Log associato al deploy concluso: {target}")


def failure_code_snapshot(root, branch, code):
    """Use a snapshot of the installed HEAD after rollback, never an old pair."""
    head = git(root, "rev-parse", "HEAD").strip()
    folder = root / "BM_snapshots"
    if code is not None and code.parent == folder and code.is_file() and not code.with_suffix('.txt').exists():
        with zipfile.ZipFile(code) as archive:
            if archive.comment.decode("ascii", errors="replace") == head:
                return code
    say("📦 Snapshot CODE del commit operativo dopo il fallimento (non della patch rifiutata)")
    return code_snapshot(root, branch or "detached", ref=head)


class DeployInterrupted(KeyboardInterrupt):
    def __init__(self, signum):
        super().__init__(f"Interruzione: {signal.Signals(signum).name}")
        self.exit_code = 128 + signum


def interrupt_deploy(signum, _frame):
    # Let the existing rollback, worker cleanup and log-finalization paths run.
    raise DeployInterrupted(signum)


def main():
    global _capture_code
    _capture_code = None
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--patch")
    parser.add_argument("--snapshot", choices=("code", "full", "both"))
    parser.add_argument("--start", action="store_true", help="avvia tutte e tre le istanze dopo il deploy")
    parser.add_argument("--resume-state", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--resume-lock-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = args.root.resolve()
    os.umask(0o077)
    if args.resume_state is not None or args.resume_lock_fd is not None:
        if args.resume_state is None or args.resume_lock_fd is None or args.patch or args.snapshot or args.start:
            raise ValueError("Argomenti self-reexec non validi")
        return resume_candidate(root, args.resume_state, args.resume_lock_fd)
    if Path(git(root, "rev-parse", "--show-toplevel").strip()) != root:
        raise ValueError("Directory progetto errata")
    setup(root)
    started = time.monotonic()
    desired = ()
    log_dir = root / "BM_snapshots/deploy_logs"
    with tempfile.NamedTemporaryFile(dir=log_dir, prefix=f"{PREFIX}-deploy-{stamp()}-", suffix=".txt", delete=False) as stream:
        log_file = Path(stream.name)
    with (root / "BM_snapshots/.deploy.lock").open("a") as lock:
        owns_lock = False
        rc = 0
        branch = None
        with capture_output(log_file) as tee:
            try:
                say("== DEPLOY LOG START ==")
                say(f"Inizio acquisizione: {dt.datetime.now().astimezone().isoformat()}")
                say(f"File log: {log_file}")
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    owns_lock = True
                except BlockingIOError:
                    rc = 75
                    raise RuntimeError("Esiste già un deploy Barcellometro in corso")
                section("🚀 DEPLOY START" if not args.snapshot else "🗜️ PROJECT SNAPSHOT ZIP")
                branch = git(root, "symbolic-ref", "--short", "HEAD").strip()
                say(f"Project: {root}")
                say(f"Service: {', '.join(MANAGED_UNITS)} (dashboard se già attiva)")
                say(f"Branch: {branch} | HEAD: {git(root, 'rev-parse', '--short', 'HEAD').strip()}")
                check_cutover_for_deploy(root)
                if args.snapshot:
                    if git(root, "status", "--porcelain").strip():
                        raise RuntimeError("Working tree non pulita: snapshot bloccato")
                    if args.patch or args.start:
                        raise ValueError("--snapshot non combinabile con --patch o --start")
                    if args.snapshot in ("code", "both"):
                        code_snapshot(root, branch)
                    if args.snapshot in ("full", "both"):
                        full_snapshot(root, branch, force=True)
                else:
                    desired = deploy(root, branch, args, lock_fd=lock.fileno())
            except (Exception, KeyboardInterrupt) as exc:
                rc = rc or getattr(exc, "exit_code", 130 if isinstance(exc, KeyboardInterrupt) else 1)
                say(f"❌ DEPLOY/SNAPSHOT INTERROTTO: {exc}")
                if owns_lock:
                    previous_code, _capture_code = _capture_code, None
                    try:
                        _capture_code = failure_code_snapshot(root, branch, previous_code)
                    except Exception as snapshot_exc:
                        _capture_code = None
                        say(f"⚠️ Snapshot CODE del fallimento non disponibile: {snapshot_exc}; conservato il log storico")
            finally:
                timing("TOTAL", started)
        try:
            publish_log(root, log_file, _capture_code, rc, tee.returncode, owns_lock=owns_lock)
        except Exception as exc:
            say(f"❌ Salvataggio finale del log fallito: {exc} | storico: {log_file}")
            rc = rc or 1
        if tee.returncode:
            say(f"⚠️ Acquisizione log non completa (tee exit {tee.returncode})")
            rc = rc or 1
    if rc:
        return rc
    # Journal following is outside both lock and finite deploy log.
    if desired and os.environ.get("FOLLOW_LOGS", "1") == "1":
        section("📜 LOG LIVE")
        say("Ctrl+C per uscire")
        try:
            follow_journal(desired)
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt_deploy)
    try:
        sys.exit(main())
    except (Exception, KeyboardInterrupt) as exc:
        say(f"❌ DEPLOY/SNAPSHOT INTERROTTO: {exc}")
        sys.exit(getattr(exc, "exit_code", 130 if isinstance(exc, KeyboardInterrupt) else 1))
