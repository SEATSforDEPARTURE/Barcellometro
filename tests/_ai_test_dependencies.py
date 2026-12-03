"""Shared import doubles for the isolated AI unit-test family.

Do not import this from conftest: other families need real libraries.
"""
import sys
from types import ModuleType


class OfflineAsyncClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, *args, **kwargs):
        raise RuntimeError("unavailable")


def ensure_ai_test_dependencies():
    if "httpx" not in sys.modules:
        module = ModuleType("httpx")
        module.AsyncClient = OfflineAsyncClient
        sys.modules["httpx"] = module
    if "openai" not in sys.modules:
        module = ModuleType("openai")
        module.AsyncOpenAI = object
        sys.modules["openai"] = module
