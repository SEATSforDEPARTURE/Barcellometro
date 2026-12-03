"""Bound automatic AI effects to a durable operation, not a scheduler tick.

Manual commands do not enter this context. No DB transaction spans a provider
call. A committed attempt is never released on cancellation or uncertain failure.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)
GUARD_PREFIX = 'bm.ai.guard.v1:'
GUARD_TTL = 86400
MAX_PROVIDER_ATTEMPTS = 64
MAX_AUTOMATIC_CONCURRENCY = 2


def fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


@dataclass
class AutomaticScope:
    key: str
    attempts: set[str] = field(default_factory=set)
    blocked: bool = False
    results: dict = field(default_factory=dict)


_scope: ContextVar[AutomaticScope | None] = ContextVar('automatic_ai_scope', default=None)


@contextmanager
def automatic_ai_scope(*parts):
    token = _scope.set(AutomaticScope(fingerprint(*parts)))
    try:
        yield
    finally:
        _scope.reset(token)


def is_automatic_ai():
    return _scope.get() is not None


class AutomaticAiBlocked(RuntimeError):
    pass


class AutomaticProviderCoolingDown(RuntimeError):
    """The configured alternate provider can still be tried."""


class AutomaticProviderGuard:
    def __init__(self, database):
        self.database = database
        self._semaphore = asyncio.Semaphore(MAX_AUTOMATIC_CONCURRENCY)
        self._failures = {}

    async def run(self, provider, model, mode, payload, invoke):
        scope = _scope.get()
        if scope is None:
            return await invoke()
        digest = fingerprint(provider, model, mode, payload)
        if not scope.blocked and digest in scope.results:
            return scope.results[digest]
        if scope.blocked or digest in scope.attempts or len(scope.attempts) >= MAX_PROVIDER_ATTEMPTS:
            raise AutomaticAiBlocked('automatic AI duplicate or operation budget exhausted')
        scope.attempts.add(digest)
        key = GUARD_PREFIX + 'provider:' + fingerprint(scope.key, digest)
        async with self._semaphore:
            if scope.blocked:
                raise AutomaticAiBlocked('automatic AI operation blocked')
            target = (provider, model)
            _, until = self._failures.get(target, (0, 0.0))
            if until > time.monotonic():
                raise AutomaticProviderCoolingDown('automatic AI provider cooling down')
            if until:
                self._failures.pop(target, None)
            # Runtime PostgreSQL must commit the attempt BEFORE contacting AI.
            # SQLite compatibility tests retain the in-process scope guard.
            from app.services.database_runtime import is_postgres
            if is_postgres(self.database):
                try:
                    won = await self.database.claim_automatic_ai_attempt(key, 'attempted', GUARD_TTL)
                except Exception as exc:
                    scope.blocked = True
                    logger.warning('automatic AI blocked: cannot persist attempt (%s)', type(exc).__name__)
                    raise AutomaticAiBlocked('automatic AI persistence unavailable') from exc
                if not won:
                    logger.info("[AI-AUTO] duplicate blocked operation=%s", scope.key[:12])
                    raise AutomaticAiBlocked('automatic AI attempt already persisted')
                # Another concurrent claim in this operation may have failed
                # while this one was awaiting the database. Keep the durable
                # marker but do not start an external effect after that denial.
                if scope.blocked:
                    raise AutomaticAiBlocked('automatic AI operation blocked during claim')
            logger.info("[AI-AUTO] admitted provider=%s model=%s mode=%s operation=%s", provider, model, mode, scope.key[:12])
            try:
                result = await invoke()
            except Exception:
                count = self._failures.get(target, (0, 0.0))[0] + 1
                self._failures[target] = (count, time.monotonic() + 300 if count >= 3 else 0.0)
                raise
            else:
                self._failures.pop(target, None)
                scope.results[digest] = result
                return result
