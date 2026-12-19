"""LLM client — OpenRouter free models (OPENROUTER_API_KEY).

Agents call `generate_content` / `generate_content_async` with a
generation_config dict and read `.text` from the result.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from phases.phase_00.config import get_settings

BASE_URL = "https://openrouter.ai/api/v1/chat/completions"
# Tried in order by OpenRouter itself; the last one is its own pick of any free
# model, so this keeps working when a named model is busy or withdrawn.
# The named two gave correct intents in 2.5-5s when compared on 2026-12-19.
MODELS = ["nvidia/nemotron-3.5-super-vl:free", "nvidia/nemotron-3.5-lightning:free", "openrouter/free"]
_TIMEOUT = 30.0


class _Response:
    """Minimal response wrapper — callers only use `.text`."""

    __slots__ = ("text",)

    def __init__(self, text: str) -> None:
        self.text = text


def _build_payload(contents: Any, generation_config: dict | None) -> dict:
    """Map the agents' (contents, generation_config) style → OpenAI chat payload."""
    cfg = generation_config or {}

    # contents: str → one user message; list → [system, user, ...] (persona style)
    if isinstance(contents, str):
        messages = [{"role": "user", "content": contents}]
    else:
        parts = [str(c) for c in contents]
        messages = []
        if len(parts) > 1:
            messages.append({"role": "system", "content": parts[0]})
            parts = parts[1:]
        for p in parts:
            messages.append({"role": "user", "content": p})

    # Thinking first made replies take 11-20s, too slow for a chat.
    payload: dict = {"model": MODELS[0], "models": MODELS, "messages": messages,
                     "reasoning": {"enabled": False}}

    if "temperature" in cfg:
        payload["temperature"] = cfg["temperature"]

    # JSON mode; not every free model takes a response_schema,
    # so append it to the prompt — Pydantic still validates downstream.
    if cfg.get("response_mime_type") == "application/json":
        payload["response_format"] = {"type": "json_object"}
        schema = cfg.get("response_schema")
        if schema:
            messages[-1]["content"] += (
                "\nReturn ONLY valid JSON matching this schema:\n"
                + json.dumps(schema)
            )

    # Give JSON responses headroom — thinking models burn
    # reasoning tokens inside max_tokens, so a small cap truncates the JSON.
    max_tokens = cfg.get("max_output_tokens")
    if max_tokens:
        payload["max_tokens"] = max(int(max_tokens), 4096)

    return payload


def _extract_text(data: dict) -> str:
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise RuntimeError(f"Unexpected OpenRouter response: {str(data)[:200]}")


class LLMClient:
    def __init__(self) -> None:
        self._key = get_settings().openrouter_api_key

    def _request(self, contents: Any, generation_config: dict | None) -> dict:
        return {
            "headers": {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"},
            "json": _build_payload(contents, generation_config),
        }

    def generate_content(self, contents: Any, generation_config: dict | None = None) -> _Response:
        resp = httpx.post(BASE_URL, timeout=_TIMEOUT, **self._request(contents, generation_config))
        resp.raise_for_status()
        return _Response(_extract_text(resp.json()))

    async def generate_content_async(self, contents: Any, generation_config: dict | None = None) -> _Response:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(BASE_URL, **self._request(contents, generation_config))
        resp.raise_for_status()
        return _Response(_extract_text(resp.json()))
