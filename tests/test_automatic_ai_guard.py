"""No provider/network calls: test durable claims and failure injection."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from app.services.automatic_ai import (AutomaticAiBlocked, AutomaticProviderCoolingDown, AutomaticProviderGuard,
    GUARD_PREFIX, automatic_ai_scope)
from app.services.climate_analysis_service import ClimateAnalysisService
from tests.test_postgres_schema_repository import LocalExecutor


def test_provider_scope_reuses_success_and_blocks_replay_across_instances():
    async def run():
        db = LocalExecutor()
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
            db.conn.close()
    asyncio.run(run())


def test_database_failure_before_ai_blocks_whole_scope():
    async def run():
        db = LocalExecutor()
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
            db.conn.close()
    asyncio.run(run())


def test_uncertain_provider_failure_is_not_replayed():
    async def run():
        db = LocalExecutor()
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
            db.conn.close()
    asyncio.run(run())


def test_provider_failure_circuit_does_not_block_manual_calls():
    async def run():
        guard = AutomaticProviderGuard(Mock(claim_automatic_ai_attempt=AsyncMock(return_value=True)))
        invoke = AsyncMock(side_effect=TimeoutError())
        for i in range(3):
            with automatic_ai_scope('slot', i):
                with pytest.raises(TimeoutError):
                    await guard.run('ollama','m','text','p',invoke)
        with automatic_ai_scope('slot', 4):
            with pytest.raises(AutomaticProviderCoolingDown):
                await guard.run('ollama','m','text','p',invoke)
        assert invoke.await_count == 3
        with pytest.raises(TimeoutError):
            await guard.run('ollama','m','text','p',invoke)
        assert invoke.await_count == 4
    asyncio.run(run())


def test_expired_guard_cleanup_does_not_remove_other_caches():
    async def run():
        db = LocalExecutor()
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
            db.conn.close()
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
        db=LocalExecutor()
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
            db.conn.close()
    asyncio.run(run())


def test_climate_invalid_validation_never_reinvokes_unvalidated_models():
    ai=fake_ai(); ai.ask_for_task_with_validator.return_value=None
    asyncio.run(ClimateAnalysisService(ai).analyze_window(rows=[{'content':'grazie'}]))
    ai.ask_for_task_with_validator.assert_awaited_once()
    ai.ask_for_task.assert_not_awaited()


def test_guard_budget_and_concurrency(monkeypatch):
    from app.services import automatic_ai
    monkeypatch.setattr(automatic_ai, 'MAX_PROVIDER_ATTEMPTS', 3)
    async def run():
        guard=AutomaticProviderGuard(Mock(claim_automatic_ai_attempt=AsyncMock(return_value=True)))
        running=peak=0
        async def invoke():
            nonlocal running,peak
            running+=1
            peak=max(peak,running)
            await asyncio.sleep(.01)
            running-=1
            return 'ok'
        with automatic_ai_scope('slot'):
            out=await asyncio.gather(*(guard.run('ollama','m','text',str(i),invoke) for i in range(4)),return_exceptions=True)
        assert out.count('ok')==3
        assert sum(isinstance(x,AutomaticAiBlocked) for x in out)==1
        assert peak==2
    asyncio.run(run())


def test_real_ai_service_does_not_fallback_after_guard_denial():
    from tests._ai_test_dependencies import ensure_ai_test_dependencies
    ensure_ai_test_dependencies()
    from app.services.ai import AiService
    async def run():
        db=LocalExecutor()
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
            db.conn.close()
    asyncio.run(run())


def test_smoke_automatic_ai_sql_contract_on_local_executor():
    from datetime import datetime, timedelta, timezone
    from tools.maintenance.bm_postgres_smoke import exercise_automatic_ai
    db=LocalExecutor()
    try:
        now=datetime.now(timezone.utc)
        asyncio.run(exercise_automatic_ai(db,db,now, (now-timedelta(seconds=1)).isoformat()))
    finally:
        db.conn.close()


def test_concurrent_claim_cannot_invoke_after_sibling_database_failure():
    async def run():
        db = LocalExecutor()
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
            db.conn.close()
    asyncio.run(run())


def test_automatic_provider_without_repository_cannot_bypass_persistence():
    async def run():
        invoke = AsyncMock(return_value='manual')
        guard = AutomaticProviderGuard(None)
        with automatic_ai_scope('slot'):
            with pytest.raises(AutomaticAiBlocked):
                await guard.run('ollama', 'm', 'text', 'p', invoke)
        invoke.assert_not_awaited()
        assert await guard.run('ollama', 'm', 'text', 'p', invoke) == 'manual'
    asyncio.run(run())


def test_climate_automatic_without_repository_uses_local_analysis():
    ai = fake_ai()
    result, models = asyncio.run(ClimateAnalysisService(ai).analyze_window(
        rows=[{'message_id': '1', 'content': 'grazie'}], automatic_scope=('g', 'c')))
    assert not result['ai_used'] and models == []
    ai.ask_for_task_with_validator.assert_not_awaited()
    ai.ask_for_task.assert_not_awaited()
