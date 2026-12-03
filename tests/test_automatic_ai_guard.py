"""No provider/network calls: test durable claims and failure injection."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from app.services.automatic_ai import (AutomaticAiBlocked, AutomaticProviderCoolingDown, AutomaticProviderGuard,
    GUARD_PREFIX, automatic_ai_scope)
from app.services.climate_analysis_service import ClimateAnalysisService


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
