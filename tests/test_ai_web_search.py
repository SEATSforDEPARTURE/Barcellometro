import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from tests._ai_test_dependencies import ensure_ai_test_dependencies

ensure_ai_test_dependencies()

from app.services.ai import AiService


def test_ask_general_with_web_calls_responses_with_tool() -> None:
    service = AiService(Mock(), api_key="x")
    client = Mock()
    client.responses.create = AsyncMock(return_value=SimpleNamespace(output_text="ok"))
    service._enabled = True
    service._client = client
    service._model_map = {"summary": "openai:gpt-4o-mini"}

    out = asyncio.run(
        service.ask_general_with_web(
            question="meteo domani a Torino",
            persona_system="Sei Barcellometro",
            history=[{"role": "user", "content": "meteo domani a Torino"}],
        )
    )

    assert out == "ok"
    kwargs = client.responses.create.await_args.kwargs
    assert kwargs["model"] == "gpt-4o-mini"
    assert kwargs["tools"] == [{"type": "web_search"}]
    assert kwargs["input"][0]["role"] == "system"


def test_load_settings_initializes_audio_summary_default() -> None:
    db = Mock()

    async def _get_setting(key: str):
        values = {
            "ai_enabled": "true",
            "ai_model.summary": "openai:gpt-4.1-mini",
            "ai_model.transcription": "openai:gpt-4o-transcribe",
            "ai_model.translation": "openai:gpt-4o-mini",
        }
        return values.get(key)

    db.get_setting = AsyncMock(side_effect=_get_setting)
    db.set_setting = AsyncMock()
    service = AiService(db, api_key="")

    asyncio.run(service.load_settings())

    assert service.get_model_config("audio_summary") == "openai:gpt-4o-mini"
    db.set_setting.assert_any_await("ai_model.audio_summary", "openai:gpt-4o-mini")
