import asyncio
from unittest.mock import AsyncMock, Mock

from tests._ai_test_dependencies import ensure_ai_test_dependencies

ensure_ai_test_dependencies()

from app.services.ai import AiService
from app.services.ai_utils import parse_model_string


def test_parse_model_string() -> None:
    assert parse_model_string("openai:gpt-4o-mini") == ("openai", "gpt-4o-mini")
    assert parse_model_string("ollama:qwen2.5:1.5b") == ("ollama", "qwen2.5:1.5b")
    assert parse_model_string("gpt-4o-mini") == ("openai", "gpt-4o-mini")


def test_generate_text_uses_fallback() -> None:
    service = AiService(Mock(), api_key="")
    service._enabled = True
    service._model_map = {"summary": "openai:gpt-4o-mini"}
    service._fallback_model_map = {"summary": "ollama:qwen2.5:1.5b"}
    service.ask_for_task = AsyncMock(return_value="ok-fallback")

    out = asyncio.run(service.generate_text("summary", "prompt", "sys"))

    assert out == "ok-fallback"
    service.ask_for_task.assert_awaited_once_with("summary", "prompt", "sys")
