"""All LLM calls go to OpenRouter's free models."""

from types import SimpleNamespace

import httpx
import pytest

from phases.phase_00.services import llm_client as lc


@pytest.fixture
def api(monkeypatch):
    st = SimpleNamespace(status=200, url=None, sent=None)
    monkeypatch.setattr(lc, "get_settings", lambda: SimpleNamespace(openrouter_api_key="or-key"))

    def answer(url, kw):
        st.url, st.sent = url, kw
        return httpx.Response(st.status, json={"choices": [{"message": {"content": "hello"}}]},
                              request=httpx.Request("POST", url))

    class AsyncClient:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, **kw): return answer(url, kw)

    monkeypatch.setattr(lc.httpx, "AsyncClient", AsyncClient)
    monkeypatch.setattr(lc.httpx, "post", lambda url, **kw: answer(url, kw))
    return st


@pytest.mark.asyncio
async def test_both_call_styles_use_free_models_only(api):
    client = lc.LLMClient()
    assert client.generate_content("hi").text == "hello"
    assert (await client.generate_content_async(["system", "user"])).text == "hello"
    assert api.url.startswith("https://openrouter.ai/")
    assert api.sent["headers"]["Authorization"] == "Bearer or-key"
    assert [m["role"] for m in api.sent["json"]["messages"]] == ["system", "user"]
    assert api.sent["json"]["models"] and all("free" in m for m in api.sent["json"]["models"])


def test_json_schema_is_added_to_the_prompt(api):
    lc.LLMClient().generate_content("parse", {"response_mime_type": "application/json",
                                             "response_schema": {"title": "X"}, "max_output_tokens": 256})
    body = api.sent["json"]
    assert body["response_format"] == {"type": "json_object"} and '"title": "X"' in body["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_out_of_quota_raises_so_callers_use_their_rules(api):
    api.status = 429
    with pytest.raises(httpx.HTTPStatusError):
        await lc.LLMClient().generate_content_async("hi")
