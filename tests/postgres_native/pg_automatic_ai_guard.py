"""No provider/network calls: test durable claims and failure injection."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from app.services.automatic_ai import (AutomaticAiBlocked, AutomaticProviderCoolingDown, AutomaticProviderGuard,
    GUARD_PREFIX, automatic_ai_scope)
from app.services.climate_analysis_service import ClimateAnalysisService
from tests.postgres_native.repository import open_test_repository


def test_provider_scope_reuses_success_and_blocks_replay_across_instances():
    async def run():
        db = await open_test_repository()
        try:
            invoke = AsyncMock(return_value='result')
            with automatic_ai_scope('slot', 1):
                guard = AutomaticProviderGuard(db)
                for _ in range(2):
                    assert await guard.run('ollama','model','text','prompt',invoke) == 'result'
            with automatic_ai_scope('slot', 1):
                with pytest.raises(AutomaticAiBlocked):
                    await AutomaticProviderGuard(db).run('ollama','model','text','prompt',invoke)
            assert invoke.await_count == 1
            with automatic_ai_scope('slot', 2):
                assert await guard.run('ollama','model','text','prompt',invoke) == 'result'
            # Manual calls are not deduplicated.
            await guard.run('ollama','model','text','prompt',invoke)
            await guard.run('ollama','model','text','prompt',invoke)
            assert invoke.await_count == 4
        finally:
            await db.close()
    asyncio.run(run())


def test_database_failure_before_ai_blocks_whole_scope():
    async def run():
        db = await open_test_repository()
        try:
            db.claim_automatic_ai_attempt = AsyncMock(side_effect=RuntimeError('lock'))
            invoke = AsyncMock()
            guard = AutomaticProviderGuard(db)
            with automatic_ai_scope('slot'):
                for model in ('main','fallback'):
                    with pytest.raises(AutomaticAiBlocked):
                        await guard.run('ollama',model,'text','prompt',invoke)
            invoke.assert_not_awaited()
            assert db.claim_automatic_ai_attempt.await_count == 1
        finally:
            await db.close()
    asyncio.run(run())


def test_uncertain_provider_failure_is_not_replayed():
    async def run():
        db = await open_test_repository()
        try:
            invoke = AsyncMock(side_effect=TimeoutError())
            with automatic_ai_scope('slot'):
                with pytest.raises(TimeoutError):
                    await AutomaticProviderGuard(db).run('ollama','m','text','p',invoke)
            with automatic_ai_scope('slot'):
                with pytest.raises(AutomaticAiBlocked):
                    await AutomaticProviderGuard(db).run('ollama','m','text','p',invoke)
            assert invoke.await_count == 1
        finally:
            await db.close()
    asyncio.run(run())


def test_expired_guard_cleanup_does_not_remove_other_caches():
    async def run():
        db = await open_test_repository()
        try:
            key=GUARD_PREFIX+'test'
            assert await db.claim_automatic_ai_attempt(key,'owner',60)
            assert not await db.claim_automatic_ai_attempt(key,'other',60)
            assert not await db.complete_automatic_ai_attempt(key,'other','bad')
            assert await db.complete_automatic_ai_attempt(key,'owner','good')
            assert await db.get_cache(key)=='good'
            await db.set_cache('qna:test','unrelated',60)
            await db.execute('UPDATE kv_cache SET expires_at=%s',('2000-01-01T00:00:00+00:00',))
            assert await db.claim_automatic_ai_attempt(key,'new',60)
            assert (await db.fetchone('SELECT value FROM kv_cache WHERE key=%s',('qna:test',)))['value']=='unrelated'
            assert not await db.complete_automatic_ai_attempt(key,'owner','stale')
        finally:
            await db.close()
    asyncio.run(run())


def fake_ai():
    ai=Mock()
    ai.is_enabled.return_value=True
    ai.get_model_config.return_value='ollama:m'
    ai.get_fallback_model.return_value=None
    ai.get_runtime_model_contributors.return_value=['m']
    payload=ClimateAnalysisService().classify_rule_based(content='grazie', mentions=[],reply_to_id='').to_dict()
    ai.ask_for_task_with_validator=AsyncMock(return_value=json.dumps(payload))
    ai.ask_for_task=AsyncMock(return_value=None)
    return ai


@pytest.mark.parametrize('fail_result_write',[False,True])
def test_climate_restart_does_not_repeat_after_persistence_failure(fail_result_write):
    async def run():
        db=await open_test_repository()
        try:
            ai=fake_ai(); service=ClimateAnalysisService(ai,database=db)
            rows=[{'message_id':'1','author_id':'u','content':'grazie'}]
            if fail_result_write:
                db.complete_automatic_ai_attempt=AsyncMock(side_effect=RuntimeError('db failure'))
            a, models=await service.analyze_window(rows=rows,automatic_scope=('g','c'))
            assert a['ai_used'] and models==['m']
            b,_=await service.analyze_window(rows=rows,automatic_scope=('g','c'))
            assert b['ai_used'] # in-process result reused even if storage failed
            c,_=await ClimateAnalysisService(ai,database=db).analyze_window(rows=rows,automatic_scope=('g','c'))
            assert c['ai_used'] is not fail_result_write
            assert ai.ask_for_task_with_validator.await_count==1
            # New message version is eligible for a new analysis.
            rows[0]['content']='ottimo'
            await service.analyze_window(rows=rows,automatic_scope=('g','c'))
            assert ai.ask_for_task_with_validator.await_count==2
        finally:
            await db.close()
    asyncio.run(run())


def test_real_ai_service_does_not_fallback_after_guard_denial():
    from tests._ai_test_dependencies import ensure_ai_test_dependencies
    ensure_ai_test_dependencies()
    from app.services.ai import AiService
    async def run():
        db=await open_test_repository()
        try:
            ai=AiService(db,'')
            ai._enabled=True
            ai._model_map={'campaign_prompt':'ollama:main'}
            ai._fallback_model_map={'campaign_prompt':'ollama:fallback'}
            ai._ollama.generate_text=AsyncMock(return_value='text')
            with automatic_ai_scope('slot'):
                assert await ai.ask_for_task('campaign_prompt','prompt','sys')=='text'
            with automatic_ai_scope('slot'):
                with pytest.raises(AutomaticAiBlocked):
                    await ai.ask_for_task('campaign_prompt','prompt','sys')
            assert ai._ollama.generate_text.await_count==1
        finally:
            await db.close()
    asyncio.run(run())


def test_smoke_automatic_ai_sql_contract_on_native_repository():
    from datetime import datetime, timedelta, timezone
    from tools.maintenance.bm_postgres_smoke import exercise_automatic_ai
    async def run():
        db = await open_test_repository()
        try:
            now = datetime.now(timezone.utc)
            await exercise_automatic_ai(db, db, now, (now-timedelta(seconds=1)).isoformat())
        finally:
            await db.close()
    asyncio.run(run())


def test_concurrent_claim_cannot_invoke_after_sibling_database_failure():
    async def run():
        db = await open_test_repository()
        try:
            first_started = asyncio.Event()
            release_first = asyncio.Event()
            attempts = 0
            original = db.claim_automatic_ai_attempt
            async def claim(*args):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    first_started.set()
                    await release_first.wait()
                    return await original(*args)
                raise RuntimeError('database unavailable')
            db.claim_automatic_ai_attempt = claim
            invoke = AsyncMock(return_value='result')
            guard = AutomaticProviderGuard(db)
            with automatic_ai_scope('concurrent failure'):
                first = asyncio.create_task(guard.run('ollama', 'm', 'text', 'first', invoke))
                await first_started.wait()
                try:
                    with pytest.raises(AutomaticAiBlocked):
                        await guard.run('ollama', 'm', 'text', 'second', invoke)
                finally:
                    release_first.set()
                with pytest.raises(AutomaticAiBlocked):
                    await first
            invoke.assert_not_awaited()
            assert attempts == 2
        finally:
            await db.close()
    asyncio.run(run())
