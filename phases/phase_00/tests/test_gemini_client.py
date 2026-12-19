"""When Emergent refuses a call, Bhook uses the Gemini key instead."""

from types import SimpleNamespace

import httpx
import pytest

from phases.phase_00.services import gemini_client as g


@pytest.fixture
def llm(monkeypatch):
    calls = {"emergent": 0, "gemini": 0, "status": 401}
    monkeypatch.setattr(g, "_emergent_off_until", 0.0)
    monkeypatch.setattr(g, "get_settings", lambda: SimpleNamespace(
        emergent_llm_key="e", gemini_api_key=calls.get("gemini_key", "g")))

    def answer():
        calls["emergent"] += 1
        if calls["status"] == "timeout":
            raise httpx.ReadTimeout("slow")
        return httpx.Response(calls["status"], json={"choices": [{"message": {"content": "from emergent"}}]},
                              request=httpx.Request("POST", "https://x"))

    class AsyncClient:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, **kw): return answer()

    def gemini(**kw):
        calls["gemini"] += 1
        return SimpleNamespace(text="from gemini")

    async def agemini(**kw):
        return gemini()

    monkeypatch.setattr(g.httpx, "AsyncClient", AsyncClient)
    monkeypatch.setattr(g.httpx, "post", lambda url, **kw: answer())
    monkeypatch.setattr(g.GeminiModel, "_direct", lambda self: SimpleNamespace(
        models=SimpleNamespace(generate_content=gemini),
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=agemini))))
    return calls


@pytest.mark.asyncio
async def test_inactive_key_switches_and_is_not_retried_every_call(llm):
    m = g.GeminiModel()
    assert (await m.generate_content_async("hi")).text == "from gemini"
    assert m.generate_content("hi").text == "from gemini"
    assert (await g.GeminiModel().generate_content_async("hi")).text == "from gemini"
    assert llm["emergent"] == 1 and llm["gemini"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503, "timeout"])
async def test_temporary_failure_switches_for_that_call_only(llm, status):
    llm["status"] = status
    m = g.GeminiModel()
    assert (await m.generate_content_async("hi")).text == "from gemini"
    llm["status"] = 200
    assert (await m.generate_content_async("hi")).text == "from emergent"


@pytest.mark.asyncio
async def test_without_a_gemini_key_the_error_surfaces(llm):
    llm["gemini_key"] = ""
    with pytest.raises(httpx.HTTPStatusError):
        await g.GeminiModel().generate_content_async("hi")


def test_gemini_client_is_kept_for_the_whole_call(monkeypatch):
    monkeypatch.setattr(g, "get_settings", lambda: SimpleNamespace(emergent_llm_key="", gemini_api_key="g"))
    m = g.GeminiModel()
    assert m._direct() is m._direct()
